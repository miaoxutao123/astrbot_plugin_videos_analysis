"""
回答守卫：模型输出到达用户之前的校验，以及外部文本进入提示词之前的隔离。不依赖网络、模型和本包其他模块。

同一份文件也复制在 AstrBot 插件的 services/answer_guard.py（测试会检查两份一致），改动时两边一起改。

1. normalize_citations：把 【V9 99:00】、全角冒号、[V1 01:00, V2 03:00]、[V1 01:00-02:00] 等写法统一成 [V1 01:00] / [V1 01:00-02:00]
2. validate_answer：
   - 引用的视频编号必须存在，时间（范围的两端）不能超过视频时长
   - 带时间的引用必须“落地”：距该视频某个提炼出的知识点 ≤60 秒，或落在实际读过的转写窗口里
   - ✅ ❌ ⚠️（及 ✔ ☑ ✓ ✖ ✗ ✘ 等）只有在这一行真的在讲某条已核查的说法时才保留：
     同一视频、时间相近（不带时间的引用不放宽），且这段文字的关键词大部分出自那条说法；核查结论也要和标记一致
3. fence：外部文本里伪造的数据标签（含零宽字符、全角尖括号、HTML 实体、大小写变体）一律失效
"""

import html
import re

# ── 时间与分词（与 text.py 一致的最小实现，保持本文件独立） ─────────────


def fmt_t(t) -> str:
    t = int(float(t))
    return f"{t // 3600}:{t % 3600 // 60:02d}:{t % 60:02d}" if t >= 3600 else f"{t // 60:02d}:{t % 60:02d}"


def parse_t(s) -> float | None:
    m = re.fullmatch(r"\s*(\d+)[:：](\d{1,2})(?:[:：](\d{1,2}))?\s*", str(s or ""))
    if not m:
        return None
    a, b, c = m.groups()
    return float(int(a) * 3600 + int(b) * 60 + int(c)) if c else float(int(a) * 60 + int(b))


_WORD = re.compile(r"[a-zA-Z][a-zA-Z0-9+#.\-]*|\d+(?:\.\d+)?")
_CJK = re.compile(r"[一-鿿]+")
_STOP = set("的了是在我你他她它们这那和与及或就也都很还吗呢吧啊呀什么怎么如何为什么哪些一个一下可以能够视频请帮总结讲说")


def terms(text: str) -> set[str]:
    text = (text or "").lower()
    out = {w for w in _WORD.findall(text) if len(w) > 1}
    for run in _CJK.findall(text):
        run = "".join(ch for ch in run if ch not in _STOP) if len(run) > 2 else run
        out.update(run[i:i + 2] for i in range(len(run) - 1))
        if len(run) == 1:
            out.add(run)
    return out


# ── 1. 引用归一化 ────────────────────────────────────────

_TS = r"\d{1,2}[:：]\d{2}(?:[:：]\d{2})?"
_BRACKET = re.compile(r"[\[【［〔]\s*([Vv]\s*\d+[^\[\]【】［］〔〕\n]{0,120}?)\s*[\]】］〕]")
_TOKEN = re.compile(rf"[Vv]\s*(\d+)|({_TS})(?:\s*[-~～–—至到]\s*({_TS}))?")
CITE = re.compile(rf"\[V(\d+)(?: ({_TS})(?:-({_TS}))?)?\]")
INVALID = "[未核实的引用]"


def normalize_citations(body: str) -> str:
    def one(m):
        out, cur, used = [], None, False
        for tok in _TOKEN.finditer(m.group(1)):
            if tok.group(1):
                if cur is not None and not used:
                    out.append(f"[V{cur}]")
                cur, used = int(tok.group(1)), False
            elif cur is not None:
                t1 = fmt_t(parse_t(tok.group(2)))
                t2 = f"-{fmt_t(parse_t(tok.group(3)))}" if tok.group(3) else ""
                out.append(f"[V{cur} {t1}{t2}]")
                used = True
        if cur is not None and not used:
            out.append(f"[V{cur}]")
        return "".join(out) or m.group(0)

    return _BRACKET.sub(one, body or "")


# ── 2. 校验 ──────────────────────────────────────────────

# 标记 → 核查结论
MARK_KIND = {"✅": "supported", "✔": "supported", "☑": "supported", "✓": "supported", "🆗": "supported",
             "❌": "contradicted", "✖": "contradicted", "✗": "contradicted", "✘": "contradicted", "❎": "contradicted",
             "⚠": "partly"}
MARKS = re.compile(r"(✅|✔|☑|✓|🆗|❌|✖|✗|✘|❎|⚠)️?(?![️\s]*(分歧|注意))")
ANCHOR_SECONDS = 60
NEAR_SECONDS = 60
MIN_CONTENT = 0.5


def _content(text: str) -> str:
    text = CITE.sub(" ", text.replace(INVALID, " "))
    text = MARKS.sub(" ", text)
    return re.sub(r"^[\s•·\-*\d.、)）:：]+", "", text).strip()


def _backed(text: str, claim: str) -> bool:
    """这段文字的关键词大部分出自这条说法（防止“氧气来自叶绿素分解”借用“氧气来自水的光解”的 ✅）。"""
    t = terms(text)
    return bool(t) and len(t & terms(claim)) / len(t) >= MIN_CONTENT


