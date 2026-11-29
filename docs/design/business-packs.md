# 业务包（Business Pack）契约 —— 让任何预设业务 Agent 插进来用

> 目的：当前仓库把「扫地机器人售后客服」的业务逻辑（typed 状态机、追问策略、领域数据、语料、评测）和平台（运行时、发布、观测、安全）长在了一起。要支持**任意预设业务 Agent**接入，业务必须成为一个可插拔的 **pack**，平台只认契约、不认业务。
>
> 一句话验收：**换一个 `RVS_BUSINESS_PACK` + 构建一次，同一个平台就变成另一个业务 Agent，且平台代码零改动。**

## 0. 分层（硬边界）

| 层 | 目录 | 允许依赖 | 禁止 |
|---|---|---|---|
| 平台 platform | `runtime/modules/**`、`runtime/core/**`、`product_ui/`、`deploy/`、`docker/` | 只依赖「业务包契约」（`runtime/modules/business/` 里的 Protocol/数据类） | **不得 import 任何 `business.<id>` 的模块**；不得硬编码场景名/业务字段 |
| 业务包 pack | `business/<pack_id>/**` | 可依赖平台公开 API（`core/*`、`modules/artifacts`、契约类） | 不得 import 其他 pack；不得写平台内部实现细节 |
| 运维 ops | `E:\k8s-tools\cloud`、`/etc/rvs`、服务器 | 只通过 `pack.json` 与构建产物交互 | 不在运维侧判断业务字段 |

边界由测试强制：`tests/test_pack_boundary.py` 用 AST 扫描 `runtime/`（排除 `runtime/modules/business/`）不得出现 `business.` 开头或已知 pack 模块名的 import；反向扫描每个 pack 不得 import 其他 pack。

## 1. Pack 目录形状

```
business/
  README.md                     # 如何新写一个 pack（10 分钟上手）
  robot_vacuum/                 # 示例包（现有售后客服业务搬到这里）
    pack.json                   # 唯一清单（见 §2）
    __init__.py
    plugin.py                   # 实现 BusinessPack 协议（见 §3）
    state.py interpretation.py questions.py routing.py diagnostic_scope.py actions.py evidence.py execution.py
    catalog/                    # 领域结构化数据（型号/故障码/政策/配件）
    knowledge/                  # 本包语料（md/txt/pdf/docx，平铺）
    rag_index/                  # 本包索引（由构建脚本生成，产物入库）
    eval/suite.json cases.jsonl # 本包评测集与 oracle
  demo_faq/                     # 第二个参考包：最小可跑（验证"任何 Agent 插进来"）
    pack.json plugin.py knowledge/README.md
  _template/                    # 新包脚手架（不参与构建）
```

约定：`pack_id` 用小写字母/数字/下划线，与目录名一致；包内不得出现绝对路径。

## 2. `pack.json`（manifest v1）

```json
{
  "schema_version": 1,
  "pack_id": "robot_vacuum",
  "display_name": "扫地机器人售后客服",
  "version": "5.0.0",
  "scenario": {"name": "robot_vacuum", "spec": "spec/v5.json", "default_workflow": "agent"},
  "entrypoint": "plugin:RobotVacuumPack",
  "tools": ["rag_summarize", "rag_retrieve", "query_order", "check_warranty", "quote_part", "book_service", "escalate_to_human"],
  "assets": {
    "knowledge_dir": "knowledge",
    "rag_index_dir": "rag_index",
    "models": ["bge-small-zh-v1.5"],
    "external": []
  },
  "prompts": {"system": "prompt/system.md", "rag": "prompt/rag.md"},
  "eval": {"suite": "eval/suite.json", "cases": "eval/cases.jsonl"},
  "ui": {"title": "扫地机器人售后客服", "welcome": "您好，我是澄风售后助手…"},
  "data_provenance": {
    "kind": "synthetic",
    "sources": [{"name": "澄风官方售后资料（自著）", "license": "project-original", "reviewed_by": null}],
    "notes": "演示用虚构品牌数据，不代表真实厂商政策；公开科普语料来自第三方，仓库不再分发。"
  },
  "capabilities": {"typed_support_state": true, "handoff": true, "admin_console": true}
}
```

校验规则（`runtime/modules/business/manifest.py`）：
- 必填：`schema_version`（=1）、`pack_id`（`^[a-z][a-z0-9_]{1,31}$`）、`display_name`、`version`（semver）、`scenario`、`entrypoint`、`data_provenance.kind`（`synthetic|public|licensed|internal`）。
- 所有路径必须是包内相对路径，**不得** `..`、不得命中符号链、不得指向 `runtime/` 或仓库外。
- `tools` 必须是字符串数组且去重；未知工具在启动期告警而非崩溃（便于渐进接入）。
- `capabilities` 缺省全 false；声明 true 时平台才调用对应钩子。
- `data_provenance` 必填，构建产物与 `/api/health` 必须原样带出（见 §6）。

