"""三种部署模式的接口、注册表与共同的控制方断言。"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Protocol

from lib.kubernetes import Cluster, quantity
from cli.services import OWNER, require
from cli.services.images import ImageTools
from cli.services.state import read_control_mode


@dataclass(frozen=True)
class Bundle:
    objects: list[dict]
    image: dict
    identity: dict


@dataclass(frozen=True)
class Control:
    """控制模式驱动只接收本次操作使用的配置、传输和受限回调。"""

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
    """部署模式接口；deploy 只经 check / start / stop / status 驱动模式。"""

    def check(self, control: Control) -> Mapping[str, object]: ...
    def start(self, control: Control) -> Mapping[str, object]: ...
    def stop(self, control: Control) -> Mapping[str, object]: ...
    def status(self, control: Control) -> Mapping[str, object]: ...


def moderegistry():
    """延迟导入，避免模式模块与公共函数循环引用。"""
    from . import autoscaler, fixed, hpa
    return {"fixed": fixed, "hpa": hpa, "autoscaler": autoscaler}


def live_mode(control: Control) -> str:
    """以实际 HPA / 控制器 Deployment / Pod 判断当前控制方，不信任状态记录。"""
    return read_control_mode(control.cluster, control.namespace, control.control_ns, control.controller, control.targets)


def metrics_available(control: Control) -> bool:
    """Metrics API 可用且两个目标服务当前 Pod 都有指标。"""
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
    """停止当前所有副本控制方并确认；失败时不启动新模式。"""
    control.check_lease()
    hpas = control.cluster.get("hpa", namespace=control.namespace)["items"]
    require(all(item["metadata"].get("labels", {}).get("course.retail/managed-by") == "environment"
                and item["spec"]["scaleTargetRef"]["name"] in control.targets for item in hpas),
            "Unowned or unexpected HPA")
    for item in hpas:
        control.check_lease()
        control.cluster.delete("hpa", item["metadata"]["name"], namespace=control.namespace)
    require(not control.cluster.get("hpa", namespace=control.namespace)["items"], "HPA deletion not confirmed")
    from . import autoscaler
    stopped = autoscaler.stop(control)
    return {"hpasDeleted": [item["metadata"]["name"] for item in hpas],
            "controllerStopped": stopped["controllerStopped"]}


def assert_only_owner(control: Control, mode: str) -> dict:
    """断言目标模式是唯一控制方，返回现场快照。"""
    actual = live_mode(control)
    require(actual == mode, f"Requested controller ownership not established: {actual}")
    hpas = control.cluster.get("hpa", namespace=control.namespace)["items"]
    controller = control.cluster.get_optional("deployment", control.controller, control.control_ns)
    controller_pods = control.cluster.workload_pods("deployment", control.controller, namespace=control.control_ns) if controller else []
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


def reservation_replicas(control: Control, mode: str) -> int:
    value = control.params(mode).get("reservationReplicas")
    require(isinstance(value, int) and not isinstance(value, bool) and value >= 0,
            f"{mode}: reservationReplicas must be a non-negative integer")
    require(value == (0 if mode == "autoscaler" else 1), f"{mode}: invalid control reservation")
    return value


def set_reservation(control: Control, mode: str) -> None:
    """Called only after the previous controller has completely exited."""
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
