# /// script
# dependencies = [
#   "fastapi",
#   "uvicorn",
#   "httpx",
# ]
# ///

import asyncio
import json
import httpx
import os
import logging
import threading
import hashlib
import time
import traceback
from urllib.parse import urlparse
from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse, JSONResponse

# --- 日志配置 ---
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S"
)
logger = logging.getLogger("mimo-proxy")

app = FastAPI()

# 小米官方 OpenAI 兼容端点
TARGET_URL = "https://token-plan-cn.xiaomimimo.com/v1/chat/completions"

# 多轮思考模式：客户端常不回传 reasoning；按「第 k 条 assistant 对应第 k 次流式思维」建索引列表（非 pop）
# 按会话隔离：组合 user + 稳定对话开头指纹 + 可选显式 ID；同会话流式串行化，降低多终端/并发串台
_reasoning_lock = threading.Lock()
_reasoning_sessions: dict[str, list[str]] = {}  # session_key -> reasoning_history
_session_cleanup_lock = threading.Lock()
_last_cleanup_time = 0.0
# 同一 session_key 上同时只允许一路流式上游，避免两段 reasoning 交错 append
_session_stream_locks: dict[str, asyncio.Lock] = {}
_session_stream_locks_guard = asyncio.Lock()

# 需要脱敏的请求头（值只保留前 16 字符）
_SENSITIVE_HEADERS = {"authorization", "cookie", "set-cookie", "x-api-key", "proxy-authorization"}


def _truthy_env(name: str) -> bool:
    """判断环境变量是否为常见真值（用于开关类配置）。"""
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def _verbose_body_logging() -> bool:
    """MIMO_VERBOSE_BODY=1 时打印完整请求体（含 messages 全文），默认关闭以降低日志体积。"""
    return _truthy_env("MIMO_VERBOSE_BODY")


def _resolve_http_proxy_for_upstream() -> tuple[str | None, str]:
    """
    解析转发小米 API 时 httpx 使用的 HTTP(S) 代理。
    返回 (proxy_url, source说明)：source 标明来自哪一环境变量，便于区分「本程序未写死代理、
    而是继承了终端/系统的 HTTPS_PROXY」这一情况。

    - MIMO_DISABLE_HTTP_PROXY=1：强制直连，忽略全局 HTTPS_PROXY。
    - MIMO_HTTP_PROXY：非空时优先使用。
    - 否则沿用 HTTPS_PROXY / https_proxy（常见为 Clash、公司脚本写入）。
    """
    if _truthy_env("MIMO_DISABLE_HTTP_PROXY"):
        return None, "已忽略环境代理(MIMO_DISABLE_HTTP_PROXY=1，强制直连)"
    explicit = (os.environ.get("MIMO_HTTP_PROXY") or "").strip()
    if explicit:
        return explicit, "环境变量 MIMO_HTTP_PROXY"
    h = (os.environ.get("HTTPS_PROXY") or "").strip()
    if h:
        return h, "环境变量 HTTPS_PROXY（多为系统/终端继承，非本程序默认开启）"
    h2 = (os.environ.get("https_proxy") or "").strip()
    if h2:
        return h2, "环境变量 https_proxy（多为系统/终端继承）"
    return None, "未设置（进程内无 HTTP 代理，直连小米）"


def _proxy_label(proxy_url: str | None) -> str:
    """日志中展示代理目标（不含用户名密码路径），便于排查连接问题。"""
    if not proxy_url:
        return "未使用(直连)"
    try:
        u = urlparse(proxy_url)
        host = u.hostname or "?"
        port = u.port
        hostport = f"{host}:{port}" if port else host
        return f"{u.scheme or 'http'}://{hostport}"
    except Exception:
        return "已配置(URL 无法解析)"


def _sanitize_headers(headers: dict) -> dict:
    """对敏感 header 值做截断脱敏，方便日志打印"""
    result = {}
    for k, v in headers.items():
        if k.lower() in _SENSITIVE_HEADERS and len(v) > 16:
            result[k] = v[:16] + "...(truncated)"
        else:
            result[k] = v
    return result


