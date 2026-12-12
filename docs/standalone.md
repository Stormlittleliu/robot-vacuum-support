# 仓库与交付边界

`docs/platform-description` 是 BusinessPack 基线文档分支：包含 `business/robot_vacuum/` 与 `business/demo_faq/`；不包含 `robot_vacuum_visual`，不把视觉能力写成已交付。

独立交付由代码、业务配置、安装或启动入口组成。模型凭据、实例配置、用户会话、数据库和第三方知识原文由部署方管理。发布产物应标识其业务、数据来源以及运行所需依赖。更换业务时检查包清单和资产绑定，升级平台时检查产物兼容性与会话行为。

[项目说明](PROJECT.md) · [部署与验收](deployment.md)
