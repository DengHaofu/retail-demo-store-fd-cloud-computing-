"""三种部署模式的接口、注册表与共同的控制方断言。"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Protocol

from lib.kubernetes import quantity
from cli.services.state import read_control_mode

from .. import DeployContext, OWNER, require

CHECKS = ("fixed", "hpa", "autoscaler")


class Mode(Protocol):
    """部署模式接口；deploy 只经 check / start / stop / status 驱动模式。"""

    def check(self, env: DeployContext) -> Mapping[str, object]: ...
    def start(self, env: DeployContext) -> Mapping[str, object]: ...
    def stop(self, env: DeployContext) -> Mapping[str, object]: ...
    def status(self, env: DeployContext) -> Mapping[str, object]: ...


def moderegistry():
    """延迟导入，避免模式模块与公共函数循环引用。"""
    from . import autoscaler, fixed, hpa
    return {"fixed": fixed, "hpa": hpa, "autoscaler": autoscaler}


def live_mode(env: DeployContext) -> str:
    """以实际 HPA / 控制器 Deployment / Pod 判断当前控制方，不信任状态记录。"""
    actual = read_control_mode(env.cluster, env.namespace, env.control_ns, env.controller, env.targets)
    if actual != "fixed":
        return actual
    saved = env.state() if env.cluster.get_optional("namespace", env.control_ns) else {}
    if saved.get("phase") in ("restoring", "restore-failed", "switch-failed"):
        return str(saved["phase"])
    return "fixed"


def metrics_available(env: DeployContext) -> bool:
    """Metrics API 可用且两个目标服务当前 Pod 都有指标。"""
    service = env.cluster.apiservice("v1beta1.metrics.k8s.io")
    if not service or not any(condition["type"] == "Available" and condition["status"] == "True"
                              for condition in service.get("status", {}).get("conditions", [])):
        return False
    names = {pod["metadata"]["name"] for pod in env.cluster.pod_metrics(env.namespace).get("items", [])}
    return all(pod["metadata"]["name"] in names
               for service_name in env.targets
               for pod in env.cluster.workload_pods("deployment", service_name, namespace=env.namespace)
               if not pod["metadata"].get("deletionTimestamp"))


def stop_controllers(env: DeployContext) -> dict:
    """停止当前所有副本控制方并确认；失败时不启动新模式。"""
    env.check_lease()
    hpas = env.cluster.get("hpa", namespace=env.namespace)["items"]
    require(all(item["metadata"].get("labels", {}).get("course.retail/managed-by") == "environment"
                and item["spec"]["scaleTargetRef"]["name"] in env.targets for item in hpas),
            "Unowned or unexpected HPA")
    for item in hpas:
        env.cluster.delete("hpa", item["metadata"]["name"], namespace=env.namespace)
    require(not env.cluster.get("hpa", namespace=env.namespace)["items"], "HPA deletion not confirmed")
    from . import autoscaler
    stopped = autoscaler.stop(env)
    return {"hpasDeleted": [item["metadata"]["name"] for item in hpas],
            "controllerStopped": stopped["controllerStopped"]}


def assert_only_owner(env: DeployContext, mode: str) -> dict:
    """断言目标模式是唯一控制方，返回现场快照。"""
    actual = live_mode(env)
    require(actual == mode, f"Requested controller ownership not established: {actual}")
    hpas = env.cluster.get("hpa", namespace=env.namespace)["items"]
    controller = env.cluster.get_optional("deployment", env.controller, env.control_ns)
    controller_pods = env.cluster.workload_pods("deployment", env.controller, namespace=env.control_ns) if controller else []
    if mode == "fixed":
        require(not hpas and not controller_pods and not (controller and controller["spec"].get("replicas", 0)),
                "fixed mode must not have an active controller")
    elif mode == "hpa":
        require(len(hpas) == len(env.targets), "HPA set mismatch")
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


def reservation_replicas(env: DeployContext, mode: str) -> int:
    value = env.params(mode).get("reservationReplicas")
    require(isinstance(value, int) and not isinstance(value, bool) and value >= 0,
            f"{mode}: reservationReplicas must be a non-negative integer")
    require(value == (0 if mode == "autoscaler" else 1), f"{mode}: invalid control reservation")
    return value


def set_reservation(env: DeployContext, mode: str) -> None:
    """Called only after the previous controller has completely exited."""
    env.check_lease()
    count = reservation_replicas(env, mode)
    current = env.cluster.get("deployment", env.reservation, namespace=env.control_ns)
    require(OWNER.items() <= current["metadata"].get("labels", {}).items(), "Foreign control reservation")
    if current["spec"].get("replicas") != count:
        env.cluster.scale("deployment", env.reservation, count, namespace=env.control_ns)
    env.cluster.wait_workload("deployment", env.reservation, namespace=env.control_ns, replicas=count)

    def released():
        quota = env.cluster.get("resourcequota", env.control_plane["controlQuotaName"], namespace=env.control_ns)
        used = quota.get("status", {}).get("used", {})
        return all("requests." + key in used and quantity(used["requests." + key]) == count * quantity(value)
                   for key, value in env.control_plane["controlRequests"].items())

    env.cluster.wait_for("control quota accounting", released)


def control_usage(env: DeployContext) -> dict:
    """记录控制组件实际用量；缺失不是零用量。"""
    samples, errors = [], []
    for namespace in (env.control_ns, "kube-system"):
        try:
            data = env.cluster.pod_metrics(namespace).get("items", [])
        except Exception as error:
            errors.append({"namespace": namespace, "error": str(error)})
            continue
        for pod in data:
            name = pod["metadata"]["name"]
            if namespace == "kube-system" and not name.startswith(("metrics-server-", "kube-controller-manager-")):
                continue
            samples.append({
                "namespace": namespace, "pod": name,
                "timestamp": pod["timestamp"], "window": pod["window"],
                "cpuMilli": str(sum(quantity(container["usage"]["cpu"]) * 1000 for container in pod["containers"])),
                "memoryMi": str(sum(quantity(container["usage"]["memory"]) / 1024**2 for container in pod["containers"])),
            })
    return {"samples": samples, "unavailable": errors,
            "note": "kube-controller-manager is shared; its CPU cannot be attributed solely to HPA. "
                    "Missing samples are not zero usage."}
