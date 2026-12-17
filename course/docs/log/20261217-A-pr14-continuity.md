# 2026-12-17 A｜PR #14 测试归位与连续性回归修复

- [PR #14](https://github.com/Jiadezhende/retail-demo-store/pull/14) · 分支 `feat/t04-continuity` · 基于 `a93a863`
- 补丁 `855d2b1`、`906b664`、`0065dd9`、`8a359a2`、`e0227cc`
- 涉及 `course/src/experiments/`、`course/src/README.md` 和 [T04 实验摘要](../experiments/20261215-continuity-baseline/result.json)
- 243 项离线测试通过。另用临时 CLI 替身跑通正常及提前停止两个子进程场景，未连接真实集群。

## 做了什么

#14 已包含 [#13](https://github.com/Jiadezhende/retail-demo-store/pull/13) 的两个重构提交，统一面向 master 评审。分析、连续性、归档及入口测试按模块归位。时间解析恢复显式时区校验。连续性按同一服务的实际触发顺序，分列 C1 与 C2 窗口，保留无效原因。实验摘要只替换两处本机路径，已与原提交比对。

## 卡点与处理

原场景仅检查负载进程返回值，遇到停止过早、核验不一致、落盘不全或观测回收失败仍可能报告成功。独立场景与矩阵现共用采集校验。独立场景仅在伸缩目标 Pod 身份完整、部分指标缺失且其他采样条件满足时返回覆盖诊断。正式矩阵的覆盖要求保持不变。

离线测试从 224 项增至 243 项。子进程复验中，正常场景的两次触发分别命中窗口 0 和 2，标准输出与归档一致。提前停止返回退出码 1，两次触发记录均保留。

## 下一步

D 在下次独立场景复测时核对新 Pod 指标补齐和尾窗覆盖。正式 B1/B2 的覆盖判定仍按现有规则执行。

## 引用

- [代码空间第 5 节](../../src/README.md#5-experiments)
- [T04 单服务连续性验证需求](../tasks/T04_请求连续性探索需求.md)
- [T04 基线观测限制](../experiments/20261215-continuity-baseline/notes.md)
