# Kubernetes 练习清单（基于本项目）

这套清单是"骨架已搭好、你来练"：集群、镜像、基础清单都已就绪并在本机跑通，
你按下面的题目亲手操作和修改。每道题都写了**应该看到什么**，凡是标"实测"的
都是在这台机器上真实跑出来的结果。

---

## 0. 现在你手里有什么

| 东西 | 位置 / 地址 |
|---|---|
| `kubectl` 1.37.3、`kind` 0.33.0 | `E:\k8s-tools\bin`（已加入用户 PATH，新开终端生效） |
| 集群 `rvs`（Kubernetes 1.37.0，单节点） | 节点容器名 `rvs-control-plane` |
| 集群配置文件 | `E:\k8s-tools\kubeconfig`（用 `KUBECONFIG` 环境变量指向它） |
| 应用清单 | `deploy/kustomization.yaml` + `deploy/k8s/*.yaml` |
| 浏览器入口 | 客户端 `http://127.0.0.1:18081/` ，人工后台 `http://127.0.0.1:18081/admin` |
| 镜像导入脚本（仅本机需要） | `E:\k8s-tools\import-image.sh` |

**每次练习前做两件事：**

```powershell
$env:KUBECONFIG = "E:\k8s-tools\kubeconfig"
```

然后**另开一个终端窗口**，让它在整个练习期间一直开着：

```powershell
docker logs -f rvs-control-plane      # 顺便就是节点的实时日志；按 Ctrl+C 结束
```

原因（实测）：本机的 Docker 引擎在最后一条 docker 命令之后**十几秒**就会自动
停止，而 `kubectl` 不算 docker 命令，维持不了它。引擎一停，集群节点容器跟着
停。上面这个常驻窗口就是一个一直连着的 docker 客户端。

**如果 `kubectl` 还是连不上**：执行一次 `docker ps`，它会把引擎和节点唤起，
约 45 秒后两个 Pod 重新就绪（实测），应用状态不丢。`RESTARTS` 列的数字会
每停一次加一，这是正常的。

---

## 1. 文件导览（先读一遍，再做题）

| 文件 | 讲什么 | 重点看 |
|---|---|---|
| `deploy/k8s/Dockerfile` | 在 compose 用的镜像上叠一层资产 | 构建上下文是 `assets/` 目录 |
| `deploy/k8s/kind-config.yaml` | 集群定义 | `extraPortMappings` 把 30080 映射到本机 18081 |
| `deploy/kustomization.yaml` | Kustomize 入口 | `namespace`、`configMapGenerator`、`images` |
| `deploy/k8s/00-namespace.yaml` | 命名空间 | 清理用 `kubectl delete -k deploy` |
| `deploy/k8s/01-backend.yaml` | 配置、数据卷、后端、Service | `strategy`、三个探针、`fsGroup` |
| `deploy/k8s/02-frontend.yaml` | 前端 | 两个 `initContainers`、`emptyDir`、`subPath`、`NodePort` |

一条请求的路径：浏览器 → 本机 18081 → 节点 30080 → `frontend` Service →
nginx → `backend` Service → 后端 Pod 8000 端口。

**和 compose 的对照：**

| compose | Kubernetes |
|---|---|
| `environment:` | ConfigMap（非密钥）+ Secret（令牌与模型 Key） |
| `volumes: rvs-data:/data` | PVC `backend-data` |
| `depends_on: service_healthy` | `readinessProbe` + Service 只把就绪的 Pod 加入后端 |
| `ports: 18080:8080` | NodePort 30080 + kind 的 `extraPortMappings` |
| `restart: unless-stopped` | Deployment 自动维持副本数 |
| `nginx.conf` 挂载文件 | `configMapGenerator` 从同一个文件生成 ConfigMap |

Secret 没有写成文件（不应入库）。重建命令：

