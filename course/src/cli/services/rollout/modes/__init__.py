"""定义模式驱动的公共接口，检查副本控制权并管理控制资源预留。"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Protocol

from lib.kubernetes import Cluster, quantity
from cli.services import OWNER, require
from cli.services.images import ImageTools
from cli.services.manifests import Bundle, reservation_replicas
from cli.services.shared.resources import control_mode_from_resources, read_control_mode, read_control_resources


@dataclass(frozen=True)
class Control:
    """为模式驱动提供集群客户端、模式配置、镜像工具和操作回调。"""

    cluster: Cluster
    namespace: str
    control_plane: Mapping
    targets: list[str]
    params: Callable[[str], Mapping]
    check_lease: Callable[[], None]
    save: Callable[[str, object], object]
    tools: ImageTools
    b2: Bundle | None = None
    hpas: tuple[dict, ...] = ()

    @property
    def control_ns(self) -> str:
        return str(self.control_plane["controlNamespace"])

    @property
    def controller(self) -> str:
        return str(self.control_plane["controllerDeployment"])

    @property
    def reservation(self) -> str:
        return str(self.control_plane["reservationDeployment"])


class Mode(Protocol):
    """定义各模式共用的预检、启动、停止和状态查询接口。"""

    def check(self, control: Control) -> Mapping[str, object]: ...
    def start(self, control: Control) -> Mapping[str, object]: ...
    def stop(self, control: Control) -> Mapping[str, object]: ...
    def status(self, control: Control) -> Mapping[str, object]: ...


def moderegistry():
    """延迟导入，避免模式模块与公共函数循环引用。"""
    from . import autoscaler, fixed, hpa
    return {"fixed": fixed, "hpa": hpa, "autoscaler": autoscaler}


def live_mode(control: Control) -> str:
    """根据集群中的 HPA、控制器 Deployment 和 Pod 判断当前由谁控制副本数。"""
    return read_control_mode(control.cluster, control.namespace, control.control_ns, control.controller, control.targets)


def metrics_available(control: Control) -> bool:
    """检查 Metrics API 是否可用，并确认伸缩目标下所有未进入终止流程的 Pod 都有指标。"""
    service = control.cluster.apiservice("v1beta1.metrics.k8s.io")
    if not service or not any(condition["type"] == "Available" and condition["status"] == "True"
                              for condition in service.get("status", {}).get("conditions", [])):
        return False
    names = {pod["metadata"]["name"] for pod in control.cluster.pod_metrics(control.namespace).get("items", [])}
    return all(pod["metadata"]["name"] in names
               for service_name in control.targets
               for pod in control.cluster.workload_pods("deployment", service_name, namespace=control.namespace)
               if not pod["metadata"].get("deletionTimestamp"))


def stop_controllers(control: Control) -> dict:
    """依次停用 HPA 和 B2 控制器，确认两者都已停止控制副本数。"""
    modes = moderegistry()
    hpas = modes["hpa"].stop(control)
    stopped = modes["autoscaler"].stop(control)
    return {"hpasDeleted": hpas["deleted"], "controllerStopped": stopped["controllerStopped"]}


def reserve_fixed(control: Control) -> None:
    """在原控制方退出后恢复 fixed 模式的资源预留，等待副本数和配额用量更新。"""
    set_reservation(control, "fixed")


def assert_only_owner(control: Control, mode: str) -> dict:
    """断言目标模式是唯一控制方，返回现场快照。"""
    require(control.cluster.get_optional("namespace", control.namespace),
            "Requested controller ownership not established: missing")
    hpas, controller, controller_pods = read_control_resources(
        control.cluster, control.namespace, control.control_ns, control.controller,
    )
    actual = control_mode_from_resources(hpas, controller, controller_pods, control.targets)
    require(actual == mode, f"Requested controller ownership not established: {actual}")
    if mode == "fixed":
        require(not hpas and not controller_pods and not (controller and controller["spec"].get("replicas", 0)),
                "fixed mode must not have an active controller")
    elif mode == "hpa":
        require(len(hpas) == len(control.targets), "HPA set mismatch")
        require(not controller_pods, "autoscaler must not run in hpa mode")
    else:
        require(not hpas, "HPA must not exist in autoscaler mode")
        require(controller and controller["spec"].get("replicas") == 1 and len(controller_pods) == 1,
                "autoscaler must be a single active process")
    return {
        "mode": actual,
        "hpas": [item["metadata"]["name"] for item in hpas],
        "controllerReplicas": controller["spec"].get("replicas") if controller else 0,
        "controllerPods": [pod["metadata"]["uid"] for pod in controller_pods],
    }


def set_reservation(control: Control, mode: str) -> None:
    """在原控制方退出后调整资源预留，等待预留副本数和配额用量达到目标值。"""
    control.check_lease()
    count = reservation_replicas(control, mode)
    current = control.cluster.get("deployment", control.reservation, namespace=control.control_ns)
    require(OWNER.items() <= current["metadata"].get("labels", {}).items(), "Foreign control reservation")
    if current["spec"].get("replicas") != count:
        control.check_lease()
        control.cluster.scale("deployment", control.reservation, count, namespace=control.control_ns)
    control.cluster.wait_workload("deployment", control.reservation, namespace=control.control_ns, replicas=count)

    def released():
        quota = control.cluster.get("resourcequota", control.control_plane["controlQuotaName"], namespace=control.control_ns)
        used = quota.get("status", {}).get("used", {})
        return all("requests." + key in used and quantity(used["requests." + key]) == count * quantity(value)
                   for key, value in control.control_plane["controlRequests"].items())

    control.cluster.wait_for("control quota accounting", released)
