"""
借用 AstrBot 里已经接入的“搜索类 MCP 服务”做网页搜索，用于交叉验证视频里的说法

不内置任何搜索引擎、也不需要单独的密钥：用户在 AstrBot 的 MCP 面板里接上任意搜索 MCP
（Tavily / Brave / Exa / Bing / 博查 / 秘塔 / SearXNG / DuckDuckGo / 智谱 web-search …），这里自动发现并调用。

- 发现：遍历 FunctionToolManager.func_list 里的 MCPTool（带 mcp_client / mcp_tool 属性），
  配置了 research_search_tools 就只用配置的（全名、MCP 原名或服务器名都行），否则按名称/描述识别“搜索”工具
- 调参：读工具的 inputSchema，自动找“查询词”字段（query / q / keyword …）和“条数”字段；
  还有其他必填且没有默认值的字段的工具直接跳过，避免乱填
- 结果：CallToolResult 的文本内容 → 尽量解析成 [{title, url, snippet}]，解析不了就保留原文节选
- 只读：只会调用被识别为“搜索”的工具，不会调用其他 MCP 工具
"""

import asyncio
import json
import re
import time
from collections import OrderedDict
from datetime import timedelta

from astrbot.api import logger

_SEARCH_HINT = re.compile(
    r"search|搜索|检索|web|tavily|bing|google|brave|exa|serp|duckduckgo|ddg|baidu|bocha|博查|metaso|秘塔|searx|jina|perplexity",
    re.I,
)
# 明显不是“网页搜索”的工具：抓取单页、图片、代码仓库、本地文件、地图等
_NOT_SEARCH = re.compile(r"fetch|crawl|scrape|extract|screenshot|image|img|map|github|repo|file|code|memory|calendar|mail", re.I)
QUERY_KEYS = ("query", "q", "search_query", "searchQuery", "keyword", "keywords", "search_term", "term", "question", "text", "input", "prompt")
COUNT_KEYS = ("max_results", "maxResults", "num_results", "numResults", "count", "limit", "top_k", "topK", "num", "size")
_URL = re.compile(r"https?://[^\s\"'<>)\]}，。]+")

_CACHE: "OrderedDict[str, tuple[float, dict]]" = OrderedDict()
_CACHE_TTL = 1800
_CACHE_MAX = 128


def _schema(tool) -> dict:
    sch = getattr(tool, "parameters", None) or getattr(getattr(tool, "mcp_tool", None), "inputSchema", None) or {}
    return sch if isinstance(sch, dict) else {}


def _is_mcp_tool(tool) -> bool:
    return getattr(tool, "mcp_client", None) is not None and getattr(tool, "mcp_tool", None) is not None


def _names(tool) -> set[str]:
    raw = getattr(tool.mcp_tool, "name", "") or ""
    return {n.lower() for n in (tool.name, raw, getattr(tool, "mcp_server_name", "") or "") if n}


def build_args(tool, query: str, n: int = 5) -> dict | None:
    """按工具的 inputSchema 拼参数；不认识的必填字段（且无默认值）→ 返回 None 表示这个工具用不了。"""
    sch = _schema(tool)
    props: dict = sch.get("properties") or {}
    required = set(sch.get("required") or [])
    qkey = next((k for k in QUERY_KEYS if k in props), None)
    if qkey is None:  # 没有常见名字时，取第一个必填的字符串字段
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


def discover(plugin) -> list:
    """可用的搜索 MCP 工具（优先级从高到低）。"""
    try:
        mgr = plugin.context.get_llm_tool_manager()
        tools = [t for t in getattr(mgr, "func_list", []) or [] if _is_mcp_tool(t) and getattr(t, "active", True)]
    except Exception as e:
        logger.info(f"[mcp_search] 读取 MCP 工具失败: {e}")
        return []
    wanted = [w.strip().lower() for w in re.split(r"[,，\s]+", str(plugin.config.get("research_search_tools", "") or "")) if w.strip()]
    if wanted:
        picked = [t for t in tools if _names(t) & set(wanted)]
        return [t for t in picked if build_args(t, "test") is not None]

    def score(t) -> int:
        name = " ".join(_names(t))
        desc = (getattr(t, "description", "") or "")[:300]
        if _NOT_SEARCH.search(name):
            return -1  # 记忆/文件/代码库里的“search”不是网页搜索
        s = 0
        if "search" in name or "搜索" in name:
            s += 3
        if re.search(r"web|网页|联网|internet", name + desc, re.I):
            s += 1
        if _SEARCH_HINT.search(name):
            s += 2
        if _SEARCH_HINT.search(desc):
            s += 1
        if re.search(r"news|image|video|academic|scholar", name, re.I):
            s -= 1  # 专项搜索排后面
        return s

    ranked = sorted(((score(t), t) for t in tools), key=lambda x: -x[0])
    return [t for s, t in ranked if s >= 2 and build_args(t, "test") is not None]


