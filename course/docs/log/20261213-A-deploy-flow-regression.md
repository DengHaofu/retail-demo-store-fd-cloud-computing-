# 2026-12-13 A｜部署流程修复与双存储验收

- PR：[#7](https://github.com/Jiadezhende/retail-demo-store/pull/7) · 分支 `codex/fix-deploy-flow`
- 修复提交：`1fee047` · containerd 验收记录提交：`3c5d8d9`
- 涉及路径：`course/src/cli/commands/deploy/`、`course/src/lib/kubernetes/`、`course/deploy/retail/README.md`
- 结论：133 项离线测试通过；经典及 containerd 两种 Docker 镜像存储下的 fixed 部署、重复部署与真实购物冒烟均通过。

## 问题与修复

组员反馈 `deploy fixed` 在镜像准备阶段报 `Locked image content changed`。旧实现把宿主 Docker `.Id` 当作跨存储驱动一致的内容标识；经典存储返回 config digest，而本次 containerd 环境返回 manifest/index digest，同一镜像因此被误判为内容变化。

- 已有镜像锁改为按完整 `pullRef` 与 `RepoDigests` 精确匹配；存在多个摘要时保留原锁定值，拒绝缺失或不一致的摘要。宿主 ID 继续用于运行记录、本地标签与节点缓存判断，不匹配时保守重新导入单平台归档。
- 真实部署发现第二处阻塞：Metrics 安装调用已删除的 `manifest.documents`。改经 `Cluster.render_manifest` 转换清单，与 Kustomize 共用 JSON 对象流解析。
- 补充镜像锁、Metrics 安装调用路径及单对象/List/连续 JSON 文档的回归测试。镜像测试在旧代码上出现 2 个失败、2 个错误；修复后全套 133 项通过。

## 真实验收结果

| 验证项 | 经典存储 | containerd 存储 |
| --- | --- | --- |
| 首次 fixed 部署 | 通过；8 个 Pod 就绪、3 个 PVC 绑定 | 通过；8 个 Pod 就绪、3 个 PVC 绑定 |
| Metrics API 与资源预算 | 通过 | 通过 |
| 重复 fixed 部署与购物冒烟 | 通过；PostgreSQL 订单数由 15 增至 16 | 通过；PostgreSQL 订单数由 0 增至 1 |
| 重复部署资源身份与摘要比较 | 未单独记录此项比较 | 8 个 Pod、3 个 PVC 的 UID 不变；版本、镜像摘要汇总、参数及清单摘要不变 |
| 验证后停止 | 通过；保留集群和数据 | 通过；业务 Pod 为 0、三节点 Ready，保留 PVC、数据与镜像 |

containerd 验收使用 Docker Desktop 中的 Engine 28.4.0 / API 1.51，证据确认 `driver-type=io.containerd.snapshotter.v1`。直接使用原经典存储生成的镜像锁：8 个宿主 ID 全部变化，8 个 `pullRef` 全部不变，镜像准备、单平台归档导入和实际运行均通过，无需追加代码修复。

此次结果限于部署修复，不等同于完整破坏性 `status --check` 或正式对照实验；部署配置分层改造后的完整 `status --check` 本次未重跑。本机验收后状态见上表，团队交付范围见 [TEAM.md](../TEAM.md)。

## 环境卡点与处理

- 经典环境首次部署因 Allocatable 漂移失败；按 kind-cluster skill 重校既有集群预算后通过，未放宽资源校验。
- 切换到 containerd 后旧容器不可见，但项目网络和本地 ownership 标记仍存在。备份旧连接记录，核对网络为空且所有权匹配后按 skill 清理遗留项，再按原固定规格创建三节点集群；网络与预算探针通过，原业务数据未迁移。
- 节点镜像经用户代理的新加坡节点下载，低速触发 600 秒超时；按用户要求停止。用户调整域名规则后，剩余约 26 MB 连同校验、解包约 9 秒完成。这只是续传改善，不作为完整下载吞吐基准；未更换镜像源或锁定摘要。
- 验收后核对所有 `pullRef` 不变，仓库镜像锁恢复原基线；宿主 ID、标签及顺序差异保留在运行证据中，不作为镜像版本变更提交。

## 证据与复现

以下路径均相对 `course/.evidence/`；运行产物不入库。目录中的时间戳为 UTC，对应本地 2026-12-13。

| 路径 | 证据内容 |
| --- | --- |
| `20261212T162531Z-budget-correction/` | 经典环境预算重校通过 |
| `retail/20261212T162601133529Z-deploy/` | 复现 Metrics 失效调用 |
| `retail/20261212T162729339247Z-deploy/` | 经典存储首次部署通过 |
| `retail/20261212T162844440471Z-deploy/` | 经典存储重复部署与购物冒烟通过 |
| `retail/20261212T162929479634Z-stop/` | 经典环境验证后停止 |
| `20261213-containerd-cluster/` | `result.json`：集群验收；`image-transport.json`：存储驱动 |
| `retail/20261212T165633685751Z-deploy/` | containerd 首次部署；`storage-comparison.json`：旧锁与宿主 ID 比较 |
| `retail/20261212T170615702158Z-deploy/` | containerd 重复部署与购物冒烟；`idempotency.json`：资源身份及摘要比较 |
| `retail/20261212T170840798167Z-stop/` | containerd 环境验证后停止 |

在 `course/src` 下依次执行：

```powershell
python -B -m unittest discover -s . -p "test_*.py"
python -B -m cli deploy fixed
python -B -m cli deploy fixed --smoke
python -B -m cli stop
```

前提是按 kind-cluster skill 准备好对应存储环境的三节点集群。部署预期退出码 0、JSON `ok=true`，购物冒烟结果 `smoke.passed=true`；`--smoke` 会新增测试订单，`stop` 保留数据。

## 引用

- 任务：`course/docs/tasks/T01_实验平台需求.md`
- 部署入口：`course/deploy/retail/README.md`
