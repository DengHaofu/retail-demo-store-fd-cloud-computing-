# 2026-12-13 A｜部署镜像锁与 Metrics 安装回归修复

- PR：未创建 · 分支 `codex/fix-deploy-flow` · 提交：见本文件所属 Git 提交
- 涉及路径：`course/src/cli/commands/deploy/`、`course/src/lib/kubernetes/`、`course/deploy/retail/README.md`
- 结论：133 项离线测试通过；经典 Docker 存储上的 fixed 部署、重复部署与真实购物冒烟通过；containerd 存储的 ID 差异有离线模拟回归，未做该存储下的真实部署。

## 做了什么

- 已有镜像锁按完整 `pullRef` 与 `RepoDigests` 精确核对，避免宿主 `.Id` 语义随存储切换导致误拒绝；多摘要时保留原锁定值。宿主 ID 继续作为运行记录和节点缓存判断依据，不匹配时保守重新导入。
- 修复真实部署发现的第二处阻塞：Metrics 安装调用已删除的 `manifest.documents`。改经 `Cluster.render_manifest` 转换清单，与 Kustomize 共用 JSON 对象流解析。
- 新增镜像锁、Metrics 安装调用路径及单对象/List/连续 JSON 文档的回归测试。镜像测试在旧代码上出现 2 个失败、2 个错误，修复后全套通过。

## 卡点与处理

- 首次真实部署因 Allocatable 漂移失败；按 kind-cluster skill 对现有集群重校预算，通过后继续。未放宽资源校验、未重建集群。
- 镜像锁生成物只有顺序变化，核对逐镜像字段完全一致后恢复原文件，不提交运行噪声。
- 环境证据在 `course/.evidence/`，不入库；以下目录时间戳为 UTC，对应本地 2026-12-13：
  - `20261212T162531Z-budget-correction/`：预算重校通过。
  - `retail/20261212T162601133529Z-deploy/`：复现 Metrics 失效调用。
  - `retail/20261212T162729339247Z-deploy/`：fixed 部署通过，8 个就绪 Pod、3 个绑定 PVC。
  - `retail/20261212T162844440471Z-deploy/`：重复 fixed 部署与购物冒烟通过，PostgreSQL 订单数由 15 增至 16。
  - `retail/20261212T162929479634Z-stop/`：恢复停止状态，活动业务 Pod 为 0，PVC 与三节点保留。

## 下一步（谁的什么）

- A/D 在组员的 containerd 存储环境复跑 `python -B -m cli deploy fixed`（`course/src` 下执行）；真实双存储验证尚未完成。完整破坏性平台验收和正式实验不属于此次回归结果。

## 引用

- 任务：`course/docs/tasks/T01_实验平台需求.md`
- 部署入口：`course/deploy/retail/README.md`
