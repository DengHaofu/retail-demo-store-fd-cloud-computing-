# 配置（cluster.json）

何时读：要改端口、网段、节点资源、预算或超时，或需要判断某次改动会不会影响集群外的引用。

`assets/cluster.json` 是本项目唯一的集群配置。组员复跑使用同一份文件，不按机器调整节点数或资源；所有取值由脚本读取并校验。

## 字段与改动影响

| 字段 | 作用 | 契约 |
| --- | --- | --- |
| `docker.context` | Docker context；脚本经 `DOCKER_CONTEXT` 传给 docker/kind | 外部 |
| `docker.platform` | 节点创建前拉取镜像的锁定平台；创建后归档平台由实际目标节点架构派生 | 口径 |
| `docker.requireDockerDesktop` | 是否强制要求 Docker Desktop 环境 | 口径 |
| `cluster.name` | 集群名；派生 kubeconfig context、节点名与 ownership 标签 | 外部 |
| `cluster.apiServerAddress` / `apiServerPort` | API 绑定地址与端口 | 外部 |
| `cluster.podSubnet` / `serviceSubnet` | Pod 与 Service 网段 | 内部 |
| `cluster.dockerNetwork` | 专用网络名、子网与 ownership 标签 | 内部 |
| `kind.binary` / `version` / `sha256` / `download` | kind 版本锁定与完整性校验 | 口径 |
| `images.node` / `images.helper` | 节点镜像（digest 固定）与 helper 镜像 | 口径 |
| `nodes[]` | 固定三节点的 `name/role/cpus/memoryMiB` | 口径 |
| `budget` | `systemReserved`、`kubeReserved`、`evictionHard`，决定预期 Allocatable | 口径 |
| `workspace.stateDir` / `evidenceDir` | 状态目录与证据目录 | 外部 |
| `checks` | 宿主机余量、VM 预留、磁盘阈值、`watchPaths` | 内部 |
| `smoke` | 命名空间、ServiceAccount、Service、端口、payload、server/client 节点 | 口径 |
| `probes` | 超预算/预算内请求值与目标节点 | 口径 |
| `timeouts` | 创建、Ready、收敛、拉取、导入超时 | 内部 |

## 脚本强制的校验

`Context.validate()` 在读取配置时直接拒绝以下情况：

- `cluster.name` 不是可用的 DNS label（小写字母数字与 `-`，≤40 字符）。
- 不是恰好一个控制平面，或 `nodes[0]` 不是 `control-plane`。
- 节点名不符合 kind 派生规则：`<name>-control-plane`、`<name>-worker`、`<name>-worker<N>`。
- 某节点 `cpus < 1` 或 `memoryMiB < 512`。
- 三个网段（`podSubnet`、`serviceSubnet`、`dockerNetwork.subnet`）无法解析。
- `budget.enabled=true` 时，预留量或驱逐阈值无法解析。

配置错误返回 `1`，不进入预检。

## 改动规则

**外部契约**：`cluster.name`、API 地址与端口、`workspace` 目录、`docker.context` 会被集群外对象引用（kubeconfig 的 context 与 server、节点名与 Docker 标签、T01/主线/报告里的证据路径）。改动必须同步更新这些引用，因此默认固定。

**内部参数**：`podSubnet`、`serviceSubnet`、`dockerNetwork` 只在集群内部使用——应用清单按 Service 名访问，没有固定 ClusterIP/NodePort。与宿主机、VPN 或既有 Docker 网络冲突时，只改这几项并重建，外部引用无需更新。

**实验口径**：节点资源、预算、探针、超时、镜像与 kind 版本属于实验设定，同样固定，但不产生集群外引用；改了就要重做实验并重采证据。
