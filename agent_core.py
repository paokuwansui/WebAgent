import atexit
import base64
import os
import re
import shutil
import tempfile
import time
import json
import uuid
from patchright.sync_api import sync_playwright

# ================= 全局配置 =================
PROFILE_DIR = os.path.abspath("./google_ai_profile")      # 默认（持久化）浏览器配置目录
PROFILE_ROOT = os.path.abspath("./google_ai_profiles")    # --new 时按时间戳新建的会话目录根
WORKSPACE_DIR = os.path.abspath(".")
UPLOAD_DIR = os.path.abspath("./upload_file")
GOOGLE_AI_URL = "https://google.com/aimode"

# 持久化登录：True=复用 PROFILE_DIR 里的登录态；False=每次用临时 profile，退出即删除
PERSISTENT_PROFILE = True
# 全新会话：True=忽略已有 profile，新建一个空 profile（需要重新登录）
FRESH_SESSION = False

HEADLESS = False
REPLY_TIMEOUT = 180
# 单个用户请求内最多自动执行多少轮；0 表示不限制（默认不限制，需要时可用 --max-turns 指定）
MAX_AGENT_TURNS = 0
# 思考/生成阶段（页面出现三个点、停止按钮、流式标记）最多额外等待多久；
# 只要页面还在生成就不会因为“文本暂时没变化”而提前判定结束或触发格式追问
MAX_GENERATION_WAIT = 1800
EXEC_TIMEOUT = 60
MAX_INLINE_CHARS = 7500  # Google AI 输入框 maxlength 为 8192，7500 以内直接发送更快更稳
MAX_UPLOAD_CHARS = 4_000_000  # 附件模式单文件字符上限，超过直接报错（不再分段重传）

# AI 模式真正的输入框是 textarea.ITIRGe（placeholder="尽情提问"），
# 页面上通常同时存在“0 状态”和“对话中”两个，取可见的最后一个。
INPUT_SELECTOR = (
    'textarea.ITIRGe, '
    'rich-textarea div[contenteditable="true"], '
    'textarea[name="q"], textarea[aria-label*="问"], textarea[aria-label*="Ask"], '
    'textarea[placeholder*="问"], textarea[placeholder*="Ask"], textarea[placeholder*="搜索"], '
    'div[contenteditable="true"][role="textbox"], div[contenteditable="true"][aria-label*="问"], '
    'div[contenteditable="true"][aria-label*="Ask"], div[role="textbox"][contenteditable="true"]'
)

START_TAG = "<<<DSH_JSON>>>"
END_TAG = "<<<END_DSH_JSON>>>"

TURN_SELECTOR = '[data-subtree="aimc"], .Zkbeff'
STOP_BUTTON_SELECTOR = (
    'button[aria-label*="停止"], button[aria-label*="Stop"], '
    'button[data-testid="stop-button"], [data-xid*="stop-button"], [data-xid*="stop"]'
)
SEND_BUTTON_SELECTOR = (
    'button[aria-label*="发送"], button[aria-label*="Send"]:not([aria-label*="feedback"]), '
    'button[aria-label*="提交"], button[data-testid="send-button"], button[type="submit"]'
)
# 回复没有合法信封（拒答 / 输出搜索卡片 / 格式错）时，最多连续追加纠正重发几次
# 每次大约一轮网页往返；默认按“不达标就追问 5 次”的要求设为 5
ENVELOPE_RETRY_TIMES = 5
# 重发请求的等待上限
REPAIR_TIMEOUT = 120
# 文本连续多少轮（0.8s/轮）毫无变化就认为这一轮已经结束（防止“生成中”误判导致长时间空等）
STALL_ROUNDS_JSON = 15
STALL_ROUNDS_TEXT = 8
# 生成标记仍在（例如残留的 aria-busy/加载动画）但正文长时间不变且没有可见停止按钮时，
# 最多再等这么久就按已结束处理，避免页面状态误判导致永远不纠正格式。
GEN_STALL_SECONDS = 15
# 发送后多久还没出现新的回复节点，就判定这条消息没发出去（而不是傻等到 REPLY_TIMEOUT）
NO_TURN_TIMEOUT = 25
# 重发时发给模型的修正指令（缺信封）
ENVELOPE_REPAIR_PROMPT = (
    f"你上一条回复没有按协议输出。请把刚才的结论重新输出一次，要求：\n"
    f"1. 整条回复是一个 JSON 对象，用 {START_TAG} 开头、{END_TAG} 结尾；\n"
    f'2. 【重要】把 JSON 对象放进一个 ```json 代码块里（代码块能原样保留空格、缩进、星号 *、下划线 _ 等字符，'
    f'避免被网页 Markdown 吞掉）；定界符放在代码块外面，除此之外不要写任何说明；\n'
    f'3. 字符串里必须转义：双引号写 \\"（反斜杠+引号），换行写 \\n，反斜杠写 \\\\——裸双引号会直接让 JSON 失效；\n'
    f'4. 代码、命令、文件内容直接用普通 JSON 字符串并正确转义即可（JSON 在代码块里会原样保留，'
    f'不需要为空格/星号/下划线改用 base64）；只有内容含三反引号或转义极易出错时才可用 *_b64 字段兜底；\n'
    f'5. 代码块有长度上限：超长内容必须拆成多段、分多次工具调用完成（如先创建文件再分段追加），'
    f'base64 不能绕过该上限；\n'
    f'6. 只汇报结论时 "type" 填 "message"，"tool_calls" 填 []；要调用工具时 "type" 填 "tool_calls"、"content" 填 null。'
)

# Google AI Mode 把“文字+附件”混发当成搜索词时会回这些句子
GOOGLE_REFUSAL_MARKERS = (
    "似乎无法针对此搜索生成回答",
    "试试问点别的",
    "I couldn't generate an answer for this search",
    "Try asking something else",
)

# 拒答时发给模型的修正指令（换一个说法的提示词，避免复读同一句）
REFUSAL_RETRY_PROMPT = (
    f"上一条回复是搜索引擎返回的“无法回答”提示，不是你真正的答案，请忽略它。\n"
    f"请不要触发网页搜索，直接依据上文的对话内容（如果上一轮有附件，请直接读取附件内容）重新作答。\n"
    f"仍然按协议用一个 JSON 对象回复：以 {START_TAG} 开头、{END_TAG} 结尾，把 JSON 对象放进一个 ```json 代码块里，"
    f"定界符放在代码块外，除此之外不要有任何字符。代码块有长度上限，超长内容要分多段输出。"
)

# 网页搜索卡片 / 免责声明等噪声行（不是模型回答的一部分）
_PAGE_NOISE_PATTERNS = (
    re.compile(r'^\s*\d+\s*个网站\s*$', re.M),
    re.compile(r'^\s*以下这些热门网页搜索结果.*$', re.M),
    re.compile(r'^\s*[^\s·]{1,40}·https?://\S+\s*$', re.M),
    re.compile(r'^\s*https?://\S+\s*$', re.M),
    re.compile(r'^\s*AI 回答可能包含错误。?\s*(了解详情)?\s*$', re.M),
    re.compile(r'^\s*了解详情\s*$', re.M),
    re.compile(r'^\s*(重来|重试|Retry|Try again)\s*$', re.M),
)


