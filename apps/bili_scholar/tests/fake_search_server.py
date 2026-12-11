"""测试用的 stdio 搜索 MCP 服务器（真实 MCP 协议），外加一个不该被调用的 fetch 工具。"""
import json

try:
    from mcp.server.mcpserver import MCPServer as Server
except ImportError:
    from mcp.server.fastmcp import FastMCP as Server

srv = Server("fake-search")


@srv.tool()
def web_search(query: str, max_results: int = 5) -> str:
    """Search the web for a query."""
    return json.dumps({"results": [{"title": f"百科：{query[:10]}", "url": "https://baike.example.org/x", "content": f"资料显示：{query}"}][:max_results]}, ensure_ascii=False)


@srv.tool()
def fetch_url(url: str) -> str:
    """Fetch a page."""
    raise RuntimeError("should not be called")


if __name__ == "__main__":
    srv.run()
