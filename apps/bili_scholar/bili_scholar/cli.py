"""
命令行：
  bili-scholar ask "量子计算的原理是什么"            研究一个问题（--json 输出结构化结果）
  bili-scholar chat                                   交互：先提问研究，之后追问；/new 新问题 /sources 来源 /verify 追问时联网核对
  bili-scholar eval --out runs/v1 [--record c.json]   跑评测（closed_book / videos_only / full 三组对比）
  bili-scholar doctor                                 检查模型、B站登录、语音转写、搜索 MCP 配置
  bili-scholar mcp                                    作为 MCP 服务器运行（给 Claude Code 等用）

环境变量：
  BILI_SCHOLAR_LLM      模型，默认 anthropic:claude-opus-5-5（也可 openai:deepseek-chat，需 OPENAI_BASE_URL/OPENAI_API_KEY）
  BILI_SCHOLAR_JUDGE    评测用的评审模型，默认 anthropic:claude-opus-5-5@high（建议与被测模型不同）
  BILI_COOKIE           B站 cookie（至少 SESSDATA；没有登录时字幕接口基本拿不到字幕）
  ASR_BASE_URL / ASR_API_KEY / ASR_MODEL   没字幕时的语音转写（OpenAI 兼容，如硅基流动）
  BILI_SCHOLAR_MCP      搜索 MCP 配置文件，默认 ./mcp.json（与 Claude Code 的 .mcp.json 同格式）
  BILI_SCHOLAR_HOME     数据目录（知识库等），默认 ~/.bili_scholar
"""

import argparse
import asyncio
import json
import logging
import os
import sys
from contextlib import asynccontextmanager

from .asr import OnlineASR
from .bilibili import BiliClient
from .cassette import Cassette, RecordedBili, RecordedSearch
from .llm import make_llm
from .pipeline import Config, KnowledgeBase, Researcher
from .websearch import WebSearch

HOME = os.path.expanduser(os.environ.get("BILI_SCHOLAR_HOME", "~/.bili_scholar"))


@asynccontextmanager
async def build(llm_spec=None, cassette: Cassette | None = None, kb_path: str | None = None, cfg: Config | None = None,
                mcp_config: str | None = None):
    live = not (cassette and cassette.mode == "replay")
    bili = BiliClient(os.environ.get("BILI_COOKIE", "")) if live else None
    search = WebSearch.from_config(mcp_config) if live else None
    try:
        if search:
            await search.__aenter__()
        b, s = bili, search
        if cassette and cassette.mode != "live":
            b, s = RecordedBili(bili, cassette), RecordedSearch(search, cassette)
        kb = KnowledgeBase(kb_path if kb_path is not None else os.path.join(HOME, "kb.json"))
        yield Researcher(make_llm(llm_spec), b, s, OnlineASR.from_env() if live else None, kb, cfg or Config())
    finally:
        if cassette:
            cassette.save()
        if search:
            await search.__aexit__(None, None, None)
        if bili:
            await bili.aclose()


def _cfg(a) -> Config:
    return Config(max_videos=a.videos_n, verify_max=a.verify_max, excerpt_chars=a.excerpt_chars)


async def cmd_ask(a):
    async with build(a.llm, cfg=_cfg(a)) as r:
        res = await r.research(a.question, videos=a.videos or None, verify=not a.no_verify)
    if a.json:
        print(json.dumps(res, ensure_ascii=False, indent=1))
    else:
        print(res.get("report") or f"失败：{res.get('error')}\n{'；'.join(res.get('notes') or [])}")
        if a.verbose and res.get("trace"):
            print("\n[trace]", json.dumps(res["trace"], ensure_ascii=False))


async def cmd_chat(a):
    async with build(a.llm, cfg=_cfg(a)) as r:
        session, verify = None, False
        print("Bili Scholar —— 输入问题开始研究；之后可以继续追问。/new 新问题  /sources 来源  /verify 切换追问联网核对  /quit 退出")
        while True:
            try:
                line = input("\n你> ").strip()
            except (EOFError, KeyboardInterrupt):
                break
            if not line:
                continue
            if line in ("/quit", "/exit"):
                break
            if line == "/new":
                session = None
                print("好的，下一个问题会重新搜索视频。")
                continue
            if line == "/verify":
                verify = not verify
                print(f"追问时联网核对：{'开' if verify else '关'}")
                continue
            if line == "/sources":
                for b in (session or {}).get("bvids", []):
                    e = r.kb.get(b) or {}
                    print(f"- {e.get('title', b)} {e.get('url', '')}")
                continue
            if session is None:
                print("🔎 搜索视频、读字幕、提炼、交叉验证中…")
                res = await r.research(line)
                print(res.get("report") or f"失败：{res.get('error')}")
                session = res.get("session")
            else:
                res = await r.ask(line, session, verify=verify)
                print(res.get("answer") or f"失败：{res.get('error')}")


def _default_judge() -> str:
    """评审尽量与被测模型不同家族：配置了 OpenAI 兼容接口和 BILI_SCHOLAR_JUDGE_MODEL 时用它，否则用 Claude 并在报告里标注同家族。"""
    if os.environ.get("OPENAI_BASE_URL") and os.environ.get("OPENAI_API_KEY") and os.environ.get("BILI_SCHOLAR_JUDGE_MODEL"):
        return "openai:" + os.environ["BILI_SCHOLAR_JUDGE_MODEL"]
    return "anthropic:claude-opus-5-5@high"


