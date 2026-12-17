"""OpenAI 兼容网关：把 DSH 的 chat.completions 请求转发给 Google AI Mode 网页会话。

依赖 agent_core.py（浏览器自动化层）。

启动：
    python web_agent.py                     # 默认：复用持久化登录态
    python web_agent.py --new               # 全新会话：空 profile，需要重新登录
    python web_agent.py --no-persistent     # 关闭持久化：临时 profile，退出即删
    python web_agent.py --headless --port 8001
    python web_agent.py --nogui --port 8001       # --nogui 与 --headless 同义
"""

import argparse
import json
import os
import queue
import threading
import time
import uuid
from functools import wraps

from flask import Flask, Response, jsonify, request

import agent_core

from agent_core import (
    END_TAG,
    START_TAG,
    UPLOAD_DIR,
    configure,
    decode_base64_text,
    extract_json_envelope_text,
    launch_browser,
    reset_chat_session,
    send_message,
    try_parse_json_envelope,
)

API_KEY = os.environ.get("AGENT_API_KEY", "")

INIT_HANDSHAKE_PROMPT = (
    "你好！你现在将作为一个专业的代码开发与系统分析助手，通过 API 网关接收用户的开发指令与上下文（有时会通过 .txt 附件发送完整上下文或工具说明）。"
    "请保持清晰、准确、严格遵循后续发送的系统规范与 JSON 信封输出格式；"
    "JSON 信封会放在 ```json 代码块里发送；代码、命令、文件内容直接写成正常的 JSON 字符串并正确转义即可，"
    "base64 仅在特殊情况下作兜底。注意代码块有长度上限，超长内容要拆成多段输出。"
    "注意：当输入框为空且只收到一个 .txt 附件时，请把附件内容当作完整提问直接阅读作答，不要反问或索要文字说明。"
    "现在请简短回复“已就绪”即可。"
)

app = Flask(__name__)
task_queue = queue.Queue(maxsize=20)
result_store = {}
result_lock = threading.Lock()
browser_ready = threading.Event()
browser_error = {"msg": None}
session_state = {"initialized": False, "tools_hash": "", "first_user_msg": ""}


