# 独立仓库说明（GitHub 发布边界）

本仓库是 **多业务 Agent 平台**（历史名 `robot-vacuum-support`）的独立发布副本：平台在 `runtime/`，业务在 `business/<pack_id>/`，不依赖父工作区 `agent-workspace` 的 `PYTHONPATH`、计划文件或构建产物。本文说明克隆后能直接看到什么、哪些内容只在本地提供，以及历史文档里的父目录链接为什么不再指向外部文件。

## 1. 发布范围

### 已包含

- `runtime/`：平台运行时源码（core 工具/RAG/观测、实例 API、artifact 构建、`modules/business` 业务包契约）与 `runtime/config/` 配置模板
- `business/`：可插拔业务包——`robot_vacuum/`（扫地机器人售后示例：typed 状态、场景 spec、评测适配）、`demo_faq/`（最小参考包）、`_template/`（脚手架）
- `robot_vacuum/`：当前 `project.json` 声明的示例场景 spec（构建输入；`v1.json` 为权威，`v2`–`v4` 为历史版本）
- `product_ui/`：平台前端壳（标题/欢迎语/示例问题/badge 由 `pack.ui` 下发）
- `scripts/`：产品管理、评测、诊断和验收脚本
- `tests/`：单元、集成、fault、评测、UI 与业务包契约/边界测试
- `eval/`：评测 runner、scorer、数据契约、小型 case 数据和 review UI 源码。测试 fixture 中含少量知识原文短引用（单条不超过约 100 字符，用于证据绑定校验），不包含 6 份资料全文
- `docs/`：设计、契约（含 `docs/design/business-packs.md`）、评测口径、失败分析和发布说明
- `project.json`、`requirements.txt`、`.env.example`、`instance.example.json`
- `assets/*/README.md`：本地资产的恢复说明和校验值

### 未包含

| 路径 | 内容 | 原因 |
|---|---|---|
| `assets/knowledge/` | 6 份知识原文 | 未找到明确的再分发授权；只保留文件名、字节数和 SHA-256。`robot_vacuum` 的 `pack.json` 用 `assets.provisioned` 声明"由部署侧提供" |
| `assets/models/` | `bge-small-zh-v1.5` 模型 | 约 92 MB，可通过官方模型仓库重新获取 |
| `assets/rag_index/` | Chroma 向量索引 | 派生自知识原文，体积较大；从可信本地备份恢复 |
| `outputs/` | 构建产物、报告、截图、demo、真实会话与 smoke 证据 | 大生成产物；其中含运行会话、模型输出和本地路径 |
| `eval/results/` | live/state 运行结果和 session storage | 运行会话日志与模型输出 |
| `eval/reviews/` | 人工审核 JSON、reviewer 和 notes 原文 | 个人审核原文敏感数据 |
| `eval/judge_results/`、`eval/runs/` | Judge 和开发 run 结果 | 运行证据，体积与隐私边界 |
| `runtime/data/`、`runtime/outputs/` | 本地 Chroma 缓存、日志和 trace | 运行缓存与日志 |
| `__pycache__/`、`.pytest_cache/`、`.pytest-eval-tmp/` | Python/pytest 缓存 | 可再生成 |
| `.env`、凭据、venv | 本地密钥和环境 | 安全边界 |

因此，README 和其他历史文档里指向 `outputs/...`、`eval/results/...` 的链接表示**本地证据位置**，不是公开仓库中的可点击文件。需要复核时，应在本机原工作区查看；公开仓库只保留代码、文档、测试和小型数据契约。

## 2. 克隆后的最小理解路径

1. [README.md](../README.md)：平台与业务包分层、构建/运行方式、当前边界。
2. [docs/design/business-packs.md](design/business-packs.md)：业务包契约（manifest/协议/边界/资产/评测/发布）。
3. [business/README.md](../business/README.md)：10 分钟接一个新业务；[business/_template](../business/_template) 是脚手架。
4. [project.json](../project.json)：当前示例工程的 spec/runtime/frontend/assets 声明。
5. [runtime/config/rag.yml](../runtime/config/rag.yml) 与 [runtime/config/chroma.yml](../runtime/config/chroma.yml)：模型、检索和索引配置。
6. [robot_vacuum/v1.json](../robot_vacuum/v1.json)：示例场景 spec；`v4.json` 为当前迭代版本，`business/robot_vacuum/spec/` 内为包内副本。
7. [eval/README.md](../eval/README.md)：评测口径、数据契约和命令（`runner` 支持 `--pack`）。
8. [docs/manual-review.md](manual-review.md)：人工审核边界。

## 3. 本地恢复资产

### 3.1 知识原文

把有权的 6 份文件放到 `assets/knowledge/`，文件名和 SHA-256 见 [assets/knowledge/README.md](../assets/knowledge/README.md)。如果替换了内容，检索证据、索引和部分评测结果都会变化。

### 3.2 模型

把 `BAAI/bge-small-zh-v1.5` 放到 `assets/models/bge-small-zh-v1.5/`，文件清单与校验值见 [assets/models/README.md](../assets/models/README.md)。当前索引要求 **512 维**。

### 3.3 向量索引

把可信备份恢复到 `assets/rag_index/`，参数与 `chroma.sqlite3` 校验值见 [assets/rag_index/README.md](../assets/rag_index/README.md)。仓库没有发布独立的一键重建索引 CLI；重建需复用 `runtime/core/tools/rag/` 的解析、分块和 embedding 逻辑，并保持 collection `agent` 与 512 维一致。

