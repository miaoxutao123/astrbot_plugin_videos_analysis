"""
LLM 工具 video_research 的实现：research / ask / sources

研究一次要搜索、下载转写好几个视频再多次调用模型，常常超过 AstrBot 的工具超时（默认 120 秒）。
所以和长视频 watch 一样：先等 research_sync_seconds 秒，来得及就直接返回报告；
来不及就让它在后台继续跑，跑完把报告推送到当前会话，工具这边立刻返回“正在研究”。
同一会话同时只跑一个研究任务，防止模型重复调用把机器压垮。
"""

import asyncio

from astrbot.api import logger

from ..services import research_service as rs

_RUNNING: dict[str, asyncio.Task] = {}


def _bool(v, default: bool) -> bool:
    s = str(v or "").strip().lower()
    if not s:
        return default
    return s not in ("0", "false", "no", "off", "否", "不", "关", "不用", "关闭")


async def video_research(plugin, event, action: str, question: str = "", videos: str = "", platform: str = "",
                         depth: str = "", verify: str = "") -> dict:
    action = (action or "research").strip().lower()
    umo = event.unified_msg_origin
    if action == "sources":
        return rs.list_sources(event)
    if not question.strip():
        return {"error": "需要 question（用户想了解的问题）"}
    depth = depth if depth in ("fast", "deep") else "auto"

    if action == "ask":
        coro = rs.ask(plugin, event, question, videos, verify_on=_bool(verify, False))
        label = "追问"
    elif action == "research":
        if (t := _RUNNING.get(umo)) and not t.done():
            return {"status": "busy", "message": "上一个研究还在进行，完成后会自动发到聊天里。请告诉用户稍等，不要重复调用。"}
        coro = rs.research(plugin, event, question, videos, platform, depth,
                           verify_on=_bool(verify, bool(plugin.config.get("research_verify_default", True))))
        label = "研究"
    else:
        return {"error": "action 只能是 research / ask / sources"}

    task = asyncio.create_task(coro)
    if action == "research":
        _RUNNING[umo] = task
        task.add_done_callback(lambda t: _RUNNING.pop(umo, None) if _RUNNING.get(umo) is t else None)
    sync_s = float(plugin.config.get("research_sync_seconds", 90) or 90)
    done, _ = await asyncio.wait({task}, timeout=sync_s)
    if done:
        try:
            res = task.result()
        except Exception as e:
            logger.warning(f"[research] {label}失败: {e}")
            return {"error": f"{label}失败：{str(e)[:200]}"}
        if res.get("status") == "done":
            res["tip"] = "把 report/answer 转述给用户：保留 [V1 03:12] 引用、验证标记和链接，不要编造报告里没有的内容"
        return res

    async def push():
        try:
            res = await task
            text = res.get("report") or res.get("answer") or f"{label}没有结果：{res.get('error', '未知原因')}"
            if res.get("report"):
                text = f"📚 研究完成：{question}\n\n{text}"
        except Exception as e:
            text = f"{label}「{question[:30]}」时出错了：{e}"
        await plugin.creator_ops._send(umo, text)

    asyncio.create_task(push())
    return {"status": "researching_in_background",
            "message": f"{label}需要搜索并看多个视频，已在后台进行，完成后会把带引用的总结直接发到聊天里（通常 1~5 分钟）。"
                       "请告诉用户稍等，不要重复调用。"}
