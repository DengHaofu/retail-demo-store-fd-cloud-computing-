"""校验固定副本参数，基线安装完成后确认没有自动控制器运行。"""
from __future__ import annotations

from collections.abc import Mapping

from cli.services.manifests import fixed_params
from . import Control, assert_only_owner


def check(control: Control) -> Mapping[str, object]:
    """校验 fixed 模式的参数。原控制方由部署流程在切换时停用。"""
    params = fixed_params(control)
    return {"passed": True, "mode": "fixed", "params": params}


def start(control: Control) -> Mapping[str, object]:
    control.check_lease()
    return assert_only_owner(control, "fixed")


def stop(control: Control) -> Mapping[str, object]:
    """fixed 模式没有独立的控制进程，只需确认 HPA 和 B2 控制器均未运行。"""
    return assert_only_owner(control, "fixed")


def status(control: Control) -> Mapping[str, object]:
    params = fixed_params(control)
    replicas = {}
    for name in control.targets:
        obj = control.cluster.get_optional("deployment", name, control.namespace)
        replicas[name] = {
            "desired": obj["spec"].get("replicas") if obj else None,
            "actual": obj.get("status", {}).get("replicas") if obj else None,
            "ready": obj.get("status", {}).get("readyReplicas") if obj else None,
        }
    return {"mode": "fixed", "params": params, "replicas": replicas}
