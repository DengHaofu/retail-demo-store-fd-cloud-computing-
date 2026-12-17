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

**验收前先确认实验排期和数据可清理。** 默认验收包含模式切换、两条 HPA 负载、节点重启和业务数据清理。可用 `--checks` 只重跑指定项。宿主级 `restart-desktop` 需要单独显式选择，默认不执行。

```powershell
python -B -m cli status --check
python -B -m cli status --check --checks shared,persistence
python -B -m cli status --check --checks restart-desktop
```

**B2 专项验收** 需要从就绪的 fixed 环境单独执行。它会切入自研控制器，检查运行身份和手动伸缩互斥，再回到 fixed 核对预留，保留业务数据。准备条件与恢复方式见 [B2 交接契约](../../../deploy/retail/README.md#b2-交接契约)。

```powershell
python -B -m cli status --check --checks autoscaler
```

## 模式与部署身份

| 模式 | 部署物 | 副本控制方 | 控制额度 |
| --- | --- | --- | --- |
| `fixed` | 无控制器 | CLI 按参数设固定副本，`scale` 可单独调整一个服务 | 预留占位保持 |
| `hpa` | 两个 HPA | HPA | 预留占位保持 |
| `autoscaler` | 单副本 Deployment + SA/RBAC | autoscaler 进程 | 占满，预留切 0 |

`deploy.py` 在操作锁内校验目标、停止旧控制方、应用固定基线并启动目标模式，最后断言只有一个副本控制方。首次执行安装商城，重复部署同一模式不会重置数据。`scale` 不切换模式或改参数文件。

- 模式接口由 `modes/__init__.py` 定义，包括 `check / start / stop / status`。扩展时提供 `modes/<name>.py` 和 `course/deploy/control/<mode>/` 参数目录。
- 模式参数以 `course/deploy/control/<mode>/params.json` 为准，控制器配置经 ConfigMap 挂载，调参无需重建镜像。内部模式映射保留 B0、B1、B2，命令行和状态记录统一使用 `fixed`、`hpa`、`autoscaler`。
- 部署记录 `mode`、`version`、`digest`、`paramsSha256` 和 `manifestSha256`。清单摘要包含渲染后的商城清单、目标模式对象及探针、preStop 和宽限期等生命周期配置。
- 切换时先更新完整身份，再写 `mode-after` 快照。`status` 查询集群记录的身份。重复部署 HPA 时，身份相同就保留控制器并核验状态，变化时重新应用。

## 源码与资产

```text
deploy/
├─ __init__.py      DeployContext 复用本次命令的 Session，管理证据、锁和状态
├─ deploy.py        安装或切换模式（deploy fixed/hpa/autoscaler）
├─ controller_image.py  B2 源码摘要、镜像构建、导入与校验
├─ manifest.py      清单渲染与对象目录（Kustomize → 派生集合/卷/镜像）
├─ images.py        镜像准备（deploy 内部步骤）
├─ stop.py          业务副本缩到 0，保留数据（stop）
├─ status.py        当前状态与 --check 验收入口（status）
├─ selfcheck.py     环境检查实现（status --check 调用）
├─ restore.py       数据与环境恢复（restore）
├─ scale.py         单服务副本调整（scale，仅 fixed 模式）
├─ probes.py        真实 Service / 订单 / DynamoDB / 数据计数探针
├─ selfcheck_load.js HPA 诊断负载（固定 Checkout Pod 内有界 Node 进程）
├─ guard.py         操作锁与状态记录（deploy/stop/restore/scale 共用）
└─ modes/           三种部署模式
   ├─ __init__.py   模式接口与分发
   ├─ fixed.py      固定副本
   ├─ hpa.py        CPU HPA
   └─ autoscaler.py 容量控制器
```

部署资产位于 `course/deploy/`。从 [index.json](../../../deploy/index.json) 读取指针，`local.json` 管理本机证据路径。商城的 namespace、配额、业务与后端集合、PVC、镜像和基础副本由 `retail/overlays/local` 渲染结果派生。`control/targets.json` 仅登记伸缩目标，`lab/` 提供控制命名空间、预算、Lease 与 Metrics Server 参数。文件布局和调参方法沿页首的部署配置总纲查询。

[B2 部署目录](../../../deploy/control/autoscaler/) 包含策略参数 `params.json`、单副本模板 `deployment.yaml`、`Dockerfile` 与 `image.lock.json`。CLI 根据源码和镜像输入构建控制器，并在切换前验证身份和预算。

本地 UI 使用 `kubectl port-forward`。旧的 `serve`、`build-catalog` 和 `verify-source` 已移除。需要重建时按 `upstream.lock.json` 的源码与官方 Dockerfile 手工执行，历史练习记录保留在本机证据和工作目录。
