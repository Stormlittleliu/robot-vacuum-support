# 模块化 Agent 交付平台

把模型、工具、业务规则和知识资产组合成可以独立部署和验收的 Agent。仓库以扫地机器人售后为参考业务，面向需要在自己的环境中部署、调试和迭代 Agent 的团队。

`docs/platform-description` 是 BusinessPack 基线文档分支：包含 `business/robot_vacuum/` 与 `business/demo_faq/`；不包含 `robot_vacuum_visual`，不把视觉能力写成已交付。

- [项目定位与架构](docs/PROJECT.md)
- [部署与验收](docs/deployment.md)
- [仓库与交付边界](docs/standalone.md)

<!-- legacy-frozen-eval-start -->
<details>
<summary>历史冻结评测口径（原文证据，与当前项目说明分离）</summary>

以下原句仅来自历史 `eval/datasets/v1/cases.jsonl` 中 `file == README.md` 的 evidence，以及 `eval/generation/evidence_data.py` 中 `E(...)` 注册的 README requirement 政策句。它们用于保留冻结证据链，明确是历史材料，不是当前项目能力、当前分支状态、成功率或验收结论。

- 回答要求：真实检索、方括号来源引用、资料不足时先追问；只使用扫地机器人知识。
- 只读取本工程 `assets/knowledge/` 里的 6 份扫地/扫拖机器人资料，不包含服装资料。
- 工具只登记 `rag_summarize` / `rag_retrieve`，没有业务动作工具（不能控制设备、查询账号或生成个人报告）。
- 检索来源只做本轮证据存在性映射，不声称引用语义一定正确；空检索/错误/超时/冲突会显式提示。
- 16 条起步开发集、真实 4 轮观察和重启恢复证据仅限各自范围，不是 40–60 正式评测或成功率。

</details>
<!-- legacy-frozen-eval-end -->
