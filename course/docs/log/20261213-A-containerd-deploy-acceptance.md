# 2026-12-13 A｜containerd 镜像存储真实部署验收

- PR：未创建 · 分支 `codex/fix-deploy-flow` · 提交：见本文件所属 Git 提交
- 验证代码：`1fee047`
- 结论：补齐真实 containerd 存储下的首次部署、重复部署及购物冒烟，均通过。本次无需追加代码修复。

## 做了什么

- Docker Desktop 中的 Engine 28.4.0 / API 1.51，运行证据确认 `driver-type=io.containerd.snapshotter.v1`。使用原镜像锁验证，8 个镜像的宿主 ID 均发生变化，8 个 `pullRef` 全部不变，全部通过准备及单平台归档导入。
- 按 kind-cluster skill 创建固定三节点集群，网络与预算探针通过；未改节点规格、预算、镜像来源或锁定摘要。
- 首次 fixed 部署通过：8 个 Pod 就绪、3 个 PVC 绑定、Metrics API 安装成功、资源预算通过。
- 重复 `deploy fixed --smoke` 通过：8 个 Pod 与 3 个 PVC 的 UID 均不变，版本、镜像摘要汇总、参数摘要和清单摘要不变；真实 UI 购物成功，PostgreSQL 订单数从 0 增至 1。
- 验证后执行 `stop`，业务 Pod 为 0，三节点 Ready，保留 PVC、数据和镜像。仓库镜像锁恢复原基线；containerd 生成记录保留在证据中，不将宿主存储差异提交为镜像版本变更。

## 卡点与处理

- 切换存储后旧容器不可见，但项目网络和本地 ownership 标记仍存在。备份旧连接记录，核对网络为空且所有权一致后按 skill 清理遗留项，再创建新集群。原业务数据未迁移。
- 首次节点下载经过用户代理的新加坡节点，观察到低速并触发 600 秒超时；按用户要求停止下载。用户调整域名规则后重试，节点层剩余约 26 MB 连同校验、解包约 9 秒完成，此结果只表示该次续传改善，不作为完整下载吞吐基准。
- 离线测试 133 项通过。此次验收范围是部署修复，不等同于完整破坏性 `status --check` 或正式对照实验。

## 证据与复现

目录时间戳为 UTC，对应本地 2026-12-13；运行产物均在 `course/.evidence/`，不入库：

- `20261213-containerd-cluster/result.json`：集群验收；同目录 `image-transport.json` 记录存储驱动。
- `retail/20261212T165633685751Z-deploy/`：首次部署；`storage-comparison.json` 比较旧锁与 containerd ID。
- `retail/20261212T170615702158Z-deploy/`：重复部署与购物冒烟；`idempotency.json` 保存资源身份和摘要比较。
- `retail/20261212T170840798167Z-stop/`：验证后停止。

在 `course/src` 下依次运行 `python -B -m cli deploy fixed`、`python -B -m cli deploy fixed --smoke`；预期退出码 0、JSON `ok=true`，第二次结果中 `smoke.passed=true`。`--smoke` 会新增测试订单。

## 引用

- 任务：`course/docs/tasks/T01_实验平台需求.md`
- 部署入口：`course/deploy/retail/README.md`