def check_auth(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if API_KEY:
            auth = request.headers.get("Authorization", "")
            if auth != f"Bearer {API_KEY}":
                return jsonify({"error": {"message": "Invalid API Key", "type": "auth_error"}}), 401
        return f(*args, **kwargs)
    return decorated


@app.after_request
def add_cors_headers(response):
    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization, X-Workspace-Dir"
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    return response


def parse_message_content(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        texts = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                texts.append(item.get("text", ""))
        return "\n".join(texts)
    return str(content) if content is not None else ""


def is_title_generation_request(messages: list) -> bool:
    for m in messages:
        if m.get("role") == "system":
            txt = parse_message_content(m.get("content", ""))
            if "Create a concise title for an AI coding-assistant session" in txt:
                return True
    return False


def format_tools_instruction(tools: list) -> str:
    """生成强制结构化 JSON 信封协议及合法工具白名单"""
    tool_defs = []
    if tools:
        for t in tools:
            if t.get("type") == "function" and "function" in t:
                fn = t["function"]
                tool_defs.append({
                    "name": fn.get("name"),
                    "description": fn.get("description", ""),
                    "parameters": fn.get("parameters", {})
                })

    sample_tool = tool_defs[0]["name"] if tool_defs else "bash"
    sample_envelope = json.dumps(
        {
            "type": "message 或 tool_calls",
            "content": "自然语言回复内容（纯调用工具时填 null）",
            "tool_calls": [
                {"name": sample_tool, "arguments": {"command": "..."}}
            ] if tool_defs else []
        },
        ensure_ascii=False,
        indent=2
    )

    header = (
        "=== STRICT JSON ENVELOPE PROTOCOL (强制结构化输出协议) ===\n"
        f"无论本轮是【普通回答】还是【调用本地工具】，你的回复必须是一个合法的顶层 JSON 对象，并用 {START_TAG} 和 {END_TAG} 严格包裹！\n"
        f"输出形式：把 JSON 对象放进一个 ```json 代码块里，定界符放在代码块外面。\n"
        "（网页的 Markdown 渲染会吞掉普通文本里的连续空格、缩进、星号 *、下划线 _；代码块里的内容会原样保留，"
        "所以 JSON 必须放在代码块里。严禁在定界符和代码块外输出任何说明。）\n\n"
        f"输出模板：\n{START_TAG}\n```json\n{sample_envelope}\n```\n{END_TAG}\n\n"
        "【执行铁律】\n"
        '1. 纯聊天或汇报结果时："type" 填 "message"，"tool_calls" 必须为 []，完整回答写在 "content" 字段里。\n'
        '2. 需要执行命令、读写文件或查询信息时：**必须直接调用工具**！"type" 填 "tool_calls"，"content" 填 null，在 "tool_calls" 中填入合法工具调用后立即停止输出。\n'
        f"3. 定界符 {START_TAG} / {END_TAG} 分别放在 ```json 代码块的前后。\n"
        '4. **转义铁律（最容易出错，必须逐字照做）**：JSON 字符串里的双引号必须写成 \\"（反斜杠 + 双引号），换行写成 \\n，反斜杠写成 \\\\。'
        '正确示例：{"name": "bash", "arguments": {"command": "printf \\"hello\\" > a.txt"}}；'
        '错误示例：{"command": "printf "hello" > a.txt"}（裸引号会让整个 JSON 失效，调用将被丢弃）。\n'
        '5. 【正常 JSON 即可，不必默认 base64】JSON 已经在 ```json 代码块里，连续空格、缩进、星号 *、下划线 _、反引号等都会原样保留，'
        '所以代码、命令、文件内容可以直接写成普通 JSON 字符串，只要按规则 4 正确转义即可。'
        '网关仍兼容 *_b64 字段（如 "command_b64" / "content_b64" / "old_string_b64" / "new_string_b64"），'
        '但只建议在内容本身含三反引号、或引号/反斜杠/换行多到手工转义极易出错时作为兜底使用。\n'
        '6. 【代码块长度上限】单个 ```json 代码块有长度上限，不能无限输出。代码或待写入的文件内容很长时，'
        '必须拆成多段、分多次工具调用/多轮完成（例如先写入第一段，后续用追加方式写入剩余部分）；'
        '每次只输出可控长度，绝不要把超长内容一次性塞进一个 JSON 代码块。'
        'base64 只会让内容更长，不能绕过这个上限。'
    )

    if not tool_defs:
        return header + "\n\n当前可用工具列表：[]（本轮无可用工具，tool_calls 请保持为空数组 []）。"

    return (
        header
        + "\n\n=== AVAILABLE TOOLS (当前会话合法工具定义) ===\n"
        + json.dumps(tool_defs, ensure_ascii=False, indent=2)
    )
def extract_allowed_tool_names(tools: list) -> set:
    allowed = set()
    for t in (tools or []):
        if t.get("type") == "function" and "function" in t:
            name = t["function"].get("name")
            if name:
                allowed.add(name)
    return allowed


def extract_prompt_for_session(messages: list, tools: list) -> tuple:
    """
    返回 (prompt_text, need_reset_session)：
    1. 自动检测客户端是否开启了全新会话（首条 user 消息发生变化且历史消息极短），避免旧对话串台。
    2. 每次工具结果回传时附带简短协议提醒，防止长对话后模型遗忘 JSON 信封格式。
    """
    user_msgs = [parse_message_content(m.get("content", "")).strip() for m in messages if m.get("role") == "user"]
    first_user = user_msgs[0] if user_msgs else ""
    last_user = user_msgs[-1] if user_msgs else ""

    # 显式重置命令检测
    if last_user.lower() in ("/new", "/clear", "新对话"):
        return "/new", True

    # 自动新会话检测：已初始化过，但收到了全新的首轮对话（无 assistant 历史）
    has_assistant_history = any(m.get("role") == "assistant" for m in messages)
    need_reset = False
    if session_state["initialized"] and not has_assistant_history and first_user != session_state["first_user_msg"]:
        session_state["initialized"] = False
        session_state["tools_hash"] = ""
        need_reset = True

    tools_str = json.dumps(tools, sort_keys=True, ensure_ascii=False) if tools else ""
    tools_changed = bool(tools_str and tools_str != session_state["tools_hash"])

    if not session_state["initialized"]:
        session_state["first_user_msg"] = first_user
        full_parts = []
        for m in messages:
            role = m.get("role", "user").upper()
            txt = parse_message_content(m.get("content", "")).strip()
            if txt:
                full_parts.append(f"=== {role} ===\n{txt}")
        full_parts.append(format_tools_instruction(tools))
        session_state["tools_hash"] = tools_str
        return "\n\n".join(full_parts), need_reset

    latest_msgs = []
    for m in reversed(messages):
        role = m.get("role", "")
        if role == "assistant":
            break
        txt = parse_message_content(m.get("content", "")).strip()
        if not txt:
            continue
        if role in ("tool", "function"):
            call_id = m.get("tool_call_id", "")
            prefix = f"[工具执行结果 (id={call_id})]" if call_id else "[工具执行结果]"
            latest_msgs.append(f"{prefix}\n{txt}")
        elif role == "user":
            latest_msgs.append(txt)

    latest_msgs.reverse()

    if tools_changed and tools:
        latest_msgs.insert(0, format_tools_instruction(tools))
        session_state["tools_hash"] = tools_str
    else:
        latest_msgs.append(
            f"（请严格继续使用 {START_TAG} ... {END_TAG} JSON 信封格式回复；"
            "JSON 放在 ```json 代码块里，代码/内容用正常 JSON 字符串即可；"
            "代码块有长度上限，超长内容要分多段、分多次工具调用输出）"
        )

    return "\n\n".join(latest_msgs), False


def _decode_b64_arguments(args):
    """把 xxx_b64 参数解码成 xxx（模型用 base64 绕开 JSON 转义与 Markdown 吞字符问题）"""
    if not isinstance(args, dict):
        return args
    decoded_args = {}
    for key, value in args.items():
        if isinstance(key, str) and key.endswith("_b64") and isinstance(value, str):
            decoded = decode_base64_text(value)
            if decoded is None:
                print(f"[警告] base64 参数解码失败（{key}），按原始内容保留")
                decoded_args[key] = value
                continue
            decoded_args[key[:-4]] = decoded
            continue
        decoded_args[key] = value
    return decoded_args


def parse_structured_reply_for_dsh(reply_text: str, allowed_tools: set):
    """
    将模型输出的结构化 JSON 信封直接转换为 DSH 可识别的 (content, openai_tool_calls)。
    - 仅提取最后一对定界符包裹的顶层 JSON，绝不在正文中乱扫子串。
    - 强制校验工具名必须在 allowed_tools 白名单内。
    """
    # 多个信封时取最外层（与 agent_core 的等待逻辑同一套规则）
    json_body = extract_json_envelope_text(reply_text)
    envelope = try_parse_json_envelope(json_body) if json_body else None

    # 降级兜底：若模型未按 JSON 输出，剥离定界符后作为纯文本安全透传给 DSH
    if envelope is None:
        fallback = reply_text.replace(START_TAG, "").replace(END_TAG, "").strip()
        if fallback.startswith("{"):
            print(f"[警告] 回复看起来是 JSON 但解析失败，已按纯文本透传（前 80 字：{fallback[:80]!r}）")
        return fallback, None

    content = envelope.get("content")
    if isinstance(envelope.get("content_b64"), str):
        decoded_content = decode_base64_text(envelope["content_b64"])
        if decoded_content is not None:
            content = decoded_content
        else:
            print("[警告] content_b64 解码失败，忽略该字段")
    if content is not None and not isinstance(content, str):
        content = json.dumps(content, ensure_ascii=False)
    content_str = content.strip() if isinstance(content, str) else ""

    raw_calls = envelope.get("tool_calls") or []
    openai_calls = []

    if isinstance(raw_calls, list):
        for idx, call in enumerate(raw_calls):
            if not isinstance(call, dict):
                continue
            fn_name = call.get("name")
            if not fn_name or not isinstance(fn_name, str):
                continue
            # 白名单校验：过滤掉无效或未授权的工具名，防止 DSH 报 unknown tool
            if allowed_tools and fn_name not in allowed_tools:
                continue

            fn_args = call.get("arguments", {})
            if isinstance(fn_args, str):
                try:
                    parsed_args = json.loads(fn_args)
                    if isinstance(parsed_args, dict):
                        fn_args = json.dumps(_decode_b64_arguments(parsed_args), ensure_ascii=False)
                except Exception:
                    # 有些模型会把整个 arguments 也做成 base64 字符串
                    decoded_args = decode_base64_text(fn_args)
                    if decoded_args:
                        try:
                            parsed_args = json.loads(decoded_args)
                            if isinstance(parsed_args, dict):
                                fn_args = json.dumps(_decode_b64_arguments(parsed_args), ensure_ascii=False)
                        except Exception:
                            pass
            else:
                fn_args = json.dumps(_decode_b64_arguments(fn_args), ensure_ascii=False)

            openai_calls.append({
                "index": idx,
                "id": f"call_{uuid.uuid4().hex[:24]}",
                "type": "function",
                "function": {
                    "name": fn_name,
                    "arguments": fn_args
                }
            })

    if openai_calls:
        return (content_str or None), openai_calls

    return content_str, None


def _bootstrap_session(page, attempts: int = 3) -> bool:
    """握手：页面没就绪就先等登录，失败重试，绝不因为一次失败就把 worker 弄死"""
    if not agent_core.wait_for_page_ready(page, timeout=120):
        print("[worker] ⚠ 120s 内没检测到输入框：可能停在 Google 登录页，请先完成登录（会继续等）")
        if not agent_core.wait_for_page_ready(page, timeout=300):
            print("[worker] ⚠ 仍未就绪，先继续启动，首条请求会自带完整协议")

    for attempt in range(1, attempts + 1):
        print(f"[worker] 正在发送初始握手提示词（第 {attempt}/{attempts} 次）...")
        try:
            init_reply = send_message(
                page, INIT_HANDSHAKE_PROMPT, expect_json=False, no_turn_timeout=60
            )
            print(f"[worker] 初始握手完成 (AI回复: {init_reply[:30]}...)")
            return True
        except Exception as e:
            print(f"[worker] 握手失败（第 {attempt}/{attempts} 次）：{type(e).__name__}: {e}")
            try:
                page.wait_for_timeout(2000)
            except Exception:
                pass
    print("[worker] ⚠ 握手未成功，但服务继续启动（首条请求会带完整协议）")
    return False


def worker():
    try:
        print("[worker] 启动浏览器（支持强制结构化 JSON 信封协议中转）...")
        page = launch_browser()
        _bootstrap_session(page)

        print("[worker] ✅ 就绪，等待客户端请求...")
        browser_ready.set()

        while True:
            task_id, prompt, need_reset = task_queue.get()
            with result_lock:
                entry = result_store.get(task_id)
            step_queue = entry.get("step_queue") if entry else None

            try:
                if prompt == "/new":
                    reset_chat_session(page)
                    _bootstrap_session(page, attempts=2)
                    session_state["initialized"] = False
                    session_state["tools_hash"] = ""
                    session_state["first_user_msg"] = ""
                    reply = f"{START_TAG}\n{json.dumps({'type': 'message', 'content': '✅ 已重置会话。', 'tool_calls': []}, ensure_ascii=False)}\n{END_TAG}"
                else:
                    if need_reset:
                        print("[worker] 检测到新会话，自动重置网页对话上下文...")
                        reset_chat_session(page)
                        send_message(page, INIT_HANDSHAKE_PROMPT, expect_json=False)
                    reply = send_message(page, prompt, expect_json=True)
                    session_state["initialized"] = True

                if entry:
                    entry["reply"] = reply
                if step_queue is not None:
                    step_queue.put(reply)
            except Exception as e:
                if entry:
                    entry["error"] = f"{type(e).__name__}: {e}"
            finally:
                if step_queue is not None:
                    step_queue.put(None)
                if entry:
                    entry["event"].set()
                task_queue.task_done()
    except Exception as e:
        browser_error["msg"] = f"worker 启动失败: {e}"
        print(f"[worker] ❌ {browser_error['msg']}")
        browser_ready.set()
def make_openai_response(raw_reply: str, model: str, allowed_tools: set):
    clean_text, tool_calls = parse_structured_reply_for_dsh(raw_reply, allowed_tools)
    message = {"role": "assistant"}
    if tool_calls:
        message["content"] = clean_text if clean_text else None
        message["tool_calls"] = [
            {k: v for k, v in tc.items() if k != "index"} for tc in tool_calls
        ]
        finish_reason = "tool_calls"
    else:
        message["content"] = clean_text or ""
        finish_reason = "stop"

    return {
        "id": f"chatcmpl-{uuid.uuid4().hex[:24]}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [{
            "index": 0,
            "message": message,
            "finish_reason": finish_reason,
        }],
        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    }


