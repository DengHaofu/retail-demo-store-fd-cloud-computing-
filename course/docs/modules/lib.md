# lib 公共库

[代码空间](../../src/README.md#2-libs) · [源码](../../src/lib/)

`lib` 为宿主命令和集群内控制器提供统一的技术接口，只依赖标准库。调用方负责业务规则、实验编排、结果判定和输出格式。

## 模块与实现

| 模块 | 能力 | 实现状态 |
| --- | --- | --- |
| [kubernetes](../../src/lib/kubernetes/) | `Cluster` 封装 kubectl 读取、apply、exec、logs、scale 和等待，另提供 `read_resources`、`scale_deployment` 及资源账目函数 | 宿主与集群内传输均已实现 |
| [metrics](../../src/lib/metrics/) | 解析与筛选 Prometheus 文本，读取 Metrics Server 用量和逐 Pod 应用计数 | 已实现 |
| [storage](../../src/lib/storage/) | 原子写入 JSON、追加 JSONL、严格读取两类文件 | 已实现 |
| [config](../../src/lib/config/) | 加载配置与契约、校验必填字段，计算 `sha256`、`paramsSha256` 和 `manifestSha256` | 已实现 |

## 集群传输

- [client.py](../../src/lib/kubernetes/client.py) 提供宿主侧传输，供 CLI 和开发调试使用。`Cluster.exec` 可从标准输入传送执行器脚本，`Cluster.logs` 读取指定时间之后的日志。执行失败时保留原始输出，调用方可另行归档。对外接口由 [kubernetes/__init__.py](../../src/lib/kubernetes/__init__.py) 导出。
- [incluster.py](../../src/lib/kubernetes/incluster.py) 通过 ServiceAccount 直连集群 API，每次请求重新读取 token 并验证 CA。`incluster.request` 支持请求超时与 JSON Merge Patch。配置缺失或请求失败时直接报错，不回退到宿主 kubectl。
- 上层统一经 `lib.kubernetes` 和 `lib.metrics` 访问集群与指标。传输细节留在库内，调用方不自行拼接命令或 HTTP 请求。
