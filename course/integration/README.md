# T01 平台集成测试

从[课程索引](../docs/index.md)进入。日常排查用 `cli status` 查看快照，用 `cli check` [只读核验当前环境是否就绪](../docs/modules/cli/deploy.md#状态与就绪)。本目录验证平台在真实操作前后的行为，场景会改动集群。

旧版 `cli status --check` 和 `--checks` 已停用。需要核验就绪的脚本改用 `cli check`，读取返回值中的 `command=check` 和 `checks`。原先执行平台验收的脚本改用 `integration.runner` 并核对场景覆盖。单次就绪不能证明真实扩缩容或重启恢复。

## 运行前

1. 预约独占时段并确认集群空闲。集群 Lease 由各条 CLI 命令和测试夹具分段持有，不能替代整段排期。控制预留、控制器、Metrics Server 和 kind 节点由整套集群共享。
2. 在独立的开发副本中准备本机集群入口、kind 和部署配置，见[商城部署](../deploy/retail/README.md)。使用专用的 `dev-` 业务命名空间和全新测试卷。在 `deploy/retail/overlays/local/` 中使 `kustomization.yaml` 的 `namespace` 与 `namespace.yaml` 的 `metadata.name` 相同，例如 `dev-t01-local`。把 `deploy/lab/control-plane.json` 中的 `stateConfigMap` 另设为独立的 `dev-` 名称，例如 `dev-t01-local-state`。保留公共控制命名空间、Lease 和预留。不要把个人配置、kubeconfig 或证据提交到仓库。
3. 确认配置无误后，在该副本的 `course/src` 下执行 `python -B -m cli deploy fixed`。执行器会核对命名空间、操作记录、就绪、镜像和基线身份。普通 `scale` 后即使服务健康，当前副本也可能不符合测试的起始基线。
4. 从该副本的 `course/` 运行下方命令。`--confirm-namespace` 必须与配置和渲染结果一致，**它不负责切换命名空间**。项目缺省的共享商城及状态记录不会通过预检。

## 选择场景

以下 PowerShell 示例只执行控制权场景。运行时需将示例名称换成实际配置值。查看参数帮助可以直接在 `course/` 下运行 `python -B -m integration.runner --help`。

```powershell
$previousPath = $env:PYTHONPATH
try {
    $env:PYTHONPATH = (Resolve-Path -LiteralPath ./src).Path
    python -B -m integration.runner --confirm-namespace dev-t01-local --cases ownership
} finally {
    $env:PYTHONPATH = $previousPath
}
```

`--cases` 接受逗号分隔的场景名，按指定顺序执行。遇到第一个失败即停止后续场景。空项、未知项和重复项均无效。省略 `--cases` 会选择下表前八项，必须同时显式传入 `--allow-restart` 和 `--allow-restore`。两个专项各自单独执行。

| 场景 | 核验内容 | 影响 |
| --- | --- | --- |
| `budget` | 区分配额拒绝与单节点容量不足导致的 Pending | 创建并回收临时 Pod |
| `ownership` | 重复部署、切换 HPA、缺少 B2 依赖及竞争部署被拒、HPA UID 保持 | 多次部署，切回 fixed |
| `shared` | 购物车和结算跨副本读取、会话隔离、Service 多实例接流 | 写测试数据，临时调整三个服务副本，逆序复原 |
| `persistence` | 核对更换后端实例前后的购物车、结算和订单 | 写数据并重启测试命名空间内的后端，避免在不能中断服务时执行 |
| `hpa-catalog` | Catalog 固定副本、真实扩容与撤载回落 | 写数据、发压、切换模式 |
| `hpa-carts` | Carts 固定副本、真实扩容与撤载回落 | 写数据、发压、切换模式 |
| `restart` | 节点恢复、PVC UID、数据和指标 | **重启整个 kind 集群的节点**，需要 `--allow-restart` |
| `restore` | 连续两次恢复后的数据计数与固定模式 | **清空登记的测试卷业务数据**，需要 `--allow-restore` |
| `autoscaler` | 核对 B2 身份、拒绝手动伸缩、回到 fixed 后恢复预留 | 更新共享控制器配置，切回后控制器保持停用，保留业务数据 |
| `restart-desktop` | 引擎与节点恢复、预算校正、数据及订单核对 | **重启整台 Docker Desktop**，需要 `--allow-restart`。会写入测试数据 |

子集收尾不会隐式清库。`--allow-restore` 只授权已选的 `restore` 场景。`--allow-restart` 控制节点和宿主级场景，若不能重启任何后端也应排除 `persistence`。结束后按需在测试副本执行 `cli stop` 停用工作负载并保留测试卷。切回 fixed 不会恢复之前其他开发环境使用的闲置控制器配置，切换开发环境前需核对归属。

## 证据与失败处理

- 运行退出码 0 表示所选全部场景和末次基线核验通过，1 表示执行失败，2 表示参数错误。stdout 输出报告，日志走 stderr。退出码 2 可能只有用法提示。
- 在配置的证据目录中查看 `<UTC>-integration/result.json`。核对 `selected`、`completed`、`failed`、`notRun` 和 `passed`。仅当八个常规场景全部完成且整次通过时，才能记为完整八项通过。专项单独报告。
- `error` 保留首错，`cleanupErrors` 跟踪后续收尾错误。失败时尝试保存状态和事件。子进程记录保留参数、退出码和两路输出，子进程的证据路径相对于本次验收目录。遇到失锁、超时或控制权漂移时先查看现场，避免用后续写入覆盖新控制方。
- 请求从 Checkout 的有界 Node 进程发出。共享检查用直连 Pod 验证数据，用 Service 请求前后的逐 Pod 计数验证实际接流。`lib.metrics` 精确匹配 GET 路由，兼容只有 `path` 且缺少 `method` 的旧 Catalog 样本。目标路由未出现可记零，整个计数器缺失则失败。压测时间线仅用于平台验收。
- 执行器在证据目录内使用临时源码和配置副本。控制器依赖缺失仅在副本中模拟，正常操作都经公开 CLI 子进程。夹具负责临时对象、故障注入与专用探针。测试覆盖和离线运行方法见[代码空间](../src/README.md#b-起步命令)。