# ================= 自增编号管理 =================
def _init_upload_counter() -> int:
    os.makedirs(UPLOAD_DIR, exist_ok=True)
    max_num = 0
    for name in os.listdir(UPLOAD_DIR):
        m = re.match(r'^context_(\d+)\.txt$', name)
        if m:
            max_num = max(max_num, int(m.group(1)))
    return max_num


_upload_counter = _init_upload_counter()


def get_next_upload_filepath() -> str:
    global _upload_counter
    os.makedirs(UPLOAD_DIR, exist_ok=True)
    _upload_counter += 1
    return os.path.join(UPLOAD_DIR, f"context_{_upload_counter:04d}.txt")


# ================= 页面内 JS =================
_INPUT_EL_JS = '''
    const el = document.querySelector('textarea[name="q"]')
        || document.querySelector('textarea[aria-label*="Ask"]')
        || document.querySelector('textarea[aria-label*="问"]')
        || document.querySelector('div[contenteditable="true"][role="textbox"]');
'''

# 三个注入脚本共用：按优先级找输入框，并优先挑“可见”的那个（页面上有两个 textarea.ITIRGe）
_PICK_INPUT_JS = r'''
    const __SEL = [
        'textarea.ITIRGe',
        'rich-textarea div[contenteditable="true"]',
        'textarea[name="q"]',
        'textarea[aria-label*="问"]',
        'textarea[aria-label*="Ask"]',
        'textarea[placeholder*="问"]',
        'textarea[placeholder*="Ask"]',
        'textarea[placeholder*="搜索"]',
        'div[contenteditable="true"][role="textbox"]',
        'div[role="textbox"][contenteditable="true"]'
    ];
    function __isVisible(el) {
        const st = window.getComputedStyle(el);
        if (st.visibility === 'hidden' || st.display === 'none') return false;
        if (el.disabled) return false;
        return el.getClientRects().length > 0;
    }
    function __pickInput() {
        // 优先用上次成功写入的那个元素（写入时会打 data-cc-target 标记），
        // 避免页面在两次 evaluate 之间换了一个输入框导致读回内容对不上
        const marked = document.querySelector('[data-cc-target="1"]');
        if (marked && __isVisible(marked)) return marked;

        const all = [];
        for (const sel of __SEL) {
            for (const el of document.querySelectorAll(sel)) {
                if (all.indexOf(el) === -1) all.push(el);
            }
        }
        if (!all.length) return null;
        const vis = all.filter(__isVisible);
        const pool = vis.length ? vis : all;
        return pool[pool.length - 1];
    }
'''

SET_VALUE_JS = r'''
(text) => {
__PICKER__
    const el = __pickInput();
    if (!el) throw new Error('未找到 Google AI 输入框');

    el.focus();
    const isField = el.tagName === 'TEXTAREA' || el.tagName === 'INPUT';

    if (isField) {
        const proto = el.tagName === 'INPUT'
            ? window.HTMLInputElement.prototype
            : window.HTMLTextAreaElement.prototype;
        const setter = Object.getOwnPropertyDescriptor(proto, 'value').set;
        setter.call(el, text);
        el.dispatchEvent(new Event('input', { bubbles: true }));
        el.dispatchEvent(new Event('change', { bubbles: true }));
    } else {
        // contenteditable：直接赋值会丢换行，必须用 execCommand 或 <br> 拼接
        let inserted = false;
        try {
            document.execCommand('selectAll', false, null);
            document.execCommand('delete', false, null);
            inserted = document.execCommand('insertText', false, text);
        } catch (e) {
            inserted = false;
        }
        if (!inserted) {
            el.innerHTML = '';
            const lines = text.split('\n');
            lines.forEach((line, idx) => {
                if (idx) el.appendChild(document.createElement('br'));
                el.appendChild(document.createTextNode(line));
            });
        }
        el.dispatchEvent(new InputEvent('input', { bubbles: true, inputType: 'insertText', data: text }));
        el.dispatchEvent(new Event('change', { bubbles: true }));
    }

    try {
        document.querySelectorAll('[data-cc-target="1"]').forEach((node) => node.removeAttribute('data-cc-target'));
        el.setAttribute('data-cc-target', '1');
    } catch (e) { /* 标记失败不影响发送 */ }

    const read = isField ? el.value : (el.innerText || el.textContent || '');
    return {
        length: read.length,
        newlines: (read.match(/\n/g) || []).length,
        lenNoNl: read.replace(/\n/g, '').length,
        head: read.slice(0, 40),
        tail: read.slice(-40),
        tab: el.tagName
    };
}
'''.replace("__PICKER__", _PICK_INPUT_JS)

READ_INPUT_JS = r'''
() => {
__PICKER__
    const el = __pickInput();
    if (!el) return { length: -1, newlines: -1, lenNoNl: -1, head: '', tail: '', tab: '' };
    const isField = el.tagName === 'TEXTAREA' || el.tagName === 'INPUT';
    const read = isField ? el.value : (el.innerText || el.textContent || '');
    return {
        length: read.length,
        newlines: (read.match(/\n/g) || []).length,
        lenNoNl: read.replace(/\n/g, '').length,
        head: read.slice(0, 40),
        tail: read.slice(-40),
        tab: el.tagName
    };
}
'''.replace("__PICKER__", _PICK_INPUT_JS)

CLEAR_INPUT_JS = r'''
() => {
__PICKER__
    const el = __pickInput();
    if (!el) return false;

    // contenteditable 里可能插着附件 chip，直接清空会把附件也删掉，故只处理 textarea/input
    if (el.tagName !== 'TEXTAREA' && el.tagName !== 'INPUT') return false;
    if (!el.value) return true;

    const proto = el.tagName === 'INPUT' ? window.HTMLInputElement.prototype : window.HTMLTextAreaElement.prototype;
    const setter = Object.getOwnPropertyDescriptor(proto, 'value').set;
    setter.call(el, '');
    el.dispatchEvent(new Event('input', { bubbles: true }));
    el.dispatchEvent(new Event('change', { bubbles: true }));
    return true;
}
'''.replace("__PICKER__", _PICK_INPUT_JS)

