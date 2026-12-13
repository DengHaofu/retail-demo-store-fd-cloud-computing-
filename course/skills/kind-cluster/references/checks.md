# 预检项（check）

何时读：`check` 或 `build` 的预检失败，需要判断是环境问题、遗留对象还是配置漂移。

预检由脚本逐项执行，每项写入 `course/.evidence/preflight.json`（`check` / `ok` / `detail` / `fatal`）。只有 `image-node` 与 `image-helper` 是警告项。任一 fatal 检查失败，`build` 直接返回 `1`，不创建任何集群对象。

| 检查 | 查什么 | 失败处理 |
| --- | --- | --- |
| `docker-cli` | `docker` 在 PATH | 安装 Docker CLI 或修 PATH |
| `docker-engine` | 引擎 `OSType` 为 `linux` | 切到 Linux 容器引擎 |
| `docker-image-store` | `DriverStatus` 中有 containerd snapshotter 标记 | 按[前置条件](../SKILL.md#前置条件)核对宿主机镜像存储 |
| `docker-desktop` | 仅当 `docker.requireDockerDesktop=true`：OS 名含 `Docker Desktop` | 用 Docker Desktop 跑，或明确关闭该要求 |
| `cgroup-v2` | 仅当 `budget.enabled=true`：`CgroupVersion=2`（校正要读 `memory.max`） | 在 Docker Desktop 中启用 cgroup v2 |
| `docker-vm-capacity` | 三节点内存上限之和 + `checks.vmReserveMiB` ≤ VM `MemTotal` | 调大 Docker VM 内存，或减少并存的节点 |
| `docker-vm-cpu` | VM `NCPU` ≥ 最大节点的 `cpus` | 调大 Docker VM CPU |
| `host-memory-free` | 宿主机当前空闲内存 ≥ `checks.minHostFreeMiB` | 关掉占内存的程序再跑 |
| `disk-free` | 项目所在盘空闲 ≥ `checks.minDiskGiB` | 清理磁盘 |
| `api-port-free` | `cluster.apiServerAddress:apiServerPort` 可绑定 | 释放端口；改端口属外部契约，见 [参考索引](../SKILL.md#参考索引) 的 configuration.md |
| `no-leftover-containers` | 无带 `io.x-k8s.kind.cluster=<cluster.name>` 标签的容器 | 先 `cleanup` |
| `no-leftover-network` | `cluster.dockerNetwork.name` 未被占用 | 先 `cleanup`；确认不是他人手动建的同名网络 |
| `no-ownership-marker` | `state/private/owned` 不存在 | 先 `cleanup`（`--keep` 会留下它） |
| `kind-binary` | `kind.binary` 文件存在 | 按 `kind.download` 下载后放到该路径 |
| `kind-binary-sha256` | 文件 SHA256 等于 `kind.sha256` | 二进制被替换；重新下载 |
| `kind-version` | `kind version` 输出含 `kind.version` | 同上 |
| `image-archive-platform` | kind 二进制存在时检查 Docker API 与单平台归档能力 | 查看 `image-transport.json`，核对 Docker 版本与 CLI |
| `network-cidr-overlap` | `podSubnet`、`serviceSubnet`、`dockerNetwork.subnet` 不与宿主机路由、既有 Docker 网络重叠 | 换网段属内部参数，见 [参考索引](../SKILL.md#参考索引) 的 configuration.md；改后重建并重采证据 |
| `image-node` | WARN：节点镜像是否已在本地 | 不阻断；`build` 会拉取，拉不动则记阻塞 |
| `image-helper` | WARN：helper 镜像是否已在本地 | 同上 |

## 宽松项与只读性

- 镜像缺失只记 WARN，不阻断 `check`；真正的失败出现在 `build` 的拉取阶段。
- `check` 只写 `course/.evidence/` 下的 `run.log`、`preflight.json`（引擎可用时还有 `engine.json`），不创建集群对象，也不改 kubeconfig。
- `network-cidr-overlap` 在换机、接 VPN、新增 Docker 网络后最容易变红；脚本比对 Windows `Get-NetRoute` 与既有 Docker 网络子网。
