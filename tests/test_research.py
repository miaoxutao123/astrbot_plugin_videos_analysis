"""视频研究：检索/提炼工具函数、搜索 MCP 适配、完整流水线（假模型 + 假搜索 MCP + 假平台）。"""

import json
import types

import pytest

from astrbot_plugin_videos_analysis.services import mcp_search
from astrbot_plugin_videos_analysis.services import research_service as rs
from astrbot_plugin_videos_analysis.services.creator.base import Work
from astrbot_plugin_videos_analysis.tools import research_tool
from tests.conftest import FakeEvent


# ── 工具函数 ─────────────────────────────────────────────


def test_time_format_and_parse():
    assert rs.fmt_t(192) == "03:12" and rs.fmt_t(3723) == "1:02:03"
    assert rs.parse_t("03:12") == 192 and rs.parse_t("1:02:03") == 3723 and rs.parse_t("") is None
    assert rs.parse_t("约 05:30 处") == 330 and rs.parse_t(42) == 42


def test_parse_json_tolerates_fences_and_wrappers():
    assert rs.parse_json('好的\n```json\n{"a": 1}\n```', {}) == {"a": 1}
    assert rs.parse_json("结果：[3, 1]", []) == [3, 1]
    assert rs.parse_json('{"items": [1, 2]}', []) == [1, 2]
    assert rs.parse_json("没有 JSON", {}) == {}


def test_terms_and_similarity():
    t = rs.terms("量子计算的原理是什么")
    assert "量子" in t and "计算" in t
    assert rs.similar("Python 列表推导式更快", "列表推导式比循环更快 python") > 0.3
    assert rs.similar("猫咪喜欢吃鱼", "火箭发射需要燃料") == 0


def _entry(segs, **kw):
    return {"platform": "bilibili", "id": "BV1xx411c7mD", "title": "t", "author": "a", "url": "u",
            "segments": rs.compact_segments(segs), "summary": "", "source": "B站字幕", **kw}


def test_retrieve_picks_relevant_windows_in_time_order():
    segs = [{"start": i * 30, "end": i * 30 + 30, "text": ("闲聊天气很好" * 20)} for i in range(20)]
    segs[10]["text"] = "光合作用的原理是叶绿体吸收光能" * 5
    segs[15]["text"] = "光合作用产生氧气和葡萄糖" * 5
    out = rs.retrieve(_entry(segs), "光合作用原理", budget=700)
    assert "叶绿体" in out and "葡萄糖" in out
    assert out.index("叶绿体") < out.index("葡萄糖")  # 按时间顺序
    assert "[05:00]" in out
    assert len(out) < 1200


def test_retrieve_without_timeline():
    out = rs.retrieve(_entry([{"start": 0, "end": 0, "text": "完整文本" * 10}]), "文本", budget=3000)
    assert out.startswith("完整文本") and "[" not in out


def test_consensus_and_pick_checkable():
    claims = [
        {"claim": "Python 列表推导式比 for 循环更快", "v": 1, "kind": "fact", "checkable": True, "rel": 3, "order": 1},
        {"claim": "列表推导式比for循环更快（Python）", "v": 2, "kind": "fact", "checkable": True, "rel": 2, "order": 2},
        {"claim": "我个人更喜欢写循环", "v": 2, "kind": "opinion", "checkable": False, "rel": 2, "order": 3},
    ]
    rs.consensus(claims)
    assert claims[0]["related"] == [2] and claims[1]["related"] == [1] and claims[2]["related"] == []
    picked = rs.pick_checkable(claims, 5)
    assert len(picked) == 1 and picked[0]["v"] == 1  # 几乎一样的说法只查一条，观点不查