async def _get_session_stream_lock(session_key: str) -> asyncio.Lock:
    # 同一 session_key 复用一把 asyncio.Lock，保证多路流式不会交错写 reasoning 缓存
    async with _session_stream_locks_guard:
        if session_key not in _session_stream_locks:
            _session_stream_locks[session_key] = asyncio.Lock()
        return _session_stream_locks[session_key]


def _reasoning_cache_enabled() -> bool:
    # 默认开启；MIMO_REASONING_CACHE=0 关闭（多客户端并发同一代理时索引可能错位）
    return os.environ.get("MIMO_REASONING_CACHE", "1").strip() not in ("0", "false", "False")


def _missing_reasoning_placeholder() -> str:
    """
    思考模式下小米 API 要求历史中每条 assistant 均携带 reasoning_content。
    从其它模型迁入、或尚无本代理缓存时，用占位文本通过参数校验（可自定义）。
    """
    raw = (os.environ.get("MIMO_MISSING_REASONING_PLACEHOLDER") or "").strip()
    if raw:
        return raw
    return "[No reasoning preserved for this history turn.]"


def _normalize_content_for_fingerprint(raw) -> str:
    """将 content 规范为可参与指纹的纯文本（多模态只取 text 段）。"""
    if isinstance(raw, str):
        return raw
    if isinstance(raw, list):
        texts: list[str] = []
        for item in raw:
            if isinstance(item, dict) and item.get("type") == "text":
                texts.append(str(item.get("text", "")))
        return "\n".join(texts)
    return str(raw)


def _stable_thread_opening_signature(messages: list[dict]) -> str:
    """
    生成跨轮稳定的「对话开头」指纹：从首条起直到第一条 user（含其前所有 system/developer）。
    多轮请求里后续轮次仍包含相同开头，故指纹不变，可与 reasoning 列表对齐。
    """
    if not messages:
        return "empty"
    parts: list[str] = []
    for m in messages:
        role = m.get("role") or ""
        if role in ("system", "developer"):
            parts.append(f"{role}\0{_normalize_content_for_fingerprint(m.get('content'))}")
            continue
        if role == "user":
            parts.append(f"{role}\0{_normalize_content_for_fingerprint(m.get('content'))}")
            break
        # 少见：user 前出现其它角色，纳入一条以免与标准双消息开头撞车
        parts.append(f"{role}\0{_normalize_content_for_fingerprint(m.get('content'))}")
        break
    return "\x1e".join(parts) if parts else "empty"


def _extract_explicit_session_id(request: Request, raw_body: dict) -> str | None:
    """
    可选显式会话 ID：请求头（默认 x-mimo-session-id）或 metadata.mimo_session_id，
    多标签/多窗口并行时由客户端自行保证唯一，可彻底避免仅靠内容指纹的碰撞。
    """
    header_name = os.environ.get("MIMO_SESSION_ID_HEADER", "x-mimo-session-id").lower()
    for hk, hv in request.headers.items():
        if hk.lower() == header_name and str(hv).strip():
            return str(hv).strip()[:128]
    meta = raw_body.get("metadata")
    if isinstance(meta, dict):
        for mk in ("mimo_session_id", "mimoProxySessionId"):
            v = meta.get(mk)
            if v is not None and str(v).strip():
                return str(v).strip()[:128]
    return None


def _build_reasoning_session_key(
    request: Request, raw_body: dict, messages: list[dict]
) -> str:
    """
    reasoning 缓存命名空间：优先显式会话 ID；否则为 user + 稳定开头指纹（anon 时并入客户端 IP）。
    """
    user_id = str(raw_body.get("user") or "").strip() or "anon"
    explicit = _extract_explicit_session_id(request, raw_body)
    client_host = (request.client.host if request.client else "") or "unknown"
    if explicit:
        inner = f"explicit|{explicit}"
    else:
        sig = _stable_thread_opening_signature(messages)
        inner = f"fp|{hashlib.sha256(sig.encode('utf-8')).hexdigest()}"
    if user_id == "anon":
        raw = f"{user_id}\x00{client_host}\x00{inner}"
    else:
        raw = f"{user_id}\x00{inner}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def _cleanup_old_sessions():
    """按时间节流检查；会话数超过上限时删除一批最早写入的 key，降低内存占用。"""
    global _last_cleanup_time
    now = time.time()
    # 每 10 分钟清理一次
    if now - _last_cleanup_time < 600:
        return
    with _session_cleanup_lock:
        _last_cleanup_time = now
        # 简单策略：如果会话数超过 100，清空最早的 50 个
        if len(_reasoning_sessions) > 100:
            keys_to_remove = list(_reasoning_sessions.keys())[:50]
            for k in keys_to_remove:
                del _reasoning_sessions[k]
            logger.info("清理过期会话缓存，当前剩余 %d 个会话", len(_reasoning_sessions))


