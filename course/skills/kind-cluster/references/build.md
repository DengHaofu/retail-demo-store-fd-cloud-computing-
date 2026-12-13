# 构建流水线（build）

何时读：核对 `build` 做了什么、某份证据从哪来、失败后留下了什么，或要向同伴解释复跑过程。

## 流水线（实际执行顺序）

1. 预检，同 `check`；有 fatal 失败即返回 `1`，不创建对象。
2. 快照写 `before.json`：宿主容器、Docker 网络、默认 kubeconfig 的 SHA256、`checks.watchPaths`、空闲内存。
3. 按 `docker.platform` 拉取缺失镜像；同一引用最多尝试三次，摘要保持不变，原始错误与超时部分输出写 `run.log`。失败即阻塞，不切源。写 `versions.json`、`images.json`。
4. 创建专用 Docker 网络（带 ownership 标签），写 `state/private/owned` 标记。同名容器/网络存在时预检已拒绝，脚本不覆盖。
5. `kind create`（`--retain`，生成的 kind 配置在 `state/kind.json`）。容器一出现就用 `docker update --cpus/--memory/--memory-swap` 加外层限制；创建期间监视宿主空闲内存，跌破安全阈值即中止；随后等三节点 `Ready` 与 CoreDNS rollout。
6. 采集 `baseline-*` 证据：节点对象、容器限制、节点内 cgroup 上限、Pod 全量。
7. 用 `docker image save --platform` + `kind load image-archive` 导入 helper 镜像（不要 `docker cp` 后 `ctr import`，原因见 [参考索引](../SKILL.md#参考索引) 的 troubleshooting.md）。
8. 跨工作节点 Service/DNS：短名、FQDN、末尾带点 FQDN 三种写法。
9. 校正前探针：按默认预算提交超限请求，记录它们仍能 `Running` 的默认行为。
10. 逐节点校正 kubelet：读 `configz` → 差额写入 `systemReserved`（保留其余字段）→ 重启 kubelet → 等 Allocatable 精确等于预期且节点 `Ready`。原理见 [参考索引](../SKILL.md#参考索引) 的 budget-correction.md。
11. 采集 `corrected-*` 证据（同第 6 步）。
12. 校正后探针：超预算 Pod 必须 `Pending`（`Unschedulable` 且消息含 `Insufficient`），预算内 Pod `Running`。
13. 三次 `docker stats` 采样，写 `memory-samples.json`。
14. 写 `result.json`：汇总、`passed`、配置与脚本的 SHA256、`scope`。
15. `finally`：默认 `cleanup`，再快照 `after.json`、写 `isolation.json`；`--keep` 时保留集群并打印 kubeconfig 路径（ownership 标记会留着，下次跑前先 `cleanup`）。

## 状态目录

`course/.local/kind-cluster/`（`workspace.stateDir`，相对 ROOT=`course/`）：

| 路径 | 内容 |
| --- | --- |
| `kind.json` | 本次生成的 kind 集群配置 |
| `private/kubeconfig` | 集群 kubeconfig（`--keep` 时用它连集群） |
| `private/owned` | ownership 标记，`cleanup` 的删除前提 |
| `private/<node>-config-before.json` | 校正前各节点 `configz` 快照 |

## 证据

`course/.evidence/`（`workspace.evidenceDir`），每次运行重新生成，可逐项复核：

| 文件 | 内容 |
| --- | --- |
| `preflight.json` | 预检项与明细（`check` 也写） |
| `engine.json` | Docker 引擎：版本、OS、内核、cgroup、CPU、内存 |
| `versions.json` / `images.json` | kind 版本与 SHA256、镜像引用与 RepoDigests、本次是否拉取 |
| `image-transport.json` | Docker context、Client/Server 版本与 API、存储驱动及 DriverStatus、kind 版本、目标平台、CLI 单平台导出能力 |
| `create.log` / `run.log` | `kind create` 与命令执行（含导入、失败和超时）日志 |
| `baseline-*` / `corrected-*` | 校正前后的节点、容器限制、cgroup、Pod、探针、事件（`*-probe-result.json` 为判定摘要） |
| `budget-correction.json` | 每节点差额、实际 `systemReserved`、预期 Allocatable |
| `network.json` | 三种 Service/DNS 写法结果 |
| `memory-samples.json` | 三次容器内存采样与宿主空闲内存 |
| `result.json` | 汇总、`passed`、配置与脚本 SHA256、`scope` |
| `before.json` / `after.json` / `isolation.json` | 隔离核对 |
| `cleanup.log` / `run.log` / `error.json` | 清理输出、时间线、异常与 traceback |

## 隔离核对

`snapshot()` 在创建前后各采一次宿主状态，`isolation.json` 记录：默认 kubeconfig 是否被改、`watchPaths` 文件是否变化、容器与网络名单的增减、宿主空闲内存变化。`cleanup` 按配置的节点名与网络名逐个核对 ownership 标签后才删；标签不符时抛错并保留对象，不覆盖、不强删。

## 失败时

- 预检失败：返回 `1`，不写 `error.json`，不创建对象。
- 执行异常：写 `error.json`（含 traceback），返回 `1`；`finally` 仍会尝试清理。
- 建成但断言不通过：返回 `2`，`result.json` 记录 `passed=false` 与逐项结果。
- 清理自身失败：异常写入 `error.json` 并返回 `1`，所有权对象保留，需人工确认，见 [参考索引](../SKILL.md#参考索引) 的 troubleshooting.md。

单平台归档先写宿主临时目录，再由 kind 导入所有指定节点；成功、导出失败或导入失败均清理临时目录。缺少目标平台内容时 Docker save 明确失败，不退回普通 save。仅指定 pull 平台不能替代此导出步骤。
