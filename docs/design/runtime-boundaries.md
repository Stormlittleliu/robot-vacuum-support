# 运行时边界：从选中产物到场景/子问题

> 本文是当前工程的实现参考，不把计划当现状。适用对象是选中
> `robot_vacuum_visual` 的通用主机产物。平台、业务包、场景、Skill 和工具的边界
> 以本文为准。

## 1. 一条请求的实际路径

视觉业务当前采用选包产物部署。

1. [`scripts/build_selected_pack.py`](../../scripts/build_selected_pack.py) 只把
   `runtime/`、`product_ui/`、`requirements*.txt` 和选中的
   `business/<pack_id>/` 复制进 v2 产物。根目录其他内容不会进入产物。
2. 产物 manifest 固定 `business_pack`、pack source hash 和
   `visual_dialog` capability。宿主通过
   [`deploy/compose.artifact.yml`](../../deploy/compose.artifact.yml) 或
   instance.json 挂载完整只读 artifact 和可写 `/data`。
3. 通用主机由 instance 的 `host`/`port` 决定。compose 内部固定
   `RVS_PORT=8000`，宿主端口由 `RVS_ARTIFACT_PORT` 控制（默认临时端口）。
   `/api/sessions`、`/api/sessions/{id}/messages`、
   `/api/sessions/{id}/images`、`/api/health` 都是通用 HTTP/SSE 入口，不按
   T4 或“边刷”写路由。
4. [`server.py`](../../runtime/modules/instances/runtime/server.py) 在
   `_run_image_turn` 中只做一次 typed scene selection，然后按
   `generic` / `request_image` / `guided` 分支执行。路由只决定“由谁处理”，
   不执行观察、检索或业务步骤。
5. 业务包由
   [`registry.py`](../../runtime/modules/business/registry.py) 按 manifest/env
   解析。当前包的入口和 capability 在
   [`pack.json`](../../business/robot_vacuum_visual/pack.json) 与
   [`manifest.py`](../../runtime/modules/business/manifest.py) 的
   `visual_dialog` 白名单汇合。

| 层 | 实际所有者 | 当前实现 |
|---|---|---|
| 产物/部署 | 构建器与 instance | `build_selected_pack.py`、`compose.artifact.yml` |
| 通用主机 | `runtime/modules/instances` | 通用 API/SSE、附件上传/读取、health |
| 业务包 | `business/<pack_id>` | manifest、prompt、typed visual hooks |
| 场景路由 | 业务包 | `select_visual_route(VisualTurn)` |
| 子问题执行 | 业务包 + 平台适配层 | `guide_visual_turn`、`observe_profile` |
| 通用文本 | 场景 spec + 固定/包 prompt | `build_generic_spec_scenario` |

## 2. 通用文本与场景 prompt

通用文本走 `build_generic_spec_scenario`。对匹配且显式 opt-in
（manifest 声明 `prompts.pack`）的包，[`generic.py`](../../runtime/core/scenarios/generic.py)
严格组合以下三个块。

1. 固定系统块 [`runtime/config/prompts/system.md`](../../runtime/config/prompts/system.md)。
2. 选中包块 [`business/robot_vacuum_visual/prompts/pack.md`](../../business/robot_vacuum_visual/prompts/pack.md)。
3. 兼容的 `prompt.yml` 块只能追加，不能替换或截断前两块。

两个 trusted 块都必须是非空、UTF-8、受字节上限约束的文件。缺失、空、非法
UTF-8 或超限会抛固定 `SpecError`，不会静默退回空 system prompt。未配置包或
选中包与场景名不匹配时，保留原有 legacy `system_prompt` / `prompt.yml`
行为。

视觉包的 spec `tools=[]` 且包已 opt-in prompt 时，构建走真正的零工具路径。
该路径不打开 `pools.toolbox`，并使用 `tools=[]`、`runtime=None`、`defaults={}`。
其他调用仍走原工具盒路径。Office 工具实现以
[`runtime/modules/tools/office.py`](../../runtime/modules/tools/office.py) 为
canonical。[`runtime/modules/runtime/office_tools.py`](../../runtime/modules/runtime/office_tools.py)
只是兼容 alias。

## 3. 附件 DSN 与步骤 DSN

图片附件和步骤/媒体是两条可独立配置的存储边界，均复用现有 knowledge schema，
没有新增服务或 schema。

| 配置 | 用途 | 实际行为 |
|---|---|---|
| `RVS_ATTACHMENT_DSN` | 通用附件/图片 | 显式配置时是 authoritative 附件存储。不可用时 fail closed，不回退到 knowledge DSN。 |
| `RVS_KNOWLEDGE_DSN` | 步骤与媒体 | 只在 guided 分支需要 procedure/media 时通过 lazy lookup 打开。 |

未显式设置 `RVS_ATTACHMENT_DSN` 时，附件入口为兼容旧部署回退到
`RVS_KNOWLEDGE_DSN`。一旦显式设置，两个 store 不再互相冒充。通用图片只依赖
附件 store，不需要 procedure store。`AH_VISION_ENABLED=1` 是视觉 opt-in。
官方 DeepSeek 视觉传输见 [`vision.py`](../../runtime/core/llm/vision.py)。

## 4. Typed visual contract

共享类型在 [`protocol.py`](../../runtime/modules/business/protocol.py)。

- `ObservationProfile(focus, fields, fallback)` 负责冻结、键/枚举/fallback 校验。
- `VisualTurn(prompt, history, has_image)` 是路由输入。
- `VisualRoute(kind, scene_id='', observation_profile=None)` 只允许
  `generic` / `request_image` / `guided`。
- `VisualPack` 是可选的 `select_visual_route` / `guide_visual_turn` 协议。

