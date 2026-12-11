import json
import os
import sys

import pytest

from bili_scholar import text
from bili_scholar.bilibili import clean_title, mixin_key, parse_cookie, parse_duration, wbi_sign
from bili_scholar.cassette import Cassette, RecordedBili, RecordedSearch
from bili_scholar.evals import metrics
from bili_scholar.evals.runner import evaluate, load_dataset
from bili_scholar.pipeline import Config, KnowledgeBase, Researcher
from bili_scholar.websearch import WebSearch, build_args, parse_hits, search_score
from fakes import FakeBili, FakeSearch, ScriptedLLM

HERE = os.path.dirname(os.path.abspath(__file__))


def test_wbi_matches_reference_vector():
    k = mixin_key("https://i0.hdslb.com/bfs/wbi/7cd084941338484aae1ad9425b84077c.png",
                  "https://i0.hdslb.com/bfs/wbi/4932caff0ff746eab6f01bf08b70ac45.png")
    assert k == "ea1db124af3c7062474693fa704f4ff8"
    assert wbi_sign({"foo": "114", "bar": "514", "zab": 1919810}, k, now=1702204169)["w_rid"] == "8f6f2b5b3d485fe1886cec6a0be8c5d4"


def test_bili_parsers():
    assert clean_title('<em class="keyword">光合</em>作用 &amp; 呼吸') == "光合作用 & 呼吸"
    assert parse_duration("12:34") == 754 and parse_duration("1:02:03") == 3723 and parse_duration(90) == 90
    assert parse_cookie("SESSDATA=a; bili_jct=b")["bili_jct"] == "b"


def test_retrieve_and_cites():
    segs = [{"start": i * 30, "end": i * 30 + 30, "text": "闲聊天气" * 20} for i in range(20)]
    segs[12]["text"] = "叶绿体吸收光能进行光合作用" * 5
    out = text.retrieve({"segments": text.compact_segments(segs)}, "光合作用 叶绿体", 500)
    assert "[06:00]" in out and "叶绿体" in out
    assert metrics.citations("a [V1 03:12] b [V2] c [V3 1:02:03]") == [(1, 192), (2, None), (3, 3723)]


def test_search_tool_selection():
    assert search_score("tavily_search", "") > 2 and search_score("fetch_url", "") < 0 and search_score("memory_search", "") < 0
    assert build_args({"properties": {"q": {"type": "string"}, "count": {"type": "integer"}}, "required": ["q"]}, "x", 3) == {"q": "x", "count": 3}
    assert build_args({"properties": {"a": {"type": "string"}, "b": {"type": "string"}}, "required": ["a", "b"]}, "x") is None
    hits = parse_hits(json.dumps({"web": {"results": [{"title": "T", "url": "https://u", "description": "D"}]}}))
    assert hits == [{"title": "T", "url": "https://u", "snippet": "D"}]


def make(tmp_path, llm=None, search=None, **cfg):
    return Researcher(llm or ScriptedLLM(), FakeBili(), search if search is not None else FakeSearch(), None,
                      KnowledgeBase(str(tmp_path / "kb.json")), Config(**cfg))


async def test_research_pipeline_end_to_end(tmp_path):
    r = make(tmp_path, max_videos=2)
    res = await r.research("光合作用的氧气从哪里来？")
    assert res["status"] == "done"
    assert [s["bvid"] for s in res["sources"]] == ["BV1aaaaaaaaa", "BV1bbbbbbbbb"]
    # 热评质疑的说法被优先核查，并被网页资料否定
    disputed = next(c for c in res["claims"] if c.get("disputed"))
    assert disputed["verify"]["verdict"] == "contradicted"
    assert r.search.queries[0].startswith("光合作用释放的氧气来自二氧化碳")
    compose = next(p for k, p in r.llm.prompts if k == "compose")
    assert "评论区质疑" in compose and "V2 有相关说法" in compose
    assert "https://www.bilibili.com/video/BV1aaaaaaaaa" in res["report"] and "❌1" in res["report"]
    assert res["trace"]["llm_calls"] == 6 and res["trace"]["search_calls"] == 3
    assert {q[:12] for q in r.search.queries} >= {"光合作用释放的氧气来自二", "光合作用释放的氧气来自水"}  # 相反说法都核查
    # 追问只用知识库，不再访问 B站
    before = len(r.bili.calls)
    ans = await r.ask("在哪里进行？", res["session"])
    assert ans["answer"].startswith("叶绿体") and len(r.bili.calls) == before


