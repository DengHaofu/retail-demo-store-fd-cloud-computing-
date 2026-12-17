"""hpa 模式：两个目标各一个 CPU HPA，使用同一最低保障与共同预算。"""
from __future__ import annotations

from collections.abc import Mapping

from cli.services import require
from . import Control, assert_only_owner, metrics_available


def _params(control: Control) -> Mapping[str, object]:
    params = control.params("hpa")
    for key in ("minReplicas", "maxReplicas", "cpuUtilization",
                "scaleUpPeriodSeconds", "scaleDownWindowSeconds", "scaleDownPeriodSeconds"):
        value = params.get(key)
        require(isinstance(value, int) and not isinstance(value, bool) and value > 0,
                f"hpa: {key} must be a positive integer")
    require(params["minReplicas"] <= params["maxReplicas"], "hpa: minReplicas must not exceed maxReplicas")
    require(params["cpuUtilization"] <= 100, "hpa: cpuUtilization must not exceed 100")
    return params


def objects(control: Control) -> list[dict]:
    params = _params(control)
    return [{
        "apiVersion": "autoscaling/v2",
        "kind": "HorizontalPodAutoscaler",
        "metadata": {"name": name + "-cpu", "namespace": control.namespace,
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
    } for name in control.targets]


def check(control: Control) -> Mapping[str, object]:
    """HPA 需要可用的 Metrics API；不通过时保留当前模式。"""
    params = _params(control)
    require(metrics_available(control), "Metrics unavailable; preserving current mode")
    return {"passed": True, "mode": "hpa", "params": params}


def start(control: Control) -> Mapping[str, object]:
    control.check_lease()
    check(control)
    fixed = control.params("fixed")["replicas"]
    for name in control.targets:
        control.check_lease()
        control.cluster.scale("deployment", name, int(fixed[name]), namespace=control.namespace)
    for name in control.targets:
        control.cluster.wait_workload("deployment", name, namespace=control.namespace)
    control.check_lease()
    control.cluster.apply(control.hpas, dry_run=False)

    def observed():
        items = control.cluster.get("hpa", namespace=control.namespace)["items"]
        return (len(items) == len(control.targets)
                and all(item.get("status", {}).get("desiredReplicas") is not None for item in items))

    control.cluster.wait_for("HPA status observed", observed, timeout=90)
    return assert_only_owner(control, "hpa")


def stop(control: Control) -> Mapping[str, object]:
    control.check_lease()
    items = control.cluster.get("hpa", namespace=control.namespace)["items"]
    for item in items:
        require(item["metadata"].get("labels", {}).get("course.retail/managed-by") == "environment",
                "Unowned HPA")
        control.check_lease()
        control.cluster.delete("hpa", item["metadata"]["name"], namespace=control.namespace)
    require(not control.cluster.get("hpa", namespace=control.namespace)["items"], "HPA deletion not confirmed")
    return {"mode": "fixed", "deleted": [item["metadata"]["name"] for item in items]}


def status(control: Control) -> Mapping[str, object]:
    items = control.cluster.get("hpa", namespace=control.namespace)["items"]
    return {"mode": "hpa", "params": _params(control), "hpas": [{
        "name": item["metadata"]["name"],
        "target": item["spec"]["scaleTargetRef"]["name"],
        "desired": item.get("status", {}).get("desiredReplicas"),
        "current": item.get("status", {}).get("currentReplicas"),
        "conditions": item.get("status", {}).get("conditions", []),
    } for item in items]}
