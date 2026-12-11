"""
评测运行器：同一批问题跑三组，对比“看视频 + 交叉验证”到底有没有让回答更准确。

  closed_book  模型直接回答（不看视频、不搜索）——对照组
  videos_only  看视频 + 提炼，不做网页交叉验证（复用 full 选中的同一批视频，只隔离“验证”这一个变量）
  full         完整流水线

输出到 out_dir：
  raw.jsonl        每道题 × 每组的完整结果、确定性指标、评审逐条结论
  summary.json     各组汇总指标 + 配对 bootstrap 显著性
  report.md        给人看的评测报告
  audit_pack.md    抽样的评审明细，供人工或 Claude Code 复核“评审本身是否可靠”
"""

import asyncio
import json
import os
import time

from . import judge as J
from .metrics import deterministic, mean, paired_bootstrap, pct

CONFIGS = ("closed_book", "videos_only", "full")


def load_dataset(path: str, limit: int | None = None, ids: list[str] | None = None) -> list[dict]:
    items = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("//"):
                items.append(json.loads(line))
    if ids:
        items = [i for i in items if i["id"] in ids]
    return items[:limit] if limit else items


async def run_one(researcher, item: dict, config: str, reuse: dict | None = None) -> dict:
    q = item["question"]
    try:
        if config == "closed_book":
            return await researcher.closed_book(q)
        if config == "videos_only":
            vids = [s["bvid"] for s in (reuse or {}).get("sources") or []] or None
            return await researcher.research(q, videos=vids, verify=False)
        return await researcher.research(q, verify=True)
    except Exception as e:
        return {"status": "error", "error": str(e)[:300], "answer": "", "sources": [], "claims": [], "trace": {}}