EXTRACT_GOOGLE_AI_JS = r'''
(scanRefusal) => {
    const turns = document.querySelectorAll('[data-subtree="aimc"], .Zkbeff');
    if (!turns.length) {
        return { raw: scanRefusal ? scanPageRefusal() : '', isGenerating: false,
                 genReasons: [], stopVisible: false };
    }
    const lastTurn = turns[turns.length - 1];
    const contentRoot = lastTurn.querySelector('[data-container-id="main-col"]') || lastTurn;

    // 统一的“可见”判断：offsetParent 对 position:fixed / visibility:hidden / opacity:0 都不可靠，
    // 页面里残留的隐藏节点不能再被当成“正在生成”。
    function isVisible(el) {
        if (!el || !el.getClientRects || el.getClientRects().length === 0) return false;
        const st = window.getComputedStyle(el);
        if (!st) return false;
        if (st.display === 'none' || st.visibility === 'hidden') return false;
        if (parseFloat(st.opacity || '1') === 0) return false;
        const rect = el.getBoundingClientRect();
        if (rect.width <= 0 || rect.height <= 0) return false;
        if (rect.bottom <= 0 || rect.right <= 0) return false;
        const vw = window.innerWidth || document.documentElement.clientWidth || 0;
        const vh = window.innerHeight || document.documentElement.clientHeight || 0;
        if (vw && vh && (rect.top >= vh || rect.left >= vw)) return false;
        return true;
    }
    function firstVisible(root, selector) {
        try {
            for (const node of root.querySelectorAll(selector)) {
                if (isVisible(node)) return node;
            }
        } catch (e) { /* 选择器异常不影响 */ }
        return null;
    }

    // 1. 检测网页是否仍在思考/输出：只认可见的停止按钮、可见的流式/加载标记
    const stopSel = 'button[aria-label*="停止"], button[aria-label*="Stop"], button[data-testid="stop-button"], '
        + '[data-xid*="stop-button"], button[data-xid*="stop"]';
    const stopBtn = firstVisible(document, stopSel);
    const busyNode = firstVisible(lastTurn, '[aria-busy="true"], [data-is-streaming="true"]');
    const loadingSel = [
        '[role="progressbar"]',
        '[aria-busy="true"]',
        '[data-is-streaming="true"]',
        '[aria-label*="正在思考"]', '[aria-label*="正在生成"]', '[aria-label*="生成中"]',
        '[aria-label*="Thinking"]', '[aria-label*="Generating"]',
        '[aria-label*="Loading"]', '[aria-label*="加载中"]'
    ].join(', ');
    // 加载/进度标记只在本轮回复节点内找，避免把页面其他地方的加载动画误当成模型仍在输出
    const loadingNode = firstVisible(lastTurn, loadingSel);
    const genReasons = [];
    if (stopBtn) genReasons.push('停止按钮');
    if (busyNode) genReasons.push('流式状态');
    if (loadingNode) genReasons.push('加载指示');
    let isGenerating = genReasons.length > 0;

    // 2. 递归提取纯净文本（屏蔽交互按钮、SVG、引用角标及提示噪声）
    function extractPureText(node) {
        if (node.nodeType === 3) return node.textContent;
        if (node.nodeType !== 1) return '';

        const tag = node.tagName;
        if (['BUTTON', 'SVG', 'STYLE', 'SCRIPT', 'TEXTAREA', 'NAV', 'FOOTER', 'SUP'].includes(tag)) return '';
        if (node.getAttribute('role') === 'button') return '';
        if (node.getAttribute('aria-live') === 'polite') return '';
        if (node.getAttribute('aria-hidden') === 'true') return '';
        if (node.classList && (node.classList.contains('v4bSkd') || node.classList.contains('zkL70c'))) return '';

        // Google AI Mode 的代码块容器里还包含语言标签、复制按钮、底部提示等界面元素，
        // 这些文字会随语言/地区变化，不能靠文案匹配。整块只取 <pre> 里的代码，其余跳过。
        const cls = typeof node.className === 'string' ? node.className : '';
        if (cls.indexOf('aiModeUiCodeBlock') !== -1) {
            const pre = node.querySelector('pre');
            if (!pre) return '';
            const codeInPre = pre.querySelector('code');
            return '\n' + (codeInPre ? codeInPre.innerText : pre.innerText) + '\n';
        }

        // 若模型将 JSON 输出在 <pre><code> 中，直接取 code 内部原始文本，免疫头部语言栏和复制按钮干扰
        if (tag === 'PRE') {
            const codeEl = node.querySelector('code');
            return '\n' + (codeEl ? codeEl.innerText : node.innerText) + '\n';
        }

        let res = '';
        for (const child of node.childNodes) {
            res += extractPureText(child);
        }
        if (['P', 'DIV', 'LI', 'BR', 'TR'].includes(tag)) {
            res += '\n';
        }
        return res;
    }

    let raw = extractPureText(contentRoot);
    raw = raw.trim();

    // 最后一条回复正文如果只有“...”/“…”占位（思考中），也按仍在生成处理
    // （只在整条正文就是省略号时才算，避免正常回答里恰好有省略号被误判）
    if (!isGenerating) {
        try {
            const probe = raw.replace(/\s+/g, '');
            if (probe === '...' || probe === '…' || probe === '•••'
                || /^(?:正在)?(?:思考中?|生成中?|搜索中?|Thinking|Generating|Searching)(?:[.。…·]*)$/i.test(probe)) {
                isGenerating = true;
                genReasons.push('占位提示');
            }
        } catch (e) { /* 占位识别失败不影响主流程 */ }
    }

    // 3. 拒答/错误卡片的兜底统计（只在 Python 明确要求时执行）
    //    注意：只能靠“次数变多”判断是不是本轮新出现的，历史消息里的旧拒答会一直留在页面上
    let refusalCount = 0;
    let refusalText = '';
    if (scanRefusal) {
        const pageText = document.body ? (document.body.innerText || '') : '';
        const matches = pageText.match(/似乎无法针对此搜索生成回答[^\n]*/g) || [];
        refusalCount = matches.length;
        refusalText = matches.length ? matches[matches.length - 1].trim() : '';
    }

    // 4. 定界符/大括号的选取放到 Python 端统一做（支持多个信封时取最外层）
    return { raw: raw, isGenerating: isGenerating, genReasons: genReasons,
             stopVisible: Boolean(stopBtn), refusalCount: refusalCount, refusalText: refusalText };
}
'''
# ================= 结构化信封校验与提取工具 =================
# 手工拼 JSON 时最容易出的两类错：字符串里有裸换行、字符串里有未转义的双引号
_ENVELOPE_REPAIR_MAX_CHARS = 400_000
_ENVELOPE_REPAIR_MAX_TRIES = 600


def _escape_messy_slice(seg: str) -> str:
    """把一段“本该在 JSON 字符串里”的文本转义成合法字符串内容（保留已有的 \\x 转义）"""
    out = []
    i, n = 0, len(seg)
    while i < n:
        ch = seg[i]
        if ch == "\\" and i + 1 < n:
            out.append(seg[i:i + 2])
            i += 2
            continue
        if ch == '"':
            out.append('\\"')
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")
        elif ch == "\t":
            out.append("\\t")
        else:
            out.append(ch)
        i += 1
    return "".join(out)


def _loads_any(text: str):
    """按宽松程度逐级尝试：标准 JSON -> 允许裸控制字符 -> 容忍尾随逗号"""
    attempts = (text, re.sub(r',\s*([}\]])', r'\1', text))
    for candidate in attempts:
        for strict in (True, False):
            try:
                return json.loads(candidate, strict=strict)
            except Exception:
                continue
    return None


def decode_base64_text(value):
    """把模型用 base64 传过来的文本解码成 UTF-8。

    网页 Markdown 会吞掉普通文本里的连续空格、*、_ 等字符；代码类内容走 base64 就不会被改写。
    这里容忍换行/空格分隔、URL-safe 字母表和缺失的 = 填充，方便模型任意排版。
    """
    if not isinstance(value, str):
        return None
    compact = re.sub(r"\s+", "", value)
    compact = compact.replace("-", "+").replace("_", "/")
    if not compact:
        return ""
    compact += "=" * (-len(compact) % 4)
    try:
        raw = base64.b64decode(compact, validate=False)
    except Exception:
        return None
    try:
        return raw.decode("utf-8")
    except Exception:
        return None


