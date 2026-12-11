"""
B站 Web 接口客户端（只读）：视频搜索、视频信息、字幕、热评、音频流地址。

- 搜索走 WBI 签名接口；首次请求自动获取 buvid3/buvid4 设备 cookie（没有会被 -412 风控）
- 字幕需要登录 cookie（SESSDATA）才返回列表；x/player/v2 偶尔混入别的视频的 AI 字幕，按 id / URL 前缀校验
- 可选配置 SESSDATA 等 cookie：BILI_COOKIE="SESSDATA=...; bili_jct=..."
- 全部请求带统一的浏览器 UA，内置最小请求间隔，避免被风控
"""

import asyncio
import hashlib
import re
import time
from urllib.parse import quote, urlencode, urljoin, urlsplit

import httpx

API = "https://api.bilibili.com"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/131.0.0.0 Safari/537.36")
_MIXIN = [
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35, 27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39,
    12, 38, 41, 13, 37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4, 22, 25, 54, 21, 56, 59, 6, 63,
    57, 62, 11, 36, 20, 34, 44, 52,
]
BV_RE = re.compile(r"BV1[0-9A-Za-z]{9}")
COOKIE_DOMAINS = ("bilibili.com", "hdslb.com")  # 登录 cookie 只发给这些域名（字幕 URL 来自接口返回，不能盲目信任）


def cookie_allowed(url: str) -> bool:
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    return parts.scheme == "https" and any(host == d or host.endswith("." + d) for d in COOKIE_DOMAINS)


def mixin_key(img_url: str, sub_url: str) -> str:
    raw = "".join(u.rsplit("/", 1)[-1].split(".")[0] for u in (img_url, sub_url))
    if len(raw) < 64:
        raise RuntimeError("获取 WBI 密钥失败")
    return "".join(raw[i] for i in _MIXIN)[:32]


def wbi_sign(params: dict, key: str, now: int | None = None) -> dict:
    signed = {**params, "wts": int(now if now is not None else time.time())}
    signed = {k: "".join(c for c in str(v) if c not in "!'()*") for k, v in sorted(signed.items())}
    # 空格必须编码成 %20（与实际请求一致），默认的 "+" 会让签名不匹配
    signed["w_rid"] = hashlib.md5((urlencode(signed, quote_via=quote) + key).encode()).hexdigest()
    return signed


def parse_cookie(s: str) -> dict:
    out = {}
    for part in (s or "").split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def clean_title(t: str) -> str:
    """搜索结果标题里带 <em class="keyword"> 高亮和 HTML 实体。"""
    import html

    return html.unescape(re.sub(r"<[^>]+>", "", t or "")).strip()


def parse_duration(d) -> int:
    """搜索结果的时长是 "12:34" 或 "1:02:03" 字符串，view 接口是秒数。"""
    if isinstance(d, (int, float)):
        return int(d)
    parts = [int(p) for p in re.findall(r"\d+", str(d or ""))]
    total = 0
    for p in parts:
        total = total * 60 + p
    return total