def clean_messages(messages, session_key: str):
    """
    清洗消息列表：
    1. 将 content 从 list 转换为 string。
    2. 保留 tool 角色必须的 tool_call_id。
    3. 保留 assistant 角色可能包含的 tool_calls。
    4. 保留或补全 assistant 的 reasoning_content：优先请求内原文，其次本会话缓存，最后用占位以满足思考模式必填。
    """
    cleaned = []
    # 与当前会话的 reasoning_history 下标对齐
    assistant_index = 0
    inject_ok = 0
    inject_placeholder = 0

    # 复制一份快照，避免读列表期间并发 append 导致长度与内容不一致
    with _reasoning_lock:
        session_history = list(_reasoning_sessions.get(session_key, []))

    for msg in messages:
        role = msg.get("role")
        raw_content = msg.get("content", "")

        # 处理 content 格式：如果是列表，提取 text 部分
        content_str = ""
        if isinstance(raw_content, list):
            parts = [item["text"] for item in raw_content if item.get("type") == "text"]
            content_str = "\n".join(parts)
        else:
            content_str = str(raw_content)

        new_msg = {"role": role, "content": content_str}

        # 修复 tool_call_id 丢失问题
        if role == "tool":
            new_msg["tool_call_id"] = msg.get("tool_call_id")

        # 修复 assistant 发出的工具调用指令丢失问题
        if "tool_calls" in msg:
            new_msg["tool_calls"] = msg.get("tool_calls")

        # 思考模式：上游要求历史里每条 assistant 都带 reasoning_content（缺则 400）
        if role == "assistant":
            rc = msg.get("reasoning_content")
            if rc is not None and str(rc).strip() != "":
                new_msg["reasoning_content"] = rc if isinstance(rc, str) else str(rc)
            elif _reasoning_cache_enabled() and assistant_index < len(session_history):
                new_msg["reasoning_content"] = session_history[assistant_index]
                inject_ok += 1
            else:
                # 无原文且无缓存命中（含关闭缓存）：占位以满足 Param 校验，常见于换模型后的历史
                new_msg["reasoning_content"] = _missing_reasoning_placeholder()
                inject_placeholder += 1

            assistant_index += 1

        cleaned.append(new_msg)

    if _reasoning_cache_enabled() and inject_ok:
        logger.info(
            "会话[%s]从缓存补全 %d 条 assistant 的 reasoning_content（缓存共 %d 条）",
            session_key, inject_ok, len(session_history),
        )
    if inject_placeholder:
        logger.info(
            "会话[%s]对 %d 条 assistant 使用 reasoning 占位（换模型/无缓存/未命中时可避免上游 400），"
            "可通过 MIMO_MISSING_REASONING_PLACEHOLDER 自定义占位文本",
            session_key,
            inject_placeholder,
        )
    return cleaned

@app.get("/")
@app.get("/v1")
async def health_check():
    return {"status": "Proxy is running", "target": TARGET_URL}

