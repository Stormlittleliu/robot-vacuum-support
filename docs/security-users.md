# 用户管理与会话隔离运维（M4.2 / M4.3）

本文是**平台级**运维手册：认证失败封禁（4.2）、用户主体生命周期与会话隔离（4.3）、token 轮换，以及对应的审计/指标关注点。这些能力属于平台（`runtime/modules/instances/runtime/`），对所有业务包生效；实现以 `server.py`、`auth_guard.py`、`auth_store.py`、`audit.py` 与 `tests/` 为准，本文只描述可运维的事实，不复制代码。

> 所有示例都是占位符：管理员/访问 token 用 `$RVS_ADMIN_TOKEN` / `$RVS_ACCESS_TOKEN` 表示，一次性用户 token 用 `<token>` 表示。**不要**把真实值写进仓库、工单、聊天记录或命令历史。

## 1. 主体与凭据

| 凭据 | 用途 | 存放/来源 |
|---|---|---|
| `RVS_ADMIN_TOKEN` | 管理 API（人工后台、`/api/admin/users`）的唯一 Bearer | 服务器 `~/rvs/.env.docker`（0600），经发布链路下发 |
| 用户 token（每主体一枚） | 用户侧 API：会话、文件、转人工等 | 服务端只存 `token_sha256` + salt；明文只在 `add`/`rotate` 响应中出现**一次** |
| `RVS_ACCESS_TOKEN` | 历史共享访问门禁（单租户演示） | 迁移期保留；遗留会话归属 legacy 主体 |
| `ALT_TOKEN` | 演示用固定替代 token（nginx map 翻译成真实 token） | `~/rvs/ALT_TOKEN` + `nginx-extra/http-extra/00-alt-token.conf`（0600）；M4.3 迁移完成后应撤销 |

用户主体字段（管理 API 返回，**绝不含 token 哈希/盐**）：`subject_id`、`role`（`user|admin`）、`source`（`store|legacy_env`）、`created_at`、`expires_at`、`revoked_at`。`role` 是主体属性，用于审计和后续授权扩展；管理端点本身仍只接受 `RVS_ADMIN_TOKEN`。

管理端点（全部要求管理员 Bearer）：`GET /api/admin/users`、`POST /api/admin/users`（返回一次性明文 token）、`POST /api/admin/users/{id}/revoke`、`POST /api/admin/users/{id}/rotate`。管理写请求必须是 `application/json`（`rvsctl` 会发 `{}`），并受 Origin 校验保护。

## 2. 生命周期：`rvsctl user`

`rvsctl` 在 `E:\k8s-tools\cloud`，跑在服务器（自动读 `$APP_DIR/.env.docker` 的管理员 token），或从工作站经短命 SSH 隧道（`RVS_SSH_HOST`，默认 `aliyun`；`RVS_API_TUNNEL_PORT`，默认 18084）。工作站需先 `export RVS_ADMIN_TOKEN=...`；`RVS_API_BASE=http://host:port` 可覆盖端点。

```bash
# 列出主体（表格：subject_id / role / source / expires_at / revoked）
rvsctl user list

# 新建用户；--role 默认 user；--expires 只接受 YYYY-MM-DD；token 只显示这一次
rvsctl user add alice --role user --expires 2027-01-31 --note "售后一组"
# token: <token>
# WARNING: this token is shown only once; save it now, it cannot be read again.

# 轮换：发新 token，旧 token 立即失效（用户会掉线，需重新登录）
rvsctl user rotate alice

# 吊销：该主体所有 token 立即失效，记录保留（revoked_at 非空）
rvsctl user revoke alice
```

约定：

- `add`/`rotate` 打印的 `<token>` 是唯一一次明文机会，立即交给用户或存入密码管理器；丢失只能 `rotate`。
- `expires_at` 到点后 token 失效；当前没有"编辑主体"端点，延期 = `revoke` 后重新 `add`（或先 `rotate` 再按需重建）。已吊销/已过期的主体**不能** `rotate`（返回 409 `user_revoked` / `user_expired`），避免把停用账号复活。
- 至少保留一名可用管理员：吊销最后一个有效管理员返回 409 `last_admin`。
- 非 2xx 时脚本打印服务端 `detail` 并非零退出；`401/403` 先怀疑管理员 token 不是当前值。
- 用户删/停由 `revoke` 表达，主体记录不删除，保证审计可对账。

## 3. 会话隔离语义（4.3）

- 每个会话记录归属创建它的 `subject_id`；**A 用户看不到 B 用户的会话**（列表、消息、文件、handoff 全部按归属过滤）。
- 直接访问他人的会话 id 返回 **404**（不是 403），不泄露"该会话是否存在"。
- 管理后台按管理员凭据可查看工单/会话摘要；管理员 `role=admin` 主体调用用户侧接口时不做归属过滤（能看到全部会话），用户侧只看到自己的。
- M4.3 之前的旧会话没有主体归属，统一归 `RVS_LEGACY_OWNER` 指定的 legacy 主体（默认 `legacy-access`，即历史共享访问 token 的主体）。迁移期给 legacy 主体发一枚 token，让旧演示会话继续可读；新用户一律用新 token。
- 共享 `RVS_ACCESS_TOKEN` 在 4.3 后映射为 `legacy-access` 主体，只对它自己的会话可见；迁移完成后轮换并移除。

## 4. Token 轮换流程

