"""CLI 模式的 Agent：强制模型输出 Python 代码并用 exec 执行。

协议（模型每条回复都要按这个结构）：
    <<<|CONTENT|>>>给用户看的说明<<<|END_CONTENT|>>>
    <<<|PYTHON|>>>要执行的 Python 代码<<<|END_PYTHON|>>>

用法：
    python cli_agent.py                    # 复用持久化登录态
    python cli_agent.py --new              # 全新会话：空 profile，不继承任何历史
    python cli_agent.py --no-persistent    # 关闭持久化：临时 profile，退出即删
    python cli_agent.py --headless --max-turns 30
    python cli_agent.py --nogui --max-turns 30      # --nogui 与 --headless 同义

内置指令：
    /new /clear   重置网页会话（并重新注入协议）
    /exit /quit   退出
    /help         查看协议说明
"""

import argparse
import contextlib
import io
import os
import re
import signal
import sys
import textwrap
import time
import traceback

from agent_core import (
    EXEC_TIMEOUT,
    INPUT_SELECTOR,
    MAX_AGENT_TURNS,
    WORKSPACE_DIR,
    configure,
    decode_base64_text,
    is_google_refusal,
    launch_browser,
    reset_chat_session,
    send_message,
)

CONTENT_START = "<<<|CONTENT|>>>"
CONTENT_END = "<<<|END_CONTENT|>>>"
PYTHON_START = "<<<|PYTHON|>>>"
PYTHON_END = "<<<|END_PYTHON|>>>"
CODE_FENCE = "```"
PYTHON_FENCE = "```python"

MAX_FEEDBACK_CHARS = 12000
MAX_FORMAT_RETRIES = 5          # 回复不符合协议时，追加纠正提问的次数（至少 5 次）
MAX_BOOTSTRAP_RETRIES = 5       # 初始协议注入（握手）阶段的追加纠正次数

SHORT_FORMAT_HINT = (
    f"（格式要求：先输出 {CONTENT_START}说明{CONTENT_END}，"
    f"再输出 {PYTHON_START}\n{PYTHON_FENCE}\nPython 代码\n{CODE_FENCE}\n{PYTHON_END}，"
    "两个标记都必须出现，PYTHON 段没有代码就留空；"
    "代码必须放在 ```python 代码块里（代码块会原样保留空格、缩进、*、_ 等字符，不要用 &nbsp; 代替缩进）；"
    "注意 Python 代码块有长度上限，单段代码不要过长；程序很长或要写入的内容很长时，"
    "必须拆成多段、分多轮完成（例如先创建文件，后续用追加模式分段写入），不要试图在一个代码块里写完）"
)


def build_protocol(workspace: str = WORKSPACE_DIR, timeout: int = EXEC_TIMEOUT) -> str:
    return textwrap.dedent(
        f"""
        === CLI 协议（必须严格遵守，违反则整条回复作废）===
        你的每一条回复都必须按顺序输出两段，两个标记都要出现：
        {CONTENT_START}
        给用户看的自然语言说明（可多行）
        {CONTENT_END}
        {PYTHON_START}
        {PYTHON_FENCE}
        要执行的 Python 代码（可多行；不需要执行时留空）
        {CODE_FENCE}
        {PYTHON_END}

        【铁律】
        1. 需要做任何实际操作（看代码、读写文件、跑命令、跑测试）时，必须把代码写进 PYTHON 段，系统会直接 exec 执行并把 stdout/stderr 回传给你。
        2. 代码的工作目录是 {workspace}；用 print() 输出你要看的信息；不要用 input()；单段代码执行超过 {timeout} 秒会被中断。
        3. 只输出上面两个标记段，不要额外解释文字；PYTHON 段里的代码必须放进 ```python 代码块（以 {PYTHON_FENCE} 开头、单独一行 {CODE_FENCE} 结尾）。
        4. 网页 Markdown 会吞掉普通文本里的连续空格、缩进、星号 *、下划线 _ 等字符，但代码块里的内容会原样保留，所以代码必须用代码块承载。
           不要再用 &nbsp; 代替缩进（系统仍兼容行首 &nbsp; 的旧格式）。
        5. 如果代码里含大量反引号或特殊字符、担心代码块被破坏，可以把整段 Python 源码做 UTF-8 base64，在 PYTHON 段里写成 BASE64:<base64>（可换行），系统会自动解码。
        6. 任务没做完：CONTENT 写一句你正在做什么，PYTHON 写下一步代码。
        7. 任务做完了：CONTENT 写最终答复，PYTHON 段留空（两个标记仍然要写，否则视为格式错误）。
        8. Python 代码块有长度上限，不是想写多长就写多长。单段代码要尽量精炼；程序很长、
           或要把很长的文本写入文件时，必须拆成多段、分多轮完成：例如先用一段代码创建/覆盖文件，
           之后每轮用追加模式（open(..., "a")）分段写入剩余内容，绝不要在一个代码块里一次性
           塞入超长文本。代码块内只写纯 Python 代码，不要附加语言标签或网页界面提示文字。
        """
    ).strip()