@app.post("/v1/chat/completions")
async def proxy_mimo(request: Request):
    # 无 messages 时闭包仍可能引用，先给默认值避免 NameError
    session_key = "default"
    # 打印完整请求信息，便于排查会话标识、鉴权头等问题
    logger.info("=" * 60)
    logger.info(
        ">>> [FULL REQUEST] %s %s from %s:%s",
        request.method, request.url.path, request.client.host, request.client.port,
    )
    logger.info(">>> [REQUEST HEADERS] %s", json.dumps(_sanitize_headers(dict(request.headers)), ensure_ascii=False))
    try:
        raw_body = await request.json()
        # 仅在 MIMO_VERBOSE_BODY=1 时打印完整请求体；默认只打摘要，避免 messages 全文撑爆日志
        if _verbose_body_logging():
            logger.info(">>> [REQUEST BODY] %s", json.dumps(raw_body, ensure_ascii=False, default=str))
        else:
            msgs_count = len(raw_body.get("messages") or [])
            logger.info(
                ">>> [REQUEST BODY 摘要] model=%s | messages=%d | stream=%s | user=%s",
                raw_body.get("model"),
                msgs_count,
                raw_body.get("stream"),
                raw_body.get("user"),
            )
        
        # 1. 字段白名单过滤，剔除小米不支持的私有字段
        allowed_keys = [
            "model", "messages", "stream", "temperature",
            "top_p", "tools", "tool_choice", "max_tokens", "user", "stream_options",
        ]
        body = {k: v for k, v in raw_body.items() if k in allowed_keys}
        
        # 2. 清洗消息格式并修复 Tool Call ID
        if "messages" in body:
            msgs = body["messages"]
            # 生成会话 key：user + 稳定开头指纹 或 显式 ID，用于多终端隔离 reasoning 缓存
            session_key = _build_reasoning_session_key(request, raw_body, msgs)
            logger.info(">>> [SESSION] reasoning 缓存键(前 16 位): %s...", session_key[:16])
            # 首轮仅 system/user、尚无 assistant 时清空该会话缓存
            n_asst = sum(1 for m in msgs if m.get("role") == "assistant")
            if n_asst == 0 and len(msgs) <= 2 and _reasoning_cache_enabled():
                with _reasoning_lock:
                    _reasoning_sessions.pop(session_key, None)
                logger.info("会话[%s]首轮短请求，已清空 reasoning 缓存", session_key)
            # 定期清理过期会话
            _cleanup_old_sessions()
            body["messages"] = clean_messages(msgs, session_key)
        
        logger.info(f">>> [REQUEST] Model: {body.get('model')} | Stream: {body.get('stream')}")
    except Exception as e:
        logger.error(f"Request Parse Error: {e}")
        return JSONResponse({"error": "Invalid request body"}, status_code=400)
        
    # 3. 准备请求头
    headers = dict(request.headers)
    headers.pop("host", None)
    headers.pop("content-length", None)
    headers["bypass-tunnel-reminder"] = "true" # 绕过 localtunnel 保护页
    
    proxy_url, proxy_source = _resolve_http_proxy_for_upstream()

    async def event_generator():
        # 同一会话串行跑上游流，避免两段 SSE 同时 append 导致 reasoning 顺序错乱
        stream_lock = await _get_session_stream_lock(session_key)
        async with stream_lock:
            # 注意：新版 httpx 使用 proxy 而非 proxies
            async with httpx.AsyncClient(proxy=proxy_url, verify=False) as client:
                try:
                    logger.info(
                        ">>> [UPSTREAM] 请求小米流式接口 | url=%s | 代理=%s | 来源=%s",
                        TARGET_URL,
                        _proxy_label(proxy_url),
                        proxy_source,
                    )
                    async with client.stream(
                        "POST", TARGET_URL, json=body, headers=headers, timeout=120.0
                    ) as response:

                        if response.status_code != 200:
                            error_text = await response.aread()
                            logger.error(f"XIAOMI API Error {response.status_code}: {error_text.decode()}")
                            yield f"data: {json.dumps({'error': 'API_ERROR', 'details': error_text.decode()})}\n\n"
                            return

                        # 每轮完整流式结束后 append 一条，与 messages 中 assistant 顺序一一对应
                        reasoning_parts: list[str] = []
                        saw_reasoning_key = False
                        pushed_to_history = False

                        chunk_count = 0
                        async for line in response.aiter_lines():
                            chunk_count += 1
                            if not line.strip():
                                yield line + "\n"
                                continue

                            if line.startswith("data: "):
                                data_str = line[6:]
                                if data_str == "[DONE]":
                                    if _reasoning_cache_enabled() and saw_reasoning_key:
                                        full_r = "".join(reasoning_parts)
                                        with _reasoning_lock:
                                            if session_key not in _reasoning_sessions:
                                                _reasoning_sessions[session_key] = []
                                            _reasoning_sessions[session_key].append(full_r)
                                        pushed_to_history = True
                                        logger.info(
                                            "会话[%s]已缓存本轮 reasoning_content（长度 %d，缓存共 %d 条）",
                                            session_key, len(full_r), len(_reasoning_sessions[session_key]),
                                        )
                                    logger.info("会话[%s]流正常结束 [DONE]，共 %d 行 chunk", session_key, chunk_count)
                                    yield line + "\n"
                                    break
                                # 解析 delta，累积思维片段（仍原样转发整行）
                                try:
                                    chunk = json.loads(data_str)
                                    choices = chunk.get("choices") or []
                                    if choices:
                                        ch0 = choices[0]
                                        delta = ch0.get("delta") or {}
                                        if "reasoning_content" in delta:
                                            saw_reasoning_key = True
                                            piece = delta.get("reasoning_content")
                                            if piece is not None:
                                                reasoning_parts.append(
                                                    piece if isinstance(piece, str) else str(piece)
                                                )
                                except (json.JSONDecodeError, KeyError, IndexError, TypeError):
                                    pass
                                yield line + "\n"
                            else:
                                yield line + "\n"

                        # 上游未发 [DONE] 就断开时，仍尽量落库已收集的思维，降低下一轮 400 概率
                        if (
                            _reasoning_cache_enabled()
                            and saw_reasoning_key
                            and not pushed_to_history
                        ):
                            full_r = "".join(reasoning_parts)
                            with _reasoning_lock:
                                if session_key not in _reasoning_sessions:
                                    _reasoning_sessions[session_key] = []
                                _reasoning_sessions[session_key].append(full_r)
                            logger.info(
                                "会话[%s]流异常结束仍缓存 reasoning_content（长度 %d，缓存共 %d 条）",
                                session_key, len(full_r), len(_reasoning_sessions[session_key]),
                            )
                        # 上游流式迭代结束但未收到 [DONE]：上游主动截断（通常为 token 限制或内容策略）
                        # 区别于下面 except 里的连接断开（超时/隧道中断等网络侧问题）
                        if not pushed_to_history:
                            logger.warning(
                                "会话[%s]上游流未发 [DONE] 即结束（已收 %d 行 chunk），"
                                "通常是模型主动截断（token 上限 / 内容策略）；若 chunk 数很少则可能是网络断开",
                                session_key, chunk_count,
                            )
                except Exception as e:
                    cause = getattr(e, "__cause__", None)
                    detail = f"{type(e).__name__}: {e}"
                    if cause is not None:
                        detail = f"{detail} | cause={type(cause).__name__}: {cause}"
                    logger.error(
                        "Proxy Stream Error: %s | upstream=%s | 代理=%s | 来源=%s | 已收到 %d 行 chunk",
                        detail,
                        TARGET_URL,
                        _proxy_label(proxy_url),
                        proxy_source,
                        chunk_count,
                    )
                    if proxy_url:
                        logger.error(
                            "提示: httpx 正使用上述代理（由「%s」提供）。若 Clash 等未开启或端口不对，会连接失败。"
                            "不需要代理访问小米时：取消 HTTPS_PROXY，或设置 MIMO_DISABLE_HTTP_PROXY=1。",
                            proxy_source,
                        )
                    else:
                        logger.error(
                            "提示: 当前为直连。请检查本机/隧道网络、DNS、防火墙是否能访问 "
                            "token-plan-cn.xiaomimimo.com；公司网络可尝试配置正确的 MIMO_HTTP_PROXY。"
                        )
                    logger.debug("Proxy Stream Traceback:\n%s", traceback.format_exc())
                    yield f"data: {json.dumps({'error': str(e)})}\n\n"

    return StreamingResponse(event_generator(), media_type="text/event-stream")

if __name__ == "__main__":
    import uvicorn
    # 建议保持 127.0.0.1，依靠隧道工具暴露
    uvicorn.run(app, host="127.0.0.1", port=3000)