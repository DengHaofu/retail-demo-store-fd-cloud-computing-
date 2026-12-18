# 部署配置总纲（course/deploy）

本目录是 T01 的部署配置根。商城对象以 Kustomize 渲染结果为准。CLI 根据实验台配置、模式参数和控制器模板生成各模式需要的控制资源。

- 商城运行说明见 [retail/README.md](retail/README.md)；
- 实验台组件与参数见 [lab/README.md](lab/README.md)；
- 三种模式参数见 [control/](control/)；
- 集群规格、kind/Kubernetes 版本与预算由 [cluster.json](../skills/kind-cluster/assets/cluster.json) 唯一登记，本目录只通过 `clusterConfig` 指针引用。

## 1. 分层与职责

| 位置 | 负责 | 不负责 |
| --- | --- | --- |
| `index.json` | 只放指针：集群、本地、retail、lab、control | 任何 K8s 对象取值 |
| `local.json` | 本机工具配置：证据目录 | 集群与业务参数 |
| `retail/base/` | 官方发布清单原件，不手改 | 本地覆盖 |
| `retail/overlays/local/` | namespace、配额、存储、应用配置、后端、镜像覆盖、副本与生命周期 patch | 实验模式策略 |
| `retail/upstream.lock.json` | 上游仓库/标签/提交/清单摘要 | 运行时对象 |
| `retail/images.lock.json` | 拉取结果与本地引用（生成物） | 手写配置 |
| `lab/control-plane.json` | 控制命名空间、预留/控制器/状态/Lease、控制预算、T03 指针 | Metrics Server 参数 |
| `lab/metrics.json` | Metrics Server 版本、镜像、清单摘要、采集参数 | 控制面命名 |
| `lab/metrics-server.yaml` | 官方 Metrics Server 清单原件 | 本地参数 |
| `control/targets.json` | 伸缩目标（实验策略） | K8s 对象定义 |
| `control/<mode>/params.json` | fixed/HPA/autoscaler 的策略与预留 | K8s 对象定义 |
| `control/autoscaler/` | B2 Deployment、Dockerfile、基础镜像锁与开发策略参数 | 本地构建产物 |

原则：**谁生成对象，谁拥有 placement 与 budget 参数。** 商城对象由 Kustomize 生成，所以 namespace、quota、镜像、副本、资源、生命周期都在 `retail/overlays/local/`；控制面对象由代码生成，所以控制命名空间、控制配额、Lease、Metrics Server 参数在 `lab/`。

## 2. 指针与路径

`index.json` 示例：

```json
{
  "clusterConfig": "../skills/kind-cluster/assets/cluster.json",
  "localConfig": "local.json",
  "retail": {
    "base": "retail/base/kubernetes.yaml",
    "overlay": "retail/overlays/local",
    "upstreamLock": "retail/upstream.lock.json",
    "imagesLock": "retail/images.lock.json"
  },
  "lab": {
    "controlPlane": "lab/control-plane.json",
    "metrics": "lab/metrics.json"
  },
  "control": {
    "targets": "control/targets.json",
    "params": {
      "fixed": "control/fixed/params.json",
      "hpa": "control/hpa/params.json",
      "autoscaler": "control/autoscaler/params.json"
    }
  }
}
```

- `index.json` 内的路径都相对 `course/deploy/` 解析，`DeployContext` 通过本次会话的 `ProjectSettings.resolve()` 统一解析路径。
- `lab/metrics.json` 的 `manifest`、`controller.manifest`、`controller.imageLock` 同样相对 `course/deploy/`。
- `cluster.json` 内部的 `workspace`/`kind` 路径是 course 根相对，这是外部集群 skill 的约定，不在本目录改写。

## 3. 商城对象从哪里来

`kubectl kustomize retail/overlays/local` 的输出就是商城对象全集，`cli.services.manifests` 从渲染结果派生：