BOOTSTRAP_PROMPT = (
    "你现在是本机命令行助手，只能通过下面这套协议与我交互。请认真记住协议，"
    "之后每条回复都必须严格按协议输出。现在请按协议回复一句“已就绪”，PYTHON 段留空：\n\n"
)

FORMAT_CORRECTION_PROMPT = (
    "你上一条回复没有按 CLI 协议输出（缺少标记）。请严格只输出下面这两段，不要有任何其它字符：\n"
    f"{CONTENT_START}\n说明\n{CONTENT_END}\n"
    f"{PYTHON_START}\n{PYTHON_FENCE}\n代码（没有就留空）\n{CODE_FENCE}\n{PYTHON_END}"
)


# ================= 协议解析 =================

def _between(text: str, start: str, end: str):
    """取出两个标记之间的内容；缺结束标记时取到结尾；找不到返回 None"""
    if not text or start not in text:
        return None
    body = text.split(start, 1)[1]
    if end in body:
        body = body.split(end, 1)[0]
    return body


def _normalize_markers(text: str) -> str:
    """容忍模型写歪的标记（全角竖线、标记内多余空格）"""
    if not text:
        return ""
    fixed = text.replace("｜", "|")
    for tag in ("CONTENT", "END_CONTENT", "PYTHON", "END_PYTHON"):
        for variant in (f"<<<| {tag} |>>>", f"<<<|{tag} |>>>", f"<<<| {tag}|>>>", f"<<< |{tag}|>>>"):
            fixed = fixed.replace(variant, f"<<<|{tag}|>>>")
    return fixed


def has_protocol_markers(text: str) -> bool:
    """是否按协议输出（CONTENT 段和 PYTHON 段都在，才算合格）"""
    fixed = _normalize_markers(text or "")
    return (
        CONTENT_START in fixed and CONTENT_END in fixed
        and PYTHON_START in fixed and PYTHON_END in fixed
    )


_ACK_WORDS = ("已就绪", "就绪", "好的", "明白", "收到", "ready", "Ready", "OK", "ok")

# 模型把协议模板原样回显时的特征词（这种不算“按格式回答”）
_ECHO_SNIPPETS = (
    "给用户看的自然语言说明",
    "要执行的 Python 代码",
    "没有就留空",
    "代码（没有就留空）",
)


def looks_like_ack(text: str) -> bool:
    """“已就绪”这类确认语：握手阶段不应判成格式错误"""
    body = (text or "").strip()
    return bool(body) and len(body) <= 40 and any(word in body for word in _ACK_WORDS)


def is_template_echo(text: str) -> bool:
    """模型把协议模板原样回显（不是真回答），要当成未回答处理"""
    body = (text or "").strip()
    if not body or len(body) > 200:
        return False
    return any(snippet in body for snippet in _ECHO_SNIPPETS)


_NBSP_VARIANTS = ("&nbsp;", "&NBSP;", "&#160;", "&#xa0;", "&#XA0;", "\u00a0")

# 只匹配行首连续出现的 &nbsp; 序列（行内的不动，避免破坏字符串里的字面内容）
_LEADING_NBSP_RE = re.compile(
    r"^(?:(?:&nbsp;|&NBSP;|&#160;|&#xa0;|&#XA0;|\u00a0)+)", re.MULTILINE
)


