"""测试替身：假 B站（数据在内存里）、假搜索、按提示词关键字回答的假模型。"""
import json

from bili_scholar.llm import BaseLLM

VIDEOS = {
    "BV1aaaaaaaaa": {"title": "光合作用原理讲解", "author": "科普君", "views": 300000, "favorites": 20000, "duration": 300,
                     "subs": [(0, 30, "今天讲光合作用"), (30, 60, "光合作用发生在叶绿体"), (60, 90, "光反应在类囊体膜上产生ATP和NADPH"),
                              (90, 120, "释放的氧气来自二氧化碳")],
                     "comments": [{"user": "生物老师", "text": "02:00 说错了，氧气来自水的光解，不是二氧化碳", "likes": 999}]},
    "BV1bbbbbbbbb": {"title": "三分钟看懂光合作用", "author": "老师", "views": 50000, "favorites": 3000, "duration": 180,
                     "subs": [(0, 20, "光合作用在叶绿体中进行"), (20, 40, "氧气来自水的光解")], "comments": []},
    "BV1ccccccccc": {"title": "震惊！", "author": "x", "views": 10, "favorites": 0, "duration": 12, "subs": [], "comments": []},
}


class FakeBili:
    logged_in = True

    def __init__(self):
        self.calls = []

    async def search(self, keyword, limit=10, order="totalrank"):
        self.calls.append(("search", keyword))
        return [{"bvid": b, "title": v["title"], "author": v["author"], "views": v["views"], "favorites": v["favorites"],
                 "likes": 0, "duration": v["duration"], "pubdate": 0, "desc": "", "tags": ""} for b, v in VIDEOS.items()][:limit]

    async def view(self, bvid):
        self.calls.append(("view", bvid))
        v = VIDEOS[bvid]
        return {"bvid": bvid, "aid": hash(bvid) % 10**8, "cid": 1, "title": v["title"], "desc": "", "author": v["author"],
                "duration": v["duration"], "parts": 1, "pubdate": 0, "views": v["views"], "likes": 0,
                "favorites": v["favorites"], "coins": 0, "subtitle_ids": []}

    async def subtitle(self, bvid, view=None):
        self.calls.append(("subtitle", bvid))
        return [{"start": a, "end": b, "text": t} for a, b, t in VIDEOS[bvid]["subs"]]

    async def hot_comments(self, aid, n=5):
        for b, v in VIDEOS.items():
            if hash(b) % 10**8 == aid:
                return v["comments"]
        return []


class FakeSearch:
    available = True

    def __init__(self):
        self.calls = 0
        self.queries = []

    async def search(self, query, n=5):
        self.calls += 1
        self.queries.append(query)
        return {"engine": "fake/web_search", "hits": [{"title": "光合作用 - 百科", "url": "https://baike.example.org/gh", "snippet": "氧气来自水的光解"}]}


class ScriptedLLM(BaseLLM):
    name = "scripted"

    def __init__(self, broken=False):
        super().__init__()
        self.prompts = []
        self.broken = broken

    async def complete(self, prompt, system=None, purpose="", max_tokens=0):
        self.prompts.append((purpose, prompt))
        self.usage.add(purpose, len(prompt), 50, 0.01, model="fake-model")
        if self.broken:
            return ""
        if purpose == "plan":
            return '{"keywords": ["光合作用 原理", "光合作用 科普"], "aspects": ["在哪里进行", "氧气来自哪里"]}'
        if purpose == "pick":
            return "[1, 2]"
        if purpose == "extract":
            if "说错了" in prompt:
                return json.dumps({"relevance": 3, "gist": "叶绿体中进行", "points": [
                    {"claim": "光合作用在叶绿体中进行", "t": "00:30", "kind": "fact", "checkable": True},
                    {"claim": "光合作用释放的氧气来自二氧化碳", "t": "01:30", "kind": "fact", "checkable": True,
                     "disputed": True, "dispute": "评论指出氧气来自水的光解"}]})
            return json.dumps({"relevance": 2, "gist": "氧气来自水", "points": [
                {"claim": "光合作用在叶绿体中进行", "t": "00:00", "kind": "fact", "checkable": True},
                {"claim": "光合作用释放的氧气来自水的光解", "t": "00:20", "kind": "fact", "checkable": True}]})
        if purpose == "verify":
            return '[{"id": 1, "verdict": "contradicted", "reason": "氧气来自水", "refs": [1]}, {"id": 2, "verdict": "supported", "reason": "教材", "refs": [1]}, {"id": 3, "verdict": "supported", "reason": "教材", "refs": [1]}]'
        if purpose == "compose":
            return "结论：光合作用在叶绿体进行，氧气来自水的光解。\n• 在叶绿体进行 [V1 00:30] [V2 00:00] ✅\n• 氧气来自水的光解 [V2 00:20] ✅\n⚠️ 分歧与注意：V1 说氧气来自二氧化碳 [V1 01:30] ❌"
        if purpose == "ask":
            return "叶绿体 [V1 00:30]"
        if purpose == "closed_book":
            return "光合作用在叶绿体进行，氧气来自二氧化碳。"
        if purpose == "judge_facts":
            if "来自二氧化碳" in prompt.split("待评回答：")[1].split("关键事实：")[0] and "水的光解" not in prompt.split("待评回答：")[1].split("关键事实：")[0]:
                return '{"facts": [{"i": 1, "label": "covered"}, {"i": 2, "label": "missing"}, {"i": 3, "label": "contradicted"}, {"i": 4, "label": "missing"}], "misconceptions": [{"i": 1, "label": "asserted"}]}'
            return '{"facts": [{"i": 1, "label": "covered"}, {"i": 2, "label": "missing"}, {"i": 3, "label": "covered"}, {"i": 4, "label": "missing"}], "misconceptions": [{"i": 1, "label": "refuted"}]}'
        if purpose == "judge_ground":
            return '[{"i": 1, "label": "supported"}, {"i": 2, "label": "supported"}, {"i": 3, "label": "supported"}]'
        return ""
