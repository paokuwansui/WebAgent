# Google AI Mode Agent & OpenAI-Compatible Gateway

基于 [Patchright](https://github.com/Kalindadad/patchright) 驱动浏览器的本地 AI Agent 与 OpenAI 兼容网关，将 Google Search AI Mode（`https://google.com/aimode`）封装为本机命令行编程助手与标准 OpenAI Chat Completions 接口（支持流式输出与 Function Calling / `tool_calls`），可接入 DSH、Cline、Continue、Open WebUI 等客户端。

---

## 核心特性

- **OpenAI 兼容 HTTP 网关（`web_agent.py`）**
  - 提供 `/v1/chat/completions` 与 `/v1/models` 接口，支持流式（SSE）与非流式响应。
  - 内置强制结构化 JSON 信封协议与工具白名单校验，完整支持 `Function Calling` / `tool_calls` 本地工具调用。
  - 支持通过环境变量 `AGENT_API_KEY` 配置 Bearer Token 鉴权。
- **本机命令行编程助手（`cli_agent.py`）**
  - 模型直接输出可执行 Python 代码段，由本地 `exec` 自动运行并回传 `stdout` / `stderr`，实现自主读写文件、排查报错、运行测试。
  - 支持内置快捷指令：`/new`、`/clear`（重置网页会话并重新注入协议）、`/help`（查看协议说明）、`/exit`、`/quit`（退出）。
- **超长上下文与特殊字符无损传输（`agent_core.py`）**
  - **自动附件化**：当发送文本超过输入框安全阈值（`MAX_INLINE_CHARS = 7500`）时，自动保存为 `.txt` 文件并作为附件上传至 Google AI Mode。
  - **Base64 无损传输**：支持 `BASE64:<payload>` 代码传输与 `*_b64` 工具参数自动解码，彻底避免网页 Markdown 吞掉缩进、星号 `*`、下划线 `_` 或破坏 JSON 转义。
  - **会话与拒答自愈**：内置页面生成状态检测、搜索引擎拒答自动重试以及格式纠错机制。
- **浏览器登录态持久化**
  - 默认将浏览器配置保存在 `./google_ai_profile/`，一次登录后持久复用；也支持 `--new` 开启全新独立会话，或 `--no-persistent` 使用临时配置（退出即自动清理）。

---

## 目录结构

```text
google_ai_agent/
├── agent_core.py        # 核心驱动层：Patchright 浏览器管理、输入框注入、附件上传、流式等待与协议修复
├── cli_agent.py         # CLI 命令行 Agent（自动执行 Python 代码并多轮回传结果）
├── web_agent.py         # OpenAI 兼容 Flask HTTP 服务（支持 Function Calling 与 SSE）
├── google_ai_profile/   # 持久化浏览器 Profile 目录（已加入 .gitignore）
└── upload_file/         # 超长上下文自动生成的临时 .txt 附件目录（已加入 .gitignore）
```

---

## 快速开始

### 1. 安装依赖

建议使用 Python 3.10+ 环境：

```bash
pip install patchright flask
patchright install chromium
```

### 2. 首次启动并登录 Google 账号

首次运行会打开 Chromium 浏览器并进入 `https://google.com/aimode`。请在弹出的浏览器窗口中手动完成 Google 账号登录，登录态会自动保存至 `./google_ai_profile/` 目录中：

```bash
python cli_agent.py
```

---

## 使用方式

### 方式一：CLI 本地命令行助手

```bash
# 默认启动（复用 google_ai_profile 登录态）
python cli_agent.py

# 全新会话（创建独立空 profile，不继承历史）
python cli_agent.py --new

# 临时会话（退出时自动清理临时浏览器目录）
python cli_agent.py --no-persistent

# 无头模式并限制单次任务最大自动执行轮数
python cli_agent.py --headless --max-turns 30
```

### 方式二：OpenAI 兼容 API 网关（dsh填写监听地址，key随意填写就能使用，推荐极简模式）

```bash
# 默认启动（监听 0.0.0.0:8000，复用持久化登录态）
python web_agent.py

# 自定义监听地址、端口与无头模式
python web_agent.py --host 127.0.0.1 --port 8001 --headless

# 启用 API Key 鉴权
AGENT_API_KEY=your-secret-key python web_agent.py
```

**调用示例：**

```bash
curl http://127.0.0.1:8000/v1/chat/completions \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer your-secret-key" \
  -d '{
    "model": "google-ai",
    "messages": [{"role": "user", "content": "你好，请介绍一下这个项目"}],
    "stream": true
  }'
```

---

## 注意事项

- **隐私与安全**：上传代码至 GitHub 前，请确保 `.gitignore` 已生效，切勿将包含个人 Google 登录 Cookie 的 `google_ai_profile/` 或 `google_ai_profiles/` 提交到公开仓库。
- **合规使用**：本项目仅供个人学习、开发调试与接口适配研究使用，请遵守相关服务条款。