def test_contradictory_claims_are_not_deduplicated():
    """字面很像但意思相反的说法必须分别核查（相似度 0.56 > 意思相同的改写 0.42）。"""
    claims = [
        {"claim": "光合作用释放的氧气来自二氧化碳", "v": 1, "kind": "fact", "checkable": True, "rel": 3, "order": 1},
        {"claim": "光合作用释放的氧气来自水的光解", "v": 2, "kind": "fact", "checkable": True, "rel": 3, "order": 2},
    ]
    rs.consensus(claims)
    assert len(rs.pick_checkable(claims, 5)) == 2


def test_score_prefers_relevant_substantive_videos():
    q = rs.terms("量子计算 原理")
    good = Work(id="BV1", title="10分钟讲清量子计算原理", views=200000, duration=600)
    bait = Work(id="BV2", title="震惊！你绝对想不到", views=2000000, duration=15)
    assert rs.score_work(good, q) > rs.score_work(bait, q)


# ── 搜索 MCP 适配 ─────────────────────────────────────────


class FakeResult:
    def __init__(self, text, is_error=False):
        self.content = [types.SimpleNamespace(text=text)]
        self.isError = is_error
        self.structuredContent = None


class FakeClient:
    def __init__(self, reply):
        self.reply, self.calls = reply, []

    async def call_tool_with_reconnect(self, tool_name, arguments, read_timeout_seconds):
        self.calls.append((tool_name, arguments))
        text = self.reply(arguments) if callable(self.reply) else self.reply
        return FakeResult(text)


def fake_tool(name, schema, reply, server="srv", desc=""):
    return types.SimpleNamespace(
        name=f"mcp__{server}__{name}", description=desc, parameters=schema, active=True,
        mcp_tool=types.SimpleNamespace(name=name, inputSchema=schema), mcp_client=FakeClient(reply), mcp_server_name=server,
    )


def fake_plugin(tools=(), config=None, llm=None):
    mgr = types.SimpleNamespace(func_list=list(tools))
    sent = []

    async def _send(umo, text):
        sent.append((umo, text))
        return True

    plugin = types.SimpleNamespace(
        config=config or {}, context=types.SimpleNamespace(get_llm_tool_manager=lambda: mgr),
        creator_ops=types.SimpleNamespace(_send=_send), sent=sent,
    )
    return plugin


SEARCH_SCHEMA = {"type": "object", "properties": {"query": {"type": "string"}, "max_results": {"type": "integer"}}, "required": ["query"]}


def test_build_args_maps_query_and_count():
    t = fake_tool("tavily_search", SEARCH_SCHEMA, "")
    assert mcp_search.build_args(t, "量子", 3) == {"query": "量子", "max_results": 3}
    odd = fake_tool("x", {"type": "object", "properties": {"words": {"type": "string"}, "region": {"type": "string"}},
                          "required": ["words", "region"]}, "")
    assert mcp_search.build_args(odd, "q") is None  # 不认识的必填字段 → 不用
    enum = fake_tool("y", {"type": "object", "properties": {"q": {"type": "string"}, "engine": {"enum": ["bing", "google"]}},
                           "required": ["q", "engine"]}, "")
    assert mcp_search.build_args(enum, "q") == {"q": "q", "engine": "bing"}


def test_discover_prefers_search_tools_and_respects_config():
    search = fake_tool("web_search", SEARCH_SCHEMA, "", server="bocha")
    fetch = fake_tool("fetch_url", {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]}, "")
    mem = fake_tool("memory_search_notes", SEARCH_SCHEMA, "", server="notes")
    plugin = fake_plugin([fetch, mem, search])
    assert mcp_search.discover(plugin)[0] is search and fetch not in mcp_search.discover(plugin)
    plugin.config["research_search_tools"] = "notes"
    assert mcp_search.discover(plugin) == [mem]