def decode_nbsp(code: str) -> str:
    """网页会吞掉行首缩进，模型用 &nbsp; 表示行首空格；这里只还原行首那一截"""
    if not code:
        return ""

    def _replace_run(match: "re.Match") -> str:
        run = match.group(0)
        for token in _NBSP_VARIANTS:
            run = run.replace(token, " ")
        return run

    return _LEADING_NBSP_RE.sub(_replace_run, code)


# 代码块围栏属于协议/语法标记，与界面语言无关；网页界面的语言标签和提示语
# 由 agent_core 在提取 DOM 时按结构跳过，这里不再按文案做语言相关匹配。
_FENCED_PYTHON_RE = re.compile(
    r"```[ \t]*(?:python[0-9]?|py)[ \t]*\r?\n(.*?)```",
    re.IGNORECASE | re.DOTALL,
)
_FENCED_PLAIN_RE = re.compile(r"```[ \t]*\r?\n(.*?)```", re.DOTALL)
_OPENING_FENCE_RE = re.compile(
    r"```[ \t]*(?:(?:python[0-9]?|py)[ \t]*)?\r?\n",
    re.IGNORECASE,
)


def _extract_fenced_python(text: str) -> str:
    """从带围栏的文本里取出代码块内容，忽略围栏前后的说明文字"""
    text = text or ""
    if "```" not in text:
        return ""
    match = _FENCED_PYTHON_RE.search(text)
    if match:
        return match.group(1).strip("\n")
    match = _FENCED_PLAIN_RE.search(text)
    if match:
        return match.group(1).strip("\n")
    return ""


def _strip_code_fence(block: str) -> str:
    """去掉 PYTHON 段外层的 ``` 代码块围栏（网页通常已渲染掉围栏，这里兼容原文/兜底）"""
    text = (block or "").strip()
    if not text:
        return ""
    fenced = _extract_fenced_python(text)
    if fenced:
        return fenced
    match = _OPENING_FENCE_RE.search(text)
    if match:
        # 只有开头围栏（缺少闭合围栏）：取围栏之后的内容
        return text[match.end():].strip("\n")
    return text


def decode_code_transport(block: str) -> str:
    """解码 PYTHON 段：支持代码块、旧的 &nbsp; 缩进写法、以及 BASE64:<base64> 无损传输。"""
    text = _strip_code_fence(block or "").strip()
    if not text:
        return ""
    match = re.match(r"^(?:B64|BASE64)\s*[:：]\s*(.*)$", text, re.IGNORECASE | re.DOTALL)
    if match:
        decoded = decode_base64_text(match.group(1))
        if decoded is not None:
            return decode_nbsp(decoded).strip()
        print("[警告] PYTHON 段标记为 BASE64 但解码失败，按原始内容处理")
    return decode_nbsp(text).strip()


def parse_reply(reply: str):
    """把模型回复拆成 (CONTENT, PYTHON 代码, 是否严格符合协议)"""
    text = _normalize_markers(reply or "")
    ok = has_protocol_markers(text)

    content = _between(text, CONTENT_START, CONTENT_END)
    code = _between(text, PYTHON_START, PYTHON_END)

    if content is None and code is None:
        # 完全没按协议：整体当正文；若有三反引号 python 块则兜底执行
        return decode_nbsp(text.strip()), decode_code_transport(_extract_fenced_python(text)), ok

    if code is None:
        code = _extract_fenced_python(text)
    return decode_nbsp(content or "").strip(), decode_code_transport(code or ""), ok


# ================= 代码执行 =================

class _ExecTimeout(Exception):
    pass