def _repair_messy_string(text: str):
    """模型常把长命令塞进 JSON 字符串却不转义引号。

    这里定位“最长的那个字符串值”，从后往前猜它的收尾引号，
    把中间的裸引号/裸换行补上转义，直到能解析成功。
    """
    if len(text) > _ENVELOPE_REPAIR_MAX_CHARS:
        return None

    starts = [m.end() - 1 for m in re.finditer(r':\s*"', text)]
    if not starts:
        return None

    # 从最靠后的值往前试几个（通常是 command / content 这类大字符串）
    for anchor in sorted(starts, reverse=True)[:4]:
        quote_positions = [i for i in range(anchor + 1, len(text)) if text[i] == '"']
        for tried, q in enumerate(reversed(quote_positions)):
            if tried >= _ENVELOPE_REPAIR_MAX_TRIES:
                break
            # 收尾引号不能落在转义序列中间
            backslashes = 0
            j = q - 1
            while j > anchor and text[j] == "\\":
                backslashes += 1
                j -= 1
            if backslashes % 2 == 1:
                continue
            candidate = text[:anchor + 1] + _escape_messy_slice(text[anchor + 1:q]) + text[q:]
            data = _loads_any(candidate)
            if isinstance(data, dict):
                return data
    return None


def try_parse_json_envelope(json_str: str):
    """校验并解析顶层结构化 JSON 信封（容错：尾随逗号 / 裸换行 / 未转义引号）"""
    if not json_str:
        return None
    cleaned = re.sub(r'^```(?:json|python|text)?\s*|\s*```$', '', json_str.strip(), flags=re.IGNORECASE)
    if not (cleaned.startswith("{") and cleaned.endswith("}")):
        return None

    def accept(data):
        return isinstance(data, dict) and ("content" in data or "tool_calls" in data or "type" in data)

    data = _loads_any(cleaned)
    if accept(data):
        return data

    # 正文里还残留定界符说明这是“多段拼接”而不是单个信封，别硬修（会误吞别的信封）
    if START_TAG in cleaned or END_TAG in cleaned:
        return None

    data = _repair_messy_string(cleaned)
    if accept(data):
        return data
    return None


def _read_input_state(page) -> dict:
    try:
        state = page.evaluate(READ_INPUT_JS)
        if isinstance(state, dict):
            return state
    except Exception:
        pass
    return {"length": -1, "newlines": -1, "lenNoNl": -1, "head": "", "tail": "", "tab": ""}


def set_input_value(page, text: str, input_el=None):
    """把 text 写进输入框；contenteditable 会用 execCommand/<br> 保留换行

    不再回读输入框比较内容是否与预期一致（网页富文本输入框会镜像重排内容，这种比较会误报）。
    只要 JS 写入后输入框不是空的就直接交给发送流程；完全没写进去时才用 fill() 兜底。
    """
    info = page.evaluate(SET_VALUE_JS, text) or {}
    if isinstance(info, dict) and (info.get("length") or 0) > 0:
        return

    if input_el is not None:
        try:
            input_el.fill(text)
            page.wait_for_timeout(200)
        except Exception:
            pass

    state = _read_input_state(page)
    if state.get("length") in (0, -1):
        raise RuntimeError(f"输入框没写进去（读到 {state.get('length')} 个字符）")


# ================= 信封定位（多个信封时取最外层） =================

def _iter_envelope_candidates(text: str):
    """按优先级产出候选 JSON 文本：最外层跨度 → 由后向前的闭合对 → 裸大括号兜底"""
    if not text:
        return

    starts, ends = [], []
    pos = 0
    while True:
        idx = text.find(START_TAG, pos)
        if idx == -1:
            break
        starts.append(idx)
        pos = idx + 1
    pos = 0
    while True:
        idx = text.find(END_TAG, pos)
        if idx == -1:
            break
        ends.append(idx)
        pos = idx + 1

    if starts and ends:
        first, last = starts[0], ends[-1]
        if first < last:
            yield text[first + len(START_TAG):last].strip()
        for start in reversed(starts):
            end = next((e for e in ends if e > start), None)
            if end is None:
                continue
            yield text[start + len(START_TAG):end].strip()

    left, right = text.find("{"), text.rfind("}")
    if left != -1 and right > left:
        yield text[left:right + 1].strip()


def extract_json_envelope_text(text: str) -> str:
    """返回第一个能解析成信封的候选；都没有则返回空串"""
    for body in _iter_envelope_candidates(text):
        if try_parse_json_envelope(body) is not None:
            return body
    return ""


def has_valid_envelope(text: str) -> bool:
    return bool(extract_json_envelope_text(text))


def wrap_envelope(json_body: str) -> str:
    return f"{START_TAG}\n{json_body}\n{END_TAG}"


def _sanitize_raw_text(text: str) -> str:
    """剔掉搜索卡片、免责声明这类不是模型回答的页面噪声"""
    if not text:
        return ""
    cleaned = text
    for pattern in _PAGE_NOISE_PATTERNS:
        cleaned = pattern.sub("", cleaned)
    cleaned = re.sub(r'\n{3,}', '\n\n', cleaned)
    return cleaned.strip()


def extract_structured_state(page, scan_refusal: bool = False) -> dict:
    """抓取当前最后一条回复，并由 Python 侧判定信封是否完整可解析

    scan_refusal=True 时额外整页扫描一次拒答卡片（错误提示不一定落在 turn 节点里）。
    """
    try:
        res = page.evaluate(EXTRACT_GOOGLE_AI_JS, scan_refusal)
        if isinstance(res, dict):
            raw = res.get("raw") or ""
            if not isinstance(raw, str):
                raw = str(raw)
            raw = _sanitize_raw_text(raw)
            is_generating = bool(res.get("isGenerating"))
            reasons = res.get("genReasons") or []
            if not isinstance(reasons, list):
                reasons = []
            reasons = [str(item) for item in reasons if str(item).strip()]
            body = extract_json_envelope_text(raw)
            return {
                "raw": raw,
                "jsonBody": body,
                "isComplete": bool(body) and (END_TAG in raw or not is_generating),
                "isGenerating": is_generating,
                "genReasons": reasons,
                "stopVisible": bool(res.get("stopVisible")),
                "refusalCount": int(res.get("refusalCount") or 0),
                "refusalText": (res.get("refusalText") or "").strip(),
            }
    except Exception:
        pass
    return {"raw": "", "jsonBody": "", "isComplete": False, "isGenerating": False,
            "genReasons": [], "stopVisible": False, "refusalCount": 0, "refusalText": ""}


def extract_reply_content(page) -> str:
    """兼容接口：优先返回完整定界符包裹的 JSON，否则返回纯净文本"""
    state = extract_structured_state(page)
    if state.get("jsonBody"):
        return f"{START_TAG}\n{state['jsonBody']}\n{END_TAG}"
    return state.get("raw", "")


# '+' 菜单：新版 AI 模式是 [role="menu"][data-is-aim-input-menu="true"]，
# 里面每个 menuitem 自带一个隐藏的 <input type="file">（图片一个、文件一个）
ATTACH_MENU_SELECTOR = '[role="menu"][data-is-aim-input-menu="true"]:visible, [role="menu"]:visible'