`guided` 的 `scene_id` 是包私有、平台不解释的稳定 ASCII id。只有 guided
可以带 `scene_id` 和 `observation_profile`。通用/请求图片不得携带二者。

[`image_dialog.py`](../../runtime/modules/instances/runtime/image_dialog.py) 的
`run_typed_visual_turn` 接收的就是路由时的同一个 `VisualTurn` 和同一个
`VisualRoute`。路由一次确定，执行阶段不再调用分类器，也不会把 generic 图片
“降级”成业务 observer。

## 5. 选中附件场景与 Skill 懒加载

边刷 Skill 位于
[`descriptor.json`](../../business/robot_vacuum_visual/skills/side_brush_observation/descriptor.json)
和 [`SKILL.md`](../../business/robot_vacuum_visual/skills/side_brush_observation/SKILL.md)。
[`observation.py`](../../business/robot_vacuum_visual/observation.py) 只在
**guided + 实际附件** 的选中场景读取以下内容。

1. 先读小的 descriptor，校验 id/schema/revision/fields/fallback。
2. 再读 SKILL.md 的 focus body。
3. 两者都有硬字节上限。缺失/非法/超限抛 `ObservationSkillError`，
   平台映射为现有 `image_guide_failed`，不会伪造 profile 或降级到 generic。

导入 pack、通用文本、通用图片、guided 纯文本都不会读取 Skill body。legacy
`guide_image_turn` 使用调用方已经得到的 observation，也不会为了路由去打开
Skill。

side-brush 子问题仍由 [`plugin.py`](../../business/robot_vacuum_visual/plugin.py)
的 `guide_visual_turn` 执行。unclear/en-route 请求重拍，其他部件提示重新确认，
obstructed 进入清理/更换，clear 先问实际症状。模型确认和 unsupported safeguards
保持原有 action 契约。procedure 查询通过 lazy lookup，只有真的需要步骤/媒体
时才打开 `RVS_KNOWLEDGE_DSN`。照片观察不等于维修成功，也不伪造维修状态。

## 6. 当前未闭合的边界

以下都是源码现状，不应在验收材料里写成“已完成”。

- **旧 shim/兼容视觉仍在源码。** `runtime/core/scenarios/spec.py`、
  `runtime/modules/runtime/office_tools.py` 等兼容 shim 仍存在。
  `vision.observe_image` 和 legacy `classify_scene` / `guide_image_turn`
  仍保留，供旧调用方使用。
- **workspace 后端缺失时返回显式 unavailable。**
  [`context_server.py`](../../runtime/modules/mcp/context_server.py) 对预期的
  `modules.workspace` 缺失返回 `context_backend_unavailable`，不返回空结果或
  平台替身。其他依赖异常不吞。
- **DocAtlas 本地 bridge 未完成真实 E2E 闭合。** 已有本地 adapter、超时/环境
  allowlist 和 mocked 单测，但没有把它写成真实 provider/bridge 全链路已验收。
- **其他工具盒未批量迁移。** 当前只把 office 的 canonical 实现落到
  `modules.tools.office`。coding/research/mcp/rag 等没有做整批搬迁。
- **现有 public/live 链接与已发布入口未在本阶段改动。**
  本次归档只处理四个 clean tracked docs，不声称 dirty `eval/`、旧 replay、
  session/workspace 或二进制已移动。

## 7. 何时扩平台、包、Skill 或工具

- **平台** 负责跨多个包都成立的传输、存储、权限、错误码、HTTP/SSE 边界，
  例如附件 store、typed route 执行器、通用 vision transport。
- **业务包** 负责词汇、业务 action、型号/安全约束、用户可见话术，例如
  side-brush 的 model gating、unsupported 提示和 procedure action。
- **Skill** 存放选中场景的观察说明/字段/fallback，只在 selected attached scene
  读取。不要把通用聊天规则塞进 Skill。
- **工具** 用于模型需要显式调用、可复用、可审计的动作。能复用 office 工具就不
  新建一套平行实现。
- **场景路由 vs 执行。** 路由只决定 `generic` / `request_image` / `guided` 和
  opaque `scene_id`。观察、procedure 查询、action 选择和答案生成在 route 之后
  执行。不要在执行阶段重新分类，也不要引入新框架。

## 8. 证据与归档

已记录的 focused 证据包括 **390 pinned focused**、真实视觉产物
`3ce80529b2`、独立 attachment-only 真实产物 `53f3dafa6b`，以及 **94 focused
repeat verified**。独立的 synthetic second visual pack acceptance 已通过。
该包是 `shape_inspector`，场景是 `shape_inspection`。该产物与当前 runtime
字节一致，只依赖 attachment store 即可打开和运行。一次真实 DeepSeek 单例
结果为 `red_circle`。HTTP 结果为上传 201、messages 200、history 200，且没有
绑定 T4 术语，整个过程隔离运行。证据报告保留在仓库外，不写入发布文档。
独立 Office 产物 `office_probe-v1-15fe98b738` 已通过正式 HTTP/SSE 验收。工具轨迹中的 `list_notes` 返回了种子笔记，会话历史保存了同一标题。临时实例和凭据文件已清理，端口已释放。该确定性工作流只有 `call_tool` 节点，本次未测量模型出口流量。旧式实例的业务包解析异常降级已修复，修复后 100 项边界测试通过。第二个 pack 的验收只覆盖该 synthetic 单例，
不把它扩大成泛化 provider 矩阵。原有未闭合风险仍成立。

四个历史文档已归档，入口是
[`trashcash/README.md`](../../trashcash/README.md)。归档仅为历史参考，不是当前
验收证据。当前 dirty `eval/`、旧 replay/session/workspace 和二进制没有被移动。

更大的 pack 设计约定见同目录的
[`business-packs.md`](business-packs.md)。
