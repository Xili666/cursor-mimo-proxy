# Cursor-MIMO-Proxy

在 Cursor IDE 中使用小米 MIMO 大语言模型的代理服务，通过内网穿透工具（如 cpolar、ngrok 等）实现公网访问。

## 功能特性

- **OpenAI 兼容接口**：提供标准的 `/v1/chat/completions` 端点
- **流式响应支持**：完整支持 SSE 流式输出
- **思考模式缓存**：自动缓存并回传 `reasoning_content`，支持多轮对话
- **会话隔离**：按 `user`、对话开头指纹与可选显式会话 ID 生成 reasoning 缓存键，降低多客户端串台
- **无缓存占位**：从其它模型切换或尚无缓存时，为历史 assistant 注入可配置的 `reasoning_content` 占位，避免思考模式 400
- **自动清理**：超过 100 个会话时自动清理最早的 50 个，防止内存泄漏
- **Tool Call 支持**：正确处理工具调用相关的消息格式（`tool_calls` 和 `tool_call_id`）
- **字段过滤**：自动过滤小米不支持的私有字段，确保请求兼容
- **请求日志**：完整记录请求头和请求体，敏感 header 自动脱敏
- **健康检查**：`GET /` 或 `GET /v1` 返回代理状态

## 环境要求

- Python 3.14+
- uv 包管理器
- 内网穿透工具（推荐 [cpolar](https://www.cpolar.com/)，也可使用 ngrok 等）
- 小米 MIMO API Key

## 快速开始

### 1. 克隆项目

```bash
git clone <repository-url>
cd cursor-mimo-proxy
```

### 2. 安装依赖

```bash
uv sync
```

### 3. 启动代理服务

```bash
uv run mimo_proxy.py
```

服务将在 `http://127.0.0.1:3000` 启动。

### 4. 配置内网穿透

以 [cpolar](https://www.cpolar.com/) 为例（ngrok 等工具类似）：

#### 4.1 注册并安装 cpolar

1. 访问 [cpolar 官网](https://www.cpolar.com/) 注册账号
2. 下载安装客户端：[https://www.cpolar.com/download](https://www.cpolar.com/download)
3. 认证 token：

```bash
cpolar authtoken <your-authtoken>
```

#### 4.2 启动隧道

```bash
cpolar http 3000
```

启动后会显示公网地址，格式类似：
```
Forwarding  https://xxxx.cpolar.top -> http://localhost:3000
```

记录这个 `https://xxxx.cpolar.top` 地址，后续配置 Cursor 需要用到。

### 5. 配置 Cursor

1. 打开 Cursor IDE
2. 进入设置：`File` → `Preferences` → `Cursor Settings`
3. 找到 `Models` 或 `AI` 配置项
4. 添加自定义 OpenAI 兼容模型：
   - **Model Name**: `mimo`（或自定义名称）
   - **API Base URL**: `https://xxxx.cpolar.top/v1`（替换为您的 cpolar 地址）
   - **API Key**: 输入您的小米 MIMO API Key

5. 保存配置后即可在聊天中选择 `mimo` 模型使用

## 环境变量

| 变量名 | 说明 | 默认值 |
|--------|------|--------|
| `HTTPS_PROXY` / `https_proxy` | 由**系统或终端继承**的 HTTP(S) 代理；本程序未写死代理。若 Clash 未开仍可能指向 `127.0.0.1:7897` 导致连接失败 | 无 |
| `MIMO_DISABLE_HTTP_PROXY` | 设为 `1` / `true` 时**强制直连**，忽略 `HTTPS_PROXY`（适合「未开代理软件但环境变量残留」） | 关闭 |
| `MIMO_HTTP_PROXY` | 非空时**仅本代理**使用该代理访问小米，优先级高于 `HTTPS_PROXY` | 无 |
| `MIMO_REASONING_CACHE` | 是否启用思考模式缓存。设为 `0` 或 `false` 关闭 | `1`（开启） |
| `MIMO_MISSING_REASONING_PLACEHOLDER` | 无原文且无缓存命中时，写入历史 assistant 的 `reasoning_content` 占位文本，满足思考模式「每条 assistant 必带 reasoning」；换模型后历史无思维内容时依赖此项避免 400 | 内置英文短句 |
| `MIMO_SESSION_ID_HEADER` | 显式会话 ID 的请求头名（默认 `x-mimo-session-id`），与 `metadata.mimo_session_id` 二选一即可 | `x-mimo-session-id` |
| `MIMO_VERBOSE_BODY` | 设为 `1` 时打印完整请求体（含 `messages` 全文），便于排查；默认只打摘要以控制日志体积 | 关闭 |

### 使用代理

若本机**环境变量里已有** `HTTPS_PROXY`（例如曾安装 Clash 并写入用户/系统环境），httpx 会**自动走该代理**，与是否在代理软件里「当前已连接」无关。日志中 `[UPSTREAM]` 行的 **`来源=`** 会标明代理来自哪个变量。

如果**不需要代理**访问小米 API，但终端里仍带有错误的 `HTTPS_PROXY`：

```powershell
# PowerShell：当前会话取消（推荐先试）
Remove-Item Env:HTTPS_PROXY -ErrorAction SilentlyContinue
Remove-Item Env:https_proxy -ErrorAction SilentlyContinue
```

或启动代理前设置（不改全局环境）：

```bash
# Linux/macOS / Git Bash
export MIMO_DISABLE_HTTP_PROXY=1
uv run mimo_proxy.py
```

若**需要**通过代理访问小米 API：

```bash
# Linux/macOS
export HTTPS_PROXY=http://127.0.0.1:7890

# Windows PowerShell
$env:HTTPS_PROXY="http://127.0.0.1:7890"

# Windows CMD
set HTTPS_PROXY=http://127.0.0.1:7890
```

也可仅用 `MIMO_HTTP_PROXY` 为小米请求单独指定代理，而不影响其它程序。

### 关闭思考模式缓存

在多客户端并发场景下，如果遇到 reasoning_content 索引错位问题，可关闭缓存：

```bash
export MIMO_REASONING_CACHE=0
```

## 项目结构

```
cursor-mimo-proxy/
├── mimo_proxy.py      # 主程序，FastAPI 代理服务
├── pyproject.toml     # 项目配置和依赖
├── .gitignore         # Git 忽略规则
└── README.md          # 本文档
```

## 工作原理

```
┌─────────────┐      ┌─────────────┐      ┌─────────────────────┐
│   Cursor    │ ──── │   cpolar    │ ──── │   mimo_proxy.py     │
│   IDE       │      │   隧道      │      │   (localhost:3000)  │
└─────────────┘      └─────────────┘      └─────────────────────┘
                                                    │
                                                    ▼
                                         ┌─────────────────────┐
                                         │   小米 MIMO API     │
                                         │   (token-plan-cn.   │
                                         │    xiaomimimo.com)  │
                                         └─────────────────────┘
```

1. Cursor 发送 OpenAI 格式请求到 cpolar 公网地址
2. cpolar 将请求转发到本地 mimo_proxy.py
3. 代理服务执行以下处理后转发到小米官方 API：
   - **字段白名单过滤**：仅保留 `model`、`messages`、`stream`、`temperature`、`top_p`、`tools`、`tool_choice`、`max_tokens`、`user`、`stream_options`
   - **消息格式清洗**：将 `content` 从列表转为字符串，保留 `tool_calls` 和 `tool_call_id`
   - **思考模式回填**：按会话从缓存补全历史 assistant 的 `reasoning_content`；若无缓存则写入占位（见 `MIMO_MISSING_REASONING_PLACEHOLDER`），避免思考模式 400
4. 小米 API 返回流式响应，代理服务原样转发回 Cursor，同时缓存本轮 `reasoning_content`

## 常见问题

### Q: 为什么需要内网穿透？

A: Cursor IDE 运行在本地，但需要通过公网 URL 访问代理服务。cpolar、ngrok 等工具提供内网穿透服务，将本地端口映射到公网地址。

### Q: cpolar / ngrok 免费版有什么限制？

A: 免费版每次启动会更换 URL，每次重启隧道需要更新 Cursor 中的 API Base URL。cpolar 免费版支持绑定固定二级域名（需实名），可减少重启后的配置变更。

### Q: 思考模式缓存与会话 key 如何工作？

A: 代理为 reasoning 维护「按会话隔离」的列表：流式结束后追加本轮思维，下一轮按 `messages` 中 **assistant 出现顺序** 回填。会话 key 默认由请求体中的 **`user`**（OpenAI 兼容字段）与 **「从首条消息到第一条 user」的稳定指纹** 组成；无 `user` 时会并入客户端 IP。多窗口并行时可在请求头加 **`x-mimo-session-id`**（或 `metadata.mimo_session_id`），名称可通过 `MIMO_SESSION_ID_HEADER` 修改。同一 `session_key` 上的上游流式请求在代理内**串行**，避免两段 reasoning 交错写入。会话数超过 100 时会清理最早一批 key。

### Q: 从其它模型切到小米后出现 `reasoning_content` / 400？

A: 小米思考模式要求**历史中每条 assistant** 都携带 `reasoning_content`。其它模型产生的历史没有该字段时，代理会用 **`MIMO_MISSING_REASONING_PLACEHOLDER`**（可自定义）写入占位，以满足参数校验；**有缓存时仍优先使用真实缓存**。若仍 400，可查看上游返回的 `param` 说明并检查是否需新开对话。

### Q: 如何后台运行服务？

**Windows:**
```powershell
# 使用 Start-Process
Start-Process -NoNewWindow -FilePath "uv" -ArgumentList "run","mimo_proxy.py"

# 或使用 nssm 注册为服务
nssm install MIMOProxy "uv" "run mimo_proxy.py"
nssm start MIMOProxy
```

**Linux/macOS:**
```bash
# 使用 nohup
nohup uv run mimo_proxy.py > proxy.log 2>&1 &

# 或使用 screen/tmux
screen -S mimo-proxy
uv run mimo_proxy.py
# Ctrl+A, D 分离会话
```

### Q: 遇到 400 `Param Incorrect` / reasoning_content 相关错误？

A: 先确认是否从其它模型带入了无 `reasoning_content` 的长历史：代理会为缺省条注入占位（见 `MIMO_MISSING_REASONING_PLACEHOLDER`）。若为多客户端 reasoning 错位，可尝试 `MIMO_REASONING_CACHE=0` 并依赖占位，或为每个对话设置独立的 `x-mimo-session-id`。

### Q: 日志里出现 `All connection attempts failed` 且代理为 `127.0.0.1:7897`？

A: 说明进程读到了 **`HTTPS_PROXY`** 指向本机代理端口，但**该端口无程序监听**（例如 Clash 未开）。使用 `MIMO_DISABLE_HTTP_PROXY=1` 或取消 `HTTPS_PROXY` 后重试；详见上文「使用代理」一节。

## 注意事项

1. **API Key 安全**：请勿将 API Key 提交到代码仓库，建议通过环境变量或 Cursor 配置管理。代理日志中敏感 header（`authorization`、`cookie`、`x-api-key` 等）会自动截断脱敏
2. **隧道 URL 变更**：免费版隧道工具每次重启会更换 URL，需要同步更新 Cursor 配置。cpolar 支持免费绑定固定二级域名
3. **并发限制**：小米 API 可能有并发限制，多客户端使用时注意请求频率
4. **超时设置**：默认超时为 120 秒，如需调整可修改 `mimo_proxy.py` 中的 `timeout` 参数
5. **思考模式缓存**：多客户端并发使用同一代理时，会话 key 仍可能碰撞；可设置 `x-mimo-session-id` 或关闭 `MIMO_REASONING_CACHE`。占位文本仅用于通过参数校验，不改变上游对语义的要求

## 许可证

MIT License