async def cmd_eval(a):
    from .evals.runner import CONFIGS, evaluate, load_dataset

    cassette = None
    if a.replay:
        cassette = Cassette(a.replay, "replay")
    elif a.record:
        cassette = Cassette(a.record, "record")
    data = load_dataset(a.dataset, a.limit, a.ids.split(",") if a.ids else None, split=a.split)
    configs = tuple(a.configs.split(",")) if a.configs else CONFIGS
    # 评测用独立的知识库，避免被日常使用的缓存影响；回放模式下字幕来自 cassette
    kb_path = os.path.join(a.out, "kb.json")
    async with build(a.llm, cassette=cassette, kb_path=kb_path, cfg=_cfg(a)) as r:
        judge = None if a.no_judge else make_llm(a.judge or os.environ.get("BILI_SCHOLAR_JUDGE") or _default_judge())
        summary = await evaluate(r, judge, data, a.out, configs, use_judge=not a.no_judge)
    print(f"\n完成：{a.out}/report.md")
    for cfg, m in summary["configs"].items():
        print(f"  {cfg:<11} 召回 {m.get('fact_recall') if m.get('fact_recall') is None else round(m['fact_recall'] * 100)}%"
              f"  错误 {m.get('fact_contradiction') if m.get('fact_contradiction') is None else round(m['fact_contradiction'] * 100)}%"
              f"  P50 {m.get('seconds_p50')}s")


async def cmd_doctor(a):
    ok = True

    def line(good, name, detail):
        nonlocal ok
        ok &= good
        print(f"{'✅' if good else '⚠️ '} {name}：{detail}")

    try:
        llm = make_llm(a.llm)
        text = await llm.complete("只回复：OK", purpose="doctor", max_tokens=200)
        line(bool(text), "模型", f"{llm.name} {'可用' if text else '调用失败（看日志）'}")
    except Exception as e:
        line(False, "模型", str(e))
    bili = BiliClient(os.environ.get("BILI_COOKIE", ""))
    try:
        items = await bili.search("光合作用", limit=3)
        line(bool(items), "B站搜索", f"可用（示例：{items[0]['title'][:20]}）" if items else "无结果")
        if items:
            subs = await bili.subtitle(items[0]["bvid"])
            line(bool(subs) or bili.logged_in, "B站字幕",
                 f"{'已登录' if bili.logged_in else '未登录'}；示例视频字幕 {len(subs)} 段" +
                 ("" if bili.logged_in else "（未登录时字幕接口通常不返回，设置 BILI_COOKIE=\"SESSDATA=...\"）"))
    except Exception as e:
        line(False, "B站", str(e))
    finally:
        await bili.aclose()
    asr = OnlineASR.from_env()
    line(asr is not None, "语音转写", "已配置" if asr else "未配置（没字幕的视频会被跳过；可设 ASR_BASE_URL/ASR_API_KEY）")
    async with WebSearch.from_config(a.mcp) as ws:
        line(ws.available, "搜索 MCP", "、".join(t.full_name for t in ws.tools) if ws.available else
             f"未找到搜索工具（{a.mcp or os.environ.get('BILI_SCHOLAR_MCP', 'mcp.json')}）{'；'.join(ws.errors)}")
    sys.exit(0 if ok else 1)


def cmd_mcp(a):
    from .mcp_server import serve

    serve(a.llm)


def main(argv=None):
    p = argparse.ArgumentParser(prog="bili-scholar", description="B站 知识查找与分析")
    p.add_argument("--llm", help="模型，如 anthropic:claude-opus-5-5 或 openai:deepseek-chat")
    p.add_argument("-v", "--verbose", action="store_true")
    p.add_argument("--videos-n", type=int, default=3, help="每次看几个视频")
    p.add_argument("--verify-max", type=int, default=5, help="最多核查几条说法")
    p.add_argument("--excerpt-chars", type=int, default=3000, help="每个视频送给模型的字幕字数")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("ask", help="研究一个问题")
    s.add_argument("question")
    s.add_argument("--videos", nargs="*", help="指定视频（BV号/链接），不搜索")
    s.add_argument("--no-verify", action="store_true", help="不做网页交叉验证")
    s.add_argument("--json", action="store_true")
    sub.add_parser("chat", help="交互式研究与追问")

    s = sub.add_parser("eval", help="跑评测")
    s.add_argument("--dataset", default=os.path.join(os.path.dirname(__file__), "..", "evals", "knowledge_qa.jsonl"))
    s.add_argument("--out", required=True)
    s.add_argument("--configs", help="逗号分隔：closed_book,videos_only,full")
    s.add_argument("--limit", type=int)
    s.add_argument("--ids", help="只跑这些题，逗号分隔")
    s.add_argument("--split", choices=["tune", "holdout"], help="只跑调参集或保留集（默认全部）")
    s.add_argument("--record", help="录制数据源到 cassette 文件")
    s.add_argument("--replay", help="从 cassette 回放数据源（不联网）")
    s.add_argument("--judge", help="评审模型；默认优先用 openai:$BILI_SCHOLAR_JUDGE_MODEL（与被测模型不同家族），否则 anthropic:claude-opus-5-5@high")
    s.add_argument("--no-judge", action="store_true", help="只算确定性指标")

    s = sub.add_parser("doctor", help="检查配置")
    s.add_argument("--mcp", help="搜索 MCP 配置文件")
    sub.add_parser("mcp", help="作为 MCP 服务器运行")

    a = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO if a.verbose else logging.WARNING, format="%(levelname)s %(message)s")
    if a.cmd == "mcp":
        return cmd_mcp(a)
    asyncio.run({"ask": cmd_ask, "chat": cmd_chat, "eval": cmd_eval, "doctor": cmd_doctor}[a.cmd](a))


if __name__ == "__main__":
    main()
