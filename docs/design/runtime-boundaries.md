# 运行时边界（最新已验证切片）

> 仅适用于 `codex/rvs-multimodal` 的父提交 `3d74274763a75ab1a120638dc9da88a3ed7928e7`。该父提交已由独立真实服务端
> 验证 5 轮对话 + 1 张图片上传/回显；本文档提交不新增运行验证，其他分支不得据此
> 声称拥有或验证了视觉能力。

- **平台**：`runtime/` 负责 HTTP/SSE、会话、RAG、工具、鉴权、观测与产物构建，不 import
  具体业务包。
- **业务包**：`business/<pack_id>/` 通过 `pack.json` 与 `plugin.py` 的 `BusinessPack`
  协议接入；视觉包只在 guided + 实际附件场景读取 `SKILL.md` 与 descriptor。
- **产物边界**：构建器只收 `runtime/`、`product_ui/`、依赖声明和选中的
  `business/<pack_id>/`；实例挂载只读 artifact 与可写 `/data`。
- **视觉路径**：上传/读取附件 → 一次 typed route（`generic` / `request_image` /
  `guided`）→ 包内执行；通用图片不降级成业务观察，路由确定后不在执行阶段重新分类。
- **未闭合边界**：旧兼容 shim、DocAtlas bridge 与其他工具盒迁移不在本次视觉验证范围；
  不把 mock、单测或局部组件结果写成真实 provider E2E。
