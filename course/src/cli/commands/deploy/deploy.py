"""声明式部署入口：首次安装、已有环境恢复或切换模式。"""
from __future__ import annotations

import time
from collections.abc import Mapping, Sequence

from lib.config import load
from lib.kubernetes import effective_requests, quantity

from . import OWNER, DeploymentError, DeployContext, command_run, manifest_sha256, mode_name, require
from . import images, manifest, probes, status
from .modes import (assert_only_owner, live_mode, metrics_available,
                    moderegistry, reservation_replicas, set_reservation, stop_controllers)


def render(env: DeployContext) -> list[Mapping]:
    """渲染商城清单并注入镜像、目标副本与配置摘要。"""
    return manifest.render(env)


def preflight(env: DeployContext, items: Sequence[Mapping], *, switching: bool = False) -> dict:
    """部署前核对节点、归属、无 HPA、配额与单节点可放置性。"""
    nodes = env.validate_cluster()
    if env.cluster.get_optional("namespace", env.namespace):
        env.ensure_namespace(env.namespace)
        if not switching:
            require(not env.cluster.get("hpa", namespace=env.namespace)["items"],
                    "Active HPA: stop via the mode owner first")
    remaining = {}
    for node in nodes:
        if "node-role.kubernetes.io/control-plane" in node["metadata"].get("labels", {}):
            continue
        remaining[node["metadata"]["name"]] = [quantity(node["status"]["allocatable"][key]) for key in ("cpu", "memory")]
    for pod in env.cluster.get("pods", all_namespaces=True)["items"]:
        if pod["metadata"]["namespace"] == env.namespace or pod["status"]["phase"] in ("Succeeded", "Failed"):
            continue
        node_name = pod["spec"].get("nodeName")
        if node_name in remaining:
            requests = effective_requests(pod)
            for index, key in enumerate(("cpu", "memory")):
                remaining[node_name][index] -= requests[key]
    requested = []
    for item in items:
        if item["kind"] in ("Deployment", "StatefulSet"):
            containers = item["spec"]["template"]["spec"]["containers"]
            totals = [sum(quantity(container["resources"]["requests"][key]) for container in containers)
                      for key in ("cpu", "memory")]
            requested.append((item["metadata"]["name"], totals))
    total = [sum(value[index] for _, value in requested) for index in (0, 1)]
    quota = next(item for item in items if item["kind"] == "ResourceQuota")["spec"]["hard"]
    require(total[0] <= quantity(quota["requests.cpu"]) <= sum(value[0] for value in remaining.values()),
            "Shared CPU budget cannot fit")
    require(total[1] <= quantity(quota["requests.memory"]) <= sum(value[1] for value in remaining.values()),
            "Shared memory budget cannot fit")
    placement = {}
    for name, request in sorted(requested, key=lambda row: row[1][1], reverse=True):
        fits = [node for node, free in remaining.items() if all(free[index] >= request[index] for index in (0, 1))]
        require(fits, f"No worker can fit {name}")
        node = max(fits, key=lambda candidate: remaining[candidate][1])
        placement[name] = node
        remaining[node] = [remaining[node][index] - request[index] for index in (0, 1)]
    return env.save("preflight", {
        "passed": True,
        "baselineCpuMilli": int(total[0] * 1000),
        "baselineMemoryMi": int(total[1] / 1024**2),
        "quota": quota,
        "illustrativePlacement": placement,
        "note": "Placement is a feasibility check, not a scheduler reservation; "
                "existing PVC node affinity is checked by actual rollout.",
    })  # type: ignore[return-value]