def _find_plus_button(page, input_el):
    """找到当前输入栏里的 '+'（aria-haspopup=menu / aria-label 含“添加文件”）"""
    candidates = []
    if input_el is not None:
        try:
            plate = input_el.locator(
                'xpath=ancestor::div[contains(@class, "UAbVe") or contains(@class, "AgWCw") '
                'or contains(@class, "esoFne")][1]'
            )
            if plate.count() > 0:
                candidates.append(plate.locator('button[aria-haspopup="menu"]:visible'))
        except Exception:
            pass
    candidates.append(page.locator('button[aria-haspopup="menu"]:visible'))
    candidates.append(page.locator(
        'button[aria-label*="添加文件"]:visible, button[aria-label*="Add files"]:visible, button.uMMzHc:visible'
    ))

    for loc in candidates:
        try:
            if loc.count() > 0:
                return loc.last
        except Exception:
            continue
    return None


def _open_attach_menu(page, plus_btn, timeout_s: float = 5.0):
    """点开 '+' 菜单并返回可见的菜单容器（失败返回 None）"""
    if plus_btn is None:
        return None

    def menu_visible():
        try:
            menu = page.locator(ATTACH_MENU_SELECTOR).last
            return menu if menu.count() > 0 else None
        except Exception:
            return None

    existing = menu_visible()
    if existing is not None:
        return existing

    try:
        plus_btn.click(timeout=5000)
    except Exception:
        try:
            plus_btn.click(force=True, timeout=5000)
        except Exception:
            return None

    deadline = time.time() + timeout_s
    while time.time() < deadline:
        page.wait_for_timeout(300)
        menu = menu_visible()
        if menu is not None:
            return menu

    # 有些情况下第一次点是“关”，再点一次才开
    try:
        plus_btn.click(timeout=3000)
    except Exception:
        return None
    deadline = time.time() + 3.0
    while time.time() < deadline:
        page.wait_for_timeout(300)
        menu = menu_visible()
        if menu is not None:
            return menu
    return None


def _pick_file_input(scope):
    """在给定容器里挑出“文件”用的 input[type=file]（排除只收图片的那个）"""
    try:
        inputs = scope.locator('input[type="file"]')
        total = inputs.count()
    except Exception:
        return None
    for i in range(total):
        try:
            inp = inputs.nth(i)
            accept = (inp.get_attribute("accept") or "").lower()
        except Exception:
            continue
        if "image/" in accept and "text" not in accept and "pdf" not in accept:
            continue
        return inp
    return None


def _menu_item_labels(page) -> list:
    labels = []
    try:
        items = page.locator('[role="menuitem"]:visible, [role="menuitemradio"]:visible, [role="menuitemcheckbox"]:visible')
        for i in range(min(items.count(), 10)):
            try:
                label = items.nth(i).get_attribute("aria-label") or (items.nth(i).inner_text() or "").strip()[:20]
                if label:
                    labels.append(label)
            except Exception:
                continue
    except Exception:
        pass
    return labels


def upload_text_as_file(page, content: str) -> str:
    """把超长内容写成 .txt，通过输入栏 '+' 菜单里的“添加文件”上传"""
    file_path = get_next_upload_filepath()
    with open(file_path, "w", encoding="utf-8") as f:
        f.write(content)

    input_el = page.locator(f'{INPUT_SELECTOR} >> visible=true').last
    plus_btn = _find_plus_button(page, input_el)
    if plus_btn is None:
        raise AttachmentTransferError("当前输入栏中未找到 '+' 菜单按钮")

    uploaded = False
    menu = _open_attach_menu(page, plus_btn)

    # 1) 菜单里每个 menuitem 都自带隐藏的 file input：直接喂文件
    if menu is not None:
        target = _pick_file_input(menu)
        if target is not None:
            target.set_input_files(file_path)
            uploaded = True
            print("[info] 已通过菜单里的文件输入框提交附件")

        if not uploaded:
            # 2) 菜单项点击后走系统文件选择框
            item = menu.locator('[role="menuitem"]:visible').filter(
                has_text=re.compile(r"文件|File|Upload|上传", re.IGNORECASE)
            ).first
            if item.count() == 0:
                item = menu.locator(
                    '[role="menuitem"][aria-label*="文件"]:visible, [role="menuitem"][aria-label*="File"]:visible'
                ).first
            if item.count() > 0:
                with page.expect_file_chooser(timeout=10000) as fc_info:
                    item.click()
                fc_info.value.set_files(file_path)
                uploaded = True
                print("[info] 已通过“添加文件”菜单项提交附件")

    # 3) 菜单没抓到就全局找一次 file input
    if not uploaded:
        target = _pick_file_input(page)
        if target is not None:
            target.set_input_files(file_path)
            uploaded = True
            print("[info] 已通过页面里的 file input 提交附件")

    if not uploaded:
        labels = _menu_item_labels(page)
        raise AttachmentTransferError(f"点击 '+' 后未检测到可用文件上传入口（可见菜单项：{labels}）")

    # 关掉可能还开着的菜单，免得挡住发送按钮
    try:
        page.keyboard.press("Escape")
        page.wait_for_timeout(300)
    except Exception:
        pass

    # 等附件芯片出现（最多 5 秒）
    filename = os.path.basename(file_path)
    appeared = False
    for _ in range(10):
        page.wait_for_timeout(500)
        if page.locator(f'text="{filename}"').count() > 0:
            appeared = True
            break
    if not appeared:
        print(f"[警告] 附件芯片未出现（{filename}），仍尝试直接发送附件")

    # 进度条消失才说明上传完毕
    for _ in range(40):
        pending = page.locator(
            '[role="progressbar"]:visible, [aria-label*="正在上传"]:visible, [aria-label*="Uploading"]:visible'
        ).count()
        if pending == 0:
            break
        page.wait_for_timeout(500)

    page.wait_for_timeout(500)
    return file_path


# ================= 发送与回复等待 =================


class AttachmentTransferError(RuntimeError):
    """附件没能真正发出去（上传失败 / 空输入框无法触发发送）。"""


class AttachmentRejectedError(AttachmentTransferError):
    """附件发出去了，但 Google AI 回了“似乎无法针对此搜索生成回答”之类的拒答。"""


def _locate_input(page):
    """定位当前可见输入框（多套选择器兜底）"""
    input_el = page.locator(
        'textarea.ITIRGe:visible, textarea[aria-label*="尽情提问"]:visible, '
        'textarea[aria-label*="继续提问"]:visible, textarea[name="q"]:visible, '
        'div[contenteditable="true"][role="textbox"]:visible'
    ).last
    input_el.wait_for(state="visible", timeout=20000)
    return input_el


def _clear_input(page) -> bool:
    """清掉输入框里残留的文字（附件 chip 在 contenteditable 中时不动它）"""
    try:
        return bool(page.evaluate(CLEAR_INPUT_JS))
    except Exception:
        return False


def _stop_button_visible(page) -> bool:
    try:
        stop_btn = page.locator(STOP_BUTTON_SELECTOR)
        return stop_btn.count() > 0 and stop_btn.first.is_visible()
    except Exception:
        return False


def _turn_started(page, before_count: int, before_raw: str = "", before_refusal_count: int = 0) -> bool:
    """本轮是否已经开始输出：新 turn 节点 / 停止按钮 / 页面文本变化 / 新出现的拒答"""
    try:
        if page.locator(TURN_SELECTOR).count() > before_count:
            return True
    except Exception:
        return False
    if _stop_button_visible(page):
        return True
    try:
        state = extract_structured_state(page, scan_refusal=True)
        if state.get("refusalCount", 0) > before_refusal_count:
            return True
        raw = state.get("raw", "")
        if raw and raw != before_raw:
            return True
    except Exception:
        pass
    return False


