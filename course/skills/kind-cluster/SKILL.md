---
name: kind-cluster
description: 构建、复跑或核对本项目的三节点 kind 实验集群（Windows + Docker Desktop）：预检环境与承载能力、按固定规格限制容器资源、校正 kubelet Allocatable、验证跨节点 DNS/Service 与调度探针、归档证据并清理；节点规格、版本与预算以 assets/cluster.json 为准。要改集群、资源预算或复现步骤前，先读本文件。
---

# kind 集群构建

在 Windows + Docker Desktop 上按固定规格复现项目的三节点实验集群：

- `assets/cluster.json` —— 唯一配置来源（版本、网段、端口、节点资源、预算、超时）
- `scripts/kind_cluster.py` —— `check` / `build` / `cleanup` 三个命令
- `references/` —— 按问题分层的细节，见文末参考索引表

## 适用与边界

**用**：本机实验集群的构建、复跑核对、单次环境排障。
**不用**：生产、HA、其他规格集群，或绕过 `build` 的手工 `kind create`。

固定口径：三节点单控制平面；节点数、CPU/内存、kind 与 Kubernetes 版本、镜像 digest 与预算全部以 [assets/cluster.json](assets/cluster.json) 为唯一来源；kindnet；cgroup v2。改动节点数、资源或版本即偏离本 skill。

## 前置条件

- Docker Desktop 运行中（Linux 引擎、cgroup v2），context 见 `docker.context`。
- Python 3.10+，只用标准库。请保留完整仓库：脚本复用 `course/src/lib/kubernetes/images.py`。
- 按 TEAM.md A04 启用 Docker Desktop 的 containerd 镜像存储。用 `docker --context desktop-linux info --format '{{json .DriverStatus}}'` 核对输出中含有 `["driver-type","io.containerd.snapshotter.v1"]`。`check`、`build` 和 `correct` 遇到经典存储或无法识别的状态会报错，脚本不会切换全局设置。已有集群时只用上述只读命令核对存储，切换前先读[排错说明](references/troubleshooting.md#docker-desktop-镜像存储)。
- Docker Client/Server API 均需 1.48+，CLI 支持 `docker image save --platform`。
- kind 二进制在 `kind.binary`，SHA256 与 `kind.sha256` 一致；节点与 helper 镜像走 DaoCloud，缺失时记录阻塞、不回退外网。
- 内存、CPU、磁盘、端口、网段等承载能力由 `check` 逐项校验，明细见 [checks.md](references/checks.md)。

## 快速开始

仓库根目录执行（PowerShell）：

```powershell
$cfg = "course/skills/kind-cluster/assets/cluster.json"

# 1. 预检：只读，不创建任何对象，结果写入 course/.evidence/
python -u course/skills/kind-cluster/scripts/kind_cluster.py check --config $cfg

# 2. 构建 + 校正 + 验证 + 清理（默认清理，失败也清理）
python -u course/skills/kind-cluster/scripts/kind_cluster.py build --config $cfg

# 3. 保留集群：成功后不清理，kubeconfig 在 course/.local/kind-cluster/private/kubeconfig
python -u course/skills/kind-cluster/scripts/kind_cluster.py build --config $cfg --keep

# 4. 已保留集群的预算重校：Docker Desktop 重启或虚拟机容量变化后使用，不重建集群
python -u course/skills/kind-cluster/scripts/kind_cluster.py correct --config $cfg

# 5. 单独清理：只删带 ownership 标记的对象
python -u course/skills/kind-cluster/scripts/kind_cluster.py cleanup --config $cfg
```

退出码：`0` 通过；`1` 预检失败或执行异常（含配置错误）；`2` 集群建成/重校但验收断言不通过。

## 通过标准

`result.json` 中 `passed=true` 需同时满足：

1. 三节点 `Ready`，`Allocatable` 精确等于预算校正的预期值（数值与推导见 [budget-correction.md](references/budget-correction.md)）。
2. 校正后超预算 Pod（`probes` 中的超限请求值）为 `Pending`，条件 `Unschedulable` 且消息含 `Insufficient`；预算内 Pod 为 `Running`。
3. 跨工作节点 Service/DNS 三种写法（短名、FQDN、末尾带点）都取到配置的 payload。

`result.json` 的 `scope` 写明覆盖范围：容量、调度探针与轻量连通性；不含 PVC、Metrics Server、宿主重启恢复与持续压力。

## 硬约束（动手前先看）

- **预检不过不建集群**：`check` 有 fatal 失败时，先修环境或 `cleanup` 遗留对象；不要跳过。已有保留集群时不要跑 `check`，它会因端口/容器/ownership 标记占用而失败。
- **预算校正不是可选优化**：容器节点的 kubelet 从宿主 `/proc` 读 Capacity，默认 Allocatable 是 Docker VM 容量。口径与推导见 [budget-correction.md](references/budget-correction.md)。
- **Docker Desktop 重启后先重校**：虚拟机 `MemTotal` 可能变化几 KiB 到更多，旧 `systemReserved` 会让 Allocatable 漂移；用 `correct` 在保留数据的同一集群上重算并重启 kubelet，再进入商城部署或验收。
- **不改外部契约**：`cluster.name`、API 地址/端口、state/evidence 目录被 kubeconfig 与集群外文档引用；改前读 [configuration.md](references/configuration.md)。
- **只删自己创建的对象**：`cleanup` 先核对 ownership 标记再删；标记不符时脚本拒删，不带 `--force` 之类的绕过。
- **版本与镜像锁定**：不升级 kind、Kubernetes 或 helper 版本；kind SHA256、节点镜像 digest 与本次版本都写入 `versions.json`，换版本即换实验口径。

## 运行产物

- 证据：`course/.evidence/`（`preflight.json`、`result.json`、`isolation.json`、`<UTC>-budget-correction/` 等，清单见 [build.md](references/build.md)）；属运行产物，默认不入库
- 状态：`course/.local/kind-cluster/private/`（kubeconfig、ownership 标记、各节点 `configz` 快照）；不入库

## 参考索引

| 想知道 | 读 |
| --- | --- |
| 每个预检项查什么、失败意味着什么 | [references/checks.md](references/checks.md) |
| `build` 的完整流水线、状态目录、证据与隔离核对 | [references/build.md](references/build.md) |
| 配置字段含义、哪些能改、校验规则 | [references/configuration.md](references/configuration.md) |
| Allocatable 公式、数值推导、校正为何生效、重启后如何重校 | [references/budget-correction.md](references/budget-correction.md) |
| 常见报错与已知限制 | [references/troubleshooting.md](references/troubleshooting.md) |
