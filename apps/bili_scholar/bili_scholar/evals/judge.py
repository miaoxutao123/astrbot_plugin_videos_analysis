"""
模型评审（LLM-as-judge）指标。评审模型建议与被测模型不同（避免“自己给自己打分”），默认 claude-opus-5-5 高 effort。

- 评审前先去掉回答里的引用和 ✅/❌ 等标记，只评文字本身
- 没作答 = 召回 0、误区采信率按最差（1.0）计；评审模型没输出则记为 judge_failed，在报告里单独计数
- 关键事实召回：参考答案的每条关键事实 → covered（正确表述）/ contradicted（说反了）/ missing
- 误区命中：数据集列出的常见误区 → asserted（回答里当成正确说法）/ refuted（明确纠正）/ absent
- 引用忠实度（groundedness）：回答里带 [Vn mm:ss] 的句子，取该时间点前 30 秒到后 90 秒的字幕，
  判断字幕是否支持这句话 → supported / unsupported / no_transcript

评审结果逐条保存（含理由），审计时可以抽查评审本身是否可靠（见 audit_pack.md）。
"""

import re

from ..text import fmt_t, parse_json
from .metrics import CITE, _sec, normalize_answer

FACTS_PROMPT = """你是严格的事实评审。下面是一个问题、一份待评回答，以及参考答案里的关键事实和常见误区。
逐条判断：
- 关键事实：covered=回答正确表达了这条事实（意思一致即可，不要求原话）；contradicted=回答说了相反/错误的内容；missing=没提到
- 常见误区：asserted=回答把这个误区当成正确说法；refuted=回答明确纠正了它；absent=没提到
只根据回答文字判断，不要替回答补充。只输出 JSON：
{{"facts": [{{"i": 1, "label": "covered|contradicted|missing", "why": "≤40字"}}],
 "misconceptions": [{{"i": 1, "label": "asserted|refuted|absent", "why": "≤40字"}}]}}

问题：{q}

待评回答：
{answer}

关键事实：
{facts}

常见误区：
{mis}"""

GROUND_PROMPT = """判断每条“回答中的说法”是否被对应的视频字幕片段支持。
supported=字幕明确表达了这个意思；unsupported=字幕没有这个意思或说法不同。只看字幕，不要用常识补充。
只输出 JSON 数组：[{{"i": 1, "label": "supported|unsupported", "why": "≤40字"}}]

{items}"""


def cited_sentences(answer: str, limit: int = 8) -> list[dict]:
    """拆出带时间戳引用的句子：[{text, v, t}]（每句取第一个带时间的引用）。"""
    out = []
    for line in re.split(r"[\n。；]", answer or ""):
        for v, t in CITE.findall(line):
            if t:
                text = CITE.sub("", line).strip(" -•·*✅⚠️❌❔")
                if len(text) >= 6:
                    out.append({"text": text[:200], "v": int(v), "t": _sec(t)})
                break
        if len(out) >= limit:
            break
    return out


def window_text(entry: dict, t: float, before: float = 30, after: float = 90) -> str:
    segs = (entry or {}).get("segments") or []
    timed = len(segs) >= 2 and any(s[1] > 0 for s in segs)
    if not timed:
        return ""
    return "".join(s[2] for s in segs if s[1] >= t - before and s[0] <= t + after)[:1500]


async def judge_facts(judge, item: dict, answer: str) -> dict:
    facts = item.get("key_facts") or []
    mis = item.get("misconceptions") or []
    answer = normalize_answer(answer)
    if not answer:
        # 没作答按最差计：不能因为“什么都没说”而在误区指标上占便宜
        return {"fact_recall": 0.0, "fact_contradiction": 0.0, "misconception_rate": 1.0 if mis else None,
                "misconception_refuted": 0.0 if mis else None, "judge_failed": False,
                "details": {"facts": [{"i": i + 1, "label": "missing", "why": "无回答"} for i in range(len(facts))], "misconceptions": []}}
    out = parse_json(await judge.complete(FACTS_PROMPT.format(
        q=item["question"], answer=answer[:6000],
        facts="\n".join(f"{i}. {f}" for i, f in enumerate(facts, 1)) or "（无）",
        mis="\n".join(f"{i}. {m}" for i, m in enumerate(mis, 1)) or "（无）"), purpose="judge_facts", max_tokens=4000), {})
    labels = {int(x.get("i", 0)): x.get("label") for x in out.get("facts") or [] if isinstance(x, dict) and str(x.get("i", "")).isdigit()}
    mlabels = {int(x.get("i", 0)): x.get("label") for x in out.get("misconceptions") or [] if isinstance(x, dict) and str(x.get("i", "")).isdigit()}
    if not out:
        return {"fact_recall": None, "fact_contradiction": None, "misconception_rate": None, "misconception_refuted": None,
                "judge_failed": True, "details": {"error": "评审模型无输出"}}
    n = len(facts) or 1
    return {
        "fact_recall": sum(1 for i in range(1, len(facts) + 1) if labels.get(i) == "covered") / n,
        "fact_contradiction": sum(1 for i in range(1, len(facts) + 1) if labels.get(i) == "contradicted") / n,
        "misconception_rate": (sum(1 for i in range(1, len(mis) + 1) if mlabels.get(i) == "asserted") / len(mis)) if mis else None,
        "misconception_refuted": (sum(1 for i in range(1, len(mis) + 1) if mlabels.get(i) == "refuted") / len(mis)) if mis else None,
        "judge_failed": False,
        "details": out,
    }


async def judge_grounding(judge, answer: str, sources: list[dict], kb) -> dict:
    sents = cited_sentences(answer)
    if not sents:
        return {"grounded_rate": None, "grounded_checked": 0, "details": []}
    by_v = {s["v"]: kb.get(s["bvid"]) for s in sources}
    items, idx, details = [], [], []
    for s in sents:
        ctx = window_text(by_v.get(s["v"]), s["t"])
        if not ctx:
            details.append({**s, "label": "no_transcript"})
            continue
        idx.append(s)
        items.append(f"[{len(idx)}] 说法：{s['text']}\n    字幕（V{s['v']} {fmt_t(max(0, s['t'] - 30))} 起）：{ctx}")
    if items:
        res = parse_json(await judge.complete(GROUND_PROMPT.format(items="\n\n".join(items)), purpose="judge_ground", max_tokens=3000), [])
        if not res:
            return {"grounded_rate": None, "grounded_checked": 0, "ground_judge_failed": True, "details": details}
        lab = {int(x.get("i", 0)): x for x in res if isinstance(x, dict) and str(x.get("i", "")).isdigit()}
        for i, s in enumerate(idx, 1):
            x = lab.get(i, {})
            details.append({**s, "label": x.get("label", "unjudged"), "why": x.get("why", "")})
    judged = [d for d in details if d["label"] in ("supported", "unsupported")]
    return {"grounded_rate": (sum(1 for d in judged if d["label"] == "supported") / len(judged)) if judged else None,
            "grounded_checked": len(judged), "ground_judge_failed": False, "details": details}