@pytest.mark.parametrize("text", [
    json.dumps({"results": [{"title": "维基", "url": "https://zh.wikipedia.org/x", "content": "光合作用产生氧气"}]}),
    json.dumps({"webPages": {"value": [{"name": "维基", "url": "https://zh.wikipedia.org/x", "snippet": "光合作用产生氧气"}]}}),
    "1. 维基\nhttps://zh.wikipedia.org/x\n光合作用产生氧气\n\n2. 别的\nhttps://b.com\n别的内容",
])
def test_parse_hits_formats(text):
    hits = mcp_search.parse_hits(text)
    assert hits[0]["url"] == "https://zh.wikipedia.org/x" and "氧气" in hits[0]["snippet"]


async def test_web_search_falls_back_and_caches():
    mcp_search._CACHE.clear()
    bad = fake_tool("search_a", SEARCH_SCHEMA, "", server="a")
    good = fake_tool("search_b", SEARCH_SCHEMA, json.dumps([{"title": "T", "url": "https://x.org", "snippet": "S"}]), server="b")
    plugin = fake_plugin([bad, good])
    r = await mcp_search.web_search(plugin, "测试查询")
    assert r["engine"] == good.name and r["hits"][0]["url"] == "https://x.org"
    await mcp_search.web_search(plugin, "测试查询")
    assert len(good.mcp_client.calls) == 1  # 第二次走缓存
    assert (await mcp_search.web_search(fake_plugin(), "x"))["error"]


# ── 完整流水线 ───────────────────────────────────────────


class FakeCreator:
    def __init__(self, works):
        self.works = works

    async def search(self, kw, limit=10):
        return self.works


def scripted_llm(calls):
    async def _llm(plugin, event, prompt, system=None):
        calls.append(prompt)
        if prompt.startswith("你是视频知识研究助手。用户想通过看"):
            return '{"keywords": ["光合作用原理", "光合作用 科普"], "aspects": ["发生在哪里", "产物是什么"]}'
        if "请挑出最可能有干货" in prompt:
            return "[1, 2]"
        if "你在帮用户研究一个问题" in prompt:
            if "叶绿体" in prompt:
                return json.dumps({"relevance": 3, "gist": "在叶绿体中把光能变成化学能", "points": [
                    {"claim": "光合作用在叶绿体中进行", "t": "00:30", "kind": "fact", "checkable": True},
                    {"claim": "光合作用的产物是葡萄糖和氧气", "t": "01:00", "kind": "fact", "checkable": True}]})
            return json.dumps({"relevance": 2, "gist": "产物是氧气", "points": [
                {"claim": "光合作用产物是葡萄糖和氧气", "t": "00:10", "kind": "fact", "checkable": True}]})
        if "请逐条判断" in prompt:
            return '[{"id": 1, "verdict": "supported", "reason": "教科书说法", "refs": [1]}, {"id": 2, "verdict": "partly", "reason": "还有水", "refs": [1]}]'
        if "回答用户的问题" in prompt:
            return "结论：光合作用在叶绿体中把光能变成化学能。\n• 在叶绿体进行 [V1 00:30] ✅"
        if "用户在追问" in prompt:
            return "叶绿体里进行 [V1 00:30]"
        return ""
    return _llm


