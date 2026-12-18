# 实验台配置（lab）

本目录放**实验台**自身的组件清单与参数：商城之外、三种模式共用、不随模式切换而变的那层。

- 商城对象在 [`../retail/`](../retail/README.md)；
- 三种模式的参数在 [`../control/`](../control/)（含 `reservationReplicas` 与目标名单）；
- 入口是 [`../index.json`](../index.json)，由其中的 `lab.controlPlane` 和 `lab.metrics` 指针接入本目录。

## 文件

| 文件 | 唯一负责内容 |
| --- | --- |
| `control-plane.json` | 控制命名空间、控制配额名、预留/控制器 Deployment 名称、状态 ConfigMap、租约时序、控制组件 requests、T03 控制器指针 |
| `metrics.json` | Metrics Server 版本、清单路径、镜像、requests、采集窗口与本地 TLS 参数 |
| `metrics-server.yaml` | 固定版本 Metrics Server 原始清单，不手改；摘要登记在 `metrics.json` 的 `manifestSha256` |

## 边界

- `cli` 只读本目录。普通会话检查控制命名空间、控制器名称和采样周期等必要键，部署命令组还会检查完整配置的必填键。
- `controlRequests` 同时决定控制配额、占位 Deployment 的资源请求以及 T03 控制器必须匹配的请求。占位容器另设内存上限，未设 CPU 上限。
- `controlQuotaName` 是控制配额的唯一名字来源，代码不再硬编码 `control-budget`。
- `controller` 登记部署模板、镜像锁与停止契约。副本和策略参数见 [params.json](../control/autoscaler/params.json)。B2 先等占位 Pod 退出、配额用量归零，再启动控制器。切出时先确认控制器退出，再恢复占位。切换失败的恢复规则见 [B2 交接契约](../retail/README.md#b2-交接契约)。
- `metrics.json` 的 `version`、`manifestUrl` 供追溯。部署进入实验台准备阶段时，`prepare_metrics` 计算清单文件的 SHA256，与 `manifestSha256` 不一致就中止。更新上游清单时须同步摘要。
- `metrics-server.yaml` 保留官方原件，不写成 Kustomize 覆盖：安装时由 `cli` 在内存中改写控制平面节点选择、镜像本地引用与采集参数后再 apply，节点名来自 `cluster.json`，静态 patch 表达不了。
- 本目录的清单路径与 `clusterConfig`/`overlay`/`control.params` 一样写 `course/deploy/` 相对路径；`cluster.json` 内部的路径是 course 根相对，属于集群 skill 的约定。

## 验证

在 `course/src` 运行 `python -B -m cli status` 查看快照与预算，运行 `python -B -m cli check` 核验当前环境。两者都不会重算本地 Metrics Server 清单摘要。要离线核对摘要，从仓库根目录运行 `Get-FileHash -Algorithm SHA256 course/deploy/lab/metrics-server.yaml`，与 `metrics.json` 的 `manifestSha256` 比对。
