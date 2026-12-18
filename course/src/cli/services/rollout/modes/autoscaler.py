"""检查 B2 的部署条件，启停控制器并核对其镜像、配置和健康状态。"""
from __future__ import annotations

import json
from collections.abc import Mapping

from lib.config import canonical_json, sha256_bytes

from cli.services import OWNER, images, require
from cli.services.shared.resources import pod_ready
from cli.services.state import controller_snapshot
from . import Control, assert_only_owner


def check_access(control: Control) -> None:
    """检查控制器服务账号实际拥有的权限，包括其他角色绑定授予的权限。"""
    subject = f"system:serviceaccount:{control.control_ns}:{control.controller}"
    review = {"apiVersion": "authorization.k8s.io/v1", "kind": "SelfSubjectRulesReview",
              "spec": {"namespace": control.namespace}}
    result = control.cluster.run(["create", "--raw=/apis/authorization.k8s.io/v1/selfsubjectrulesreviews",
                              "--as", subject, "-f", "-"], stdin=canonical_json(review))
    status = json.loads(result)["status"]
    require(not status.get("incomplete"), "Incomplete controller permissions")
    writable = set()
    for rule in status["resourceRules"]:
        if not set(rule["verbs"]).difference({"get", "list", "watch"}):
            continue
        # 账号查询自身权限和身份的操作不涉及修改业务资源。
        if set(rule["apiGroups"]) <= {"authorization.k8s.io", "authentication.k8s.io"} and all(
                name.startswith("selfsubject") for name in rule["resources"]):
            continue
        names = set(rule.get("resourceNames") or [])
        require(rule["apiGroups"] == ["apps"] and rule["resources"] == ["deployments/scale"]
                and set(rule["verbs"]) <= {"get", "patch", "update"}
                and names and names <= set(control.targets), "Unexpected controller write permission")
        if "patch" in rule["verbs"]:
            writable.update(names)
    require(writable == set(control.targets), "Missing target scale permissions")
    for resource in ("nodes", "pods", "deployments.apps", "resourcequotas",
                     "pods.metrics.k8s.io", "nodes.metrics.k8s.io"):
        args = ["auth", "can-i", "list", resource, "--as", subject, "-n", control.namespace]
        require(control.cluster.run(args).strip() == "yes", f"Missing controller read permission: {resource}")


def check(control: Control) -> Mapping[str, object]:
    require(control.b2 is not None, "Missing prepared B2 deployment")
    for obj in control.b2.objects:
        existing = control.cluster.get_optional(obj["kind"].lower(), obj["metadata"]["name"], control.control_ns)
        require(not existing or OWNER.items() <= existing["metadata"].get("labels", {}).items(),
                "Foreign B2 resource")
    hard = control.cluster.get("resourcequota", control.control_plane["controlQuotaName"], namespace=control.control_ns)["spec"]["hard"]
    require(hard == {"requests." + k: v for k, v in control.control_plane["controlRequests"].items()},
            "B2 control budget mismatch")
    check_access(control)
    control.cluster.apply(control.b2.objects, dry_run=True)
    return {"passed": True, "mode": "autoscaler", **control.b2.identity}


def start(control: Control) -> Mapping[str, object]:
    bundle = control.b2
    control.check_lease()
    control.cluster.apply(bundle.objects, dry_run=False)
    control.cluster.wait_workload("deployment", control.controller, namespace=control.control_ns, replicas=1)
    return assert_only_owner(control, "autoscaler")


def verify(control: Control, *, recorded: Mapping | None = None) -> None:
    """核对 B2 的运行状态、配置和镜像。部署时以本次准备的规格为准，独立核验时以部署记录为准。"""
    assert_only_owner(control, "autoscaler")
    controller = control.cluster.get("deployment", control.controller, namespace=control.control_ns)
    pods = control.cluster.workload_pods("deployment", control.controller, namespace=control.control_ns)
    require(len(pods) == 1 and not pods[0]["metadata"].get("deletionTimestamp")
            and pod_ready(pods[0]), "Expected one ready, non-terminating B2 Pod")
    if recorded is None:
        require(control.b2 is not None, "Missing prepared B2 deployment")
        identity = control.b2.identity
        image = control.b2.image
    else:
        require(recorded.get("mode") == "autoscaler" and recorded.get("controllerImageDigest")
                and recorded.get("controllerConfigSha256"), "Missing deployed B2 identity")
        identity = recorded
        containers = controller["spec"]["template"]["spec"]["containers"]
        require(len(containers) == 1 and containers[0]["name"] == "autoscaler", "Unexpected B2 container")
        image = {"name": "autoscaler", "localRef": containers[0]["image"],
                 "configDigest": identity["controllerImageDigest"]}
    config = control.cluster.get("configmap", control.controller + "-config", namespace=control.control_ns)
    require(all(OWNER.items() <= obj["metadata"].get("labels", {}).items() for obj in (controller, config)),
            "Foreign B2 resource")
    data = config.get("data") or {}
    require(set(data) == {"config.json"} and isinstance(data["config.json"], str)
            and sha256_bytes(data["config.json"].encode("utf-8")) == identity["controllerConfigSha256"],
            "B2 ConfigMap drift")
    images.verify_running_images(control.tools, [image], [controller], pods)
    state = snapshot(control, controller, pods)
    control.save("controller-runtime", state)
    require(state["healthy"] and state["desired"] == state["actual"] == state["ready"] == 1 and state["lastSuccessAt"]
            and state["configSha256"] == identity["controllerConfigSha256"],
            "Controller unhealthy or loaded config differs from deployment")


def stop(control: Control) -> Mapping[str, object]:
    control.check_lease()
    controller = control.cluster.get_optional("deployment", control.controller, control.control_ns)
    if controller:
        require(OWNER.items() <= controller["metadata"].get("labels", {}).items(), "Foreign B2 Deployment")
        control.check_lease()
        control.cluster.scale("deployment", control.controller, 0, namespace=control.control_ns)
        control.cluster.wait_workload("deployment", control.controller, namespace=control.control_ns, replicas=0)
    require(not control.cluster.workload_pods("deployment", control.controller, namespace=control.control_ns),
            "B2 shutdown not confirmed")
    return {"mode": "fixed", "controllerStopped": bool(controller)}


def snapshot(control: Control, controller: dict | None, pods: list) -> dict:
    return controller_snapshot(control.cluster, control.control_ns, controller, pods)


def status(control: Control) -> Mapping[str, object]:
    controller = control.cluster.get_optional("deployment", control.controller, control.control_ns)
    pods = control.cluster.workload_pods("deployment", control.controller, namespace=control.control_ns) if controller else []
    return {"mode": "autoscaler", "controller": snapshot(control, controller, pods)}