@pytest.fixture
def pipeline(monkeypatch, tmp_path):
    monkeypatch.setattr(rs, "KB", rs.KnowledgeBase(str(tmp_path / "kb.json")))
    monkeypatch.setattr(rs, "SESSIONS", rs.Sessions())
    mcp_search._CACHE.clear()
    works = [Work(id="BV1aa", title="光合作用原理讲解", author="科普君", views=100000, duration=300),
             Work(id="BV1bb", title="光合作用 三分钟", author="老师", views=5000, duration=180),
             Work(id="BV1cc", title="无关视频", views=10, duration=10)]
    from astrbot_plugin_videos_analysis.services import creator
    monkeypatch.setattr(creator, "get_creator", lambda plugin, plat, account=None: FakeCreator(works))
    rs.KB.put("bilibili:BV1aa", _entry([{"start": 0, "end": 30, "text": "今天讲光合作用"},
                                        {"start": 30, "end": 60, "text": "光合作用发生在叶绿体"},
                                        {"start": 60, "end": 90, "text": "产物是葡萄糖和氧气"}],
                                       id="BV1aa", title="光合作用原理讲解", url=rs.video_url("bilibili", "BV1aa")))
    rs.KB.put("bilibili:BV1bb", _entry([{"start": 0, "end": 20, "text": "光合作用会放出氧气"},
                                        {"start": 20, "end": 40, "text": "就这么简单"}],
                                       id="BV1bb", title="光合作用 三分钟", url=rs.video_url("bilibili", "BV1bb")))
    calls = []
    monkeypatch.setattr(rs, "llm", scripted_llm(calls))
    search = fake_tool("web_search", SEARCH_SCHEMA,
                       json.dumps({"results": [{"title": "光合作用 - 维基百科", "url": "https://zh.wikipedia.org/wiki/光合作用", "content": "在叶绿体中进行"}]}))
    return fake_plugin([search]), calls, search


async def test_research_end_to_end(pipeline):
    plugin, calls, search = pipeline
    ev = FakeEvent()
    res = await rs.research(plugin, ev, "光合作用的原理是什么")
    assert res["status"] == "done" and [v["title"] for v in res["videos"]] == ["光合作用原理讲解", "光合作用 三分钟"]
    report = res["report"]
    assert "结论" in report and "https://www.bilibili.com/video/BV1aa" in report
    assert "交叉验证" in report and "✅1" in report and "⚠️1" in report and "wikipedia" in report
    assert res["verified"] == 2 and len(search.mcp_client.calls) == 2  # 两个视频的“产物”说法合并，只查两条
    compose = next(c for c in calls if "回答用户的问题" in c)
    assert "[V1 00:30]" in compose and "V2 有相关说法" in compose and "网页核查：✅" in compose
    # 追问：复用知识库，不再搜索/下载
    ans = await rs.ask(plugin, ev, "在哪里进行？")
    asked = calls[-1]
    assert "[V1]" in asked and "叶绿体" in asked
    assert ans["answer"].startswith("叶绿体") and len(ans["videos"]) == 2
    assert rs.list_sources(ev)["videos"][0]["gist"]


async def test_research_without_search_mcp_still_reports(pipeline):
    plugin, calls, _ = pipeline
    plugin.context.get_llm_tool_manager().func_list.clear()
    res = await rs.research(plugin, FakeEvent(), "光合作用的原理是什么")
    assert res["status"] == "done" and "未接入搜索 MCP" in res["report"]


async def test_research_falls_back_when_model_unavailable(pipeline, monkeypatch):
    plugin, _, _ = pipeline

    async def dead(*a, **k):
        return ""
    monkeypatch.setattr(rs, "llm", dead)
    res = await rs.research(plugin, FakeEvent(), "光合作用的原理是什么", verify_on=False)
    assert res["status"] == "done" and "从 2 个视频里整理到这些要点" in res["report"]
    # 审计 R2-P0-4：提炼失败不把原始转写冒充成知识点
    assert "今天讲光合作用" not in res["report"] and "提炼失败" in res["report"]


async def test_tool_goes_background_when_slow(pipeline, monkeypatch):
    plugin, _, _ = pipeline
    import asyncio

    async def slow(*a, **k):
        await asyncio.sleep(0.2)
        return {"status": "done", "report": "慢报告"}
    monkeypatch.setattr(rs, "research", slow)
    plugin.config["research_sync_seconds"] = 0.01
    ev = FakeEvent()
    res = await research_tool.video_research(plugin, ev, "research", "问题")
    assert res["status"] == "researching_in_background"
    assert (await research_tool.video_research(plugin, ev, "research", "问题"))["status"] == "busy"
    await asyncio.sleep(0.4)
    assert plugin.sent and "慢报告" in plugin.sent[0][1]


