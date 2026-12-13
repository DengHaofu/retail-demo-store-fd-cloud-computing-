# 2026-12-14 A｜部署身份和新检出回归验收

- 基于 [PR #8](https://github.com/Jiadezhende/retail-demo-store/pull/8) 后续分支 `codex/containerd-only`，修复提交 `4c25f89`。
- 涉及 `course/deploy/`、`course/src/cli/commands/deploy/`、`course/src/lib/kubernetes/`。
- 结论为两种 Git 换行设置分别通过 147 个测试，重建后六个维度的针对性验收通过。应用镜像摘要保持 `sha256:d479627f0a8a…`。

## 修复

两个上游清单和镜像锁按 LF 检出。部署与内部切换使用同一套目标模式摘要，切换后先写完整身份再采集快照。重复部署 HPA 时根据已记录的身份判断是否需要重新应用。查询使用已部署的身份。

镜像锁按容器名排序，记录渲染源引用与单平台配置摘要。仓库、标签或指定摘要变化会阻止沿用旧锁。缓存命中及导入完成后校验两台 worker 上的标签与配置摘要，部署时核对工作负载、Pod 和运行镜像。

## 验收

以下路径相对 `course/.evidence/`，时间戳使用 UTC。

| 维度 | 实测结果 | 证据 |
| --- | --- | --- |
| 功能正确性 | UI 购物使 PostgreSQL 订单数从 0 增至 1。回放中 16 个节点缓存、8 个运行镜像和 8 个源标签的单项异常均被拦截 | `retail/20261213T190257538514Z-deploy/result.json`、`20261214-negative-replay.json` |
| 幂等性 | fixed、fixed、HPA、HPA、fixed 共 5 次公开部署只导入 1 次商城镜像，8 个 Pod 和 3 个 PVC 的 UID 不变。同配置重复部署 HPA 保留两个 UID | `20261214-hpa-repeat.json`、`20261214-identity-audit.json` |
| 可复现性 | 两份独立检出的清单、镜像锁、参数及渲染摘要一致。自检中 5 份模式快照逐一匹配，包含 2 份 HPA 快照 | `20261214-checkouts.json`、`retail/20261213T190619573562Z-status-check/mode-after*.json` |
| Git 清洁性 | 分别以 `core.autocrlf=false/true` 检出 `course/` 和根忽略规则，渲染与测试后无变更。真实部署未改写锁文件 | `20261214-checkouts.json`、`20261214-identity-audit.json` |
| 下游影响 | 5 个服务的副本、端点及用量正常。配额拒绝、资源不足 Pending、控制权互斥、并发保护均通过，业务计数清零 | `20261214-query-services.json`、`retail/20261213T190619573562Z-status-check/result.json` |
| 干净启动 | 重建三节点，两个空 worker 导入 8 个商城镜像，Metrics API 可用，8 个 Pod 就绪、3 个新 PVC 绑定 | `result.json`、`retail/20261213T185726656041Z-deploy/result.json` |

临时检出使用真实 Kustomize 离线渲染，跳过需要私有 kubeconfig 的客户端初始化。真实集群在本机 Docker Desktop 的 containerd 存储上重建，沿用宿主镜像缓存。此次执行 `status --check --checks budget,ownership`，未运行其他六项平台自检、Docker Desktop 重启或正式对照实验。验收后通过 `cli stop` 停止商城，保留集群和 3 个 PVC。停机结果见 `retail/20261213T191117832363Z-stop/result.json`。

## 引用

- [T01 实验平台需求](../tasks/T01_实验平台需求.md)
- [集群构建与检查](../../skills/kind-cluster/SKILL.md)
- [商城部署与验收](../../deploy/retail/README.md)
