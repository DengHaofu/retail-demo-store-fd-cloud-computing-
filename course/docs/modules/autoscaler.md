# autoscaler 容量控制器

[代码空间](../../src/README.md#4-autoscaler) · [源码](../../src/autoscaler/) · [项目主线](../TEAM.md)

当前包已建立分层骨架。决策、协调循环、适配器和只读 API 仍有待实现的接口。下文说明集群内交付的设计约定，部署前需确认 T03 的控制器清单和镜像已就绪。

## 模块边界

| 模块 | 职责 |
| --- | --- |
| [main.py](../../src/autoscaler/main.py) | 读取配置、组装依赖、处理信号，在集群内启动前台进程 |
| [core](../../src/autoscaler/core/) | 接收时间、历史与观测，输出副本意图。纯决策不读取网络、文件或系统时钟 |
| [ports](../../src/autoscaler/ports/) | 定义 `MetricsReader`、`ResourceReader`、`ReplicaExecutor`、`DecisionRecorder` 四个协议 |
| [controller](../../src/autoscaler/controller/) | 串行执行协调循环，管理历史状态和停止保护 |
| [adapters](../../src/autoscaler/adapters/) | 通过 `lib` 实现端口协议 |
| [api](../../src/autoscaler/api/) | 只读快照接口 `/healthz`、`/readyz`、`/status` 和 `/metrics` |

## 运行与交接

- **启动**　由 `cli deploy autoscaler` 安装或切换控制器。按 TEAM A09 使用同集群单副本 Deployment 和 `Recreate` 更新策略，保证只有一个实例写目标副本数。
- **配置**　从 ConfigMap 或环境变量读取。集群内通过 ServiceAccount 访问 API，宿主 kubectl 传输只用于 CLI 与开发调试。
- **协调**　一个串行循环共同核算两个服务的预算，只写目标副本数，冲突规则确定且可回溯。范围不含调度器替换、节点扩缩容、Pod 资源规格修改、全局最优求解或预测。
- **观测**　按周期向 stdout 输出 JSONL 决策记录，由 `observe` 归一为伸缩触发和决策事件。控制器不负责采集、压测或写实验证据目录。
- **停止**　`cli stop` 先停控制器。收到 `SIGTERM` 后停止新决策，等待在途写入结束再退出。宿主侧调试入口仅用于开发。
