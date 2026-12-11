# Bili Scholar：给 Claude Code 的说明

独立的 B站 知识查找与分析应用（不依赖 AstrBot）。代码在 `bili_scholar/`，评测在 `bili_scholar/evals/` 和 `evals/`。

## 开发

- 测试：`python -m pytest -q`（全部离线：假 B站、假模型、真实 stdio 搜索 MCP 子进程）
- 改流水线（`pipeline.py`）的提示词或逻辑后，必须用回放跑一次评测，对比改动前后的 `summary.json`，不能只看单个例子。
- `bili_scholar/guard.py`（引用校验、验证标记校验、外部文本隔离、评审盲化）与插件的 `services/answer_guard.py` 必须逐字节一致，
  改一处就复制到另一处（两边测试都会检查）。
- 搜索 MCP 子进程默认不继承代理变量；需要代理时在 `mcp.json` 该服务器下写 `"inherit_env": ["HTTPS_PROXY"]`。
- 不要在代码里写任何密钥；B站 cookie、模型密钥、搜索 MCP 密钥都走环境变量或 `mcp.json`（已在 .gitignore）。

## 审计流程（评估“回答是否准确”）

1. **检查配置**：`bili-scholar doctor`，四项都应为 ✅（B站字幕需要 `BILI_COOKIE`，交叉验证需要 `mcp.json` 里有搜索 MCP）。
2. **跑评测并录制**：`bili-scholar eval --out runs/<日期> --record runs/<日期>/cassette.json`
   - 先用 `--limit 3` 试跑，确认无报错、成本可接受，再跑全量。
   - 调参时只跑 `--split tune`，最后用 `--split holdout` 报告；评审最好用不同厂商的模型（`--judge openai:<模型>`，
     或设置 `BILI_SCHOLAR_JUDGE_MODEL` + `OPENAI_BASE_URL/OPENAI_API_KEY`），同家族时报告会标出警告。
   - 报告的“可靠性计数”里：评审失败题数 > 0 时对应指标为空、不计入均值；“被拦下的无效引用 / 被去掉的无依据验证标记”
     说明成文模型在编造出处，即使用户看到的已被拦下，也要查原因。
   - UP主观点、近期内容这类题模型和网页常识都答不了，用 `evals/bili_specific.template.jsonl` 由人看参考视频后补写标准答案。
3. **读报告**：`runs/<日期>/report.md`。重点：
   - full 相对 closed_book 的“关键事实召回 / 事实错误率 / 误区采信率”差值及 95% CI 是否跨 0；
   - full 相对 videos_only 的差值 = 网页交叉验证的净贡献；
   - 引用忠实度 < 90% 说明提炼或成文在“编造出处”，要查 raw.jsonl 里 grounding 为 unsupported 的条目；
   - 来源有字幕比例低 → 结论不可信（多半是没配 cookie / 转写）。
4. **复核评审本身**：打开 `audit_pack.md`，逐条对照回答原文判断评审标签是否正确（✔/✘）。
   需要时用 `bili_transcript` 工具或 `raw.jsonl` 里的来源字幕核对引用。算出评审一致率；低于 85% 时模型打分的指标不可信，先修评审。
5. **抽查失败案例**：从 raw.jsonl 里找 fact_contradiction > 0 或 misconception_rate > 0 的 full 结果，
   判断错误来源：视频本身讲错（热评/网页核查是否发现）、提炼误读、成文时丢掉了 ❌ 标记，还是评审误判。
6. **写审计结论**：每项结论都要附数据（指标值、CI、题号），区分“已证实”与“推测”。

## 改进时的做法

- 用回放 cassette 做对比实验：同一份数据只改一处（提示词 / 模型 / 参数），比较 summary.json。
- 把数据集按 id 分成调参集和保留集，只在调参集上迭代，最后在保留集上报告，避免对 24 道题过拟合。
- 新增题目时：关键事实要写成可独立判断的短句，并确认是公认事实；常见误区写成“错误说法”本身。
