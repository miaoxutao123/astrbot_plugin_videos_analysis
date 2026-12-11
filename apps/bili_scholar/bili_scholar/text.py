"""纯文本工具：时间格式、中文分词打分、JSON 抠取、转写窗口与相关片段检索。不依赖网络和模型。"""

import json
import re

MAX_SEG_CHARS = 40000
WINDOW_SECONDS = 60

def fmt_t(t) -> str:
    if t is None:
        return ""
    t = int(float(t))
    return f"{t // 3600}:{t % 3600 // 60:02d}:{t % 60:02d}" if t >= 3600 else f"{t // 60:02d}:{t % 60:02d}"


def parse_t(s) -> float | None:
    """'03:12' / '1:02:03' / 192 → 秒；无法解析返回 None。"""
    if s is None or s == "":
        return None
    if isinstance(s, (int, float)):
        return float(s)
    m = re.search(r"(\d+):(\d{1,2})(?::(\d{1,2}))?", str(s))
    if not m:
        return float(s) if re.fullmatch(r"\d+(\.\d+)?", str(s).strip()) else None
    a, b, c = m.groups()
    return float(int(a) * 3600 + int(b) * 60 + int(c)) if c else float(int(a) * 60 + int(b))


_WORD = re.compile(r"[a-zA-Z][a-zA-Z0-9+#.\-]*|\d+(?:\.\d+)?")
_CJK = re.compile(r"[一-鿿]+")
_STOP = set("的了是在我你他她它们这那和与及或就也都很还吗呢吧啊呀什么怎么如何为什么哪些一个一下可以能够视频请帮总结讲说")


def terms(text: str) -> set[str]:
    """中文按二字词、英文按单词；去掉常见虚词。用于标题打分和转写检索。"""
    text = (text or "").lower()
    out = {w for w in _WORD.findall(text) if len(w) > 1}
    for run in _CJK.findall(text):
        run = "".join(ch for ch in run if ch not in _STOP) if len(run) > 2 else run
        out.update(run[i:i + 2] for i in range(len(run) - 1))
        if len(run) == 1:
            out.add(run)
    return out


def overlap(text: str, q: set[str]) -> float:
    if not q:
        return 0.0
    return len(terms(text) & q) / len(q)


def similar(a: str, b: str) -> float:
    ta, tb = terms(a), terms(b)
    return len(ta & tb) / max(1, len(ta | tb))


def parse_json(text: str, default):
    """从模型输出里抠出 JSON（容忍 ```json 代码块、前后废话）。"""
    text = (text or "").strip()
    text = re.sub(r"^```(?:json)?|```$", "", text, flags=re.M).strip()
    for pat in (r"\{.*\}", r"\[.*\]") if isinstance(default, dict) else (r"\[.*\]", r"\{.*\}"):
        m = re.search(pat, text, re.S)
        if not m:
            continue
        try:
            val = json.loads(m.group(0))
        except ValueError:
            continue
        if isinstance(val, type(default)):
            return val
        if isinstance(default, list) and isinstance(val, dict):  # {"items": [...]}
            inner = next((v for v in val.values() if isinstance(v, list)), None)
            if inner is not None:
                return inner
    return default


def video_url(bvid: str, t: float | None = None) -> str:
    return f"https://www.bilibili.com/video/{bvid}" + (f"?t={int(t)}" if t else "")


def compact_segments(segs: list[dict]) -> list[list]:
    """[{start,end,text}] → [[start, end, text]]，总字数封顶，节省磁盘和 token。"""
    out, total = [], 0
    for s in segs or []:
        text = (s.get("text") or "").strip()
        if not text:
            continue
        total += len(text)
        if total > MAX_SEG_CHARS:
            break
        out.append([round(float(s.get("start", 0)), 1), round(float(s.get("end", 0)), 1), text])
    return out


def windows(entry: dict, size: float = WINDOW_SECONDS) -> list[dict]:
    """把转写合并成 ~60 秒一段的窗口；没有时间轴时按 300 字切块（t=None）。"""
    segs = entry.get("segments") or []
    timed = len(segs) >= 2 and any(s[1] > 0 for s in segs)
    out = []
    if timed:
        cur, start = [], None
        for st, en, text in segs:
            start = st if start is None else start
            cur.append(text)
            if en - start >= size:
                out.append({"t": start, "text": "".join(cur)})
                cur, start = [], None
        if cur:
            out.append({"t": start, "text": "".join(cur)})
    else:
        text = "".join(s[2] for s in segs)
        out = [{"t": None, "text": text[i:i + 300]} for i in range(0, len(text), 300)]
    return out


def retrieve(entry: dict, query: str, budget: int = 3000) -> str:
    """挑出与问题最相关的几个窗口（按时间顺序拼回），再加上首段（交代背景）。"""
    wins = windows(entry)
    if not wins:
        return ""
    q = terms(query)
    total = sum(len(w["text"]) for w in wins)
    if total <= budget:
        picked = list(range(len(wins)))
    else:
        scored = sorted(range(len(wins)), key=lambda i: -(overlap(wins[i]["text"], q) + (0.05 if i == 0 else 0)))
        picked, used = [], 0
        for i in scored:
            if used + len(wins[i]["text"]) > budget and picked:
                continue
            picked.append(i)
            used += len(wins[i]["text"])
            if used >= budget:
                break
        picked.sort()
    lines = []
    for i in picked:
        w = wins[i]
        text = w["text"] if len(w["text"]) <= budget else w["text"][:budget] + "…"
        lines.append(f"[{fmt_t(w['t'])}] {text}" if w["t"] is not None else text)
    return "\n".join(lines)
