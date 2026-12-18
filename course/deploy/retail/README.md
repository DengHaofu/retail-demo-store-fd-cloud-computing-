# 本地商城部署与运行说明

上层需求：[T01](../../docs/tasks/T01_实验平台需求.md)。本目录属于 T01 / A；使用 AWS Containers Retail Sample，与仓库根目录原有的 Retail Demo Store 源码区分。

## 起点与边界

- 使用 Python 3.12+、启用 containerd 镜像存储的 Docker Desktop Linux 引擎、已建好的三节点 kind 集群、`kubectl` 与 Kustomize。从仓库根目录进入 `course/src` 后运行本页的 `python -B -m cli` 命令。
- `deploy`、`scale` 和 `restore` 在获取操作锁前检查宿主镜像存储。检查失败时可用普通 `status` 排查或用 `stop` 停止商城。存储切换注意事项见 [kind-cluster 前置条件](../../skills/kind-cluster/SKILL.md#前置条件)。
- 集群本身的创建、预算校正与清理不在本目录，沿 [kind-cluster skill](../../skills/kind-cluster/SKILL.md) 执行。
- **Docker Desktop 重启后先重校预算**：虚拟机 Capacity 可能变化，旧 `systemReserved` 会让 Allocatable 漂移；运行 `kind_cluster.py correct`，不要重建集群，也不要放宽平台校验。
- 本目录只维护商城对象：官方清单、上游锁、Kustomize 覆盖与镜像锁；部署总入口是 [`../index.json`](../index.json)，分层原则见 [`../README.md`](../README.md)。实验台组件与参数在 [`../lab/`](../lab/README.md)，三种模式的策略在 `../control/`；集群规格与 kind/Kubernetes 版本由 `cluster.json` 唯一登记。
- 命名空间、业务配额、基础副本、镜像覆盖、资源与生命周期都在 `overlays/local/` 的 YAML 中；业务/后端集合、PVC claim、镜像与基础副本由渲染结果派生，不再有 `images.json`、`volumes.json` 或 `environment.json` 清单。

## 配置来源

| 文件 | 唯一负责内容 |
| --- | --- |
| `upstream.lock.json` | 官方仓库、标签、提交、发布清单与源码归档 SHA256 |
| `base/kubernetes.yaml` | 官方发布清单原件，不手改；许可证见 `base/LICENSE` |
| `overlays/local/kustomization.yaml` | namespace、资源顺序、镜像覆盖、patch 列表 |
| `overlays/local/namespace.yaml` | 商城 Namespace |
| `overlays/local/quota.yaml` | `retail-budget` ResourceQuota（业务预算） |
| `overlays/local/storage.yaml` | 三个 PVC 的存储类与容量 |
| `overlays/local/app-config.yaml` | 应用配置：Catalog 内存、Orders 内存消息、Carts 建表开关、UI Service |
| `overlays/local/backends.yaml` | DynamoDB Local、Redis、PostgreSQL 的副本策略、资源与 PVC 挂载 |
| [overlays/local/lifecycle.yaml](overlays/local/lifecycle.yaml) | T04 的 `carts` 缩容退出钩子，已加入 Kustomize 补丁列表 |
| `overlays/local/remove-unused.yaml` | 删除 MySQL、RabbitMQ 相关对象 |
| `images.lock.json` | 按容器名排序的源引用、仓库摘要、本地标签和单平台配置摘要（生成物） |
| [`../index.json`](../index.json) | 指针：集群、base、覆盖、上游锁、镜像锁、实验台、模式 |

节点资源和 kind 版本沿用集群配置。候选伸缩服务需 S0 确认，尚未冻结。2026-12-04 用户已确认进入商城部署阶段，并明确允许：DaoCloud 拒绝 Catalog 后，本次可从官方仓库拉取业务镜像、DynamoDB Local、源码构建基础镜像与依赖；Redis/PostgreSQL 优先 DaoCloud。该授权不改变集群镜像与 kind 下载约定。脚本只访问渲染清单中的镜像源，临时失败仅重试同一源，不自动回退。

业务资源规格与生命周期的调参位置见[部署配置总纲](../README.md#4-调参导航)。`carts` 的 `preStop` 在缩容时延迟容器退出，为流量切换留出时间。正式对照各组使用同一份生命周期配置。

商城与 Metrics Server 通过同一单平台归档入口导入 kind。每次镜像准备记录 `image-transport*.json`。命令日志保留拉取失败与超时部分输出。

商城镜像的 `pullRef` 和 Metrics Server 的 `metrics.json.image` 都须在 Docker `RepoDigests` 中精确匹配完整仓库名与摘要。`localRef` 由该摘要派生。Metrics Server 部署清单直接使用导入控制平面的标签。

商城的 `sourceRef` 须与 Kustomize 渲染结果完全一致。变更源仓库、标签或指定摘要时，先在独立检出中移除待更新的锁条目，再运行 `deploy fixed` 重新生成，审查差异后与源清单一起提交。请保留其他条目，避免重新解析无关的可变标签。

`configDigest` 取自 Docker 导出的 linux/amd64 镜像配置。两个 worker 的 CRI 标签和配置摘要都匹配时才跳过商城导入。导入后再次核验，部署验收还核对工作负载模板、Pod 标签和运行中的镜像 ID。缺少配置摘要的旧锁会在首次成功导入后升级。Git 按 LF 检出两个受 SHA256 保护的上游清单及镜像锁，请勿通过忽略换行差异绕过校验。

## 环境清单

以下信息是实际环境的唯一入口，不在文档抄写数值：

| 项目 | 查询位置 |
| --- | --- |
| 宿主机与 Docker Desktop | `course/.evidence/engine.json`（ServerVersion、OSType、Kernel、CgroupVersion、NCPU、MemTotal） |
| kind 与 Kubernetes 版本、集群镜像摘要 | `course/.evidence/versions.json`、kind build 的 `result.json` |
| 三节点上限与校正后 Allocatable | `skills/kind-cluster/assets/cluster.json`、`references/budget-correction.md`、kind build/`correct` 的 `result.json` 与 `budget-correction.json` |
| 网络规划（API、Pod/Service 网段、Docker 网络） | `cluster.json` |
| 集群访问 | `python -B -m cli status`；kubeconfig 在 `course/.local/kind-cluster/private/kubeconfig`，context 由 `kind-` + cluster name 派生 |
| 本地 UI 入口 | `kubectl --kubeconfig <kubeconfig> --context kind-retail-kind -n retail-dev port-forward --address=127.0.0.1 service/ui 18080:80`；18080 是本地约定端口，不在配置中维护 |
| 资源预算表 | `python -B -m cli status` 生成 `budget.json`/`budget.md`（证据目录内） |

## 主入口：`python -m cli`

先从仓库根目录执行 `Set-Location course/src`。以下命令按需选用。首次部署或停机后保留数据重新启动，使用 `deploy fixed`。

```powershell
python -B -m cli deploy fixed
python -B -m cli status
python -B -m cli check
```

需要验证购物链路、手动伸缩或切换模式时，分别执行以下操作。`--smoke` 仅支持 `fixed` 和 `hpa`，会新增一笔演示订单。

```powershell
python -B -m cli deploy fixed --smoke

# 仅 fixed 模式、无 HPA/控制器时改单个已登记业务服务
python -B -m cli scale --service carts --replicas 2
python -B -m cli scale --service carts --replicas 1

# 切换控制方
python -B -m cli deploy hpa
python -B -m cli deploy fixed
python -B -m cli deploy autoscaler
```

`status` 成功表示已读取快照。确认环境就绪要看 `check` 的退出码和逐项结果。部署命令组成功时返回 `0`，stdout 输出含 `ok=true` 和 `evidence` 的 JSON。运行失败时检查 `error`，若有 `error.evidence`，可据此定位本次操作的证据目录。

`deploy` 的关键行为：

- 先渲染 `overlays/local`，从渲染结果派生 namespace、工作负载、PVC 与镜像，再准备镜像；不读独立清单。
- 首次执行安装 namespace、Metrics Server、控制预留/配额、业务清单与 fixed 模式；已有环境同模式执行幂等恢复，不同模式先校验目标（HPA 需 Metrics API；autoscaler 需 T03 清单与镜像），校验失败保留原控制方。
- 每次部署/切换在结果与状态记录中写入 `mode + version + digest + paramsSha256 + manifestSha256`。`paramsSha256` 来自目标模式参数文件；`manifestSha256` 覆盖渲染后的商城清单加目标模式对象，含探针、preStop、宽限期等生命周期字段；渲染清单同时保存在证据目录 `rendered-manifest.json`，可凭摘要回溯。
- 切换时先预检目标，确认旧控制方退出后交接预留、应用固定基线、启动新模式并核验控制权。首次直接部署自动模式时复用刚安装的固定基线。
- 切换中途失败时，只有确认旧控制方退出、新控制方已清理且仍持有操作锁，才尝试恢复 `fixed`。恢复成功时记录 `ready` 和 `lastSwitchFailure`，原命令仍报切换失败。未恢复时会尝试写入 `switch-failed`。请结合 `switch-failure.json` 和 `cli status` 核对现场。

命令参数和退出码见[部署命令说明](../../docs/modules/cli/deploy.md)。`B0`、`B1`、`B2` 是实验组名。`cli deploy` 只接受 `fixed`、`hpa`、`autoscaler`，省略模式时使用 `fixed`。

## 共同预算与模式

业务配额与资源规格以 Kustomize 覆盖为准（`overlays/local/quota.yaml` 的 ResourceQuota、`backends.yaml` 的资源规格）；[`../index.json`](../index.json) 只维护指针；控制组件预留与 Metrics Server 参数在 [实验台配置](../lab/README.md)；`course/deploy/control/<mode>/params.json` 维护各模式策略，当前为开发默认值、S0 后冻结。`status` 根据实时 Node/Pod requests 生成预算表，覆盖节点 Allocatable、固定组件、后端、固定业务、两个目标、控制组件和逐节点余量；预留额度与其实际组件只计一次。

| 模式 | 控制方 | 参数 | 预留 |
| --- | --- | --- | --- |
| `fixed` | CLI 按参数固定目标副本 | `control/fixed/params.json` | 占位 Deployment 保持 |
| `hpa` | 两个 CPU HPA | `control/hpa/params.json` | 占位 Deployment 保持 |
| `autoscaler` | T03 控制器（单副本 Recreate） | `control/autoscaler/params.json` + `../lab/control-plane.json` 的 `controller` | 占位切 0 |

伸缩目标由 [`../control/targets.json`](../control/targets.json) 登记；业务服务集合从渲染清单的 `app.kubernetes.io/component=service` 派生。Metrics Server 的清单、镜像与采集参数在 [实验台配置](../lab/README.md)：使用锁定的 DaoCloud 镜像，固定到控制平面，本地 kind 配置允许跳过 kubelet 服务端证书验证。fixed/hpa 模式在 `retail-control` 运行相同 requests 的占位组件，autoscaler（B2）由真实控制器替换。占位组件不执行容量策略，不作为 autoscaler 完成证据；实际控制组件用量由 `status` 单独记录，`kube-controller-manager` 的共享开销不能全部归因于 HPA。

`scale` 仅允许 fixed、无 HPA、无控制器时对业务服务生效；它不改模式、不改参数文件，也不与 `deploy` 并发。正式实验的切换与手动伸缩不在同一时段执行。

## 停止、恢复与实验起点

**日常停机和重新启动会保留业务数据。** `stop` 先停控制方，再将业务和后端副本缩到零，保留集群、命名空间、Service 与卷。重新部署 `fixed` 会按固定基线校正副本数，包括之前用 `scale` 手动调整过的副本。

```powershell
# 停机
python -B -m cli stop

# 下次使用时重新启动
python -B -m cli deploy fixed
python -B -m cli check
```

**仅在需要清空登记卷内的业务数据、重置实验起点时使用 `restore`。** 首次重置若没有已保存的商品指纹，需要通过 Checkout 读取 Catalog。若商城已正常停机，先按上面的步骤启动并确认就绪。重置中断时，应排障后重试 `restore`，普通部署会拒绝绕过未完成的重置。

```powershell
python -B -m cli restore
```

`restore` 按渲染清单确定工作负载和待清理的卷，分三步执行。

1. 核对 PVC/PV 绑定关系，取得商品指纹，记录 `restoring` 阶段。
2. 停止控制方，将业务和后端副本缩到零，清理残留维护 Job。再次确认卷绑定未变后，逐卷启动维护 Job 清空业务数据。
3. 启动后端，确保 DynamoDB 表存在，再按 `fixed` 基线启动业务并恢复控制预留。核对业务计数归零、商品指纹和卷身份未变后，记录 `ready`。重置过程中出错时会尝试记录 `restore-failed`。

正式实验前核对重置结果和 `status` 快照，切换目标模式后用 `check` 确认就绪，再启动观测和统一负载。若执行过 `--smoke`，正式采集前须再次重置数据。

## 平台验收

从 `course/src` 执行 `python -B -m cli check` 可只读核对当前环境，具体返回值见[部署命令说明](../../docs/modules/cli/deploy.md#状态与就绪)。

真实验收使用[独立集成测试](../../integration/README.md)。切换旧脚本时请核对报告覆盖的场景。节点重启会影响整个集群，恢复场景会清空测试数据，必须按排期在独立开发环境中执行。

Docker Desktop 重启后的手动恢复流程：`docker desktop start` → 若 kind 节点容器为 Exited 则 `docker start` 三节点 → 用 kind skill 的 `correct` 重校 Allocatable → `python -B -m cli status` → `python -B -m cli deploy fixed`。不重建集群，避免丢失节点内 PVC 数据。

## 单服务源码构建与本地 UI

单服务源码构建（`build-catalog` / `verify-source`）与旧 `serve` 随旧入口删除，`cli` 不提供对应命令。已有练习记录保留在 `course/.evidence/`，源码缓存与构建状态在 `course/.local/`；需要重建时按 `upstream.lock.json` 锁定的提交与官方 Dockerfile 手工执行。本地 UI 入口用 `kubectl port-forward`（见「环境清单」）。

## B2 交接契约

平台部署受限的 ServiceAccount/RBAC：读取节点、Pod 和资源指标；仅允许修改两个目标 Deployment 的 scale。A 维护镜像构建和单副本 Recreate 部署模板，C 交付控制器源码与策略，由 [实验台参数](../lab/control-plane.json) 的 `controller` 接入；入口仍为公开的 `autoscaler.main start --config ...`。控制器以集群内运行为默认：ServiceAccount 访问 API、配置经 ConfigMap 挂载、暴露 `/healthz`、`/readyz`、`/status`、`/metrics`，收到 `SIGTERM` 先停决策再退出。

`cli deploy autoscaler` 在停止旧控制方之前执行 B2 预检：清单身份、单副本 Recreate、单进程容器、SA、公开入口、版本化镜像、与占位相同的 requests、内存 limit、SIGTERM 契约、镜像 ID 与工作节点存在性、服务端 dry-run。任一不满足即失败并保留当前模式。控制器必须确认 `SIGTERM-quiesce-before-exit`；平台停止时等待真实 Pod 退出，不能以期望副本为零代替停止确认。

从 `course/src` 运行 `python -B -m cli deploy autoscaler`。首次构建需要可用的 Docker BuildKit 和锁定的 Python 3.12 slim 基础镜像。CLI 用源码、Dockerfile 和镜像锁的摘要标记 linux/amd64 镜像，核对两个 worker 的配置摘要，按需导入。fixed 和 hpa 可独立部署。

策略只编辑 [params.json](../control/autoscaler/params.json)。保留标有 PROVISIONAL 的开发值直至 S0。CLI 从商城清单派生业务命名空间，去掉占位参数并生成只读挂载的 `/etc/autoscaler/config.json`。商城 `version`、`digest` 跨组可比。B2 的 `paramsSha256` 覆盖完整策略，`manifestSha256` 还覆盖 ConfigMap 与控制器 Deployment。`controllerImageDigest` 对应镜像配置，`controllerConfigSha256` 是实际 UTF-8 配置字节摘要，启动时与 `/status` 核对。

相同身份重复部署保留 Pod。自动控制方可能在首轮直接扩容。CLI 在 `cluster.json` 的 `timeouts.readySeconds` 内重新核对实际与就绪副本，等待扩缩容完成。镜像、控制权或副本边界异常会直接报错。更新时持有 Lease，停止旧控制方，等待 Pod 退出、预留副本和配额实际收敛，再启动新控制方。启动失败后仅在确认新控制方已退出时恢复 fixed，并保留失败记录。无法确认退出时检查 `switch-failure.json` 和 `cli status`，排障后重试部署。

通过[平台集成测试](../../integration/README.md)单独执行 `autoscaler` 场景，检查运行身份、手动伸缩互斥和切回 fixed 后的预留，保留业务数据。

## 证据与范围

- 每次运行在 `course/.evidence/retail/<UTC>-<command>/` 留下独立证据；失败现场不覆盖，原集群验收证据保持原位置。
- `--smoke` 是一次真实业务调用与数据库核验，支付/配送为模拟；不构成压测、扩缩容或正式对照实验。
- `status` 和 `check` 都只读集群。集成测试结果单独归档。
- `course/.evidence/` 与 `course/.local/` 不入库；正式实验记录由 D 在 `course/docs/experiments/` 归档。
- T01 自有功能验收、真实 B2 联调、S0 参数冻结、16GB 宿主机复现分别登记，不能以任一项替代其他项。
- 离线测试：命令与放置规则见[代码空间](../../src/README.md)附录 B（`unittest discover`，测试与被测模块同包），不在此重复。

## 已知限制

- 联调范围、待复验事项和正式实验准备进度见 [TEAM 平台当前状态](../../docs/TEAM.md#平台当前状态)。
- local-path 依赖所在节点，不提供存储跨节点故障恢复；重建 kind 会丢失节点内数据。
- 官方业务服务保留原规格，CPU 不设 limits；内存 limits 明确设置。
- Metrics Server 的采集窗口由 [实验台参数](../lab/metrics.json) 的 `resolutionSeconds` 固定，HPA 诊断负载与 S0 数据不能混用。
