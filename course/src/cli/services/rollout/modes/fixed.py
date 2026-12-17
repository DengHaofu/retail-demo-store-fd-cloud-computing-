"""fixed 模式：无控制器，两个目标按参数固定副本，预留占位保持。"""
from __future__ import annotations

from collections.abc import Mapping

from cli.services import require
from . import Control, assert_only_owner


def _params(control: Control) -> Mapping[str, object]:
    params = control.params("fixed")
    replicas = params.get("replicas")
    require(isinstance(replicas, dict), "fixed: replicas must be an object")
    require(set(replicas) == set(control.targets), "fixed: replicas must list exactly the registered targets")
    for name, value in replicas.items():
        require(isinstance(value, int) and not isinstance(value, bool) and value >= 1,
                f"fixed: replicas[{name}] must be a positive integer")
    return params


def check(control: Control) -> Mapping[str, object]:
    """校验参数；模式切换由 deploy 负责先停旧控制方。"""
    params = _params(control)
    return {"passed": True, "mode": "fixed", "params": params}


def start(control: Control) -> Mapping[str, object]:
    control.check_lease()
    params = _params(control)
    for name, count in params["replicas"].items():  # type: ignore[union-attr]
        control.check_lease()
        control.cluster.scale("deployment", name, int(count), namespace=control.namespace)
    for name in control.targets:
        control.cluster.wait_workload("deployment", name, namespace=control.namespace)
    return assert_only_owner(control, "fixed")


def stop(control: Control) -> Mapping[str, object]:
    """fixed 没有独立控制进程；确认没有 HPA 或控制器在写副本即可。"""
    return assert_only_owner(control, "fixed")


def status(control: Control) -> Mapping[str, object]:
    params = _params(control)
    replicas = {}
    for name in control.targets:
        obj = control.cluster.get_optional("deployment", name, control.namespace)
        replicas[name] = {
            "desired": obj["spec"].get("replicas") if obj else None,
            "actual": obj.get("status", {}).get("replicas") if obj else None,
            "ready": obj.get("status", {}).get("readyReplicas") if obj else None,
        }
    return {"mode": "fixed", "params": params, "replicas": replicas}
