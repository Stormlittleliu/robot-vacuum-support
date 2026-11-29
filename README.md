# 多业务 Agent 平台（Agent Harness）

一个**业务可插拔**的 Agent 平台：平台负责运行时、工具、RAG、会话、SSE、鉴权、观测与发布；业务是一个个独立的 **business pack**（`business/<pack_id>/`），平台只通过契约认识它们。换 `RVS_BUSINESS_PACK` + 构建一次，同一个镜像就变成另一个业务 Agent，平台代码零改动。

仓库自带两个示例包，用来证明这条边界是真的：

| 包 | 说明 | 数据来源 |
|---|---|---|
| `business/robot_vacuum/` | 扫地/扫拖机器人售后问答客服：检索 + 来源引用 + 回充失败 typed 会话状态 + 转人工摘要 | `synthetic`（演示语料；第三方科普原文不入库，部署侧挂载） |
| `business/demo_faq/` | 最小 FAQ 包：无工具、无 typed 状态，只靠 pack 自带语料回答 | `synthetic` |

> 这里**没有可信的行业数据**。演示包的语料与规则是合成/自著的示例，不代表任何厂商的真实政策；平台把数据来源做成 `pack.json` 的 `data_provenance` 一等字段，产物 manifest、`/api/health` 与评测报告都会如实带出，不同来源的分数不允许互相比较。接入方换成 `licensed`/`internal` 数据即可得到真实业务。

## 平台 / 业务 / 运维三层

```text
platform   runtime/           运行时（core 工具、RAG、实例 API、worker、观测、鉴权）+ product_ui/ + deploy/
              ↑ 只通过 runtime/modules/business 的契约调用
business   business/<pack_id>/  pack.json + plugin.py + 语料/索引 + 场景 spec + 评测适配
ops        /etc/rvs/*.env + RVS_BUSINESS_PACK + 构建产物 + rvsctl     ← 换包只改这一行
```

硬边界由测试强制（`tests/test_pack_boundary.py`，AST 扫描）：平台不得 import 任何 `business.*`；一个包不得 import 另一个包。

Pack 契约（全文见 [docs/design/business-packs.md](docs/design/business-packs.md)）：

- `pack.json`：`pack_id`/`version`/`scenario`/`entrypoint`/`tools`/`assets`/`prompts`/`eval`/`ui`/`data_provenance`/`capabilities`；禁止绝对路径与 `..`；
- `plugin.py`：实现 `BusinessPack` 协议，必需只有 `pack_id` + `tools(ctx)`；可选钩子 `system_prompt` / `new_state` / `build_context` / `reduce` / `route` / `health`，按 `capabilities` 生效；
- 平台在 `server.create_app()` 里**只有一个**业务接入点（此前硬编码的业务 import 已移除）。

新包从 `business/_template/` 复制，10 分钟即可跑通，步骤见 [business/README.md](business/README.md)。

## 快速开始

需要 Python 3.10+。知识原文、本地 embedding 模型与 Chroma 索引因体积/授权原因不入库，先从可信本地备份恢复到 `assets/`：

```text
assets/knowledge/   assets/models/bge-small-zh-v1.5/   assets/rag_index/
```

（文件清单与校验值见各目录 README；机器人客服包的语料在 `pack.json` 里声明为 `provisioned`，表示"由部署侧提供、不随仓库分发"。）

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt

# 模型密钥只放仓库外的环境文件
Copy-Item .env.example ..\local-secrets\platform.env   # 填 DEEPSEEK_API_KEY
```

构建产物（`project.json` 当前声明的是 `robot_vacuum` 示例工程；`business/` 会整体打进产物，产物 manifest 记录 `business_pack` 与来源声明）：

```powershell
python -c "import sys; sys.path.insert(0,'runtime'); from modules.artifacts.project import build_project; import json; print(json.dumps(build_project('.', '..\platform-built', include_assets=True), ensure_ascii=False, indent=2))"
```

运行：

```powershell
# 机器人售后客服包（默认）
$env:RVS_BUSINESS_PACK = "robot_vacuum"
python ..\platform-built\robot_vacuum-v4-<id>\serve.py --instance-config instance.json

