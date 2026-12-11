"""不依赖模型的确定性指标：引用有效性、引用密度、来源字幕覆盖率、验证分布、耗时与成本。"""

import math
import random
import re

from ..guard import blind

CITE = re.compile(r"\[V(\d+)(?:\s+(\d{1,2}:\d{2}(?::\d{2})?))?[^\]]*\]")


def _sec(t: str) -> int:
    parts = [int(x) for x in t.split(":")]
    return parts[0] * 3600 + parts[1] * 60 + parts[2] if len(parts) == 3 else parts[0] * 60 + parts[1]


def citations(answer: str) -> list[tuple[int, int | None]]:
    return [(int(v), _sec(t) if t else None) for v, t in CITE.findall(answer or "")]


def citation_validity(answer: str, sources: list[dict]) -> dict:
    """引用的视频编号必须存在、时间戳不能超过视频时长（+5 秒容差）。"""
    by_v = {s["v"]: s for s in sources}
    cites = citations(answer)
    if not cites:
        return {"citations": 0, "valid_rate": None, "timestamped": 0}
    valid = 0
    for v, t in cites:
        s = by_v.get(v)
        if s and (t is None or not s.get("duration") or t <= s["duration"] + 5):
            valid += 1
    return {"citations": len(cites), "valid_rate": valid / len(cites), "timestamped": sum(1 for _, t in cites if t is not None)}


def normalize_answer(answer: str) -> str:
    """评审前的盲化：去掉引用、验证标记、emoji 和各组特有的栏目（见 guard.blind）。"""
    return blind(answer)


def uncited_share(answer: str) -> float | None:
    """正文里没有任何 [Vn] 引用的实质句子占比（“分歧与注意”等标题行、短句不计）。"""
    sents = [x.strip() for x in re.split(r"[\n。；！？]", answer or "")]
    sents = [x for x in sents if len(CITE.sub("", x).strip(" -•·*✅⚠️❌❔：:")) >= 12]
    if not sents:
        return None
    return sum(1 for x in sents if not CITE.search(x)) / len(sents)


def bullet_count(answer: str) -> int:
    return sum(1 for line in (answer or "").splitlines() if re.match(r"\s*([•\-*·]|\d+[.、)]|[✅⚠️❌❔])", line))


def model_family(name: str) -> str:
    n = (name or "").lower()
    for fam in ("claude", "gpt", "deepseek", "qwen", "glm", "gemini", "llama", "mistral", "kimi", "moonshot", "doubao"):
        if fam in n:
            return fam
    return n.split(":")[0] if n else ""


def deterministic(result: dict) -> dict:
    answer = result.get("answer") or ""
    sources = result.get("sources") or []
    claims = result.get("claims") or []
    tr = result.get("trace") or {}
    cv = citation_validity(answer, sources)
    verdicts = [c["verify"]["verdict"] for c in claims if c.get("verify")]
    bullets = bullet_count(answer)
    return {
        "answered": bool(answer.strip()) and result.get("status") == "done",
        "answer_chars": len(answer),
        "n_sources": len(sources),
        "transcript_coverage": (sum(1 for s in sources if s.get("has_transcript")) / len(sources)) if sources else None,
        "citations": cv["citations"],
        "citation_valid_rate": cv["valid_rate"],
        "citation_density": (cv["citations"] / bullets) if bullets else None,
        "uncited_share": uncited_share(answer) if result.get("sources") else None,
        "invalid_citations_fixed": tr.get("invalid_citations", 0),
        "unanchored_citations": tr.get("unanchored_citations", 0),
        # 主指标：成文模型写出的引用里有多少被校验拦下（校验后的有效率天然接近 100%，只作参考）
        "blocked_citation_rate": (tr.get("invalid_citations", 0) / tr["citations"]) if tr.get("citations") else None,
        "blocked_mark_rate": (tr.get("stripped_marks", 0) / tr["marks"]) if tr.get("marks") else None,
        "stripped_marks": tr.get("stripped_marks", 0),
        "search_failed": tr.get("search_failed", 0),
        "llm_failures": tr.get("llm_failures", 0),
        "served_models": tr.get("models") or {},
        "verified": len(verdicts),
        "verdicts": {k: verdicts.count(k) for k in ("supported", "partly", "contradicted", "unverified")},
        "disputed_claims": sum(1 for c in claims if c.get("disputed")),
        "seconds": tr.get("seconds"),
        "llm_calls": tr.get("llm_calls"),
        "input_tokens": tr.get("input_tokens"),
        "output_tokens": tr.get("output_tokens"),
        "search_calls": tr.get("search_calls"),
    }


# ── 汇总统计 ─────────────────────────────────────────────


def mean(xs):
    xs = [x for x in xs if x is not None]
    return sum(xs) / len(xs) if xs else None


def pct(xs, q):
    xs = sorted(x for x in xs if x is not None)
    if not xs:
        return None
    k = (len(xs) - 1) * q
    lo, hi = math.floor(k), math.ceil(k)
    return xs[lo] + (xs[hi] - xs[lo]) * (k - lo)


def paired_bootstrap(a: list, b: list, iters: int = 2000, seed: int = 0) -> dict:
    """同一批问题上 a - b 的均值差及 95% 置信区间（配对 bootstrap）。区间不含 0 才算显著。"""
    pairs = [(x, y) for x, y in zip(a, b) if x is not None and y is not None]
    if len(pairs) < 2:
        return {"n": len(pairs), "diff": None, "ci95": None}
    rng = random.Random(seed)
    diffs = [x - y for x, y in pairs]
    boots = sorted(sum(rng.choice(diffs) for _ in diffs) / len(diffs) for _ in range(iters))
    return {"n": len(pairs), "diff": sum(diffs) / len(diffs), "ci95": (boots[int(0.025 * iters)], boots[int(0.975 * iters) - 1])}