def _wait_turn_started(page, before_count: int, timeout_s: float = 12.0,
                       before_raw: str = "", before_refusal_count: int = 0) -> bool:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if _turn_started(page, before_count, before_raw, before_refusal_count):
            return True
        page.wait_for_timeout(400)
    return False


def _click_send_button(page, input_el=None) -> bool:
    """点击输入框旁的发送按钮；不可用则返回 False，由调用方改用回车"""
    scopes = []
    if input_el is not None:
        try:
            plate = input_el.locator(
                'xpath=ancestor::div[contains(@class, "UAbVe") or contains(@class, "AgWCw") or contains(@class, "esoFne")][1]'
            )
            if plate.count() > 0:
                scopes.append(plate)
        except Exception:
            pass
    scopes.append(page)

    for scope in scopes:
        try:
            btn = scope.locator(SEND_BUTTON_SELECTOR).last
            if btn.count() == 0 or not btn.is_visible() or btn.is_disabled():
                continue
            btn.click(timeout=3000)
            return True
        except Exception:
            continue
    return False


def is_google_refusal(text: str) -> bool:
    """识别 Google AI 的“似乎无法针对此搜索生成回答”类拒答

    页面上的拒答往往和搜索卡片、免责声明混在一起，所以不按长度限制，
    只在“没有合法信封”的前提下看有没有这句固定文案。
    """
    if not text:
        return False
    probe = text.replace(START_TAG, "").replace(END_TAG, "").strip()
    if not probe:
        return False
    return any(marker in probe for marker in GOOGLE_REFUSAL_MARKERS)


def _refusal_snippet(text: str) -> str:
    """从混着搜索卡片/旧回复的文本里挑出那句拒答，避免把无关内容透传给上游"""
    for line in (text or "").splitlines():
        line = line.strip()
        if line and any(marker in line for marker in GOOGLE_REFUSAL_MARKERS):
            return line
    return ""


def _wait_for_reply(page, before_count: int, timeout_s: int = REPLY_TIMEOUT, expect_json: bool = True,
                    before_raw: str = "", before_refusal_count: int = 0,
                    no_turn_timeout: float = None) -> str:
    """等待本轮回复完成：结构化 JSON 一旦完整立即返回，绝不提前截断。

    关键点：页面仍在“思考/生成”（三个点、停止按钮、进度条、流式属性）时，即使正文暂时
    没有任何变化，也绝不把这一轮当成“格式错误/已结束”，否则会立刻追加重发纠正提示词。
    """
    turn_locator = page.locator(TURN_SELECTOR)
    started_at = time.time()
    deadline = started_at + timeout_s
    last_raw, stable_rounds, first_seen = "", 0, False
    generating_since = None
    gen_raw = None
    gen_stable_since = None
    gen_stall_released = False

    stall_limit = STALL_ROUNDS_JSON if expect_json else STALL_ROUNDS_TEXT
    scan = True  # 首轮先扫一次页面，记录历史拒答基线

    # 只要还在生成，就允许超过 REPLY_TIMEOUT 继续等（最长额外 MAX_GENERATION_WAIT）
    while time.time() < deadline or generating_since is not None:
        page.wait_for_timeout(800)

        no_new_turn = turn_locator.count() <= before_count
        state = extract_structured_state(page, scan_refusal=scan)
        raw = state.get("raw", "")
        scan = no_new_turn or not raw
        generating = bool(state.get("isGenerating"))

        # 有些页面会在生成结束后残留 aria-busy / 加载动画，只靠 isGenerating 会永远等下去。
        # 如果正文已经稳定、没有可见停止按钮、也不是“...”占位，就按生成结束处理。
        reasons = state.get("genReasons") or []
        now = time.time()
        if raw:
            if raw != gen_raw:
                gen_raw = raw
                gen_stable_since = now
                gen_stall_released = False
        else:
            gen_raw = raw
            gen_stable_since = None
            gen_stall_released = False

        if (generating and raw and not state.get("stopVisible")
                and "占位提示" not in reasons
                and gen_stable_since is not None
                and now - gen_stable_since > GEN_STALL_SECONDS):
            if not gen_stall_released:
                print(f"[info] 正文已稳定 {int(now - gen_stable_since)}s 且没有可见停止按钮，"
                      "按生成结束处理（不再等待残留的思考状态）")
                gen_stall_released = True
            generating = False
            generating_since = None
        elif not generating:
            gen_stall_released = False

        # 记录/清除“生成中”状态，用于延长等待和防止误判
        if generating:
            if generating_since is None:
                generating_since = now
                reason_txt = "、".join(str(item) for item in reasons) or "未知"
                print(f"[info] 页面仍在思考/生成中（检测到：{reason_txt}），继续等待，不追加格式纠正...")
            elif now - generating_since > MAX_GENERATION_WAIT:
                print(f"[警告] 生成状态持续超过 {MAX_GENERATION_WAIT}s，先按当前内容返回")
                break
        else:
            generating_since = None

        # 0. 拒答/错误卡片：只认“本轮新出现”的那条，历史消息里的旧拒答不算（否则会误判并重复发问）
        refusal_count = state.get("refusalCount", 0)
        new_refusal_text = state.get("refusalText", "") if refusal_count > before_refusal_count else ""
        in_turn_refusal = bool(raw) and raw != before_raw and not state.get("jsonBody") and is_google_refusal(raw)
        if new_refusal_text or in_turn_refusal:
            snippet = new_refusal_text or _refusal_snippet(raw) or raw
            print(f"[警告] 检测到 Google AI 拒答（第 {refusal_count} 处）：{snippet[:60]}")
            return snippet

        if no_new_turn:
            limit = NO_TURN_TIMEOUT if no_turn_timeout is None else no_turn_timeout
            if time.time() - started_at > limit and not generating:
                composer = _read_input_state(page)
                raise TimeoutError(
                    f"发送后 {limit}s 内没有出现新的回复节点（输入框现有 {composer.get('length')} 字，"
                    f"消息可能没发出去或被页面拦截）"
                )
            continue

        if not raw:
            continue

        first_seen = True

        # 1. 结构化模式：信封完整且 JSON 解析通过，立即结束等待
        if expect_json and state.get("isComplete") and state.get("jsonBody"):
            return wrap_envelope(state["jsonBody"])

        # 2. 已有起始定界符但还没结束定界符：即使网页卡顿也继续等，绝不提前截断
        if expect_json and START_TAG in raw and END_TAG not in raw:
            last_raw = raw
            stable_rounds = 0
            continue

        # 3. 仍在思考/生成：正文看起来“卡住”也继续等，绝不提前按格式错误返回
        if generating:
            last_raw = raw
            stable_rounds = 0
            continue

        # 4. 兜底：确认已不在生成后，文本连续 stall_limit 轮不变才认为这一轮结束
        if raw == last_raw:
            stable_rounds += 1
            if stable_rounds >= stall_limit:
                if state.get("jsonBody"):
                    return wrap_envelope(state["jsonBody"])
                print(f"[警告] 回复 {stall_limit} 轮（约 {int(stall_limit * 0.8)}s）没有任何变化，按已结束处理")
                return raw
        else:
            last_raw = raw
            stable_rounds = 0

    if not first_seen:
        raise TimeoutError("等待 Google AI 回复超时")

    final_state = extract_structured_state(page)
    if final_state.get("jsonBody"):
        return wrap_envelope(final_state["jsonBody"])
    return final_state.get("raw", "")


