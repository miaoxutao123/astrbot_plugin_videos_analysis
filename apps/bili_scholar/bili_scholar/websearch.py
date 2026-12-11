"""
交叉验证用的网页搜索：直接连接搜索类 MCP 服务器（stdio 或 Streamable HTTP）。

配置文件与 Claude Code 的 .mcp.json 同一格式（可以直接复用）：
{
  "mcpServers": {
    "tavily": {"command": "npx", "args": ["-y", "tavily-mcp"], "env": {"TAVILY_API_KEY": "..."}},
    "bocha":  {"url": "https://example.com/mcp", "headers": {"Authorization": "Bearer ..."}}
  }
}

- 自动识别“网页搜索”工具（名字/描述含 search/web/tavily/bing…，排除 fetch/image/memory/file/github 等）
- 读 inputSchema 自动填查询词与条数字段；有不认识的必填字段（且无默认值）的工具跳过
- 结果统一成 [{title, url, snippet}]；同一查询 30 分钟内复用；一个工具失败自动换下一个
- 只调用被识别为搜索的工具（只读）
"""

import asyncio
import json
import logging
import os
import re
import time
from collections import OrderedDict
from contextlib import AsyncExitStack
from dataclasses import dataclass

log = logging.getLogger("bili_scholar")

_SEARCH_HINT = re.compile(
    r"search|搜索|检索|web|tavily|bing|google|brave|exa|serp|duckduckgo|ddg|baidu|bocha|博查|metaso|秘塔|searx|jina|perplexity", re.I)
_NOT_SEARCH = re.compile(r"fetch|crawl|scrape|extract|screenshot|image|img|map|github|repo|file|code|memory|calendar|mail", re.I)
QUERY_KEYS = ("query", "q", "search_query", "searchQuery", "keyword", "keywords", "search_term", "term", "question", "text", "input", "prompt")
COUNT_KEYS = ("max_results", "maxResults", "num_results", "numResults", "count", "limit", "top_k", "topK", "num", "size")
_URL = re.compile(r"https?://[^\s\"'<>)\]}，。]+")


_SAFE_ENV = ("PATH", "HOME", "USERPROFILE", "SYSTEMROOT", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP", "TMPDIR", "LANG",
             "LC_ALL", "SHELL", "TERM", "NODE_EXTRA_CA_CERTS", "SSL_CERT_FILE")
# 代理变量可能带账号密码，默认不传；需要时在 mcp.json 该服务器下写 "inherit_env": ["HTTPS_PROXY", ...]


def subprocess_env(cfg: dict) -> dict:
    """搜索 MCP 子进程只拿到运行必需的变量 + 配置里写明的 env；不继承 ANTHROPIC_API_KEY、BILI_COOKIE 等密钥。"""
    names = list(_SAFE_ENV) + [str(n) for n in cfg.get("inherit_env") or []]
    env = {k: os.environ[k] for k in names if k in os.environ}
    env.update({k: str(v) for k, v in (cfg.get("env") or {}).items()})
    return env


@dataclass
class SearchTool:
    server: str
    name: str
    description: str
    schema: dict
    session: object = None  # mcp.ClientSession

    @property
    def full_name(self) -> str:
        return f"{self.server}/{self.name}"


def build_args(schema: dict, query: str, n: int = 5) -> dict | None:
    props: dict = (schema or {}).get("properties") or {}
    required = set((schema or {}).get("required") or [])
    qkey = next((k for k in QUERY_KEYS if k in props), None)
    if qkey is None:
        qkey = next((k for k in props if k in required and (props[k] or {}).get("type") == "string"), None)
    if qkey is None:
        return None
    args = {qkey: query}
    ckey = next((k for k in COUNT_KEYS if k in props and (props[k] or {}).get("type") in ("integer", "number")), None)
    if ckey:
        args[ckey] = n
    for k in required - set(args):
        p = props.get(k) or {}
        if "default" in p:
            args[k] = p["default"]
        elif p.get("enum"):
            args[k] = p["enum"][0]
        else:
            return None
    return args


def search_score(name: str, desc: str) -> int:
    if _NOT_SEARCH.search(name):
        return -1
    s = 0
    if "search" in name.lower() or "搜索" in name:
        s += 3
    if _SEARCH_HINT.search(name):
        s += 2
    if _SEARCH_HINT.search(desc[:300]):
        s += 1
    if re.search(r"web|网页|联网|internet", name + desc[:300], re.I):
        s += 1
    if re.search(r"news|image|video|academic|scholar", name, re.I):
        s -= 1
    return s


def result_text(res) -> str:
    if res is None:
        return ""
    if isinstance(res, str):
        return res
    parts = []
    for c in getattr(res, "content", None) or []:
        if getattr(c, "text", None):
            parts.append(c.text)
        elif getattr(c, "resource", None) is not None and getattr(c.resource, "text", None):
            parts.append(c.resource.text)
    structured = getattr(res, "structuredContent", None) or getattr(res, "structured_content", None)
    if not parts and structured:
        parts.append(json.dumps(structured, ensure_ascii=False))
    return "\n".join(parts)


def _hit(d: dict) -> dict | None:
    url = d.get("url") or d.get("link") or d.get("href") or d.get("source") or ""
    title = d.get("title") or d.get("name") or ""
    snippet = d.get("content") or d.get("snippet") or d.get("description") or d.get("summary") or d.get("text") or d.get("body") or ""
    if not (url or snippet):
        return None
    return {"title": str(title)[:80], "url": str(url)[:300], "snippet": re.sub(r"\s+", " ", str(snippet))[:500]}