# 换成最小 FAQ 包：同一份代码与镜像，只改选择
$env:RVS_BUSINESS_PACK = "demo_faq"
```

`RVS_BUSINESS_PACK=none` 是纯 agent 模式（不加载任何业务包，support 相关字段降级为 null）。实例身份 `/api/instance` 会返回 `business_pack`（id/version/ui/data_provenance），产品页的标题、欢迎语、示例问题与"演示数据"标识都从这里来（[product_ui/index.html](product_ui/index.html)），不再写死业务文案。

## 业务包生命周期

```powershell
# 1. 新建：复制脚手架，改 pack.json + plugin.py，放自己的 knowledge/ 与 eval/
cp -r business/_template business/my_agent

# 2. 构建：business/ 自动进产物，manifest 记录包身份与数据来源
python -c "...build_project..."     # 见上

# 3. 运行/发布：只改选择（容器里是环境变量，发布链路里是 /etc/rvs/*.env）
RVS_BUSINESS_PACK=my_agent
```

回滚与切换走同一套发布链路：保留上一 tag 即可回到旧包/旧版本；包版本随 artifact manifest 记录，`rvsctl promote/rollback` 不需要理解业务。

## 架构

```mermaid
flowchart LR
  U[Browser / API] --> S[FastAPI instance]
  S --> B{business pack<br/>RVS_BUSINESS_PACK}
  B -->|tools + 可选状态钩子| M[SessionManager / per-session worker]
  M --> T[Platform tools<br/>RAG retrieve / summarize]
  T --> V[(Session-private Chroma)]
  T --> E[Shared embedding model]
  B -->|capabilities.typed_support_state| C[业务状态/上下文注入]
  M --> A[Answer + citations + business payload]
  S --> D[(Per-session storage)]
  S --> O[观测：请求日志 / metrics / audit]
  S --> AU[鉴权：管理员 + 每用户主体 + 会话归属]
```

平台能力（与业务无关）：会话与 SSE、per-session worker、hybrid RAG + 来源引用、人工转接工单、管理员后台、M3 观测（请求 id/JSON 日志、17 个冻结指标、审计 JSONL）、M4 安全（nginx 限流、认证失败封禁、每用户 token 与会话归属、内部 metrics 仅回环）。

## 目录

```text
platform/
  runtime/                 # 平台源码：core（工具/RAG/观测）+ modules（实例运行时、artifact 构建、business 契约）
  product_ui/              # 平台前端壳（业务文案来自 pack.ui）
  deploy/ docker/          # nginx、compose、entrypoint、健康探针
  business/                # 业务包：robot_vacuum（示例）、demo_faq（最小参考）、_template（脚手架）
  robot_vacuum/            # 当前 project.json 声明的示例 spec（构建输入）
  eval/                    # 评测 runner/scorer + 数据契约（runner 支持 --pack）
  tests/                   # 平台契约、业务包契约、边界、集成与回归
  assets/                  # knowledge/models/rag_index：本地提供、不入库
  docs/                    # 设计、契约、部署、安全、Demo 与历史记录
  project.json  Dockerfile  docker-compose.yml  requirements.txt
