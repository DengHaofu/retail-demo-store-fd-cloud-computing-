# 2026-12-18 A｜CLI 部署基线和命令聚合

- [PR #23](https://github.com/Jiadezhende/retail-demo-store/pull/23) · 分支 `codex/cli-rollout` · 代码提交 `8675dcd`、`55dcc1c` · 基线 `a828239`
- 涉及 `course/src/cli/`、[CLI 服务分层](../modules/cli.md)、[部署](../modules/cli/deploy.md)、[查询](../modules/cli/query.md)和[观测](../modules/cli/observe.md)。
- 全量离线测试 483 项通过，含 CLI 267 项。13 个解析器的帮助、参数及默认值与基线一致。CLI 通过 Ruff 检查。隔离集成测试的 36 次 CLI 调用中，34 次成功，2 次按预期返回错误。

## 做了什么

- 统一读取控制权相关资源，由部署基线负责初始化副本和等待就绪。首次部署 `hpa` 或 `autoscaler` 均保留两次预检，只安装一次基线。同模式重复部署时均未重装基线。
- 统一查询、采样和平台状态的公共字段。精简部署上下文，合并查询入口、工作负载命令和探针装配。

## 卡点与处理

在两个独立开发命名空间串行核对 `hpa → fixed` 和 `autoscaler → fixed → hpa → autoscaler → fixed`。手动扩容后重新部署 `fixed` 恢复到基线副本数。`autoscaler` 接管时拒绝手动扩容。在测试进程内于 `hpa` 启动后注入异常，确认自动恢复 `fixed` 并保留原始错误。

停机后重新部署，测试订单、购物车、结算记录和卷绑定均保持一致。观测 4 批，首批缺少前值，后 3 批窗口有效，服务、Pod 和事件查询结果与记录一致。未清卷、重启节点或执行正式压测。结束时测试工作负载已停用，共享控制器配置已还原。

## 下一步

A 可评估在 `workload_pods()` 中复用已读 Deployment 的选择器。`fixed` 和 `autoscaler` 下的控制权断言各发出 5 次 GET，其中 Deployment 读取两次。

## 引用

- [T01 实验平台](../tasks/T01_实验平台需求.md)
- [T02 观测与压测工具](../tasks/T02_观测与压测工具需求.md)
