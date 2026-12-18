# CLI 部署与模式切换

[CLI 契约](../cli.md) · [源码](../../../src/cli/commands/deploy/) · [部署配置总纲](../../../deploy/README.md)

部署、状态、验收、恢复、单服务伸缩和停止入口已实现。在 `course/src` 下按需运行。集群创建、预算校正和清理由 [kind-cluster](../../../skills/kind-cluster/SKILL.md) 负责。部署前会核对节点身份、Allocatable 和 Ready，失败即停。切入 `autoscaler` 还需 T03 控制器清单与镜像就绪，依赖缺失时会在停止旧控制方前报错。

## 命令与影响

| 命令 | 影响 | 主要产出 |
| --- | --- | --- |
| `python -m cli status` | 只读查看模式、副本、HPA、控制器、控制用量与预算 | JSON、证据与 `budget.md` |
| `python -m cli deploy [fixed/hpa/autoscaler]` | 准备镜像并安装、恢复或切换模式。缺省为 `fixed`，可加 `--smoke` 验证购物链路 | JSON、部署身份与证据 |
| `python -m cli scale --service <名> --replicas <n>` | 调整单个已登记服务，等待就绪。仅限 fixed、无 HPA 和控制器，且不与部署并发 | JSON、触发消息与证据 |
| `python -m cli stop` | 先停控制方，再把业务与后端副本缩到 0。保留 PVC、PV、namespace 与数据 | JSON、状态 |
| `python -m cli restore` | **清空已登记卷内的业务数据**，回到 fixed 模式 | JSON |
| `python -m cli status --check [--checks a,b]` | **破坏性平台验收**，按选项执行检查 | JSON、证据与预算报告 |

只看当前环境时运行以下命令。

```powershell
python -B -m cli status
```

下列操作会改动集群，每行是独立示例。`deploy fixed` 停止自动伸缩并应用固定基线，`stop` 还会停止业务。删除集群使用 kind-cluster 的清理流程。

```powershell
python -B -m cli deploy fixed
python -B -m cli scale --service carts --replicas 2
python -B -m cli deploy hpa
python -B -m cli deploy autoscaler
python -B -m cli stop
```

**验收前先确认实验排期和数据可清理。** 默认验收包含模式切换、两条 HPA 负载、节点重启和业务数据清理。用 `--checks` 选择常规检查子集时，收尾仍会切回 fixed，检测到业务数据会调用恢复清理。宿主级 `restart-desktop` 需要单独显式选择，默认不执行。

```powershell
python -B -m cli status --check
python -B -m cli status --check --checks shared,persistence
python -B -m cli status --check --checks restart-desktop
```