@app.route("/health", methods=["GET"])
def health():
    return jsonify({
        "browser_ready": browser_ready.is_set(),
        "browser_error": browser_error["msg"],
        "initialized": session_state["initialized"],
        "upload_dir": UPLOAD_DIR,
    })


@app.route("/models", methods=["GET", "OPTIONS"])
@app.route("/v1/models", methods=["GET", "OPTIONS"])
@check_auth
def list_models():
    if request.method == "OPTIONS":
        return "", 204
    now = int(time.time())
    return jsonify({
        "object": "list",
        "data": [{"id": "google-ai", "object": "model", "created": now, "owned_by": "local"}]
    })


@app.route("/chat/completions", methods=["POST", "OPTIONS"])
@app.route("/v1/chat/completions", methods=["POST", "OPTIONS"])
@check_auth
def chat_completions():
    if request.method == "OPTIONS":
        return "", 204

    if not browser_ready.is_set():
        if not browser_ready.wait(timeout=60):
            return jsonify({"error": "浏览器尚未就绪"}), 503
    if browser_error["msg"]:
        return jsonify({"error": browser_error["msg"]}), 503

    data = request.get_json(force=True)
    messages = data.get("messages", [])
    tools = data.get("tools", [])
    model = data.get("model", "google-ai")
    stream = data.get("stream", False)
    allowed_tools = extract_allowed_tool_names(tools)

    if is_title_generation_request(messages):
        title = "代码助手会话"
        if not stream:
            return jsonify(make_openai_response(title, model, set()))

        def gen_title():
            cid = f"chatcmpl-{uuid.uuid4().hex[:24]}"
            chunk = {
                "id": cid, "object": "chat.completion.chunk",
                "created": int(time.time()), "model": model,
                "choices": [{"index": 0, "delta": {"content": title}, "finish_reason": "stop"}]
            }
            yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"
            yield "data: [DONE]\n\n"
        return Response(gen_title(), mimetype="text/event-stream")

    prompt, need_reset = extract_prompt_for_session(messages, tools)
    if not prompt:
        return jsonify({"error": "未提取到有效用户输入"}), 400

    task_id = uuid.uuid4().hex
    step_queue = queue.Queue() if stream else None
    entry = {"event": threading.Event(), "reply": None, "error": None, "step_queue": step_queue}

    with result_lock:
        result_store[task_id] = entry

    try:
        task_queue.put((task_id, prompt, need_reset), timeout=10)
    except queue.Full:
        with result_lock:
            result_store.pop(task_id, None)
        return jsonify({"error": "任务队列已满"}), 429

    if not stream:
        try:
            if not entry["event"].wait(timeout=900):
                return jsonify({"error": "等待回复超时"}), 504
            if entry["error"]:
                return jsonify({"error": entry["error"]}), 500
            return jsonify(make_openai_response(entry["reply"], model, allowed_tools))
        finally:
            with result_lock:
                result_store.pop(task_id, None)

    def generate():
        cid = f"chatcmpl-{uuid.uuid4().hex[:24]}"
        full_reply = ""
        try:
            while True:
                try:
                    chunk_text = step_queue.get(timeout=15)
                except queue.Empty:
                    yield ": keep-alive\n\n"
                    continue
                if chunk_text is None:
                    break
                full_reply += chunk_text

            if entry["error"]:
                err_chunk = {
                    "id": cid, "object": "chat.completion.chunk",
                    "created": int(time.time()), "model": model,
                    "choices": [{"index": 0, "delta": {"content": f"\n[中转出错] {entry['error']}"}, "finish_reason": "stop"}]
                }
                yield f"data: {json.dumps(err_chunk, ensure_ascii=False)}\n\n"
                yield "data: [DONE]\n\n"
                return

            clean_text, tool_calls = parse_structured_reply_for_dsh(full_reply, allowed_tools)

            if clean_text:
                for i in range(0, len(clean_text), 40):
                    chunk = {
                        "id": cid, "object": "chat.completion.chunk",
                        "created": int(time.time()), "model": model,
                        "choices": [{"index": 0, "delta": {"content": clean_text[i:i+40]}, "finish_reason": None}]
                    }
                    yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"

            if tool_calls:
                for tc in tool_calls:
                    tc_chunk = {
                        "id": cid, "object": "chat.completion.chunk",
                        "created": int(time.time()), "model": model,
                        "choices": [{"index": 0, "delta": {"role": "assistant", "tool_calls": [tc]}, "finish_reason": None}]
                    }
                    yield f"data: {json.dumps(tc_chunk, ensure_ascii=False)}\n\n"
                end_chunk = {
                    "id": cid, "object": "chat.completion.chunk",
                    "created": int(time.time()), "model": model,
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]
                }
            else:
                end_chunk = {
                    "id": cid, "object": "chat.completion.chunk",
                    "created": int(time.time()), "model": model,
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]
                }

            yield f"data: {json.dumps(end_chunk, ensure_ascii=False)}\n\n"
            yield "data: [DONE]\n\n"
        finally:
            with result_lock:
                result_store.pop(task_id, None)

    return Response(generate(), mimetype="text/event-stream")


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Google AI Mode -> OpenAI 兼容网关",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--new", action="store_true",
                        help="全新开启会话：新建空的浏览器 profile，不复用任何登录态与历史环境")
    parser.add_argument("--no-persistent", dest="no_persistent", action="store_true",
                        help="关闭持久化登录：每次启动用临时 profile，进程退出即删除")
    parser.add_argument("--headless", "--nogui", dest="headless", action="store_true",
                        help="无头模式运行浏览器（--nogui 与其同义）")
    parser.add_argument("--host", default="0.0.0.0", help="监听地址")
    parser.add_argument("--port", type=int, default=8000, help="监听端口")
    return parser.parse_args(argv)


def main(argv=None) -> None:
    args = parse_args(argv)
    config = configure(
        persistent=not args.no_persistent,
        fresh=args.new,
        headless=args.headless or None,
    )
    print(
        f"[main] 持久化登录：{'开启' if config['persistent'] else '关闭'}"
        f" | 全新会话：{'是（--new）' if config['fresh'] else '否'}"
        f" | 无头：{'是' if config['headless'] else '否'}"
    )
    threading.Thread(target=worker, daemon=True).start()
    print(f"[main] 纯 LLM 中转服务监听 {args.host}:{args.port} (已启用强制结构化 JSON 信封协议)")
    app.run(host=args.host, port=args.port, threaded=True)


if __name__ == "__main__":
    main()