```powershell
# 在仓库根目录；值不会显示在屏幕上
kubectl -n rvs create secret generic rvs-secrets `
  --from-literal=RVS_ADMIN_TOKEN=<值> `
  --from-literal=RVS_ACCESS_TOKEN=<值> `
  --from-literal=DEEPSEEK_API_KEY=<值>
```

---

## 2. 练习 A：看与操作（不改任何东西）

每题做完回答后面的"想一想"。

**A1 对象全景**

```powershell
kubectl -n rvs get all,pvc,cm -o wide
kubectl -n rvs get pods -o yaml | more
```
想一想：Pod 名字里的随机后缀、ReplicaSet 名字里的 `pod-template-hash` 各是谁加的？

**A2 探针与事件**

```powershell
kubectl -n rvs describe pod -l app.kubernetes.io/name=backend
```
看 `Events` 段和 `State`。想一想：为什么首次启动用了几十秒却没有被判定失败？
（提示：`startupProbe` 的 `failureThreshold × periodSeconds`。）

**A3 日志**

```powershell
kubectl -n rvs logs deploy/backend --tail=50
kubectl -n rvs logs deploy/frontend -c wait-backend     # 第一个初始化容器
kubectl -n rvs logs deploy/frontend -c copy-ui          # 第二个初始化容器
```
后端日志第一行是"现场构建产物"，这就是启动慢的原因。

**A4 进容器**

```powershell
kubectl -n rvs exec -it deploy/backend -- sh
ls /assets /data ; cat /proc/1/cmdline | tr '\0' ' ' ; exit
```

**A5 端口转发（不经过 NodePort 的另一种访问方式）**

```powershell
kubectl -n rvs port-forward svc/backend 8000:8000
# 另开窗口： curl http://127.0.0.1:8000/api/health/live
```
想一想：这时访问 `/admin.html` 会怎样？为什么？（提示：`RVS_SERVE_STATIC=false`。）

**A6 用浏览器访问** `http://127.0.0.1:18081/` 发一条消息，然后观察：

```powershell
kubectl -n rvs exec deploy/backend -- cat /sys/fs/cgroup/memory.current
```
实测：空闲约 75MB，一轮对话期间升到约 1000MB，**对话结束后不下降**
（每个用过的会话常驻一个工作进程）。

---

## 3. 练习 B：亲手改（每题做完改回去，或 `kubectl apply -k deploy` 恢复）

**B1 副本数改成 2** —— `kubectl -n rvs scale deploy/backend --replicas=2`

实测：两个 Pod 都正常 Running，都进入 Service 后端；对同一会话读 8 次，全部
成功，请求被分到两个 Pod（3 次和 5 次）。
想一想：读没问题是因为会话文件在共享数据卷上。那么**写**会出什么问题？
（提示：会话锁和工作进程在各 Pod 的内存里；跨节点时数据卷还挂不上。）
做完改回 1。

**B2 探针路径改错** —— 把 `readinessProbe` 的路径改成 `/api/health/nope`，`kubectl apply -k deploy`

应看到：Pod `Running` 但 `0/1`；`kubectl -n rvs get endpointslices` 里它变成
`ready=false`。想一想：这和 `livenessProbe` 失败的区别是什么？

**B3 去掉启动探针** —— 删掉 `startupProbe` 后重新部署

观察 `RESTARTS` 列和 `kubectl -n rvs get events`。想一想：构建慢的容器为什么
需要单独的启动探针，而不是把存活探针的间隔调长？

**B4 内存上限调到 512Mi** —— 改 `resources.limits.memory`，重新部署后发一条消息

应看到：Pod 被杀后重启，`describe pod` 里写着 `OOMKilled`。这是 A6 那个
1000MB 的直接后果。做完改回 `3Gi`。

**B5 改 nginx 配置** —— 在 `deploy/nginx.conf` 的 `/healthz` 段把 `"ok\n"` 改成 `"hello\n"`，`kubectl apply -k deploy`