```

## 部署与安全

- `Dockerfile` / `docker-compose.yml` / `deploy/nginx.conf` / `docker/entrypoint.py`：单实例、backend 只在内部网络、nginx 是唯一公开端口并独立 serve `product_ui`；镜像不含知识/模型/索引与密钥；`RVS_BUSINESS_PACK` 选择业务包。
- 入口安全（M4）：nginx 按真实 IP 限流并返回 429；认证失败按 IP 封禁（封禁期正确 token 也 429，带 `Retry-After`）；每用户一个可过期/可吊销 token，会话按主体隔离，猜 id 得 404 不泄露存在性；内部 `/internal/metrics` 只绑回环。详见 [docs/security-users.md](docs/security-users.md)。
- 发布链路（仓库外 `E:\k8s-tools\cloud`）：测试 → 构建 → 推镜像 → 版本化 bundle → staging 真实模型 smoke → 生产健康门禁提升（自动回滚）。换业务包不需要改发布脚本。
- 完整步骤、token 生成占位、资产挂载、CORS 与恢复见 [docs/deployment.md](docs/deployment.md)。

## 数据可信度（为什么没有"真实售后政策"）

- `pack.json.data_provenance = {kind, sources[], reviewed_by, notes}`，`kind ∈ synthetic|public|licensed|internal`；
- 产物 `manifest.json`、`/api/health` 的 `deployment` 块、`/api/instance.business_pack` 都会带出 pack id/version/provenance；
- 评测 `run.json`/`summary.json` 记录 `business_pack`，跨来源比较分数视为无效；
- 平台不把合成数据包装成事实：演示包 UI 默认显示"演示数据"标识，文档与评测口径同步声明。

## 测试与评测

```powershell
python -m pytest tests -q                                   # 平台 + 业务包契约 + 边界 + 集成
python eval/runner.py validate-data --pack robot_vacuum --json
python eval/runner.py run --mode state --limit 5 --pack robot_vacuum
```

- 平台契约：`tests/test_business_manifest.py`、`test_pack_registry.py`、`test_pack_boundary.py`、`test_pack_build.py`、`test_pack_eval.py`；
- 业务契约：`tests/test_p1_recharge.py`、`test_action_state_contract.py`、`test_handoff_admin.py` 等（直接引用 `business.robot_vacuum`）；
- 测试与定向回归只证明被测试行为，不等于体验成功率或语义正确率。

## 已知局限（如实记录）

- **业务数据不可信**：演示包是合成/自著数据，不能当作真实厂商政策、保修条款或价格依据；接入真实业务需提供 `licensed`/`internal` 数据并在 `data_provenance` 声明。
- 机器人客服包的第三方语料授权不明，故不随仓库分发（`provisioned`）；`assets/` 需本地恢复，缺资产时 RAG 与 live 评测会明确 `needs_configuration`，不会 mock 成功。
- 评测数据集仍在全局 `eval/datasets/v1`（受 review 字节哈希与 `source_snapshot` 冻结约束），`--pack` 目前切适配层与元数据；把数据集迁进包需要一次专门的 re-freeze。
- 只有 `robot_vacuum` 包有 typed 会话状态（回充单流程）；`demo_faq` 与 `RVS_BUSINESS_PACK=none` 走纯 agent 路径，相关 support 字段为 null。
- 引用检查主要是来源存在性，不声称逐 claim 语义正确率；PDF 修复只覆盖当前编号结构。
- 单实例部署，不支持多副本/多 worker；封禁与业务包状态都是进程内/单卷状态。
- 历史文档（`docs/release-v1.md`、`docs/runtime-refactor.md`、`docs/demo-*` 等）描述的是拆分前的时间点，保留作证据记录，不代表当前仓库结构。

## 文档索引

- 业务包契约：[docs/design/business-packs.md](docs/design/business-packs.md) · 新包指南：[business/README.md](business/README.md)
- 部署与安全：[docs/deployment.md](docs/deployment.md) · [docs/security-users.md](docs/security-users.md)
- 独立发布边界：[docs/standalone.md](docs/standalone.md) · 发布契约：[AGENTS.md](AGENTS.md)
- 评测口径：[eval/README.md](eval/README.md)；历史 Demo/重构证据见 `docs/` 下既有文档。


## 附录：评测冻结的业务问答契约（原文保留）

> 以下句子是 `eval/datasets/v1` 中以 `README.md` 为 requirement 证据的原文引用。业务包拆分后它们仍是示例包（`business/robot_vacuum/`）的问答契约；为不让冻结的证据链断裂，原文在此保留，快照的 README 哈希随之更新（见 `suite.json` 的 `audit_history` v1.2）。

- 回答要求：真实检索、方括号来源引用、资料不足时先追问；只使用扫地机器人知识。
- 只读取本工程 `assets/knowledge/` 里的 6 份扫地/扫拖机器人资料，不包含服装资料。
- 工具只登记 `rag_summarize` / `rag_retrieve`，没有业务动作工具（不能控制设备、查询账号或生成个人报告）。
- 检索来源只做本轮证据存在性映射，不声称引用语义一定正确；空检索/错误/超时/冲突会显式提示。
