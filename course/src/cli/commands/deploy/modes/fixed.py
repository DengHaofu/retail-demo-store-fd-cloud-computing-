"""fixed 模式：无控制器，两个目标按参数固定副本，预留占位保持。"""
from __future__ import annotations

from collections.abc import Mapping

from .. import DeployContext, require
from . import assert_only_owner


def _params(env: DeployContext) -> Mapping[str, object]:
    params = env.params("fixed")
    replicas = params.get("replicas")
    require(isinstance(replicas, dict), "fixed: replicas must be an object")
    require(set(replicas) == set(env.targets), "fixed: replicas must list exactly the registered targets")
    for name, value in replicas.items():
        require(isinstance(value, int) and not isinstance(value, bool) and value >= 1,
                f"fixed: replicas[{name}] must be a positive integer")
    return params


def check(env: DeployContext) -> Mapping[str, object]:
    """校验参数；模式切换由 deploy 负责先停旧控制方。"""
    params = _params(env)
    return {"passed": True, "mode": "fixed", "params": params}


def start(env: DeployContext) -> Mapping[str, object]:
    env.check_lease()
    params = _params(env)
    for name, count in params["replicas"].items():  # type: ignore[union-attr]
        env.cluster.scale("deployment", name, int(count), namespace=env.namespace)
    for name in env.targets:
        env.cluster.wait_workload("deployment", name, namespace=env.namespace)
    return assert_only_owner(env, "fixed")


def stop(env: DeployContext) -> Mapping[str, object]:
    """fixed 没有独立控制进程；确认没有 HPA 或控制器在写副本即可。"""
    return assert_only_owner(env, "fixed")


def status(env: DeployContext) -> Mapping[str, object]:
    params = _params(env)
    replicas = {}
    for name in env.targets:
        obj = env.cluster.get_optional("deployment", name, env.namespace)
        replicas[name] = {
            "desired": obj["spec"].get("replicas") if obj else None,
            "actual": obj.get("status", {}).get("replicas") if obj else None,
            "ready": obj.get("status", {}).get("readyReplicas") if obj else None,
        }
    return {"mode": "fixed", "params": params, "replicas": replicas}