## 4. 配置与运行

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

模型密钥只放在**仓库外**的显式环境文件里：

```powershell
Copy-Item .env.example ..\local-secrets\platform.env
# 编辑 ..\local-secrets\platform.env，填入 DEEPSEEK_API_KEY
```

不要提交真实的 `.env`，也不要把密钥写进 artifact、实例配置或公开报告。

构建与启动使用仓库内源码和本地资产。`business/` 会整体打进产物，产物 manifest 记录 `business_pack`（id/version/data_provenance）；运行时用 `RVS_BUSINESS_PACK` 选择业务包：

```powershell
python -c "import sys; sys.path.insert(0,'runtime'); from modules.artifacts.project import build_project; build_project('.', '..\platform-built', include_assets=True)"

# 默认示例包：扫地机器人售后客服
$env:RVS_BUSINESS_PACK = "robot_vacuum"
python ..\platform-built\robot_vacuum-v4-<id>\serve.py --instance-config instance.json

# 同一份代码/镜像换业务包：只改选择（none = 纯 agent 模式）
$env:RVS_BUSINESS_PACK = "demo_faq"
```

`instance.example.json` 是占位模板；把 `artifact_root`、`storage_root`、`environment_file` 换成你机器上的仓库外绝对路径。默认监听 `127.0.0.1:8902`；`GET /api/instance` 返回 `business_pack`（含 ui 与数据来源），`GET /api/health` 的 `deployment` 块同样带出包身份。

Docker/nginx 前后端分离与云部署（token、资产只读挂载、SSE 与恢复、每用户鉴权与会话隔离）见 [deployment.md](deployment.md) 与 [security-users.md](security-users.md)。该路径不依赖开发机 artifact 或 `outputs/`；容器启动时用同一 `build_project` 在可写 `/data` 重建 runtime，并通过 `RVS_BUSINESS_PACK` 选择业务包。

没有知识原文、模型或索引时，离线结构测试仍可理解源码，但真实 RAG 问答和 live 评测会明确显示 `needs_configuration`，不会 mock 成功。

## 5. 父工作区链接的处理

旧文档里的以下链接属于原开发工作区，不随本仓库发布：

| 旧链接 | 当前处理 |
|---|---|
| `../AGENTS.md` | 父级发现指引，不发布；本仓库以根目录 `AGENTS.md` 为准 |
| `../plans/LONG_TERM_PLAN.md` | 父工作区进度权威，不发布；本仓库进度与边界以 README 和本文为准 |
| `../plans/岗位A项目边界与简历描述.md` | 父工作区内部材料，不发布 |
| `../my_agent_harness/...` | 主仓库证据，不发布 |
| `../robot-vacuum-support-built/...` | 本地构建输出，不发布 |
| `outputs/...`、`eval/results/...` | 本地证据，不发布 |

必要的入口已经改到仓库内文件；其余历史文档保留原始叙述，但不再把外部路径当作可工作的入口。

## 6. 凭据与个人数据

- 公开仓库不包含 `.env`、token、私钥或 API key 值。
- `tests/test_demo_readiness.py` 中的 `dummy-value-do-not-print` 是测试用假值，不是真实凭据。
- `eval/reviews/` 不发布；`docs/review-round-1-analysis.md` 和 `docs/approved-development-failure-analysis.md` 中逐字复现的个人审核 notes 已替换为 `[个人审核原文已从公开仓库移除]`，本地原记录保留。
- 文档中的 `C:/Users/...`、`E:/CODE/...` 是开发机历史路径，仅用于解释当时的证据位置；克隆后不要按这些路径运行。

## 7. 已知限制

- **业务数据不可信**：仓库自带的 `robot_vacuum` / `demo_faq` 都是 `synthetic` 演示数据（自著或授权不明的第三方语料），不代表真实厂商政策、保修或价格；接入真实业务需在 `pack.json.data_provenance` 声明 `licensed`/`internal` 并写清来源。
- 业务包契约的边界由 `tests/test_pack_boundary.py` 强制：平台不得 import `business.*`，包之间不得互相依赖；改契约前先读 [design/business-packs.md](design/business-packs.md)。
- 只有 `robot_vacuum` 包有 typed 会话状态（回充单流程）；其它包与 `RVS_BUSINESS_PACK=none` 走纯 agent 路径，support 字段为 null。
- 评测数据集仍留在全局 `eval/datasets/v1`（受 review 字节哈希与 `source_snapshot` 冻结约束）；`runner --pack` 目前切换适配层与报告元数据，不搬数据集。
- `robot_vacuum` 的第三方语料在 `pack.json` 里声明为 `provisioned`，不随仓库分发；没有本地资产时不能完整运行 live RAG，这是有意的发布边界，不是代码缺陷。
- `eval/real_p1_probe.py` 是一次性历史探针，仍硬编码原开发机的 artifact/仓库/env 路径；公开副本保留它用于理解当时的验收方式，不应把它当作可移植入口。可移植的评测入口是 `eval/runner.py`，env 通过 `ROBOT_VACUUM_ENV_FILE` / `--environment-file` 等显式指定。
- 其他历史文档中的 `C:/Users/...`、`E:/CODE/...` 同样是原开发机路径，不是克隆后的运行说明。
- 不发布 40–60 集正式评测、holdout 结果、真实用户量、满意率或生产 SLA；引用检查主要是来源存在性，不声称语义正确率。
- 本仓库不覆盖已有远端，也不包含任何 GitHub token 或登录状态。