async def test_verify_never_invents_sources_or_judges_failed_searches(monkeypatch):
    # 审计 P0-2：搜索失败 → 无法核实；模型没指明依据 → 不自动挂第一条搜索结果
    claims = [{"claim": "光合作用释放的氧气来自水的光解", "checkable": True, "kind": "fact", "v": 1, "rel": 2, "order": 1},
              {"claim": "深海热泉附近的生物不依赖阳光生存", "checkable": True, "kind": "fact", "v": 1, "rel": 2, "order": 2}]
    monkeypatch.setattr(mcp_search, "discover", lambda plugin: [object()])

    async def fake_search(plugin, q, n=4):
        if "热泉" in q:
            return {"error": "timeout"}
        return {"engine": "fake", "hits": [{"title": "百科", "url": "https://a.example", "snippet": "氧气来自水"}]}

    async def fake_llm(plugin, event, prompt, system=None):
        return '[{"id": 1, "verdict": "supported", "reason": "x"}, {"id": 2, "verdict": "supported", "refs": [1]}]'

    monkeypatch.setattr(mcp_search, "web_search", fake_search)
    monkeypatch.setattr(rs, "llm", fake_llm)
    plugin = types.SimpleNamespace(config={})
    await rs.verify(plugin, FakeEvent(), "?", claims, 5)
    by = {c["claim"][:4]: c["verify"] for c in claims}
    assert by["光合作用"]["verdict"] == "unverified" and by["光合作用"]["refs"] == []
    assert by["深海热泉"]["verdict"] == "unverified" and "搜索失败" in by["深海热泉"]["reason"]


async def test_plugin_final_answer_is_validated_and_data_fenced(pipeline, monkeypatch):
    # 审计 R2-P0-4：插件也校验成文里的引用和验证标记，外部内容放进数据标签、用数据系统提示
    plugin, calls, _ = pipeline
    base = rs.llm
    systems = []

    async def patched(plugin, event, prompt, system=None):
        systems.append((prompt[:20], system))
        if "回答用户的问题" in prompt:
            calls.append(prompt)
            return ("结论：在叶绿体进行。\n• 在叶绿体进行 [V1 00:30] ✅\n• 在叶绿体进行 [V1 00:30] ⚠️\n"
                    "• 产物是葡萄糖和氧气 [V1 01:00] ✅\n• 编造的出处 【V9 99:00】 ✅\n"
                    "• 时间点没有内容 [V1 04:50]\n• 产物是钻石 [V1 01:00] ✅")
        return await base(plugin, event, prompt, system)

    monkeypatch.setattr(rs, "llm", patched)
    res = await rs.research(plugin, FakeEvent(), "光合作用的原理是什么")
    body = res["report"].split("📺")[0]
    # 这条说法的核查结论是“部分支持”：✅ 去掉，⚠️ 保留
    assert "在叶绿体进行 [V1 00:30]（未核实）" in body and "在叶绿体进行 [V1 00:30] ⚠️" in body
    assert "产物是葡萄糖和氧气 [V1 01:00] ✅" in body
    assert "V9" not in body and "[V1 04:50]" not in body and body.count("[未核实的引用]") == 2
    assert "产物是钻石 [V1 01:00]（未核实）" in body
    extract = next(c for c in calls if "你在帮用户研究一个问题" in c)
    assert "<transcript>" in extract and "<video_data>" in extract
    assert all(sys == rs.DATA_SYSTEM for head, sys in systems if "用户想通过看" not in head)


def test_plugin_guard_is_same_as_app():
    import os

    here = os.path.dirname(os.path.abspath(__file__))
    app = os.path.join(here, "..", "apps", "bili_scholar", "bili_scholar", "guard.py")
    plug = os.path.join(here, "..", "services", "answer_guard.py")
    assert open(app, encoding="utf-8").read() == open(plug, encoding="utf-8").read()