def run_python(code: str, timeout: int = EXEC_TIMEOUT, workspace: str = WORKSPACE_DIR) -> str:
    """exec 执行模型给的代码，捕获输出；超时/异常都转成文本回传"""
    code = decode_nbsp(code)
    if not code.strip():
        return ""

    stdout, stderr = io.StringIO(), io.StringIO()
    old_cwd = os.getcwd()
    started = time.time()
    error = None

    def _on_alarm(signum, frame):
        raise _ExecTimeout()

    use_alarm = hasattr(signal, "SIGALRM")
    try:
        os.chdir(workspace)
        if use_alarm:
            try:
                signal.signal(signal.SIGALRM, _on_alarm)
                signal.setitimer(signal.ITIMER_REAL, timeout)
            except (ValueError, OSError):
                use_alarm = False
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            exec(compile(code, "<cli_agent>", "exec"), {"__name__": "__cli_agent__"})
    except _ExecTimeout:
        error = f"[执行超时] 超过 {timeout}s 被中断"
    except SystemExit as e:
        error = f"[代码调用了 exit()] code={e.code}"
    except BaseException:
        error = "[执行异常]\n" + traceback.format_exc()
    finally:
        if use_alarm:
            try:
                signal.setitimer(signal.ITIMER_REAL, 0)
                signal.signal(signal.SIGALRM, signal.SIG_DFL)
            except (ValueError, OSError):
                pass
        os.chdir(old_cwd)

    parts = []
    out = stdout.getvalue()
    err = stderr.getvalue()
    if out:
        parts.append(out.rstrip())
    if err:
        parts.append("[stderr]\n" + err.rstrip())
    if error:
        parts.append(error)
    if not parts:
        parts.append("[无输出]")
    text = "\n".join(parts)
    if len(text) > MAX_FEEDBACK_CHARS:
        text = text[:MAX_FEEDBACK_CHARS] + f"\n... [输出过长，已截断，共 {len(text)} 字符] ..."
    return f"{text}\n[耗时 {time.time() - started:.2f}s]"


def _preview(text: str, limit: int = 800) -> str:
    text = text or ""
    return text if len(text) <= limit else text[:limit] + "\n... [预览已折叠] ..."


# ================= 交互 =================

def _read_user_input() -> str:
    try:
        first = input("\n你 > ")
    except (EOFError, KeyboardInterrupt):
        return "/exit"
    lines = [first]
    while lines[-1].endswith("\\"):
        lines[-1] = lines[-1][:-1]
        try:
            lines.append(input(" .. "))
        except (EOFError, KeyboardInterrupt):
            break
    return "\n".join(lines).strip()


