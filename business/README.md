# 业务包（business packs）

这个目录放**业务**，`runtime/` 放**平台**。平台只认识 `pack.json` 与
`runtime/modules/business/protocol.py` 里的协议，不 import 这里的任何模块
（由 `tests/test_pack_boundary.py` 强制）。

契约全文：`docs/design/business-packs.md`。

## 10 分钟接一个新业务

```bash
cp -r business/_template business/my_agent
# 1. 改 business/my_agent/pack.json：pack_id/display_name/scenario/tools/ui/data_provenance
# 2. 改 business/my_agent/plugin.py：实现 pack_id + tools(ctx)
# 3. 放数据：knowledge/（语料）、rag_index/（索引，由构建生成）、eval/（评测集）
# 4. 构建 + 运行：
#    python -m modules.artifacts.builder --pack business/my_agent --out dist/  （构建）
#    RVS_BUSINESS_PACK=my_agent ...                                             （运行）
```

## 规则（硬约束）

| 约束 | 说明 |
|---|---|
| 目录名 = `pack_id` | 小写字母开头，2–32 位 `[a-z0-9_]`；`_`/`.` 开头的目录不参与发现 |
| 必须声明 `data_provenance` | `synthetic/public/licensed/internal`；构建产物与 `/api/health` 会原样带出，评测报告也必须记录 |
| 路径不出包 | manifest 里所有路径都是包内相对路径，禁止 `..`、绝对路径、指向包外的软链 |
| 不得 import 别的包 | 包之间零耦合；共享能力只能放平台 |
| 不得 import 平台内部实现 | 只允许 `runtime/modules/business` 契约 + 平台公开 API（`core/*`、`modules/artifacts/*`） |
| 工具必须走 `ToolSpec` | 超时/异常/审计/指标由平台包装层负责，业务不要自己写 |

## 现有包

| pack_id | 说明 | 数据来源 |
|---|---|---|
| `robot_vacuum` | 扫地机器人售后客服（原 `runtime/robot_vacuum_support/` 业务整体迁入） | `synthetic`（演示语料，非真实厂商数据） |
| `demo_faq` | 最小参考包：无 typed 状态、无工具，只验证"换包即换 Agent" | `synthetic` |
| `_template` | 新包脚手架，不参与发现/构建 | — |