async def test_pipeline_degrades_without_model_and_search(tmp_path):
    r = make(tmp_path, llm=ScriptedLLM(broken=True), search=False)
    r.search = None
    res = await r.research("光合作用的氧气从哪里来？")
    assert res["status"] == "done" and "未配置搜索 MCP" in res["report"] and "整理到这些要点" in res["answer"]


async def test_cassette_record_then_replay_offline(tmp_path):
    path = str(tmp_path / "c.json")
    rec = Cassette(path, "record")
    r = Researcher(ScriptedLLM(), RecordedBili(FakeBili(), rec), RecordedSearch(FakeSearch(), rec), None,
                   KnowledgeBase(None), Config(max_videos=2))
    a = await r.research("光合作用的氧气从哪里来？")
    rec.save()
    rep = Cassette(path, "replay")
    r2 = Researcher(ScriptedLLM(), RecordedBili(None, rep), RecordedSearch(None, rep), None, KnowledgeBase(None), Config(max_videos=2))
    b = await r2.research("光合作用的氧气从哪里来？")
    assert a["report"] == b["report"] and rep.misses == 0 and rep.hits > 0
    with pytest.raises(RuntimeError):
        await RecordedBili(None, rep).view("BV1zzzzzzzzz")


async def test_eval_runner_produces_report(tmp_path):
    ds = tmp_path / "ds.jsonl"
    ds.write_text(json.dumps({"id": "q1", "domain": "生物", "question": "光合作用的氧气从哪里来？",
                              "key_facts": ["在叶绿体中进行", "光反应产生ATP", "氧气来自水的光解", "暗反应固定二氧化碳"],
                              "misconceptions": ["氧气来自二氧化碳"]}, ensure_ascii=False) + "\n", encoding="utf-8")
    r = make(tmp_path, max_videos=2)
    out = tmp_path / "run"
    summary = await evaluate(r, ScriptedLLM(), load_dataset(str(ds)), str(out), log=lambda *_: None)
    full, closed = summary["configs"]["full"], summary["configs"]["closed_book"]
    assert full["fact_recall"] == 0.5 and closed["fact_contradiction"] == 0.25 and closed["misconception_rate"] == 1.0
    assert full["grounded_rate"] == 1.0 and full["citation_valid_rate"] == 1.0
    rows = [json.loads(line) for line in open(out / "raw.jsonl", encoding="utf-8")]
    vo = next(x for x in rows if x["config"] == "videos_only")
    assert [s["bvid"] for s in vo["result"]["sources"]] == ["BV1aaaaaaaaa", "BV1bbbbbbbbb"]  # 复用 full 的视频
    assert vo["metrics"]["verified"] == 0
    report = (out / "report.md").read_text(encoding="utf-8")
    assert "关键事实召回" in report and "full - closed_book" in report
    assert "复核：" in (out / "audit_pack.md").read_text(encoding="utf-8")


def test_bootstrap():
    r = metrics.paired_bootstrap([1, 1, 1, 0.5], [0, 0, 0.5, 0.5])
    assert r["diff"] == pytest.approx(0.625) and r["ci95"][0] > 0


def test_dataset_is_well_formed():
    items = load_dataset(os.path.join(HERE, "..", "evals", "knowledge_qa.jsonl"))
    assert len(items) >= 20 and len({i["id"] for i in items}) == len(items)
    assert all(i["question"] and len(i["key_facts"]) >= 3 for i in items)


async def test_websearch_over_real_stdio_mcp(tmp_path):
    cfg = {"fake": {"command": sys.executable, "args": [os.path.join(HERE, "fake_search_server.py")]}}
    async with WebSearch(cfg) as ws:
        assert [t.name for t in ws.tools] == ["web_search"], ws.errors
        r = await ws.search("光合作用 氧气来源", n=2)
        assert r["engine"] == "fake/web_search" and r["hits"][0]["url"] == "https://baike.example.org/x"
        await ws.search("光合作用 氧气来源")
        assert ws.calls == 1 or r == (await ws.search("光合作用 氧气来源", n=2))
