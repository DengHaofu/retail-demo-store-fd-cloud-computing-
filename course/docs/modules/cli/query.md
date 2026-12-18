# CLI 查询与事件

[CLI 契约](../cli.md) · [源码](../../../src/cli/commands/query/)

[handlers.py](../../../src/cli/commands/query/handlers.py) 为三条命令分别提供入口，统一向结果添加 `observedAt`。`events` 在创建会话前校验 `--since`，非法时段返回退出码 2。各入口将只读会话交给 [views](../../../src/cli/services/views.py) 查询。该服务组合实时集群数据和显式指定的记录，命令负责参数检查与输出。查询无需后台进程。

| 命令 | 返回内容 | 服务入口 |
| --- | --- | --- |
| `query services [--records-dir <目录>]…` | 模式、期望/实际/就绪副本、endpoint 数和窗口指标 | `query_services` |
| `query pods --service <名>` | Pod UID、所在节点、状态、就绪情况和逐 Pod 请求计数 | `query_pods` |
| `events [--since <时段>] [--service <名>] [--records-dir <目录>]…` | 伸缩触发、Pod 生命周期、控制器决策、异常 | `query_events` |

## 读取示例

在 `course/src` 下选择所需查询。`events` 是顶层命令。

```powershell
python -B -m cli query services
python -B -m cli query pods --service carts
python -B -m cli events --since 10m
python -B -m cli query services --records-dir ../.evidence/experiments/E01/records
python -B -m cli events --service catalog --records-dir ../.evidence/experiments/E01/records
```

## 记录范围

- `endpoints` 在 Endpoints 对象缺失时为 `null`，对象存在但没有就绪地址时为 `0`。Pod 用量缺失时保留 `null`。请求计数失败时查看 `requestsValid` 和可选的 `requestsError`。
- `--records-dir` 可重复。CLI 只读取调用方列出的目录，不自行搜索其他运行。
- 服务窗口取各服务最近一条有效的 `cluster` 记录。未指定记录目录时 `window=null`。
- 事件查询默认只看集群实时事件。指定目录后合并其中的 `events.jsonl`，按来源、对象、原因与时间去重。`--since` 支持 `300s`、`10m`、`2h` 等时段。
