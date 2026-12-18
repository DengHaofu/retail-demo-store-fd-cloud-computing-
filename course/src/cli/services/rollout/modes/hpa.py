"""hpa 模式：两个目标各一个 CPU HPA，使用同一最低保障与共同预算。"""
from __future__ import annotations

from collections.abc import Mapping

from cli.services import OWNER, require
from cli.services.manifests import hpa_objects, hpa_params
from . import Control, assert_only_owner, metrics_available


def check(control: Control) -> Mapping[str, object]:
    """检查 Metrics API 和目标 Pod 的指标，指标不可用时中止切换。"""
    params = hpa_params(control)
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


def verify(control: Control) -> None:
    """核对每个已登记目标的 HPA 归属和实际参数。"""
    expected = {item["metadata"]["name"]: item["spec"] for item in (control.hpas or hpa_objects(control))}
    items = control.cluster.get("hpa", namespace=control.namespace)["items"]
    require({item["metadata"]["name"] for item in items} == set(expected), "HPA set mismatch")
    for item in items:
        require(OWNER.items() <= item["metadata"].get("labels", {}).items(), "Unowned HPA")
        spec = expected[item["metadata"]["name"]]
        require(all(item["spec"].get(key) == spec[key]
                    for key in ("scaleTargetRef", "minReplicas", "maxReplicas", "metrics", "behavior")),
                "HPA configuration drift")


def stop(control: Control) -> Mapping[str, object]:
    control.check_lease()
    items = control.cluster.get("hpa", namespace=control.namespace)["items"]
    require(all(OWNER.items() <= item["metadata"].get("labels", {}).items()
                and item["spec"]["scaleTargetRef"]["name"] in control.targets for item in items),
            "Unowned or unexpected HPA")
    for item in items:
        control.check_lease()
        control.cluster.delete("hpa", item["metadata"]["name"], namespace=control.namespace)
    require(not control.cluster.get("hpa", namespace=control.namespace)["items"], "HPA deletion not confirmed")
    return {"mode": "fixed", "deleted": [item["metadata"]["name"] for item in items]}


def status(control: Control) -> Mapping[str, object]:
    items = control.cluster.get("hpa", namespace=control.namespace)["items"]
    return {"mode": "hpa", "params": hpa_params(control), "hpas": [{
        "name": item["metadata"]["name"],
        "target": item["spec"]["scaleTargetRef"]["name"],
        "desired": item.get("status", {}).get("desiredReplicas"),
        "current": item.get("status", {}).get("currentReplicas"),
        "conditions": item.get("status", {}).get("conditions", []),
    } for item in items]}
