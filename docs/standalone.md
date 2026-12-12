# 仓库与交付边界

`feat/business-packs` 是 BusinessPack 功能分支基线：包含 `business/robot_vacuum/` 与 `business/demo_faq/`；不包含 `robot_vacuum_visual`，不声称视觉五轮或图片链路已验证。

独立交付由代码、业务配置、安装或启动入口组成。模型凭据、实例配置、用户会话、数据库和第三方知识原文由部署方管理。发布产物应标识其业务、数据来源以及运行所需依赖。更换业务时检查包清单和资产绑定，升级平台时检查产物兼容性与会话行为。

[项目说明](PROJECT.md) · [部署与验收](deployment.md)