| 事实 | 派生来源 |
| --- | --- |
| namespace | 渲染对象中唯一的 `metadata.namespace`，并与 `Namespace` 对象名校验 |
| 业务服务 | Deployment 的 template label `app.kubernetes.io/component=service` |
| 后端工作负载 | 其余 Deployment/StatefulSet |
| 恢复卷 | workload 的 `volumes[].persistentVolumeClaim.claimName` |
| 镜像 | 容器 `image`；`kustomization.yaml` 的 `images` 负责镜像源覆盖 |
| 基础副本 | 渲染后 workload 的 `spec.replicas` |
| 业务配额 | 渲染后唯一的 `ResourceQuota` |

因此不再有 `businessServices`、`volumes.json`、`images.json` 或代码里的 `BACKENDS` 清单。

## 4. 调参导航

| 想改什么 | 去哪里 |
| --- | --- |
| 命名空间 | `retail/overlays/local/kustomization.yaml` 的 `namespace:` 与 `namespace.yaml` |
| 业务配额 | `retail/overlays/local/quota.yaml` |
| 基础副本 | `retail/overlays/local/kustomization.yaml` 的 `replicas` 或 patch |
| 镜像/tag/镜像源 | `retail/overlays/local/kustomization.yaml` 的 `images` |
| 业务资源规格 | 新建 `retail/overlays/local/resources.yaml` 并加入 `patches` |
| 探针/preStop/宽限期 | 编辑已纳入 `patches` 的 [lifecycle.yaml](retail/overlays/local/lifecycle.yaml)，目前仅作用于 `carts` |
| 应用配置/后端开关 | `retail/overlays/local/app-config.yaml` |
| 后端资源/PVC | `retail/overlays/local/backends.yaml`、`storage.yaml` |
| 伸缩目标 | [targets.json](control/targets.json)，同步下方列出的固定副本和 B2 策略 |
| fixed/HPA/autoscaler 参数 | `control/<mode>/params.json` |
| 控制命名空间/预算/Lease/T03 指针 | `lab/control-plane.json` |
| Metrics Server | `lab/metrics.json` + `lab/metrics-server.yaml` |
| 证据目录 | `local.json` |

`resources.yaml` 在首次需要覆盖业务资源时创建，不提交空补丁。生命周期补丁的验证要求见 [T04 连续性验证需求](../docs/tasks/T04_请求连续性探索需求.md#交付物与验收标准)。

## 5. 跨域边

1. 各模式的 `reservationReplicas` 决定实验台预留副本数。
2. `lab/control-plane.json` 的 `controller` 指向 [B2 部署模板和镜像锁](control/autoscaler/)，接入规则见[商城部署](retail/README.md#b2-交接契约)。
3. 更换伸缩目标时，`targets.json` 的 `services` 必须来自渲染后的业务 Deployment。同步 [fixed 参数](control/fixed/params.json)的 `replicas` 键和 [B2 参数](control/autoscaler/params.json)的 `policy.services[].name`，三处服务集合必须一致。每个 B2 服务的副本上下限须与 [HPA 参数](control/hpa/params.json)一致。CLI 按目标名单生成 HPA 和 RBAC 中的 `deployments/scale` 授权范围。

## 6. 校验与命令

- `Session` 加载索引和本次命令需要的配置，检查目标名单是否重复。部署命令组还校验完整部署配置。渲染时核对命名空间、配额、业务集合、镜像覆盖、PVC 和固定副本键，生成 B2 配置时核对服务集合及上下限。
- 本地渲染检查：`kubectl kustomize course/deploy/retail/overlays/local`。
- 离线测试：命令与放置规则见[代码空间](../src/README.md)附录 B（`unittest discover`，测试与被测模块同包），不在此重复。
- 从 `course/src` 运行 `python -B -m cli deploy fixed`。查看快照用 `cli status`，核验当前就绪状态用 `cli check`，详见[部署命令](../docs/modules/cli/deploy.md)。

## 7. 生成物

`retail/images.lock.json` 由 `cli.services.images.prepare_images()` 在部署时生成，按容器名排序，记录 `sourceRef`、`pullRef`、`localRef` 与 `configDigest`。部署身份不依赖宿主 Docker 的 `Id`。不要手填摘要。更新源引用、镜像存储要求与缓存判断见[商城部署](retail/README.md)。`local.json` 指向的证据目录（`course/.evidence/retail/`）只存运行证据，不入库。