应看到：生成了**新名字**的 ConfigMap（名字末尾的哈希变了），前端 Deployment
自动滚动更新；`curl http://127.0.0.1:18081/healthz` 返回 hello。
想一想：为什么不给 ConfigMap 固定名字？（答案在 `kustomization.yaml` 的注释里。）

**B6 加一个环境变量** —— 在 `01-backend.yaml` 的 ConfigMap 里加一行，`kubectl apply -k deploy`

应看到：后端是**先停旧 Pod、再起新 Pod**（`strategy: Recreate`）。把它改成
`RollingUpdate` 再试，观察差别和代价。

**B7 完整更新一次镜像**（最接近真实上线）

```powershell
# 1. 改一点代码或 product_ui 文案，然后构建
docker build -t rvs-backend:k8s-<新的git短号> -f deploy/k8s/Dockerfile assets
# 2. 存成文件并导入节点（仅本机需要，见第 5 节）
docker save -o E:\k8s-tools\rvs.tar rvs-backend:k8s-<新的git短号>
wsl -d DockerEngine -u root -- sh /mnt/e/k8s-tools/import-image.sh rvs.tar
# 3. 只改 kustomization.yaml 里的 newTag，然后
kubectl apply -k deploy
kubectl -n rvs rollout status deploy/backend
kubectl -n rvs rollout history deploy/backend
kubectl -n rvs rollout undo deploy/backend      # 回滚
```

**B8 删掉 `wait-backend` 初始化容器** —— 从 `02-frontend.yaml` 删掉它，
`kubectl apply -k deploy`，然后 `docker restart rvs-control-plane` 重启节点

实测（修复前）：节点重启后前端陷入 `CrashLoopBackOff`，一两分钟后才恢复。
想一想：读一下前端的日志（`kubectl -n rvs logs deploy/frontend -c frontend
--previous`），它为什么退出？为什么后端没有这个问题？做完把文件改回去。

---

## 4. 练习 C：从零写

**C1 备份数据卷**：写一个 Job，把 PVC 里的 `/data` 打包到一个新的 PVC。
（需要 `tar`，而本机节点拉不到外部镜像，见第 5 节，所以这题只能写到"清单
能通过 `kubectl apply --dry-run=server`"为止。）

**C2 把前后端合并成一个 Pod**（nginx 作为 sidecar，用 `emptyDir` 或直接
`127.0.0.1:8000` 通信）。想一想：合并后哪些东西可以删掉？

**C3 给 Ingress / HPA / NetworkPolicy 写清单并部署。** 本机集群都做不了：
需要拉外部镜像（Ingress 控制器、metrics-server），且 kind 自带的网络插件
不执行 NetworkPolicy。写清单、`--dry-run=server` 预检即可，留到有云服务器时做。

---

## 5. 这台机器特有的三个坑

1. **节点拉不到外部镜像**（Docker Hub、registry.k8s.io 都不通）。所以镜像要先
   `docker save` 成文件，再用 `E:\k8s-tools\import-image.sh` 导入节点；清单里
   后端写的是 `imagePullPolicy: Never`。注意不要手写 `kind load`，它会因为
   镜像包是多平台索引而报"content digest not found"。
2. **引擎空闲自停**。见第 0 节。
3. **Git Bash 会改写以 `/` 开头的参数**（例如 `/api/health/live` 被当成路径
   转换成 `C:/Program Files/Git/api/...`）。在 Git Bash 里用 kubectl 时先执行
   `export MSYS_NO_PATHCONV=1`；用 PowerShell 则没有这个问题。

---

## 6. 清理与重建

```powershell
kubectl delete -k deploy                       # 删应用，PVC 里的数据一并删除
kind delete cluster --name rvs                 # 删整个集群
kind create cluster --config deploy\k8s\kind-config.yaml    # 重建（节点镜像已缓存，约 1 分钟）
```