## 3. Python 协议（唯一平台↔业务接口）

`runtime/modules/business/protocol.py`：

```python
@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    parameters: dict          # JSON Schema
    handler: Callable[..., Any]   # 平台负责超时/异常/审计包装
    dangerous: bool = False

class BusinessPack(Protocol):
    pack_id: str
    def tools(self, ctx: PackContext) -> list[ToolSpec]: ...
    # 以下全部可选（capabilities 未声明则不调用）
    def system_prompt(self, ctx: PackContext) -> str | None: ...
    def new_state(self, session_id: str) -> dict | None: ...          # typed 会话状态初值
    def build_context(self, state: dict | None, message: str) -> str: ...  # 注入到用户消息的服务端上下文块
    def reduce(self, state: dict, message: str, result: dict) -> dict: ...  # 轮次结束后的状态归约
    def route(self, message: str) -> str | None: ...                  # 分诊（可选）
    def health(self) -> dict: ...                                     # 业务自检
```

`PackContext` 提供：`instance_config`、`data_root`、`store`、`audit`、`metrics`、`logger`、`read_asset(rel_path)`。业务**不直接**读环境变量或写 `/data`（通过 ctx）。

平台侧调用点只有一个：`server.create_app()` 里的 `support_hooks` 位置——今天硬编码 `from robot_vacuum_support import execution as support_execution` 的地方，改为 `pack = load_pack(config.business_pack or os.getenv("RVS_BUSINESS_PACK"))`，钩子存在才调用。

## 4. 工具注册与执行

- 平台维护工具注册表（`runtime/core/tools/registry.py` 已有的名字→实现映射）；pack 的 `tools()` 返回的 `ToolSpec.handler` 在**构建产物运行时**注册到该表，仅覆盖本包声明的名字。
- 工具调用统一经过平台包装：超时、异常转用户可见错误、写审计（`action="tool_call"`）、累加指标 `rvs_tool_calls_total{tool,outcome}`（新增指标名需先冻结）。
- mock/外部依赖必须是显式的：manifest `assets.external` 声明；pack 不得在 `tools()` 里做网络请求。

## 5. 资产、知识库与索引

- 每个 pack **自带** `knowledge/` 与 `rag_index/`，构建时拷进 artifact；`data/knowledge` 在实例里是**当前 pack 的知识目录**（不再全局共享），因此两个 pack 的语料不会互相污染。
- 索引重建：平台提供 `python -m modules.artifacts.rag_index build --pack business/<id>`（复用现有 chroma/embedding 配置），产物写回 `pack/rag_index/`；构建校验 manifest 的 knowledge 文件与索引 source 一一对应（`ensure_coverage` 作为兜底而非主路径）。
- 现有 6 份公开语料属于"第三方/授权未知"，**不随 pack 入库**；robot_vacuum 包通过 `data_provenance.sources` 声明，并在 `knowledge/README.md` 说明缺失行为（资料不足→追问）。

## 6. 数据可信度（回应用户提出的"缺少可信数据"）

业务价值来自可信数据，而当前没有真实厂商数据。契约不做假，而是**把可信度变成一等字段**：

- `data_provenance = {kind, sources[], reviewed_by, notes}`，`kind ∈ {synthetic, public, licensed, internal}`；
- 构建产物 `manifest.json` 与 `/api/health` 的 `deployment` 块必须带 `business_pack`（id/version）与 `data_provenance`；
- 评测报告（`eval/results/*/summary.json`）必须写入 `pack_id/pack_version/data_provenance`，禁止跨 provenance 比较分数；
- `docs/` 与 UI 页脚展示"演示数据"标识（`ui.badge` 可选字段，默认显示 kind!=internal 的提示）。

## 7. 构建、发布与切换

- 构建：`python -m modules.artifacts.builder --pack business/<id> --out dist/` → bundle 含 pack 代码、资产、spec、prompt、manifest（含 provenance）。
- 发布：`RVS_BUSINESS_PACK=<id>` 写进 `/etc/rvs/<env>.env`，`rvsctl promote <tag>`；切换业务 = 换 env + 重新提升，**平台镜像不变**。
- 回滚：保留上一 tag（现有机制）；pack 版本随 artifact manifest 记录，回滚即回到旧 pack。
- 验收：同一镜像 + 两个不同 `RVS_BUSINESS_PACK` 的 bundle，分别构建并 smoke，产物/页面/问答内容不同、平台镜像相同。

## 8. 迁移现有 robot_vacuum（不破坏 546 个测试）

1. `runtime/robot_vacuum_support/` → `business/robot_vacuum/`（git mv），保留 `runtime/robot_vacuum_support/__init__.py` 兼容 shim（re-export + DeprecationWarning），一个发布周期后删除；
2. `server.py` 改 pack 加载（seam 只有 1 处 + 健康信息）；
3. `eval/`、`scripts/`、`tests/` 的 import 改为 `business.robot_vacuum`（机械替换，单独提交便于回滚）；
4. `demo_faq` 最小包 + 契约测试；
5. 构建/发布/文档收口。