def setup_lab(env: DeployContext) -> dict:
    """确保 Metrics Server、控制预留、控制配额与 T03 所需的 SA/RBAC 存在。"""
    local = images.prepare_metrics(env)["localRef"]
    metric = env.metrics_config
    path = env.resolve(metric["manifest"])
    control_plane = [node["name"] for node in env.cluster_config["nodes"] if node["role"] == "control-plane"]
    objects = env.cluster.render_manifest(path)
    for obj in objects:
        existing = env.cluster.get_optional(obj["kind"].lower(), obj["metadata"]["name"], obj["metadata"].get("namespace"))
        if existing:
            require(existing["metadata"].get("labels", {}).get("course.retail/managed-by") == "environment",
                    "Existing metrics component not owned by T01")
        if obj["kind"] == "Deployment":
            pod = obj["spec"]["template"]["spec"]
            pod["nodeSelector"] = {"kubernetes.io/hostname": control_plane[0]}
            pod["tolerations"] = [{"key": "node-role.kubernetes.io/control-plane",
                                   "operator": "Exists", "effect": "NoSchedule"}]
            container = pod["containers"][0]
            container["image"], container["imagePullPolicy"] = local, "Never"
            container["resources"]["requests"] = metric["requests"]
            container["args"] = [arg for arg in container["args"] if not arg.startswith("--metric-resolution=")]
            container["args"] += [f"--metric-resolution={metric['resolutionSeconds']}s"]
            if metric["insecureKubeletTls"]:
                container["args"].append("--kubelet-insecure-tls")
        obj["metadata"].setdefault("labels", {}).update(OWNER)
    env.save("metrics-rendered", {"apiVersion": "v1", "kind": "List", "items": objects})
    env.cluster.apply(objects, dry_run=False)
    env.cluster.wait_workload("deployment", "metrics-server", namespace="kube-system")

    reserve = env.control_plane["controlRequests"]
    control_quota = str(env.control_plane["controlQuotaName"])
    name = env.reservation
    labels = {**OWNER, "app.kubernetes.io/name": name}
    current = env.cluster.get_optional("deployment", name, env.control_ns)
    controller = env.cluster.get_optional("deployment", env.controller, env.control_ns)
    active = controller and (controller["spec"].get("replicas") or
                             env.cluster.workload_pods("deployment", env.controller, namespace=env.control_ns))
    reservation = 0 if active else 1
    if current:
        require(OWNER.items() <= current["metadata"].get("labels", {}).items(), "Foreign control reservation")
        require(current["spec"]["template"]["spec"]["containers"][0]["resources"]["requests"] == reserve,
                "Control reservation budget mismatch")
    quota = env.cluster.get_optional("resourcequota", control_quota, env.control_ns)
    if quota:
        require(OWNER.items() <= quota["metadata"].get("labels", {}).items()
                and quota["spec"]["hard"] == {"requests." + k: v for k, v in reserve.items()},
                "Unexpected control quota")
    control_objects = [
        {"apiVersion": "v1", "kind": "ResourceQuota",
         "metadata": {"name": control_quota, "namespace": env.control_ns, "labels": OWNER},
         "spec": {"hard": {"requests.cpu": reserve["cpu"], "requests.memory": reserve["memory"]}}},
        {"apiVersion": "apps/v1", "kind": "Deployment",
         "metadata": {"name": name, "namespace": env.control_ns, "labels": labels},
         "spec": {"replicas": reservation, "strategy": {"type": "Recreate"},
                  "selector": {"matchLabels": {"app.kubernetes.io/name": name}},
                  "template": {"metadata": {"labels": labels}, "spec": {
                      "automountServiceAccountToken": False,
                      "affinity": {"nodeAffinity": {"requiredDuringSchedulingIgnoredDuringExecution": {
                          "nodeSelectorTerms": [{"matchExpressions": [
                              {"key": "node-role.kubernetes.io/control-plane", "operator": "DoesNotExist"}]}]}}},
                      "containers": [{"name": "reserve", "image": env.cluster_config["images"]["helper"],
                                      "imagePullPolicy": "Never", "command": ["sleep", "2147483647"],
                                      "resources": {"requests": reserve, "limits": {"memory": reserve["memory"]}}}]}}}},
    ]
    # Bootstrap missing objects only. Never resize the reservation before handoff.
    missing = [obj for obj, existing in zip(control_objects, (quota, current)) if not existing]
    if missing:
        env.cluster.apply(missing, dry_run=False)
    if not current:
        env.cluster.wait_workload("deployment", name, namespace=env.control_ns, replicas=reservation)
    setup_b2_contract(env)
    env.cluster.wait_for("Metrics API ready", lambda: metrics_available(env), timeout=150)
    return env.save("lab", {"reservation": name, "requests": reserve, "metrics": {"localRef": local}})  # type: ignore[return-value]