def describe(plugin) -> list[str]:
    return [t.name for t in discover(plugin)]


def _result_text(res) -> str:
    """CallToolResult → 文本（兼容 structuredContent / 纯字符串）。"""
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
    return {"title": str(title)[:80], "url": str(url)[:300], "snippet": re.sub(r"\s+", " ", str(snippet))[:400]}


def parse_hits(text: str, n: int = 5) -> list[dict]:
    """把各家搜索 MCP 五花八门的返回尽量统一成 [{title, url, snippet}]。"""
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
                if isinstance(v, dict):  # Bing: webPages.value / Brave: web.results
                    v = v.get("value") or v.get("results")
                if isinstance(v, list):
                    data = v
                    break
        if isinstance(data, list):
            hits = [h for h in (_hit(d) for d in data if isinstance(d, dict)) if h]
            if hits:
                return hits[:n]
    # Markdown / 纯文本：按空行分块，每块取第一个链接
    hits = []
    for block in re.split(r"\n\s*\n|\n(?=\d+[.、)]\s)|\n(?=#+\s)|\n(?=-{3,})", text):
        block = block.strip()
        if not block:
            continue
        m = _URL.search(block)
        first = block.splitlines()[0]
        title = re.sub(r"^[#\-*\d.、)\s]*(title[:：]\s*)?", "", first, flags=re.I)[:80]
        body = _URL.sub("", "\n".join(block.splitlines()[1:]) or block)
        hits.append({"title": title, "url": m.group(0) if m else "", "snippet": re.sub(r"\s+", " ", body).strip()[:400]})
        if len(hits) >= n:
            break
    return hits


async def call_tool(tool, args: dict, timeout: float = 30) -> str:
    res = await asyncio.wait_for(
        tool.mcp_client.call_tool_with_reconnect(
            tool_name=tool.mcp_tool.name, arguments=args, read_timeout_seconds=timedelta(seconds=timeout),
        ),
        timeout=timeout + 5,
    )
    text = _result_text(res)
    if getattr(res, "isError", False) or getattr(res, "is_error", False):  # mcp 1.x / 2.x 字段名不同
        raise RuntimeError(text[:200] or "MCP 工具返回错误")
    return text


async def web_search(plugin, query: str, n: int = 5, timeout: float = 30) -> dict:
    """
    返回 {"engine": 工具名, "hits": [...]}；没有可用工具时 {"error": ...}。
    同一查询 30 分钟内直接复用结果（研究时多个说法常会搜到同一个词）。
    """
    query = (query or "").strip()[:120]
    if not query:
        return {"error": "空查询"}
    now = time.monotonic()
    if (hit := _CACHE.get(query)) and now - hit[0] < _CACHE_TTL:
        _CACHE.move_to_end(query)
        return hit[1]
    tools = discover(plugin)
    if not tools:
        return {"error": "没有可用的搜索 MCP（在 AstrBot 的 MCP 面板接入 Tavily/Brave/博查/秘塔 等搜索服务即可）"}
    errors = []
    for tool in tools[:3]:
        args = build_args(tool, query, n)
        try:
            text = await call_tool(tool, args, timeout)
        except Exception as e:
            errors.append(f"{tool.name}: {str(e)[:80]}")
            logger.info(f"[mcp_search] {tool.name} 搜索失败: {e}")
            continue
        hits = parse_hits(text, n)
        if hits:
            out = {"engine": tool.name, "hits": hits}
            _CACHE[query] = (now, out)
            if len(_CACHE) > _CACHE_MAX:
                _CACHE.popitem(last=False)
            return out
        errors.append(f"{tool.name}: 无结果")
    return {"error": "；".join(errors) or "搜索无结果"}