## 9. 验收清单（全部可测）

- `tests/test_business_manifest.py`：schema 校验、路径逃逸拒绝、provenance 必填；
- `tests/test_pack_registry.py`：发现/加载/未知 pack 报错、pack 间隔离、`_template` 不参与；
- `tests/test_pack_boundary.py`：AST 边界（平台不 import pack；pack 不 import 平台内部或别的 pack）；
- `tests/test_pack_hooks.py`：无 pack（generic 模式）能启动并回答；有 pack 时 hooks 生效；capabilities=false 不调用；
- `tests/test_pack_build.py`：两个 pack 分别构建，manifest 的 pack_id/provenance/资产互不串；
- `tests/test_pack_eval_isolation.py`：评测报告带 provenance，跨 pack 分数不可比；
- 线上：切换 `RVS_BUSINESS_PACK` 后 smoke（页面标题、system prompt、知识库命中、工具调用各 1 次），回滚可逆。

## 10. 迁移状态（feat/business-packs 分支）

已完成（平台与业务已在代码层分离）：

- `runtime/modules/business/`：`manifest`（pack.json 校验）、`registry`（发现/加载/选择）、`protocol`（BusinessPack/ToolSpec/PackContext）、`errors`；
- `business/robot_vacuum/`：原 `runtime/robot_vacuum_support/` 业务整体迁入，新增 `pack.json` + `plugin.py`（typed support 钩子）+ `spec/`；
- `business/demo_faq/`：最小参考包（无 typed 状态/无工具），验证"换包即换 Agent"；
- `runtime/modules/instances/runtime/server.py`：不再 import 业务模块，按 `RVS_BUSINESS_PACK`（默认 `robot_vacuum`，`none` 为 generic）加载业务包，`/api/instance` 与 `/api/health` 下发 pack 身份与 `data_provenance`；
- 构建/部署：`project.py` 把 `business/` 打进 artifact 并写入 `manifest.business_pack`；`Dockerfile`/`entrypoint`/`docker-compose` 带上 `business/` 与 `RVS_BUSINESS_PACK`；
- 兼容：`runtime/robot_vacuum_support/__init__.py` 为转发 shim（旧 import 路径继续可用）；
- 测试：`tests/test_business_manifest.py`、`test_pack_registry.py`、`test_pack_boundary.py`（AST 边界）、`test_pack_build.py`（产物含 pack 且 manifest 记录 provenance），全量 574 passed。

### 收尾完成项（第二轮）

1. **资产归属契约**：`pack.json` 的 `assets` 支持 `knowledge_dir`/`rag_index_dir`（随包分发）与 `provisioned`（部署侧挂载）；`LoadedPack.asset_dir()`/`provisioned_assets()`，server 启动时只在运维**未**显式配置 `RVS_KNOWLEDGE_DIR`/`RVS_RAG_INDEX_DIR` 时采用包内目录。
   - `robot_vacuum` 的语料授权不明 → 声明 `provisioned: ["knowledge","rag_index"]`，仍由部署资产卷提供（不随仓库分发，评测哈希不变）；
   - `demo_faq` 演示"语料随包走"（`knowledge_dir`，目录内无可索引文件，仅说明）。
2. **UI 由 pack.ui 驱动**：`product_ui/index.html` 从 `/api/instance.business_pack.ui` 读取 `title`/`badge`/`examples`/`welcome`/`empty_state`，换包即换页面文案；缺字段时保持平台兜底。
3. **评测按 pack 组织**：`runner` 新增 `--pack`（`validate-data`/`select`/`run`），数据集目录优先取 pack 的 `eval.dir`，否则回落全局 v1；`run.json` 与 `summary.json` 写入 `business_pack`（id/version/data_provenance），不同来源分数不可比较。
4. **shim 已删除**：`runtime/robot_vacuum_support/` 移除，`tests/`、`scripts/`、`eval/` 全部改到 `business.robot_vacuum`（`tests/conftest.py` 同时把仓库根加入 import 路径）。
5. **域适配层外移**：`business/robot_vacuum/eval/adapter.py` 提供 `state_source_path`/`load_state_module`/`classify_scope`，由 `pack.json` 的 `eval.adapter` 声明；`runner` 只在未声明时回落内置逻辑。

### 仍未做（明确留白，不伪造数据）

- `robot_vacuum` 的评测数据集仍在 `eval/datasets/v1`（受 review 字节哈希与 source_snapshot 约束，迁移需一次专门的 re-freeze）；`--pack` 目前只切适配层与元数据。
- 语料本身未搬进包：第三方科普语料授权不明，`assets/knowledge` 仍 gitignore + 部署侧提供；只有自著/授权的包才应携带 `knowledge_dir`。