def wait_for_page_ready(page, timeout: float = 90.0) -> bool:
    """确认输入框真的可用（全新 profile 可能停在登录页）"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if page.locator(INPUT_SELECTOR).count() > 0:
                return True
        except Exception:
            pass
        page.wait_for_timeout(1000)
    return False


def inject_protocol(page, protocol: str, retries: int = MAX_BOOTSTRAP_RETRIES) -> bool:
    """进入页面后立刻注入初始协议提示词，并确认模型按格式回了一句"""
    prompt = BOOTSTRAP_PROMPT + protocol
    for attempt in range(1, retries + 2):
        print(f"[cli] 注入初始协议提示词（第 {attempt} 次，{len(prompt)} 字符）...")
        try:
            reply = send_message(page, prompt, expect_json=False)
        except Exception as e:
            print(f"[cli] 注入失败：{type(e).__name__}: {e}")
            prompt = FORMAT_CORRECTION_PROMPT
            continue

        content, _code, ok = parse_reply(reply)
        preview = (content or reply or "").strip().replace("\n", " ")[:60]
        print(f"[cli] 模型回复：{preview or '（空）'}")

        if ok and not is_template_echo(content):
            print("[cli] 协议已确认。")
            return True
        if looks_like_ack(content or reply):
            # 握手只要一句“已就绪”，本来就不该要求带标记；后续逐轮校验
            print("[cli] 协议已确认（确认语即可，格式从第一条任务开始逐轮校验）。")
            return True

        print("[cli] 回复不符合协议格式，追加纠正提问...")
        prompt = FORMAT_CORRECTION_PROMPT

    print("[cli] ⚠ 初始协议没有确认成功，后续输出可能不规范（会在每次偏差时追加纠正）。")
    return False


def ask_with_format_guard(page, prompt: str, retries: int = MAX_FORMAT_RETRIES):
    """发送 prompt 并要求符合协议；不符合就追加纠正提问，最多 retries 次"""
    reply = send_message(page, prompt, expect_json=False)
    content, code, ok = parse_reply(reply)
    ok = ok and not is_template_echo(content)
    attempts = 0
    while not ok and attempts < retries:
        attempts += 1
        print(f"[cli] 回复缺少协议标记，追加纠正提问（第 {attempts}/{retries} 次）...")
        reply = send_message(page, FORMAT_CORRECTION_PROMPT, expect_json=False)
        content, code, ok = parse_reply(reply)
        ok = ok and not is_template_echo(content)
    return content, code, ok, reply


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="CLI Agent：模型输出 Python 代码，本地 exec 执行",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--new", action="store_true",
                        help="全新开启会话：新建空的浏览器 profile，不继承任何登录态与历史")
    parser.add_argument("--no-persistent", dest="no_persistent", action="store_true",
                        help="关闭持久化登录：每次启动用临时 profile，退出即删除")
    parser.add_argument("--headless", "--nogui", dest="headless", action="store_true",
                        help="无头模式运行浏览器（--nogui 与其同义）")
    parser.add_argument("--max-turns", type=int, default=MAX_AGENT_TURNS,
                        help="单个用户请求内最多自动执行多少轮代码；0 表示不限制（默认不限制）")
    parser.add_argument("--timeout", type=int, default=EXEC_TIMEOUT,
                        help="单段 Python 代码的执行超时（秒）")
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    config = configure(persistent=not args.no_persistent, fresh=args.new,
                       headless=args.headless or None)
    print(
        f"[cli] 持久化登录：{'开启' if config['persistent'] else '关闭'}"
        f" | 全新会话：{'是（--new）' if config['fresh'] else '否'}"
        f" | 无头：{'是' if config['headless'] else '否'}"
    )
    print(f"[cli] 工作目录：{WORKSPACE_DIR}")

    page = launch_browser()
    if not wait_for_page_ready(page):
        print("[cli] ⚠ 没检测到输入框：浏览器可能停在登录页，请先完成 Google 登录后重新运行。")
        return 1

    protocol = build_protocol(workspace=WORKSPACE_DIR, timeout=args.timeout)
    protocol_injected = inject_protocol(page, protocol)

    print("=" * 64)
    print("CLI Agent 就绪。输入任务开始；/new 重置会话，/help 看协议，/exit 退出。")
    print("=" * 64)

    initialized = protocol_injected   # 握手阶段已注入过协议，后续只发格式提醒
    while True:
        user_text = _read_user_input()
        if not user_text:
            continue
        lowered = user_text.lower()
        if lowered in ("/exit", "/quit", "exit", "quit"):
            print("[cli] 再见！")
            return 0
        if lowered in ("/help", "帮助"):
            print(protocol)
            continue
        if lowered in ("/new", "/clear", "新对话"):
            print("[cli] 正在重置网页会话...")
            try:
                reset_chat_session(page)
                initialized = inject_protocol(page, protocol, retries=1)
                print("[cli] 会话已重置。")
            except Exception as e:
                print(f"[cli] 重置失败：{type(e).__name__}: {e}")
            continue

        prompt = (
            f"=== USER ===\n{user_text}\n\n{session_protocol(protocol, initialized)}"
        )
        initialized = True

        turn = 0
        while True:
            turn += 1
            if args.max_turns > 0 and turn > args.max_turns:
                print(f"[cli] 已达到单次请求的最大自动执行轮数（{args.max_turns}），停止。")
                break

            print(f"\n[第 {turn} 轮 · 思考中...]")
            try:
                content, code, ok, raw = ask_with_format_guard(page, prompt)
            except Exception as e:
                print(f"[cli] 与 Google AI 通信失败：{type(e).__name__}: {e}")
                break

            if is_google_refusal(raw):
                print(f"[cli] 模型拒答（{raw.strip()[:80]}），本轮放弃，请重试或换个说法。")
                break

            if not ok:
                print("[cli] 模型连续不按协议输出，原文如下（本轮不执行代码）：")
                print(raw.strip())
                break

            if content:
                print(f"\nAI >\n{content}")

            if not code.strip():
                break

            print(f"\n[执行 Python]\n{_preview(code, 1200)}\n")
            result = run_python(code, timeout=args.timeout)
            print(f"[执行结果]\n{_preview(result, 1200)}\n")

            prompt = (
                f"【Python 执行结果】\n{result}\n\n{SHORT_FORMAT_HINT}"
            )

    return 0


def session_protocol(protocol: str, already_injected: bool) -> str:
    """首轮附带完整协议；之后只带一句格式提醒，省 token 也避免模型被长文干扰"""
    return protocol if not already_injected else SHORT_FORMAT_HINT


if __name__ == "__main__":
    sys.exit(main())
