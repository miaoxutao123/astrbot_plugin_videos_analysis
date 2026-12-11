"""
录制 / 回放数据源（B站接口 + 网页搜索），让评测可复现、可审计：

- record：照常请求，把每次调用的参数和结果写进 cassette 文件
- replay：只从 cassette 读，不联网；缺失的调用报错（说明流水线行为变了，需要重新录制）
- live：不录不放

审计时可以把 cassette 一起交付：任何人用同一份 cassette 重跑，得到的输入数据完全一致，
差异只来自模型本身，便于对比不同模型、提示词或流水线版本。模型调用不录制（每次评测都真实调用）。
"""

import json
import os
import threading


def _key(method: str, args: tuple, kwargs: dict) -> str:
    return json.dumps([method, list(args), {k: kwargs[k] for k in sorted(kwargs)}], ensure_ascii=False, default=str)


class Cassette:
    def __init__(self, path: str, mode: str = "record"):
        assert mode in ("record", "replay", "live")
        self.path, self.mode = path, mode
        self.data: dict = {}
        self.hits = self.misses = 0
        self._lock = threading.Lock()
        if mode in ("record", "replay") and os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                self.data = json.load(f)
        if mode == "replay" and not os.path.exists(path):
            raise FileNotFoundError(f"回放需要 cassette 文件: {path}")

    def save(self):
        if self.mode != "record":
            return
        os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
        with self._lock, open(self.path, "w", encoding="utf-8") as f:
            json.dump(self.data, f, ensure_ascii=False, indent=0)

    async def call(self, method: str, fn, *args, **kwargs):
        if self.mode == "live":
            return await fn(*args, **kwargs)
        key = _key(method, args, kwargs)
        if key in self.data:
            self.hits += 1
            rec = self.data[key]
            if isinstance(rec, dict) and "__error__" in rec:
                raise RuntimeError(rec["__error__"])
            return rec
        if self.mode == "replay":
            self.misses += 1
            raise RuntimeError(f"cassette 里没有这次调用（流水线行为变了？需要重新录制）: {key[:120]}")
        try:
            result = await fn(*args, **kwargs)
        except Exception as e:
            self.data[key] = {"__error__": str(e)[:300]}
            raise
        self.data[key] = result
        return result


class RecordedBili:
    """包装 BiliClient：search / view / subtitle / hot_comments 走 cassette。音频转写不录（交给 ASR 自己）。"""

    def __init__(self, bili, cassette: Cassette):
        self._b, self.cassette = bili, cassette

    @property
    def logged_in(self):
        return getattr(self._b, "logged_in", False) if self._b else True

    async def search(self, keyword, limit=10, order="totalrank"):
        return await self.cassette.call("bili.search", self._b.search if self._b else None, keyword, limit=limit, order=order)

    async def view(self, bvid):
        return await self.cassette.call("bili.view", self._b.view if self._b else None, bvid)

    async def subtitle(self, bvid, view=None):
        fn = (lambda b: self._b.subtitle(b, view)) if self._b else None
        return await self.cassette.call("bili.subtitle", fn, bvid)

    async def hot_comments(self, aid, n=5):
        return await self.cassette.call("bili.hot_comments", self._b.hot_comments if self._b else None, aid, n)

    async def audio_url(self, bvid, cid):
        if not self._b:
            raise RuntimeError("回放模式不支持语音转写")
        return await self._b.audio_url(bvid, cid)

    async def download(self, *a, **k):
        return await self._b.download(*a, **k)


class RecordedSearch:
    def __init__(self, search, cassette: Cassette):
        self._s, self.cassette = search, cassette
        self.calls = 0

    @property
    def available(self):
        if self.cassette.mode == "replay":
            return any(k.startswith('["web.search"') for k in self.cassette.data)
        return bool(self._s and self._s.available)

    async def search(self, query, n=5):
        self.calls += 1
        return await self.cassette.call("web.search", self._s.search if self._s else None, query, n=n)