class BiliClient:
    def __init__(self, cookie: str = "", min_interval: float = 0.4, timeout: float = 15):
        self.cookies = parse_cookie(cookie)
        self.min_interval = min_interval
        self._last = 0.0
        self._lock = asyncio.Lock()
        self._wbi: tuple[str, float] = ("", 0.0)
        # 不自动跟随重定向：每一跳都重新判断该不该带 cookie，防止被重定向到别的网站时把登录态带过去
        self._http = httpx.AsyncClient(timeout=timeout, follow_redirects=False, headers={"User-Agent": UA})

    async def aclose(self):
        await self._http.aclose()

    @property
    def logged_in(self) -> bool:
        return bool(self.cookies.get("SESSDATA"))

    async def _get(self, path: str, params: dict | None = None, referer: str = "https://www.bilibili.com/") -> dict:
        async with self._lock:  # 串行 + 最小间隔：对 B站 友好，也更不容易触发风控
            wait = self.min_interval - (time.monotonic() - self._last)
            if wait > 0:
                await asyncio.sleep(wait)
            self._last = time.monotonic()
        url = path if path.startswith("http") else API + path
        cookie = "; ".join(f"{k}={v}" for k, v in self.cookies.items())
        for _ in range(5):
            headers = {"Referer": referer}
            if cookie and cookie_allowed(url):
                headers["Cookie"] = cookie
            r = await self._http.get(url, params=params, headers=headers)
            if r.status_code in (301, 302, 303, 307, 308) and r.headers.get("location"):
                url, params = urljoin(str(r.url), r.headers["location"]), None
                continue
            break
        if not r.text.lstrip().startswith(("{", "[")):
            raise RuntimeError(f"B站接口被拦截 (HTTP {r.status_code})")
        return r.json()

    async def _ensure_buvid(self):
        if self.cookies.get("buvid3"):
            return
        try:
            data = (await self._get("/x/frontend/finger/spi")).get("data") or {}
            self.cookies.setdefault("buvid3", data.get("b_3", ""))
            self.cookies.setdefault("buvid4", data.get("b_4", ""))
        except Exception:
            pass

    async def _wbi_key(self) -> str:
        key, at = self._wbi
        if key and time.time() - at < 3600:
            return key
        img = ((await self._get("/x/web-interface/nav")).get("data") or {}).get("wbi_img") or {}
        key = mixin_key(img.get("img_url", ""), img.get("sub_url", ""))
        self._wbi = (key, time.time())
        return key

    # ── 对外接口：返回普通 dict，便于录制/回放 ────────────────

    async def search(self, keyword: str, limit: int = 10, order: str = "totalrank") -> list[dict]:
        """order: totalrank 综合 / click 播放多 / pubdate 最新 / dm 弹幕多 / stow 收藏多"""
        await self._ensure_buvid()
        params = wbi_sign({"search_type": "video", "keyword": keyword, "page": 1, "order": order}, await self._wbi_key())
        data = await self._get("/x/web-interface/wbi/search/type", params, referer="https://search.bilibili.com/")
        if data.get("code") != 0:
            raise RuntimeError(f"搜索失败: {data.get('code')} {data.get('message', '')}")
        out = []
        for i in (data.get("data") or {}).get("result") or []:
            if not i.get("bvid"):
                continue
            out.append({
                "bvid": i["bvid"], "title": clean_title(i.get("title", "")), "author": i.get("author", ""),
                "views": int(i.get("play") or 0), "likes": int(i.get("like") or 0), "favorites": int(i.get("favorites") or 0),
                "duration": parse_duration(i.get("duration")), "pubdate": int(i.get("pubdate") or 0),
                "desc": (i.get("description") or "")[:200], "tags": i.get("tag", ""),
            })
        return out[:limit]

    async def view(self, bvid: str) -> dict:
        data = await self._get("/x/web-interface/view", {"bvid": bvid})
        if data.get("code") != 0:
            raise RuntimeError(f"视频信息获取失败: {data.get('code')} {data.get('message', '')}")
        v = data["data"]
        pages = v.get("pages") or []
        stat = v.get("stat") or {}
        return {
            "bvid": v.get("bvid", bvid), "aid": v.get("aid"), "cid": v.get("cid"), "title": v.get("title", ""),
            "desc": (v.get("desc") or "")[:500], "author": (v.get("owner") or {}).get("name", ""),
            "duration": int((pages[0].get("duration") if pages else v.get("duration")) or 0), "parts": len(pages),
            "pubdate": int(v.get("pubdate") or 0), "views": int(stat.get("view") or 0), "likes": int(stat.get("like") or 0),
            "favorites": int(stat.get("favorite") or 0), "coins": int(stat.get("coin") or 0),
            "subtitle_ids": [str(x.get("id_str") or x.get("id")) for x in (v.get("subtitle") or {}).get("list") or []],
        }

    async def subtitle(self, bvid: str, view: dict | None = None) -> list[dict]:
        """[{start, end, text}]；没有字幕返回 []。优先人工中文 → AI 中文 → 其他。"""
        view = view or await self.view(bvid)
        expect = set(view.get("subtitle_ids") or [])
        prefix = f"{view['aid']}{view['cid']}"

        def rank(x):
            lan = x.get("lan", "")
            return 0 if lan.startswith("zh") else 1 if lan.startswith("ai-zh") else 2

        for _ in range(3):
            data = await self._get("/x/player/v2", {"aid": view["aid"], "cid": view["cid"]},
                                   referer=f"https://www.bilibili.com/video/{bvid}")
            subs = ((data.get("data") or {}).get("subtitle") or {}).get("subtitles") or []
            good = [x for x in subs if x.get("subtitle_url") and (
                str(x.get("id_str") or x.get("id")) in expect or x["subtitle_url"].rsplit("/", 1)[-1].startswith(prefix))]
            if good:
                url = sorted(good, key=rank)[0]["subtitle_url"]
                url = "https:" + url if url.startswith("//") else url
                body = (await self._get(url)).get("body") or []
                return [{"start": float(b.get("from", 0)), "end": float(b.get("to", 0)), "text": b.get("content", "")}
                        for b in body if b.get("content")]
            if not expect and not subs:
                return []
            await asyncio.sleep(0.5)
        return []

    async def hot_comments(self, aid: int, n: int = 5) -> list[dict]:
        """按热度排序的评论（常有人指出视频里的错误，是很好的“纠错信号”）。"""
        data = await self._get("/x/v2/reply", {"oid": aid, "type": 1, "sort": 1, "ps": 20, "pn": 1})
        out = []
        for r in ((data.get("data") or {}).get("replies") or [])[:n]:
            msg = ((r.get("content") or {}).get("message") or "").strip()
            if msg:
                out.append({"user": (r.get("member") or {}).get("uname", ""), "text": msg[:200], "likes": int(r.get("like") or 0)})
        return out

    async def audio_url(self, bvid: str, cid: int) -> str:
        data = await self._get("/x/player/playurl", {"bvid": bvid, "cid": cid, "fnval": 16, "fourk": 0},
                               referer=f"https://www.bilibili.com/video/{bvid}")
        audios = (((data.get("data") or {}).get("dash") or {}).get("audio")) or []
        if not audios:
            raise RuntimeError("没有拿到音频流")
        best = sorted(audios, key=lambda a: a.get("bandwidth", 0))[0]  # 转写用最小码率即可
        return best.get("baseUrl") or best.get("base_url")

    async def download(self, url: str, path: str, max_mb: float = 50, referer: str = "https://www.bilibili.com/") -> str:
        size = 0
        async with self._http.stream("GET", url, headers={"Referer": referer}, follow_redirects=True) as r:  # 不带 cookie
            r.raise_for_status()
            with open(path, "wb") as f:
                async for chunk in r.aiter_bytes(1 << 16):
                    size += len(chunk)
                    if size > max_mb * 1024 * 1024:
                        break  # 只要开头部分（转写有时长上限）
                    f.write(chunk)
        return path