def _send_once(page, text: str, timeout_s: int = REPLY_TIMEOUT, expect_json: bool = True,
               no_turn_timeout: float = None) -> str:
    """单次发送文本并等待回复"""
    input_el = _locate_input(page)
    input_el.click()
    page.wait_for_timeout(200)
    set_input_value(page, text, input_el=input_el)
    page.wait_for_timeout(400)

    before_count = page.locator(TURN_SELECTOR).count()
    before_state = extract_structured_state(page, scan_refusal=True)
    input_el.press("Enter")
    return _wait_for_reply(
        page, before_count, timeout_s=timeout_s, expect_json=expect_json,
        before_raw=before_state.get("raw", ""),
        before_refusal_count=before_state.get("refusalCount", 0),
        no_turn_timeout=no_turn_timeout,
    )


def _send_attachment_only(page, text: str, timeout_s: int = REPLY_TIMEOUT, expect_json: bool = True) -> str:
    """把完整提示词写入 .txt 附件，清空输入框后直接发送附件本身。

    注意：输入框里一个字都不要写。Google AI Mode 在“文字 + 附件”混发时会把整条消息
    当成搜索词，直接回“似乎无法针对此搜索生成回答。试试问点别的吧。”；
    只发附件时它才会把文件内容当作提示词正常作答。
    """
    if len(text) > MAX_UPLOAD_CHARS:
        raise AttachmentTransferError(f"内容 {len(text)} 字符超出附件模式上限 {MAX_UPLOAD_CHARS}")

    try:
        file_path = upload_text_as_file(page, text)
    except Exception as e:
        raise AttachmentTransferError(f"附件上传失败: {type(e).__name__}: {e}") from e

    print(f"[info] 已上传附件 {file_path}（{len(text)} 字符），输入框留空，直接发送附件")

    input_el = _locate_input(page)
    _clear_input(page)          # 清掉可能残留的文字，避免又变成“文字 + 附件”
    page.wait_for_timeout(300)

    before_count = page.locator(TURN_SELECTOR).count()
    before_state = extract_structured_state(page, scan_refusal=True)
    before_raw = before_state.get("raw", "")
    before_refusals = before_state.get("refusalCount", 0)

    clicked = _click_send_button(page, input_el)
    if not clicked:
        input_el.press("Enter")
    sent = _wait_turn_started(page, before_count, before_raw=before_raw, before_refusal_count=before_refusals)

    if not sent and clicked:
        # 按钮点过但页面没反应（附件还没挂载完）：改用回车再试一次
        input_el.press("Enter")
        sent = _wait_turn_started(page, before_count, before_raw=before_raw, before_refusal_count=before_refusals)

    if not sent:
        raise AttachmentTransferError("附件已上传，但空输入框无法触发发送（发送按钮不可用）")

    return _wait_for_reply(
        page, before_count, timeout_s=timeout_s, expect_json=expect_json,
        before_raw=before_raw, before_refusal_count=before_refusals,
    )


def _reply_quality(reply: str) -> int:
    """2=合法信封；1=有内容但不是信封；0=拒答/空"""
    if has_valid_envelope(reply):
        return 2
    if not (reply or "").strip() or is_google_refusal(reply):
        return 0
    return 1


def _page_is_generating(page) -> bool:
    """页面此刻是否还在思考/生成（三个点、停止按钮、进度条、流式属性）。"""
    try:
        return bool(extract_structured_state(page, scan_refusal=False).get("isGenerating"))
    except Exception:
        return False


def _wait_until_not_generating(page, timeout_s: float = MAX_GENERATION_WAIT) -> bool:
    """等到页面真正生成结束；返回 False 表示超时后仍在生成。

    除了看 isGenerating，还看正文是否稳定、是否有可见停止按钮：页面残留的思考标记
    不应让这里无限等待，否则会一直不做格式纠正。
    """
    state = extract_structured_state(page, scan_refusal=False)
    if not state.get("isGenerating"):
        return True
    print("[info] 页面还在思考/生成中，先等它输出完，不会误判成格式错误去追问...")
    deadline = time.time() + timeout_s
    last_raw = None
    stable_since = None
    while time.time() < deadline:
        try:
            page.wait_for_timeout(800)
        except Exception:
            return False
        state = extract_structured_state(page, scan_refusal=False)
        if not state.get("isGenerating"):
            print("[info] 思考/生成已结束，继续校验回复格式")
            return True
        raw = state.get("raw", "")
        reasons = state.get("genReasons") or []
        now = time.time()
        if raw:
            if raw != last_raw:
                last_raw = raw
                stable_since = now
            elif (stable_since is not None and "占位提示" not in reasons
                    and not state.get("stopVisible")
                    and now - stable_since > GEN_STALL_SECONDS):
                print("[info] 正文已稳定且没有可见停止按钮，按生成结束处理")
                return True
        else:
            last_raw = raw
            stable_since = None
    print(f"[警告] 等待 {timeout_s}s 后页面仍在生成中")
    return False


def _ensure_envelope(page, reply: str, timeout_s: int = REPLY_TIMEOUT) -> str:
    """没有合法信封（拒答 / 只回了搜索卡片 / 格式错）时，连续重发直到拿到信封或用尽次数。

    每轮按上一轮失败的类型挑提示词：拒答或空回复 -> 让它别搜索、直接作答；格式错 -> 补格式。
    在页面仍在思考/生成时绝不发送纠正提示词，等生成结束后再重新读取完整回复。
    """
    best = reply
    if not has_valid_envelope(best) and _page_is_generating(page):
        if not _wait_until_not_generating(page):
            # 仍在输出：宁可不追加提示词，也不要把“思考中”当成格式错误
            return best
        latest = extract_structured_state(page)
        if latest.get("jsonBody"):
            return wrap_envelope(latest["jsonBody"])
        if latest.get("raw"):
            best = latest["raw"]

    if has_valid_envelope(best):
        return best

    for attempt in range(1, ENVELOPE_RETRY_TIMES + 1):
        refused = is_google_refusal(best) or not (best or "").strip()
        prompt = REFUSAL_RETRY_PROMPT if refused else ENVELOPE_REPAIR_PROMPT
        reason = "Google AI 拒答/无有效内容" if refused else "缺少结构化信封"
        print(f"[警告] {reason}，重发第 {attempt}/{ENVELOPE_RETRY_TIMES} 次...")
        try:
            candidate = _send_once(
                page, prompt, timeout_s=min(timeout_s, REPAIR_TIMEOUT), expect_json=True
            )
        except Exception as e:
            print(f"[警告] 重发请求失败: {type(e).__name__}: {e}")
            break

        if has_valid_envelope(candidate):
            print("[info] 重发成功，已拿到结构化信封")
            return candidate
        if _reply_quality(candidate) >= _reply_quality(best):
            best = candidate

    print(f"[警告] 连续 {ENVELOPE_RETRY_TIMES} 次重发仍未拿到合法信封，按纯文本透传（首 80 字：{best.strip()[:80]!r}）")
    return best