**`autoscaler` 专项验收** 需要从就绪的 fixed 环境单独执行。它会切入自研控制器，检查运行身份和手动伸缩互斥，再回到 fixed 核对预留，保留业务数据。准备条件与恢复方式见 [`autoscaler` 交接契约](../../../deploy/retail/README.md#b2-交接契约)。

```powershell
python -B -m cli status --check --checks autoscaler
```

## 模式与部署身份

| 模式 | 部署物 | 副本控制方 | 控制额度 |
| --- | --- | --- | --- |
| `fixed` | 无控制器 | CLI 按参数设固定副本，`scale` 可单独调整一个服务 | 预留占位保持 |
| `hpa` | 两个 HPA | HPA | 预留占位保持 |
| `autoscaler` | 单副本 Deployment + SA/RBAC | autoscaler 进程 | 占满，预留切 0 |

`deploy.py` 在操作锁内依次准备镜像、生成清单、制定计划、执行并按需冒烟。`rollout` 在写入前复核现场，切换时先做预检，再确认旧控制方已退出、交接预留、应用固定基线、启动目标模式并核验唯一控制方。启动失败时，只有旧控制方已退出且新控制方清理成功，才尝试恢复 fixed。即使恢复成功，仍返回最初的错误。

首次部署会先安装并核验固定基线。首次直接部署 `hpa` 或 `autoscaler` 时，在同一次持锁操作中复用这份基线，仍执行目标模式预检、服务端试运行、控制权交接和最终核验。已有部署切换模式和失败恢复 `fixed` 时会重新安装基线。

`baseline.py` 应用业务清单后读取各 Deployment 的副本数。若手动伸缩或旧控制器留下的副本数与渲染结果不一致，先确认当前由 `fixed` 控制并复核 Lease，再修正有差异的服务。每个业务服务按基线副本数等待一次就绪。`fixed` 和 `hpa` 驱动不重复调整副本或等待业务服务。

重复部署 `fixed` 会重新应用固定基线。重复部署 `hpa` 或 `autoscaler` 时，身份匹配就保留控制器并复核，身份变化则重建。普通部署拒绝绕过未完成的恢复。停机复核通过后由 `workloads.stop_workloads` 记录 `stopped`，若原阶段为 `restoring` 或 `restore-failed`，则保留原阶段和恢复信息。`scale` 不切换模式或改参数文件。

- 模式接口由 [rollout/modes](../../../src/cli/services/rollout/modes/) 定义，包括 `check / start / stop / status`。扩展时提供 `services/rollout/modes/<name>.py` 和 `course/deploy/control/<mode>/` 参数目录。
- 模式参数以 `course/deploy/control/<mode>/params.json` 为准，控制器配置经 ConfigMap 挂载，调参无需重建镜像。内部模式映射保留 B0、B1、B2，命令行和状态记录统一使用 `fixed`、`hpa`、`autoscaler`。
- 部署记录 `mode`、`version`、`digest`、`paramsSha256` 和 `manifestSha256`。清单摘要包含渲染后的商城清单、目标模式对象及探针、preStop 和宽限期等生命周期配置。
- 切换时先更新完整身份，再写 `mode-after` 快照。`status` 查询集群记录的身份。`autoscaler` 另以 `controllerConfigSha256` 和 `controllerImageDigest` 区分控制器配置和镜像，商城摘要保持独立。

## 核验与证据

- `assert_only_owner` 先确认业务命名空间存在，再读取 HPA、控制器 Deployment 和对应 Pod。模式判断、唯一控制方断言和返回的现场信息使用同一组对象。
- 安装或切换中的固定基线由 `verify_baseline` 核对工作负载、PVC、就绪副本和运行镜像，写入 `verify-baseline.json`。此时目标控制器可以尚未启动。
- 部署完成、复用、切换失败后恢复 fixed 和独立验收共用 `verify_deployment`。它还核对唯一控制方和模式配置，通过后保存 `verify-result.json`。目标切换失败时应同时查看 `switch-failure.json` 和命令结果，恢复成功仍会报告切换失败。
- `autoscaler` 必须有且仅有一个就绪且非终止中的控制器 Pod，实际镜像、ConfigMap 和控制器加载的配置摘要必须与部署身份一致，健康检查须通过。部署使用本次准备的身份，独立核验只读现有记录与现场，缺少 `autoscaler` 身份即失败。普通 `status` 仍可诊断不完整的现场。
- 锁前只允许初始化存放 Lease 的控制命名空间。业务命名空间缺失时须在持锁复核后创建。验收中的竞争命令须返回运行失败，且其证据目录含 `lease-busy.json` 的 `reason=lease_busy`，其他失败不能证明互斥生效。

## 源码与资产

[命令组](../../../src/cli/commands/deploy/) 按以下职责组织。

- [context.py](../../../src/cli/commands/deploy/context.py) 管理会话、商城目录缓存、证据和操作锁。[operations.py](../../../src/cli/commands/deploy/operations.py) 为镜像、商城探针和部署服务装配配置、客户端及受限回调。
- `deploy.py` 编排部署与模式切换，`status.py` 生成状态与预算报告，`selfcheck.py` 选择验收步骤。
- [workloads.py](../../../src/cli/commands/deploy/workloads.py) 提供 `scale`、`stop` 和 `restore` 三个独立入口。各入口在命令内获取操作锁，验收流程持锁期间直接复用伸缩和恢复操作。

| [服务模块](../../../src/cli/services/) | 责任 |
| --- | --- |
| `shared/guard.py` | 校验节点和命名空间归属，获取及续租 Lease，读写操作阶段与已部署身份 |
| [images/](../../../src/cli/services/images/) | `prepare.py` 检查模式与依赖后准备商城及指标镜像，`controller.py` 处理 `autoscaler` 镜像与离线配置校验，`runtime.py` 处理 Docker、kind 及镜像身份核验 |
| `manifests.py` | 渲染并校验 Catalog，派生固定基线、卷映射、HPA 与 `autoscaler` 对象及部署身份 |
| [rollout/](../../../src/cli/services/rollout/) | `planning.py` 制定计划，`execution.py` 执行和交接控制权，`lab.py` 准备实验台，`baseline.py` 核对基线，`verification.py` 完成最终核验，`modes/` 保留模式驱动 |
| `shared/resources.py` | 根据集群资源识别业务服务、判断 Pod 是否就绪以及当前由谁控制副本数 |
| `state.py`、`workloads.py` | 读取状态与预算，执行手动伸缩、停机和数据恢复 |
| `probes.py`、`acceptance.py` | 执行购物、指定次数的接流探针，核对 HPA 负载和回落、控制权、持久性及重启后的恢复。命令保留子进程和 Lease 生命周期 |

预算报告和预算探针都通过会话的 `Cluster.read_resources` 获取快照。共享状态验收中的接流探针使用 `lib.metrics` 解析逐 Pod 计数，比较 Service 请求前后 `GET /catalog/products` 和 `GET /carts/{customerId}/items` 各自的增量，并保留原始指标文本。

探针按 `lib.metrics.request_route` 返回的路由和 `method` 精确匹配。仅当旧 Catalog 样本只用 `path` 表示路由且缺少 `method` 时，探针按 GET 处理。新 Pod 已暴露请求计数器但尚无目标路由时，接流前的基线为零。缺少整个请求计数器时验收报错。

部署资产位于 `course/deploy/`。从 [index.json](../../../deploy/index.json) 读取指针，`local.json` 管理本机证据路径。商城的 namespace、配额、业务与后端集合、PVC、镜像和基础副本由 `retail/overlays/local` 渲染结果派生。`control/targets.json` 仅登记伸缩目标，`lab/` 提供控制命名空间、预算、Lease 与 Metrics Server 参数。文件布局和调参方法沿页首的部署配置总纲查询。

[`autoscaler` 部署目录](../../../deploy/control/autoscaler/) 包含策略参数 `params.json`、单副本模板 `deployment.yaml`、`Dockerfile` 与 `image.lock.json`。CLI 根据源码和镜像输入构建控制器，并在切换前验证身份和预算。

本地 UI 使用 `kubectl port-forward`。旧的 `serve`、`build-catalog` 和 `verify-source` 已移除。需要重建时按 `upstream.lock.json` 的源码与官方 Dockerfile 手工执行，历史练习记录保留在本机证据和工作目录。
