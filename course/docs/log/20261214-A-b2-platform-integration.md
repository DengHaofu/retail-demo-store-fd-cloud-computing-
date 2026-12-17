# 2026-12-14 A｜B2 控制器平台接入

- 关联 [PR #11](https://github.com/Jiadezhende/retail-demo-store/pull/11) 的 `8e18418`。A 的本地分支 `codex/b2-platform-integration` 基于 `4132130`，实现提交为 `6637e8c`、`e8f3443`、`72731b4`、`410a179`。A 侧尚未发 PR。
- 涉及 `course/deploy/`、`course/src/lib/kubernetes/`、`course/src/cli/`。
- A 独立分支离线测试 175 项通过。临时集成 #11 的控制器源码与旧测试配置后，177 项通过。运行时只使用 `control/autoscaler/params.json`，未将候选传输或旧配置打包。

## 做了什么

A 维护 ServiceAccount 传输、镜像构建与双 worker 导入、权限预检、配置生成、控制预算交接、部署身份与只读状态。预检失败保持原控制方，切换失败时先确认进程退出，才能恢复 fixed。未确认退出时保持失败状态。停止超时和失败恢复通过离线故障注入验证。

原商城已停止。联调用本机保留的 kind 开发集群和独立业务命名空间 `dev-b2-4132130`、独立 PVC 与状态记录，复用控制命名空间的 Lease、账号和预留。真实验收覆盖 fixed/HPA 与 B2 双向切换、同配置重复部署、错误预算预检、修改策略后重建、手动 scale 互斥、双服务决策采集、restore 和 stop。单独运行了 `ownership` 和 `autoscaler`，未重跑完整八项或正式负载实验。

## 卡点与处理

节点可分配内存较登记值少 8 KiB。按 kind-cluster skill 对保留集群运行 `correct`，重校后通过。证据见 `course/.evidence/20261214T041922Z-budget-correction/`。

B2 与占位组件共用同一控制配额。初始化仅补缺失对象，交接时等待旧 Pod 退出和配额实际收敛。联测将 tolerance 从 0.10 临时改为 0.11 后，运行摘要和 UID 更新，商城身份不变。参数已还原。验收结束时商城停止，预留恢复，测试数据卷保留。

## 下一步

- C 从 #11 移除候选传输与旧配置，测试改读统一参数，并在 adapter 传递 `requestTimeoutSeconds`。继续处理异常指标、预算分配、SIGTERM 与执行失败状态并补测。
- A 与 C 在合并版本上从干净检出复验。当前策略沿用开发值，待 S0 标定后再冻结。

## 引用

- [T01 需求](../tasks/T01_实验平台需求.md) 和 [部署说明](../../deploy/retail/README.md#b2-交接契约)。
- 本机验收索引 `course/.evidence/b2-integration/summary.json`。按运行目录查看 `controller-runtime.json`、`check-autoscaler.json`、`result.json`，决策记录在 `observe/events.jsonl`。环境证据不入库。