def send_message(page, text: str, timeout_s: int = REPLY_TIMEOUT, expect_json: bool = True,
                 no_turn_timeout: float = None) -> str:
    """短文本直接发送；超长文本只发附件（输入框留空）。

    附件模式失败就直接抛错，不做分段重传；拒答/空回复会由 _ensure_envelope 连续重发，
    直到模型真正给出结构化回复或次数用尽。
    """
    if len(text) <= MAX_INLINE_CHARS:
        reply = _send_once(page, text, timeout_s=timeout_s, expect_json=expect_json,
                           no_turn_timeout=no_turn_timeout)
        return _ensure_envelope(page, reply, timeout_s=timeout_s) if expect_json else reply

    reply = _send_attachment_only(page, text, timeout_s=timeout_s, expect_json=expect_json)
    if not expect_json:
        return reply

    reply = _ensure_envelope(page, reply, timeout_s=timeout_s)
    if has_valid_envelope(reply) or _reply_quality(reply) >= 1:
        return reply

    raise AttachmentRejectedError(
        f"Google AI 连续 {ENVELOPE_RETRY_TIMES} 次未给出有效回复: {str(reply).strip()[:120]}"
    )


# ================= 浏览器启动与会话管理 =================
def configure(persistent: bool = None, fresh: bool = None, headless: bool = None) -> dict:
    """运行期配置（供 CLI 参数调用）：持久化登录 / 全新会话 / 无头模式"""
    global PERSISTENT_PROFILE, FRESH_SESSION, HEADLESS
    if persistent is not None:
        PERSISTENT_PROFILE = bool(persistent)
    if fresh is not None:
        FRESH_SESSION = bool(fresh)
    if headless is not None:
        HEADLESS = bool(headless)
    return {
        "persistent": PERSISTENT_PROFILE,
        "fresh": FRESH_SESSION,
        "headless": HEADLESS,
    }


def _resolve_profile_dir(fresh: bool = None, persistent: bool = None):
    """决定用哪个浏览器配置目录，返回 (路径, 是否退出时删除, 模式说明)"""
    fresh = FRESH_SESSION if fresh is None else fresh
    persistent = PERSISTENT_PROFILE if persistent is None else persistent

    if fresh:
        # --new：全新会话，不碰任何已有登录态/历史（目录当场创建，保证每次都是新的）
        os.makedirs(PROFILE_ROOT, exist_ok=True)
        stamp = time.strftime("%Y%m%d_%H%M%S")
        for suffix in range(1, 1000):
            path = os.path.join(PROFILE_ROOT, f"session_{stamp}_{suffix:03d}")
            try:
                os.makedirs(path, exist_ok=False)
                break
            except FileExistsError:
                continue
        else:
            raise RuntimeError("无法创建全新的浏览器 profile 目录")
        # --new 且关闭持久化时，这个全新 profile 也是临时的
        return path, not persistent, "全新会话（--new，需要重新登录）"

    if persistent:
        os.makedirs(PROFILE_DIR, exist_ok=True)
        return PROFILE_DIR, False, "持久化登录（复用已有登录态）"

    path = tempfile.mkdtemp(prefix="dsh_google_ai_")
    return path, True, "临时 profile（关闭持久化，退出即删除）"


_TEMP_PROFILES = []


def _cleanup_temp_profiles():
    for path in _TEMP_PROFILES:
        try:
            shutil.rmtree(path, ignore_errors=True)
        except Exception:
            pass


atexit.register(_cleanup_temp_profiles)


def wait_for_page_ready(page, timeout: float = 120.0) -> bool:
    """页面输入框是否已经可用；全新 profile 可能停在登录页，需要人工登录"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            visible = page.locator(f"{INPUT_SELECTOR} >> visible=true")
            if visible.count() > 0:
                return True
        except Exception:
            pass
        page.wait_for_timeout(1000)
    return False


def launch_browser(fresh: bool = None, persistent: bool = None):
    """启动浏览器并返回当前页面

    fresh=True       -> 全新 profile（等价 --new）
    persistent=False -> 临时 profile，退出即删除（等价 --no-persistent）
    """
    user_data_dir, should_cleanup, mode = _resolve_profile_dir(fresh=fresh, persistent=persistent)
    if should_cleanup:
        _TEMP_PROFILES.append(user_data_dir)

    print(f"[browser] 配置目录：{user_data_dir}")
    print(f"[browser] 会话模式：{mode}")

    playwright = sync_playwright().start()
    context = playwright.chromium.launch_persistent_context(
        user_data_dir=user_data_dir,
        headless=HEADLESS,
        channel="chrome",
        no_viewport=True,
        args=["--disable-blink-features=AutomationControlled"]
    )
    page = context.pages[0] if context.pages else context.new_page()
    try:
        page.goto(GOOGLE_AI_URL, wait_until="domcontentloaded", timeout=60000)
    except Exception as e:
        print(f"[browser] 打开页面失败：{type(e).__name__}: {e}")
    page.wait_for_timeout(2000)

    _dismiss_consent(page)
    _report_page_state(page)

    # 注意：这里绝不要因为“看不到输入框”就抛异常，否则 worker 会直接死掉；
    # 交给 worker 的 wait_for_page_ready 去等用户登录。
    if not wait_for_page_ready(page, timeout=10):
        print("[browser] ⚠ 暂时没看到输入框：如果停在登录/同意页，请先在浏览器里完成登录，程序会继续等")
    else:
        print(f"[browser] 输入框已就绪（{GOOGLE_AI_URL}）")
    return page


def _report_page_state(page):
    """打印当前 URL 和标题，方便判断卡在登录页还是别的页面"""
    try:
        url = page.url
        title = page.title()
    except Exception:
        return
    print(f"[browser] 当前页面：{url}")
    if "accounts.google.com" in (url or "") or "signin" in (url or "").lower():
        print("[browser] ⚠ 看起来停在 Google 登录页：请在弹出的浏览器里完成登录")
    elif "consent" in (url or "").lower():
        print("[browser] ⚠ 看起来停在同意/隐私页：请在弹出的浏览器里点同意")
    if title:
        print(f"[browser] 页面标题：{title[:60]}")
    try:
        snippet = page.evaluate(
            "() => (document.body ? (document.body.innerText || '') : '').replace(/\\s+/g, ' ').trim().slice(0, 200)"
        )
        if snippet:
            print(f"[browser] 页面文本片段：{snippet}")
    except Exception:
        pass


def _dismiss_consent(page):
    """尽力关掉 cookie / 隐私同意弹窗（不同地区文案不同）"""
    candidates = (
        'button:has-text("全部接受")',
        'button:has-text("接受全部")',
        'button:has-text("Accept all")',
        'button:has-text("I agree")',
        'button:has-text("同意")',
        'button:has-text("Reject all")',
        'button:has-text("全部拒绝")',
    )
    for selector in candidates:
        try:
            btn = page.locator(selector).first
            if btn.count() and btn.is_visible():
                btn.click(timeout=2000)
                page.wait_for_timeout(800)
                print(f"[browser] 已处理同意弹窗：{selector}")
                return
        except Exception:
            continue


def reset_chat_session(page):
    """重置网页会话"""
    try:
        page.goto(GOOGLE_AI_URL, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_selector(INPUT_SELECTOR, state="visible", timeout=20000)
        page.wait_for_timeout(1000)
    except Exception as e:
        print(f"[警告] 重置 Google AI 会话异常: {e}")