def setup_b2_contract(env: DeployContext) -> dict:
    subject = {"kind": "ServiceAccount", "name": env.controller, "namespace": env.control_ns}
    targets = env.targets
    objects = [
        {"apiVersion": "v1", "kind": "ServiceAccount",
         "metadata": {"name": env.controller, "namespace": env.control_ns, "labels": OWNER}},
        {"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "ClusterRole",
         "metadata": {"name": "retail-capacity-observer", "labels": OWNER},
         "rules": [
             {"apiGroups": [""], "resources": ["nodes", "pods"], "verbs": ["get", "list", "watch"]},
             {"apiGroups": ["apps"], "resources": ["deployments", "replicasets", "statefulsets"], "verbs": ["get", "list", "watch"]},
             {"apiGroups": ["metrics.k8s.io"], "resources": ["pods", "nodes"], "verbs": ["get", "list"]},
         ]},
        {"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "ClusterRoleBinding",
         "metadata": {"name": "retail-capacity-observer", "labels": OWNER},
         "subjects": [subject],
         "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "ClusterRole", "name": "retail-capacity-observer"}},
        {"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "Role",
         "metadata": {"name": "retail-capacity-writer", "namespace": env.namespace, "labels": OWNER},
         "rules": [
             {"apiGroups": ["apps"], "resources": ["deployments/scale"], "resourceNames": targets,
              "verbs": ["get", "patch", "update"]},
             {"apiGroups": [""], "resources": ["events", "resourcequotas"], "verbs": ["get", "list", "watch"]},
         ]},
        {"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "RoleBinding",
         "metadata": {"name": "retail-capacity-writer", "namespace": env.namespace, "labels": OWNER},
         "subjects": [subject],
         "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "Role", "name": "retail-capacity-writer"}},
    ]
    for obj in objects:
        existing = env.cluster.get_optional(obj["kind"].lower(), obj["metadata"]["name"], obj["metadata"].get("namespace"))
        require(not existing or existing["metadata"].get("labels", {}).get("course.retail/managed-by") == "environment",
               "Foreign controller RBAC object")
    env.cluster.apply(objects, dry_run=False)
    return env.save("b2-contract", {
        "namespace": env.control_ns, "deployment": env.controller, "serviceAccount": env.controller,
        "businessNamespace": env.namespace, "targets": targets,
        "requests": env.control_plane["controlRequests"], "strategy": "Recreate", "replicas": 1,
        "entrypoint": ["python", "-B", "-m", "autoscaler.main", "start", "--config", "<container-config-path>"],
        "shutdownContract": "SIGTERM-quiesce-before-exit",
        "status": "RBAC applied",
    })  # type: ignore[return-value]


def install_baseline(env: DeployContext, items: Sequence[Mapping]) -> dict:
    """先后端后业务地应用清单；DynamoDB 表只在缺失时创建。"""
    business = [item for item in items if item["kind"] == "Deployment"
                and item["metadata"]["name"] in env.business_services]
    infrastructure = [item for item in items if item not in business]
    env.log("Applying backends before business services")
    env.cluster.apply(infrastructure, dry_run=True)
    env.cluster.apply(infrastructure, dry_run=False)
    for volume in env.restore_volumes:
        env.cluster.wait_workload(volume["kind"], volume["workload"], namespace=env.namespace)
    probes.ensure_dynamodb_table(env)
    env.cluster.apply(business, dry_run=True)
    env.cluster.apply(business, dry_run=False)
    for name in env.business_services:
        env.cluster.wait_workload("deployment", name, namespace=env.namespace)
    return verify(env)


class RolloutPending(DeploymentError):
    """A snapshot taken while the controller is changing replica counts."""


def verify(env: DeployContext) -> dict:
    deadline = time.monotonic() + env.cluster.operation_timeout_seconds
    while True:
        try:
            return _verify_once(env)
        except RolloutPending:
            if live_mode(env) not in ("autoscaler", "hpa") or time.monotonic() >= deadline:
                raise
            env.check_lease()
            time.sleep(2)


def _verify_once(env: DeployContext) -> dict:
    catalog = env.catalog()
    pods = env.cluster.get("pods", namespace=env.namespace)["items"]
    pvc = env.cluster.get("pvc", namespace=env.namespace)["items"]
    deployments = env.cluster.get("deployment", namespace=env.namespace)["items"]
    stateful = env.cluster.get("statefulset", namespace=env.namespace)["items"]
    hpas = env.cluster.get("hpa", namespace=env.namespace)["items"]
    env.save("pods", pods)
    env.save("pvc", pvc)
    env.save("workloads", deployments + stateful)
    require(len(deployments) == catalog.deployment_count
            and len(stateful) == catalog.statefulset_count, "Unexpected workload set")
    live_names = {item["metadata"]["name"] for item in deployments + stateful}
    require(live_names == catalog.workload_names, "Live workload set differs from rendered manifest")
    require(len(pvc) == len(catalog.restore_volumes)
            and all(claim["status"]["phase"] == "Bound" for claim in pvc), "PVCs are not bound")
    active = [pod for pod in pods if not pod["metadata"].get("deletionTimestamp")
              and pod["status"]["phase"] not in ("Succeeded", "Failed")]
    ready = [pod for pod in active if any(condition["type"] == "Ready" and condition["status"] == "True"
                                          for condition in pod["status"].get("conditions", []))]
    images.verify_running_images(env, load(env.image_lock_path)["images"], deployments + stateful, ready)
    mode = live_mode(env)
    require(mode in ("fixed", "hpa", "autoscaler"), "Platform has incomplete or conflicting controller state")
    desired_total = 0
    fixed = env.params("fixed")["replicas"]
    hpa_params = env.params("hpa")
    pending = []
    for workload in deployments + stateful:
        name = workload["metadata"]["name"]
        desired = workload["spec"].get("replicas", 1)
        desired_total += desired
        if name in env.targets:
            require(name in fixed, "fixed: missing target replica count: " + name)
            if mode == "fixed":
                require(desired == int(fixed[name]), "Fixed replica allocation changed: " + name)
            else:
                require(hpa_params["minReplicas"] <= desired <= hpa_params["maxReplicas"],
                        "Target replicas outside shared bounds")
        else:
            require(desired == int(catalog.baseline_replicas[name]),
                    "Baseline replica allocation changed: " + name)
        status_obj = workload.get("status", {})
        if (status_obj.get("observedGeneration", 0) < workload["metadata"]["generation"]
                or status_obj.get("replicas", 0) != desired
                or status_obj.get("readyReplicas", 0) != desired):
            pending.append(name)
    if pending or len(ready) != len(active) or len(active) != desired_total:
        raise RolloutPending(f"Workloads have not converged: {pending}, "
                             f"ready={len(ready)}, active={len(active)}, desired={desired_total}")
    if mode == "hpa":
        import cli.commands.deploy.modes.hpa as hpa_mode
        expected_hpas = {item["metadata"]["name"]: item["spec"] for item in hpa_mode.objects(env)}
        for item in hpas:
            require(item["metadata"].get("labels", {}).get("course.retail/managed-by") == "environment",
                    "Unowned HPA")
            expected = expected_hpas.get(item["metadata"]["name"])
            require(expected is not None and all(item["spec"].get(key) == expected[key]
                                                 for key in ("scaleTargetRef", "minReplicas", "maxReplicas", "metrics", "behavior")),
                    "HPA configuration drift")
    return env.save("verify-result", {
        "passed": True, "namespace": env.namespace, "readyPods": len(active),
        "boundPVCs": len(pvc), "hpaCount": len(hpas),
        "businessServices": catalog.business_services,
        "mode": mode,
        "metricsApiInstalled": bool(env.cluster.apiservice("v1beta1.metrics.k8s.io")),
    })  # type: ignore[return-value]


def _mode_objects(env: DeployContext, mode: str) -> list[Mapping]:
    if mode == "hpa":
        import cli.commands.deploy.modes.hpa as hpa_mode
        return list(hpa_mode.objects(env))
    if mode == "autoscaler":
        return env.b2.objects
    return []


def _identity(env: DeployContext, mode: str, baseline: Sequence[Mapping]) -> tuple[dict, list]:
    items = [*baseline, *_mode_objects(env, mode)]
    version = env.version_info()
    identity = {"mode": mode, "version": version["version"], "digest": version["digest"],
                "manifestSha256": manifest_sha256(items)}
    if mode == "autoscaler":
        identity.update(env.b2.identity)
    else:
        identity["paramsSha256"] = env.params_sha256(mode)
    return identity, items


def _record_identity(env: DeployContext, mode: str, baseline: Sequence[Mapping]) -> dict:
    identity, items = _identity(env, mode, baseline)
    env.save("rendered-manifest", {"sha256": identity["manifestSha256"], "items": items})
    env.state("ready", **identity, error=None)
    return identity


def switch(env: DeployContext, target: str) -> dict:
    """停旧控制方、应用固定基线并启动目标模式；调用方必须已持有 Lease。"""
    target = mode_name(target)
    before = status.snapshot(env)
    require(before.get("mode") not in ("restoring", "restore-failed"), "Restore must complete before enabling controllers")
    env.check_lease()
    module = moderegistry()[target]
    module.check(env)
    render_items = render(env)
    reservation_replicas(env, target)
    preflight(env, render_items, switching=True)
    env.cluster.apply(render_items, dry_run=True)
    if target == "hpa":
        env.cluster.apply(_mode_objects(env, target), dry_run=True)
    env.save("mode-before", before)
    env.state("switching", requestedMode=target, error=None)
    stopped = False
    try:
        stop_controllers(env)
        stopped = True
        set_reservation(env, target)
        env.check_lease()
        install_baseline(env, render_items)
        module.start(env)
        assert_only_owner(env, target)
        verify(env)
        if target == "autoscaler":
            module.verify(env)
        _record_identity(env, target, render_items)
        after = status.snapshot(env)
        return env.save("mode-after", {"passed": True, **after})  # type: ignore[return-value]
    except Exception as error:
        # Never start a second writer after an unconfirmed shutdown.
        failure = {"requestedMode": target, "error": str(error), "previousStopped": stopped}
        if stopped:
            try:
                stop_controllers(env)
                env.state("switching", **failure)
                set_reservation(env, "fixed")
                install_baseline(env, render_items)
                moderegistry()["fixed"].start(env)
                _record_identity(env, "fixed", render_items)
                failure["recoveredMode"] = "fixed"
            except Exception as recovery:
                failure["recoveryError"] = str(recovery)
        env.save("switch-failure", failure)
        if "recoveredMode" in failure:
            env.state("ready", requestedMode="fixed", lastSwitchFailure=failure)
        else:
            env.state("switch-failed", **failure)
        raise


def run(*, mode: str = "fixed", smoke: bool = False) -> dict:
    return command_run("deploy", lambda env: _run(env, mode=mode, smoke=smoke))


def _run(env: DeployContext, *, mode: str, smoke: bool) -> dict:
    target = mode_name(mode)
    require(not smoke or target != "autoscaler", "--smoke requires fixed or hpa mode")
    with env.mutation():
        env.validate_cluster()
        saved = env.state()
        require(saved.get("phase") not in ("restoring", "restore-failed"),
                "Restore must complete before deploying")
        current = live_mode(env)
        prepared = images.prepare(env)
        items = render(env)
        reservation_replicas(env, target)
        if target == "autoscaler":
            # Avoid touching the lab if image build or policy parsing fails.
            _ = env.b2
        if current == "missing":
            env.ensure_namespace(env.namespace)
            setup_lab(env)
            if target == "autoscaler":
                moderegistry()[target].check(env)
            preflight(env, items)
            set_reservation(env, "fixed")
            install_baseline(env, items)
            moderegistry()["fixed"].start(env)
            if target != "fixed":
                switch(env, target)
        else:
            setup_lab(env)
            if target != current:
                switch(env, target)
            elif target == "fixed":
                preflight(env, items)
                set_reservation(env, "fixed")
                install_baseline(env, items)
                moderegistry()["fixed"].start(env)
            else:
                desired, _ = _identity(env, target, items)
                if any(saved.get(key) != value for key, value in desired.items()):
                    switch(env, target)
                else:
                    moderegistry()[target].check(env)
                    if target == "autoscaler":
                        moderegistry()[target].verify(env)
                    else:
                        assert_only_owner(env, target)
        verification = verify(env)
        require(live_mode(env) == target, f"Requested controller ownership not established: {live_mode(env)}")
        budget = status.budget_snapshot(env)
        shopping = None
        if smoke:
            require(live_mode(env) == target, "Shopping smoke requires a stable mode")
            shopping = probes.smoke(env)
        payload = {
            **_record_identity(env, target, items),
            "images": prepared["images"],
            "evidence": env.evidence_rel(),
            "verification": verification,
            "budget": budget,
            "smoke": shopping,
        }
        env.save("result", {"passed": True, **payload})
        return payload