### 4.1 管理员/访问 token（服务器侧，按发布链路做）

1. 先备份 `~/rvs/.env.docker`（0600；真实值不进仓库）。
2. 生成新 token：在服务器执行 `python3 rotate_tokens.py`（脚本在工作站 `E:\k8s-tools\cloud\rotate_tokens.py`，用 `ssh aliyun 'python3 -' < rotate_tokens.py` 送入；只重写 `~/rvs/.env.docker` 的两行，原子替换，仅打印长度）。
3. 重新渲染替代 token 的 nginx map：`python3 ~/rvs/nginx-extra/render_alt_token.py`（把新的真实 token 写入 0600 的 `http-extra/00-alt-token.conf`）。
4. 让 backend 重新读取 env：`rvsctl promote <current_tag>`（同 tag 重放发布链路；`set_env_image` 只改镜像行，不碰 token）。不要手改运行中的容器。若该 tag 没有对应 release bundle（环境曾被手工改过），退一步只重建 backend：`sudo docker compose --env-file .env.docker -f docker-compose.yml -f docker-compose.public.yml -p rvs up -d backend`，并在变更记录注明这是密钥轮换对 C1 的例外。
5. 让 frontend 重载新 map：`sudo docker compose --env-file .env.docker -f docker-compose.yml -f docker-compose.public.yml -p rvs exec frontend nginx -s reload`。
6. 冒烟：`curl -s 127.0.0.1:8080/api/health`、用新管理员 token 调 `rvsctl user list`、用一枚用户 token 建会话。旧 token 必须立即 401。
7. 同步 ACR 凭据：`/etc/rvs/acr.env` 与工作站 `acr.env` 由 `ALT_TOKEN` 派生，**轮换 token 时必须一起更新**，否则下一次 `rvsctl promote/staging` 拉镜像失败。

### 4.2 用户 token

`rvsctl user rotate <subject_id>`；把新 `<token>` 交给该用户，旧 token 立即失效。用户丢失 token 也走同一命令（不需要重建主体）。

### 4.3 legacy 主体迁移

1. `rvsctl user add legacy --role user --note "M4.3 之前的历史会话"`，保存 `<token>`。
2. 在 `~/rvs/.env.docker` 设 `RVS_LEGACY_OWNER=legacy`，按 4.1 的发布方式生效。
3. 验证：旧会话在新 token 下可读；用户 A 访问用户 B 的会话得 404。
4. 把真实用户逐个 `add` 并发放 token，观察一周后 `revoke` 共享 token、下线 `ALT_TOKEN` 与替代 map。

## 5. 审计与指标关注点

```bash
# 4.2 认证失败封禁：被拒时 429 code=too_many_auth_failures + Retry-After
rvsctl metrics | grep -E 'rvs_rate_limited_total|rvs_audit_events_total'
# 认证失败/登录审计（既有事件名；用户管理事件名以实现为准）
rvsctl audit --action admin_auth --actor-type anonymous
rvsctl audit --action access_auth --actor-type anonymous
# 用户管理操作对账
rvsctl user list
```

- 指标 `rvs_rate_limited_total{zone="auth_fail"}` 只统计**封禁期间的 429**（4.2，先查 ban 再比 token，带正确 token 也会 429）；nginx 层 4.1 的 429（`api`/`admin`/`session`/`conn` 区）只出现在 nginx access log。
- 审计：认证失败逐次落 `admin_auth` / `access_auth` + `result=denied`；封禁拒绝落 `rate_limited` + `object_type=auth_guard`（含 `retry_after`）；用户管理写入落 `admin_write` + `object_type=user`，`extra.change` 为 `user_create` / `user_revoke` / `user_rotate`，可用 `rvsctl audit --action admin_write` 对账。
- 4.2 阈值：`RVS_AUTH_FAIL_LIMIT`（窗口内次数，默认 30，`0` 关闭）、`RVS_AUTH_FAIL_WINDOW`（默认 300s）、`RVS_AUTH_FAIL_BAN`（默认 900s）。生产 compose 设置 `RVS_TRUST_PROXY_HEADERS=1`，按 nginx 传来的真实客户端 IP 计数；**没有它时所有请求会被当成同一个 nginx 地址，一个人触发封禁会连带所有人**。
- 巡检：`user list` 与预期名单对账（每个主体可过期/可吊销）；`429`/`auth_fail` 突增先看 access log 的 `$remote_addr` 与 `$request_id`；封禁是进程内状态，backend 重启即清空（可接受，但不要据此判断"没发生过"）。

## 6. 备份、边界与风险

- 用户主体与 token 哈希在 `/data` 卷内（与审计、会话同卷），按 C3 整卷备份/恢复：`rvsctl promote` 之外的恢复操作见 `BACKUP.md` / `docs/deployment.md`；恢复后**旧 token 依然有效**，恢复卷等于恢复凭据状态。
- 单实例单 worker：封禁状态与用户存储都在本进程/本卷，不支持多副本。
- 管理员 token 是全局最高权限（可增删主体、读所有会话摘要）；泄漏等价于全量用户数据泄漏，按 4.1 轮换并检查审计。
- 用户系统不支持自助注册/改密/找回，一切由管理员发放；多管理员、细粒度角色暂未实现。
- 服务器公网仍可能是明文 HTTP（见 `docs/deployment.md` 与待办 27）：token 在链路上可被旁路读取，M4.3 不能替代 HTTPS。
