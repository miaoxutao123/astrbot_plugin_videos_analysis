# Bili Scholar · B站知识查找与分析

用一句话提问，从 B站 视频里快速拿到**准确、可追溯**的知识：自动找视频 → 读字幕 → 提炼要点 → 热评纠错 + 搜索 MCP 交叉验证 → 每条结论都带 `[V1 03:12]` 出处（可点开跳到视频对应时间）。

独立应用，不依赖 AstrBot。可作为命令行工具、交互式对话，或作为 MCP 服务器接入 Claude Code。附带一套**可复现的评测**，用来量化“看视频 + 交叉验证”到底让回答准了多少。

## 快速开始

```bash
cd apps/bili_scholar
pip install -e ".[dev]"

ant auth login                 # 或 export ANTHROPIC_API_KEY=...
export BILI_COOKIE="SESSDATA=..."   # 强烈建议：B站未登录时字幕接口基本不返回字幕
cp mcp.example.json mcp.json   # 配置一个搜索 MCP（Tavily / Brave / 博查 / 秘塔 / SearXNG…），用于交叉验证

bili-scholar doctor            # 检查：模型、B站搜索与字幕、语音转写、搜索 MCP
bili-scholar ask "光合作用释放的氧气是从哪里来的？"
bili-scholar chat              # 研究后可以继续追问：“第2个视频里光反应那段再讲细一点”
```

可选：没有字幕的视频用语音转写（硅基流动的 SenseVoice 免费）：
`export ASR_BASE_URL=https://api.siliconflow.cn/v1 ASR_API_KEY=sk-...`（需要 ffmpeg）。

模型默认 `claude-opus-5-5`（`BILI_SCHOLAR_LLM=anthropic:claude-opus-5-5@high` 可调 effort）；
也支持任何 OpenAI 兼容服务：`BILI_SCHOLAR_LLM=openai:deepseek-chat OPENAI_BASE_URL=https://api.deepseek.com OPENAI_API_KEY=...`。

## 在 Claude Code 里用

```bash
claude mcp add bili-scholar -- bili-scholar mcp
```

提供 `bili_research`（完整研究）、`bili_ask`（追问）、`bili_search`（搜视频）、`bili_transcript`（读某段字幕，用来核对引用）四个工具。

## 工作流程

| 步骤 | 做什么 | 为准确性做了什么 |
|---|---|---|
| 规划 | 模型把问题拆成 2~3 个搜索词 + 3~5 个子问题 | 多角度搜索，避免只看到一种说法 |
| 找视频 | 搜索 → 合并去重 → 打分（标题相关度、播放量、**收藏/播放比**、时长）→ 模型从前 12 个里挑 k 个 | 优先专业讲解、不同作者，避开标题党 |
| 读字幕 | 知识库缓存 → B站字幕（不下载视频）→ 语音转写 | 只用视频真实讲的内容；同时取**热门评论** |
| 检索 | 字幕切成 ~60 秒窗口，按与问题/子问题的重合度挑片段 | 控制 token，且每段都带时间戳 |
| 提炼 | 每个视频并行提炼 ≤6 条知识点：时间戳、事实/观点/步骤、是否可核查、**是否被评论区质疑** | 观点和事实分开；热评指出的错误被标记 |
| 验证 | 被质疑的说法优先，然后是可核查的事实，逐条用搜索 MCP 搜，一次调用批量判定 ✅⚠️❌❔ | 网页资料独立核对；字面相近的说法只标“相关”，由成文模型判断一致还是矛盾 |
| 成文 | 结论 → 要点（引用 + 验证标记）→ 分歧与注意；来源与参考网页由代码追加 | 被否定/被质疑/个人观点不进结论 |

## 评测与审计

```bash
# 第一次：联网录制数据源（B站 + 网页搜索），同时跑评测
bili-scholar eval --out runs/v1 --record runs/v1/cassette.json
# 之后改提示词/换模型：回放同一份数据，只有模型行为在变，结果可直接对比
bili-scholar eval --out runs/v2 --replay runs/v1/cassette.json
```

- 数据集 `evals/knowledge_qa.jsonl`：24 道跨领域知识题（物理、生物、医学、地理、计算机、经济、历史），每题有参考关键事实和常见误区。
- 三组对照：`closed_book`（模型直接答）/ `videos_only`（看视频，不联网验证，与 full 用同一批视频）/ `full`（完整流程）。
- 指标：关键事实召回、事实错误率、误区采信率/纠正率、引用忠实度（引用时间点的字幕是否支持该句）、引用有效率、来源字幕覆盖率、耗时 P50/P90、模型调用与 token、搜索次数；组间差异给出配对 bootstrap 95% 置信区间。
- 输出：`report.md`（报告）、`summary.json`、`raw.jsonl`（逐题全部数据）、`audit_pack.md`（评审抽查包：逐条复核评审模型的判断，计算评审一致率）。

评审模型默认 `claude-opus-5-5@high`，建议换成与被测模型不同的模型（`--judge`）。审计流程见 [CLAUDE.md](CLAUDE.md)。

## 局限

- 字幕依赖 B站 登录 cookie；没有字幕且没配语音转写的视频会被跳过（报告里会说明）。
- 交叉验证的质量取决于所接搜索 MCP 的结果质量；“❔未找到依据”不等于说法错误。
- 评测题目数较少，置信区间较宽；结论以区间是否跨 0 为准。