def validate_answer(body: str, sources: list[dict], claims: list[dict], anchors: dict | None = None) -> tuple[str, dict]:
    """
    sources: [{"v", "duration"}]；claims: [{"v", "t", "claim", "verify": {"verdict"}}]
    anchors: {v: [(start, end), ...]} 实际读过的转写窗口（秒）。返回 (校验后的正文, 统计)。
    """
    by_v = {x["v"]: x for x in sources}
    anchors = anchors or {}
    st = {"citations": 0, "invalid_citations": 0, "unanchored_citations": 0, "marks": 0, "stripped_marks": 0}

    def anchored(v, t1, t2) -> bool:
        lo, hi = (t1, t2) if t2 is not None else (t1, t1)
        for c in claims:
            if c.get("v") == v and c.get("t") is not None and c["t"] - NEAR_SECONDS <= hi and lo <= c["t"] + NEAR_SECONDS:
                return True
        return any(a <= hi and lo <= b for a, b in anchors.get(v) or [])

    out = []
    for line in normalize_citations(body).splitlines():
        cites = []  # (v, t1, t2, 前面那段文字)
        pos = 0
        pieces = []

        for m in CITE.finditer(line):
            st["citations"] += 1
            pieces.append(line[pos:m.start()])
            pos = m.end()
            v = int(m.group(1))
            t1 = parse_t(m.group(2)) if m.group(2) else None
            t2 = parse_t(m.group(3)) if m.group(3) else None
            src = by_v.get(v)
            dur = (src or {}).get("duration") or 0
            ok = src is not None and not any(t is not None and dur and t > dur + 5 for t in (t1, t2))
            if ok and t1 is not None and not anchored(v, t1, t2):
                ok = False
                st["unanchored_citations"] += 1
            if not ok:
                st["invalid_citations"] += 1
                pieces.append(INVALID)
                continue
            text = _content(line[:m.start()].rsplit("]", 1)[-1]) or (cites[-1][3] if cites else _content(line[:m.start()]))
            cites.append((v, t1, t2, text))
            pieces.append(m.group(0))
        pieces.append(line[pos:])
        line = "".join(pieces)

        if MARKS.search(line):
            allowed = set()
            for v, t1, t2, text in cites:
                for c in claims:
                    vv = c.get("verify") or {}
                    if c.get("v") != v or vv.get("verdict") in (None, "unverified"):
                        continue
                    if t1 is not None:
                        lo, hi = (t1, t2) if t2 is not None else (t1, t1)
                        if c.get("t") is None or not (c["t"] - 30 <= hi and lo <= c["t"] + 30):
                            continue
                    if _backed(text or _content(line), c.get("claim", "")):
                        allowed.add(vv["verdict"])
            stripped = False

            def mark(m):
                nonlocal stripped
                st["marks"] += 1
                if MARK_KIND[m.group(1)] in allowed:
                    return m.group(0)
                st["stripped_marks"] += 1
                stripped = True
                return ""

            line = MARKS.sub(mark, line)
            if stripped:
                line = re.sub(r"[ \t]+$", "", line) + "（未核实）"
        out.append(line)
    return "\n".join(out), st


def excerpt_anchors(excerpt: str, window: float = 60) -> list[tuple[float, float]]:
    """retrieve() 的输出每个窗口以 [mm:ss] 开头：据此得到实际读过的时间段。"""
    starts = [parse_t(m) for m in re.findall(rf"^\[({_TS})\]", excerpt or "", re.M)]
    return [(s, s + window + 30) for s in starts if s is not None]


# ── 3. 外部文本隔离 ──────────────────────────────────────

DATA_TAGS = ("search_results", "description", "transcript", "comments", "video_data", "web_results")
_ZW = re.compile("[​-‏‪-‮⁠-⁤⁦-⁩﻿­᠎͏]")
_ANGLE = str.maketrans({"＜": "<", "＞": ">", "﹤": "<", "﹥": ">", "〈": "<", "〉": ">", "‹": "<", "›": ">",
                        "⟨": "<", "⟩": ">", "˂": "<", "˃": ">", "／": "/", "⁄": "/", "∕": "/"})
_FULLWIDTH = {c: c - 0xFEE0 for c in range(0xFF21, 0xFF5B)}  # 全角字母 → 半角
_FULLWIDTH[0xFF3F] = ord("_")
_TAG = re.compile(r"<\s*/?\s*(" + "|".join(DATA_TAGS) + r")\b", re.I)


def fence(text) -> str:
    """把外部文本里能“闭合/伪造”数据标签的写法全部失效：先去零宽字符、还原 HTML 实体与全角字符，再替换尖括号。"""
    t = _ZW.sub("", str(text or ""))
    for _ in range(3):  # &amp;lt; 之类的多重转义
        u = html.unescape(t)
        if u == t:
            break
        t = u
    t = t.translate(_ANGLE).translate(_FULLWIDTH)
    return _TAG.sub(lambda m: "‹" + m.group(0)[1:], t)


# ── 评审前去掉能暴露组别的格式 ────────────────────────────

_EMOJI = re.compile("[\U0001F000-\U0001FAFF☀-➿⬀-⯿️‍]")


def blind(answer: str) -> str:
    """评审只看内容：去掉引用、验证标记、emoji 和各组特有的固定栏目，避免评审猜出是哪一组。"""
    t = CITE.sub("", normalize_citations(answer or ""))
    t = t.replace(INVALID, "").replace("（未核实）", "")
    t = MARKS.sub("", t)
    t = _EMOJI.sub("", t)
    t = re.sub(r"(?m)^\s*(分歧与注意|分歧与提醒|注意事项|结论|总结)\s*[:：]?\s*", "", t)
    t = re.sub(r"[（(]?评论区曾质疑[，,]?\s*网页资料支持[）)]?|网页核查[^\n，。]*|网上资料(支持|矛盾)", "", t)
    t = re.sub(r"[ \t]+", " ", t)
    return re.sub(r"\n{2,}", "\n", t).strip()
