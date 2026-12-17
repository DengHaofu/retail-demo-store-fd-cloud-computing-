"""hpa 模式：两个目标各一个 CPU HPA，使用同一最低保障与共同预算。"""
from __future__ import annotations

from collections.abc import Mapping

from .. import DeployContext, require
from . import assert_only_owner, metrics_available


def _params(env: DeployContext) -> Mapping[str, object]:
    params = env.params("hpa")
    for key in ("minReplicas", "maxReplicas", "cpuUtilization",
                "scaleUpPeriodSeconds", "scaleDownWindowSeconds", "scaleDownPeriodSeconds"):
        value = params.get(key)
        require(isinstance(value, int) and not isinstance(value, bool) and value > 0,
                f"hpa: {key} must be a positive integer")
    require(params["minReplicas"] <= params["maxReplicas"], "hpa: minReplicas must not exceed maxReplicas")
    require(params["cpuUtilization"] <= 100, "hpa: cpuUtilization must not exceed 100")
    return params


def objects(env: DeployContext) -> list[dict]:
    params = _params(env)
    return [{
        "apiVersion": "autoscaling/v2",
        "kind": "HorizontalPodAutoscaler",
        "metadata": {"name": name + "-cpu", "namespace": env.namespace,
                     "labels": {"course.retail/managed-by": "environment"}},
        "spec": {
            "scaleTargetRef": {"apiVersion": "apps/v1", "kind": "Deployment", "name": name},
            "minReplicas": params["minReplicas"],
            "maxReplicas": params["maxReplicas"],
            "metrics": [{
                "type": "Resource",
                "resource": {"name": "cpu", "target": {"type": "Utilization",
                                                       "averageUtilization": params["cpuUtilization"]}},
            }],
            "behavior": {
                "scaleUp": {"stabilizationWindowSeconds": 0, "selectPolicy": "Max",
                            "policies": [{"type": "Pods", "value": 1,
                                          "periodSeconds": params["scaleUpPeriodSeconds"]}]},
                "scaleDown": {"stabilizationWindowSeconds": params["scaleDownWindowSeconds"],
                              "selectPolicy": "Min",
                              "policies": [{"type": "Pods", "value": 1,
                                            "periodSeconds": params["scaleDownPeriodSeconds"]}]},
            },
        },
    } for name in env.targets]


def check(env: DeployContext) -> Mapping[str, object]:
    """HPA 需要可用的 Metrics API；不通过时保留当前模式。"""
    params = _params(env)
    require(metrics_available(env), "Metrics unavailable; preserving current mode")
    return {"passed": True, "mode": "hpa", "params": params}


def start(env: DeployContext) -> Mapping[str, object]:
    env.check_lease()
    check(env)
    fixed = env.params("fixed")["replicas"]
    for name in env.targets:
        env.cluster.scale("deployment", name, int(fixed[name]), namespace=env.namespace)
    for name in env.targets:
        env.cluster.wait_workload("deployment", name, namespace=env.namespace)
    env.cluster.apply(objects(env), dry_run=False)

    def observed():
        items = env.cluster.get("hpa", namespace=env.namespace)["items"]
        return (len(items) == len(env.targets)
                and all(item.get("status", {}).get("desiredReplicas") is not None for item in items))

    env.cluster.wait_for("HPA status observed", observed, timeout=90)
    return assert_only_owner(env, "hpa")


def stop(env: DeployContext) -> Mapping[str, object]:
    env.check_lease()
    items = env.cluster.get("hpa", namespace=env.namespace)["items"]
    for item in items:
        require(item["metadata"].get("labels", {}).get("course.retail/managed-by") == "environment",
                "Unowned HPA")
        env.cluster.delete("hpa", item["metadata"]["name"], namespace=env.namespace)
    require(not env.cluster.get("hpa", namespace=env.namespace)["items"], "HPA deletion not confirmed")
    return {"mode": "fixed", "deleted": [item["metadata"]["name"] for item in items]}


def status(env: DeployContext) -> Mapping[str, object]:
    items = env.cluster.get("hpa", namespace=env.namespace)["items"]
    return {"mode": "hpa", "params": _params(env), "hpas": [{
        "name": item["metadata"]["name"],
        "target": item["spec"]["scaleTargetRef"]["name"],
        "desired": item.get("status", {}).get("desiredReplicas"),
        "current": item.get("status", {}).get("currentReplicas"),
        "conditions": item.get("status", {}).get("conditions", []),
    } for item in items]}