def parse_hits(text: str, n: int = 5) -> list[dict]:
    text = (text or "").strip()
    if not text:
        return []
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    if data is not None:
        if isinstance(data, dict):
            for key in ("results", "items", "data", "organic", "organic_results", "webPages", "web", "value", "hits"):
                v = data.get(key)
                if isinstance(v, dict):
                    v = v.get("value") or v.get("results")
                if isinstance(v, list):
                    data = v
                    break
        if isinstance(data, list):
            hits = [h for h in (_hit(d) for d in data if isinstance(d, dict)) if h]
            if hits:
                return hits[:n]
    hits = []
    for block in re.split(r"\n\s*\n|\n(?=\d+[.、)]\s)|\n(?=#+\s)|\n(?=-{3,})", text):
        block = block.strip()
        if not block:
            continue
        m = _URL.search(block)
        first = block.splitlines()[0]
        title = re.sub(r"^[#\-*\d.、)\s]*(title[:：]\s*)?", "", first, flags=re.I)[:80]
        body = _URL.sub("", "\n".join(block.splitlines()[1:]) or block)
        hits.append({"title": title, "url": m.group(0) if m else "", "snippet": re.sub(r"\s+", " ", body).strip()[:500]})
        if len(hits) >= n:
            break
    return hits


class WebSearch:
    """连接配置里的 MCP 服务器、发现搜索工具并调用。用 `async with WebSearch.from_config(path)` 管理连接。"""

    def __init__(self, servers: dict, only: list[str] | None = None, timeout: float = 30):
        self.servers, self.only, self.timeout = servers or {}, [o.lower() for o in only or []], timeout
        self.tools: list[SearchTool] = []
        self.errors: list[str] = []
        self._stack: AsyncExitStack | None = None
        self._cache: OrderedDict[str, tuple[float, dict]] = OrderedDict()
        self.calls = 0

    @classmethod
    def from_config(cls, path: str | None = None, only: str = "") -> "WebSearch":
        path = path or os.environ.get("BILI_SCHOLAR_MCP", "mcp.json")
        servers = {}
        if path and os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                servers = json.load(f).get("mcpServers") or {}
        return cls(servers, [s for s in re.split(r"[,，\s]+", only or os.environ.get("BILI_SCHOLAR_SEARCH_TOOLS", "")) if s])

    @property
    def available(self) -> bool:
        return bool(self.tools)

    async def __aenter__(self):
        from mcp import ClientSession

        self._stack = AsyncExitStack()
        for name, cfg in self.servers.items():
            try:
                read, write = await self._open(name, cfg)
                session = await self._stack.enter_async_context(ClientSession(read, write))
                await asyncio.wait_for(session.initialize(), timeout=self.timeout)
                for t in (await session.list_tools()).tools:
                    schema = getattr(t, "inputSchema", None) or getattr(t, "input_schema", None) or {}
                    tool = SearchTool(name, t.name, t.description or "", schema, session)
                    names = {name.lower(), t.name.lower(), tool.full_name.lower()}
                    if self.only and not (names & set(self.only)):
                        continue
                    if (self.only or search_score(t.name, tool.description) >= 2) and build_args(schema, "x") is not None:
                        self.tools.append(tool)
            except Exception as e:
                self.errors.append(f"{name}: {str(e)[:120]}")
                log.warning("[search] 连接 MCP 服务器 %s 失败: %s", name, e)
        self.tools.sort(key=lambda t: -search_score(t.name, t.description))
        return self

    async def _open(self, name: str, cfg: dict):
        if cfg.get("url"):
            headers = cfg.get("headers") or {}
            try:  # mcp 2.x：headers 不是参数，要放进自己的 HTTP 客户端，否则需要鉴权的搜索服务会失败
                from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client

                client = await self._stack.enter_async_context(create_mcp_http_client(headers=headers))
                streams = await self._stack.enter_async_context(streamable_http_client(cfg["url"], http_client=client))
            except ImportError:  # mcp 1.x
                from mcp.client.streamable_http import streamablehttp_client

                streams = await self._stack.enter_async_context(streamablehttp_client(cfg["url"], headers=headers))
            return streams[0], streams[1]
        from mcp import StdioServerParameters
        from mcp.client.stdio import stdio_client

        params = StdioServerParameters(command=cfg["command"], args=cfg.get("args") or [], env=subprocess_env(cfg))
        streams = await self._stack.enter_async_context(stdio_client(params))
        return streams[0], streams[1]

    async def __aexit__(self, *exc):
        if self._stack:
            await self._stack.aclose()

    async def _call(self, tool: SearchTool, args: dict) -> str:
        res = await asyncio.wait_for(tool.session.call_tool(tool.name, args), timeout=self.timeout)
        text = result_text(res)
        if getattr(res, "isError", False) or getattr(res, "is_error", False):
            raise RuntimeError(text[:200] or "MCP 工具返回错误")
        return text

    async def search(self, query: str, n: int = 5) -> dict:
        query = (query or "").strip()[:120]
        if not query:
            return {"error": "空查询"}
        now = time.monotonic()
        if (hit := self._cache.get(query)) and now - hit[0] < 1800:
            return hit[1]
        if not self.tools:
            return {"error": "没有可用的搜索 MCP（在 mcp.json 里配置 Tavily/Brave/博查/秘塔/SearXNG 等）"}
        errors = []
        for tool in self.tools[:3]:
            self.calls += 1
            try:
                text = await self._call(tool, build_args(tool.schema, query, n))
            except Exception as e:
                errors.append(f"{tool.full_name}: {str(e)[:80]}")
                continue
            hits = parse_hits(text, n)
            if hits:
                out = {"engine": tool.full_name, "hits": hits}
                self._cache[query] = (now, out)
                if len(self._cache) > 256:
                    self._cache.popitem(last=False)
                return out
            errors.append(f"{tool.full_name}: 无结果")
        return {"error": "；".join(errors)}
