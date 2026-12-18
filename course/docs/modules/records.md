# 跨包约定与记录归档

[代码空间](../../src/README.md#6-跨包约定记录与产物) · [T02 字段字典](../tasks/T02_字段字典.md)

CLI 每次只处理一次运行。调用方用 `--records-dir` 将观测和负载指向同一目录。实验归属由目录表达，CLI 不向记录写入实验编号。跨运行定位、检索与归档由 `experiments` 负责。

## 三类记录

| 文件 | 来源 | 内容 |
| --- | --- | --- |
| `load.jsonl` | `load run` | 压测端的目标到达率、实际发出、完成与未发出量，五类结果计数，P50/P95/P99、订单创建数与阶段边界 |
| `cluster.jsonl` | `observe` | 服务的期望、实际和就绪副本、endpoint、QPS 和资源请求与用量，Pod 的名称、UID、节点、状态、就绪和计数，节点预算与窗口有效性 |
| `events.jsonl` | `observe` 采集，独立场景另归档 `scale` 触发消息 | 伸缩触发、Pod 生命周期、控制器决策和调度失败、配额拒绝、探针失败、OOM 等异常 |

每类记录由对应命令产生。缺失值不能填零，集群状态不能由压测报告反推。时间戳使用 UTC，按服务关联，实例事件带 Pod UID。字段、单位、枚举和有效性以页首的 T02 字段字典为准。

## 触发与生命周期

- `observe` 对比目标服务的期望副本数，结合控制方标注伸缩事件。HPA 的 `SuccessfulRescale` 和控制器的 `decision` 另行记录。分析时区分决策、实际副本变化和就绪情况。
- 手动 `scale` 将触发消息写入自身证据 JSON。`experiments` 归档时保留原始触发时间和副本变化，补充记录类型、分类、来源和触发标记。各类事件的时间字段见页首字典。
- Pod 的创建、就绪、开始终止和终止完成通过 UID、节点与时间戳关联。控制器决策记录候选和最终目标、预算判断、原因与执行结果。连续性按窗口与触发时刻归因，不记录逐请求轨迹。

## 单次运行目录

以下以 `course/.evidence/experiments/<id>/` 为例。`observe` 在前台写入，查询直接读取记录与集群状态，无需后台服务。

```text
<id>/
├─ records/              CLI 的 --records-dir
│  ├─ load.jsonl
│  ├─ cluster.jsonl
│  ├─ events.jsonl       有事件写入时生成
│  ├─ load-summary.json  负载收尾与核验
│  └─ summary.json       观测正常收尾时的记录汇总
├─ raw/                  执行器窗口原始输出和其他本地原始材料
└─ analysis/             分析命令的 --output-dir 示例
   ├─ summary.json       分析汇总
   └─ figures/           CSV 与可选图表
```

## 矩阵归档目录

[归档实现](../../src/experiments/archive.py) 为各组的每次尝试分配独立目录。已选中尝试的文件清单可从 `manifest.json` 回溯。外部记录和同级 `raw/` 在生成清单前收入归档。

```text
<output>/
├─ runs.json
└─ <label>/
   └─ attempt-N/
      ├─ manifest.json   成功尝试的实验身份和文件清单
      ├─ records/        本次尝试的三类记录与收尾摘要
      └─ raw/            本次尝试的原始输出
```

失败时保留已经写入的记录。默认每次重试另开目录。显式配置 `recordsDir` 时，CLI 使用指定路径，评测层拒绝复用非空目录。跨组条件或矩阵声明核对失败时，原始记录可能已存在，但本次汇总和清单尚未写出。