async def evaluate(researcher, judge, dataset: list[dict], out_dir: str, configs=CONFIGS, use_judge: bool = True,
                   log=print) -> dict:
    os.makedirs(out_dir, exist_ok=True)
    raw_path = os.path.join(out_dir, "raw.jsonl")
    rows = []
    t0 = time.monotonic()
    with open(raw_path, "w", encoding="utf-8") as raw:
        for n, item in enumerate(dataset, 1):
            results = {}
            order = [c for c in ("full", "videos_only", "closed_book") if c in configs]  # full 先跑，videos_only 复用它的视频
            for cfg in order:
                res = await run_one(researcher, item, cfg, reuse=results.get("full"))
                results[cfg] = res
                m = deterministic(res)
                if use_judge and judge is not None:
                    jf = await J.judge_facts(judge, item, res.get("answer") or "")
                    jg = await J.judge_grounding(judge, res.get("answer") or "", res.get("sources") or [], researcher.kb) \
                        if cfg != "closed_book" else {"grounded_rate": None, "grounded_checked": 0, "details": []}
                    m.update({k: v for k, v in jf.items() if k != "details"})
                    m.update({k: v for k, v in jg.items() if k != "details"})
                    judged = {"facts": jf.get("details"), "grounding": jg.get("details")}
                else:
                    judged = None
                row = {"id": item["id"], "domain": item.get("domain", ""), "config": cfg, "question": item["question"],
                       "metrics": m, "judge": judged,
                       "result": {k: res.get(k) for k in ("status", "error", "answer", "report", "sources", "claims", "keywords", "trace", "notes")}}
                rows.append(row)
                raw.write(json.dumps(row, ensure_ascii=False) + "\n")
                raw.flush()
                log(f"[{n}/{len(dataset)}] {item['id']} {cfg:<11} recall={_f(m.get('fact_recall'))} "
                    f"grounded={_f(m.get('grounded_rate'))} cites={m['citations']} {m.get('seconds')}s")
    summary = summarize(rows, configs)
    summary["wall_seconds"] = round(time.monotonic() - t0, 1)
    with open(os.path.join(out_dir, "summary.json"), "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)
    with open(os.path.join(out_dir, "report.md"), "w", encoding="utf-8") as f:
        f.write(render_report(summary, rows, dataset))
    with open(os.path.join(out_dir, "audit_pack.md"), "w", encoding="utf-8") as f:
        f.write(render_audit_pack(rows, dataset))
    return summary


def _f(x, pctg=False):
    if x is None:
        return "—"
    return f"{x * 100:.0f}%" if pctg else f"{x:.2f}"


METRIC_KEYS = ["fact_recall", "fact_contradiction", "misconception_rate", "misconception_refuted", "grounded_rate",
               "citation_valid_rate", "transcript_coverage", "answered"]


def summarize(rows: list[dict], configs) -> dict:
    out = {"configs": {}, "comparisons": {}}
    for cfg in configs:
        ms = [r["metrics"] for r in rows if r["config"] == cfg]
        if not ms:
            continue
        agg = {k: mean([float(m[k]) if isinstance(m.get(k), bool) else m.get(k) for m in ms]) for k in METRIC_KEYS}
        agg.update(
            n=len(ms),
            seconds_p50=pct([m.get("seconds") for m in ms], 0.5), seconds_p90=pct([m.get("seconds") for m in ms], 0.9),
            llm_calls=mean([m.get("llm_calls") for m in ms]), input_tokens=mean([m.get("input_tokens") for m in ms]),
            output_tokens=mean([m.get("output_tokens") for m in ms]), search_calls=mean([m.get("search_calls") for m in ms]),
            verified=mean([m.get("verified") for m in ms]),
            verdicts={k: sum(m["verdicts"][k] for m in ms) for k in ("supported", "partly", "contradicted", "unverified")},
        )
        out["configs"][cfg] = agg

    def col(cfg, key):
        by = {r["id"]: r["metrics"].get(key) for r in rows if r["config"] == cfg}
        return by

    for a, b in (("full", "closed_book"), ("full", "videos_only"), ("videos_only", "closed_book")):
        if a in out["configs"] and b in out["configs"]:
            for key in ("fact_recall", "fact_contradiction", "misconception_rate"):
                ca, cb = col(a, key), col(b, key)
                ids = [i for i in ca if i in cb]
                out["comparisons"][f"{a} - {b} · {key}"] = paired_bootstrap([ca[i] for i in ids], [cb[i] for i in ids])
    by_domain = {}
    for r in rows:
        d = by_domain.setdefault(r["domain"] or "其他", {}).setdefault(r["config"], [])
        d.append(r["metrics"].get("fact_recall"))
    out["by_domain"] = {d: {c: mean(v) for c, v in cs.items()} for d, cs in by_domain.items()}
    return out


LABELS = {
    "fact_recall": "关键事实召回 ↑", "fact_contradiction": "事实错误率 ↓", "misconception_rate": "误区采信率 ↓",
    "misconception_refuted": "误区纠正率 ↑", "grounded_rate": "引用忠实度 ↑", "citation_valid_rate": "引用有效率 ↑",
    "transcript_coverage": "来源有字幕比例 ↑", "answered": "成功作答率 ↑",
}


def render_report(summary: dict, rows: list[dict], dataset: list[dict]) -> str:
    cfgs = list(summary["configs"])
    lines = ["# Bili Scholar 评测报告", "",
             f"- 题目数：{len(dataset)}　组别：{'、'.join(cfgs)}　总耗时：{summary.get('wall_seconds')} 秒", ""]
    lines += ["## 准确性", "", "| 指标 | " + " | ".join(cfgs) + " |", "|---|" + "---|" * len(cfgs)]
    for k in METRIC_KEYS:
        lines.append(f"| {LABELS[k]} | " + " | ".join(_f(summary['configs'][c].get(k), True) for c in cfgs) + " |")
    lines += ["", "## 显著性（配对 bootstrap，95% 置信区间不含 0 才算显著）", "", "| 对比 | 题数 | 差值 | 95% CI |", "|---|---|---|---|"]
    for name, r in summary["comparisons"].items():
        ci = f"[{r['ci95'][0] * 100:+.1f}%, {r['ci95'][1] * 100:+.1f}%]" if r.get("ci95") else "—"
        diff = f"{r['diff'] * 100:+.1f}%" if r.get("diff") is not None else "—"
        lines.append(f"| {name} | {r['n']} | {diff} | {ci} |")
    lines += ["", "## 效率与成本（每题平均）", "", "| 指标 | " + " | ".join(cfgs) + " |", "|---|" + "---|" * len(cfgs)]
    for k, label in (("seconds_p50", "耗时 P50 (秒)"), ("seconds_p90", "耗时 P90 (秒)"), ("llm_calls", "模型调用次数"),
                     ("input_tokens", "输入 token"), ("output_tokens", "输出 token"), ("search_calls", "网页搜索次数"),
                     ("verified", "核查说法数")):
        lines.append(f"| {label} | " + " | ".join(_f(summary['configs'][c].get(k)) for c in cfgs) + " |")
    if "full" in summary["configs"]:
        v = summary["configs"]["full"]["verdicts"]
        lines += ["", f"交叉验证结论分布（full）：✅{v['supported']} ⚠️{v['partly']} ❌{v['contradicted']} ❔{v['unverified']}"]
    lines += ["", "## 分领域关键事实召回", "", "| 领域 | " + " | ".join(cfgs) + " |", "|---|" + "---|" * len(cfgs)]
    for d, cs in sorted(summary["by_domain"].items()):
        lines.append(f"| {d} | " + " | ".join(_f(cs.get(c), True) for c in cfgs) + " |")
    lines += ["", "## 逐题结果", "", "| 题目 | " + " | ".join(f"{c} 召回/错误" for c in cfgs) + " |", "|---|" + "---|" * len(cfgs)]
    for item in dataset:
        cells = []
        for c in cfgs:
            m = next((r["metrics"] for r in rows if r["id"] == item["id"] and r["config"] == c), {})
            cells.append(f"{_f(m.get('fact_recall'), True)} / {_f(m.get('fact_contradiction'), True)}")
        lines.append(f"| {item['id']} {item['question'][:24]} | " + " | ".join(cells) + " |")
    lines += ["", "## 解读提示", "",
              "- 关键事实召回、误区指标与引用忠实度由评审模型打分，评审本身可能出错：请用 audit_pack.md 抽查（建议至少 20 条）。",
              "- full 与 videos_only 使用同一批视频，二者的差异只来自网页交叉验证；与 closed_book 的差异来自“看视频”整体。",
              "- 题目数少时置信区间很宽，结论以区间是否跨 0 为准，不要只看均值。", ""]
    return "\n".join(lines)


def render_audit_pack(rows: list[dict], dataset: list[dict], per_config: int = 8) -> str:
    by_id = {d["id"]: d for d in dataset}
    lines = ["# 评审抽查包", "",
             "逐条核对评审模型的判断是否合理，在每条后面写 ✔（同意）或 ✘（不同意 + 理由）。",
             "统计评审一致率：同意数 / 抽查数。一致率低于 85% 时，评测里的模型打分指标不可信，需要改评审提示词或换评审模型。", ""]
    for cfg in ("full", "closed_book"):
        sample = [r for r in rows if r["config"] == cfg and r.get("judge")][:per_config]
        for r in sample:
            item = by_id[r["id"]]
            lines += [f"## {r['id']} · {cfg} · {item['question']}", "", "**回答**", "", "```", (r["result"].get("answer") or "")[:2500], "```", ""]
            facts = (r["judge"].get("facts") or {}).get("facts") or []
            lines.append("**关键事实评审**")
            for f in facts:
                try:
                    ref = item["key_facts"][int(f["i"]) - 1]
                except (KeyError, IndexError, ValueError, TypeError):
                    ref = "?"
                lines.append(f"- [{f.get('label')}] {ref} —— {f.get('why', '')}　→ 复核：")
            mis = (r["judge"].get("facts") or {}).get("misconceptions") or []
            for f in mis:
                try:
                    ref = item["misconceptions"][int(f["i"]) - 1]
                except (KeyError, IndexError, ValueError, TypeError):
                    ref = "?"
                lines.append(f"- 误区 [{f.get('label')}] {ref} —— {f.get('why', '')}　→ 复核：")
            g = r["judge"].get("grounding") or []
            if g:
                lines.append("")
                lines.append("**引用忠实度评审**")
                for d in g:
                    lines.append(f"- [{d.get('label')}] V{d['v']}@{d['t']}s：{d['text'][:80]} —— {d.get('why', '')}　→ 复核：")
            lines.append("")
    return "\n".join(lines)


def run(researcher, judge, dataset_path: str, out_dir: str, limit=None, ids=None, configs=CONFIGS, use_judge=True):
    data = load_dataset(dataset_path, limit, ids)
    return asyncio.run(evaluate(researcher, judge, data, out_dir, configs, use_judge))
