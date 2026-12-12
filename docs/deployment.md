# 部署与验收

`docs/platform-description` 是 BusinessPack 基线文档分支：包含 `business/robot_vacuum/` 与 `business/demo_faq/`；不包含 `robot_vacuum_visual`，不把视觉能力写成已交付。

## 准备实例

仓库提供 Docker Compose 入口。以本分支的 `.env.docker.example` 和 `docker-compose.yml` 为准，在仓库外准备模型凭据、访问凭据和有权使用的知识资产。检查容器挂载、持久化目录以及端口配置后再启动。具备选包构建器的分支可先生成选中的业务产物，再用实例配置绑定运行环境。

```bash
docker compose --env-file .env.docker config --quiet
docker compose --env-file .env.docker up -d --build
docker compose --env-file .env.docker ps
```

## 正式验收

先检查健康与就绪，核对实例的产物和业务身份。以普通用户凭据打开产品，新建会话，验证一次成功请求和一次有明确预期的失败请求。视觉实例还应核对图片上传、预览、SSE 和会话历史。更新前记录上一可用产物、配置与备份位置。业务失败与基础设施故障要分别记录。

[项目说明](PROJECT.md) · [仓库与交付边界](standalone.md)
