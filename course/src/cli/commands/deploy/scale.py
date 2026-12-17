"""`scale --service <名> --replicas <n>`：仅 fixed 模式下改单个已登记业务服务。"""
from __future__ import annotations

from . import DeployContext, command_run, require, utc
from .modes import live_mode


def scale_service(env: DeployContext, service: str, replicas: int) -> dict:
    env.check_lease()
    require(service in env.business_services,
            f"Service is not registered for scale: {service}")
    require(isinstance(replicas, int) and not isinstance(replicas, bool) and replicas >= 0,
            "replicas must be a non-negative integer")
    mode = live_mode(env)
    require(mode == "fixed", f"scale requires fixed mode without HPA or controller; current mode is {mode}")
    require(not env.cluster.get("hpa", namespace=env.namespace)["items"], "HPA exists; scale is not allowed")
    require(not env.cluster.workload_pods("deployment", env.controller, namespace=env.control_ns),
            "autoscaler is running; scale is not allowed")
    before = env.cluster.get("deployment", service, namespace=env.namespace)["spec"].get("replicas", 1)
    triggered = {
        "at": utc().isoformat(),
        "experimentId": None,
        "service": service,
        "from": before,
        "to": replicas,
        "by": "cli scale",
        "command": "scale",
    }
    env.save("scale-trigger", triggered)
    env.cluster.scale("deployment", service, replicas, namespace=env.namespace)
    env.cluster.wait_workload("deployment", service, namespace=env.namespace, replicas=replicas)
    obj = env.cluster.get("deployment", service, namespace=env.namespace)
    result = {
        "passed": True,
        "service": service,
        "from": before,
        "to": replicas,
        "desired": obj["spec"].get("replicas"),
        "ready": obj.get("status", {}).get("readyReplicas", 0),
        "pods": [pod["metadata"]["uid"] for pod in env.cluster.workload_pods(
            "deployment", service, namespace=env.namespace)],
        "trigger": triggered,
        "mode": mode,
        "evidence": env.evidence_rel(),
        "checkedAt": utc().isoformat(),
    }
    env.save("result", result)
    return result


def run(*, service: str, replicas: int) -> dict:
    return command_run("scale", lambda env: _run(env, service=service, replicas=replicas))


def _run(env: DeployContext, *, service: str, replicas: int) -> dict:
    with env.mutation():
        return scale_service(env, service, replicas)
