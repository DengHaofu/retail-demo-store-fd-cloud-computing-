"""准备 Metrics Server、控制配额和访问授权，已有预留只校验不调整。"""
from cli.services import OWNER, images, require

from .modes import Control, metrics_available


def setup_lab(control: Control) -> dict:
    """确保 Metrics Server、控制预留、控制配额与 T03 所需的 SA/RBAC 存在。"""
    local = images.prepare_metrics(control.tools)["localRef"]
    metric = control.tools.metrics_config
    path = control.tools.resolve(metric["manifest"])
    control_plane = [node["name"] for node in control.tools.cluster_config["nodes"] if node["role"] == "control-plane"]
    objects = control.cluster.render_manifest(path)
    for obj in objects:
        existing = control.cluster.get_optional(obj["kind"].lower(), obj["metadata"]["name"], obj["metadata"].get("namespace"))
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
    control.save("metrics-rendered", {"apiVersion": "v1", "kind": "List", "items": objects})
    control.check_lease()
    control.cluster.apply(objects, dry_run=False)
    control.cluster.wait_workload("deployment", "metrics-server", namespace="kube-system")

    reserve = control.control_plane["controlRequests"]
    control_quota = str(control.control_plane["controlQuotaName"])
    name = control.reservation
    labels = {**OWNER, "app.kubernetes.io/name": name}
    current = control.cluster.get_optional("deployment", name, control.control_ns)
    controller = control.cluster.get_optional("deployment", control.controller, control.control_ns)
    active = controller and (controller["spec"].get("replicas") or
                             control.cluster.workload_pods("deployment", control.controller, namespace=control.control_ns))
    reservation = 0 if active else 1
    if current:
        require(OWNER.items() <= current["metadata"].get("labels", {}).items(), "Foreign control reservation")
        require(current["spec"]["template"]["spec"]["containers"][0]["resources"]["requests"] == reserve,
                "Control reservation budget mismatch")
    quota = control.cluster.get_optional("resourcequota", control_quota, control.control_ns)
    if quota:
        require(OWNER.items() <= quota["metadata"].get("labels", {}).items()
                and quota["spec"]["hard"] == {"requests." + k: v for k, v in reserve.items()},
                "Unexpected control quota")
    control_objects = [
        {"apiVersion": "v1", "kind": "ResourceQuota",
         "metadata": {"name": control_quota, "namespace": control.control_ns, "labels": OWNER},
         "spec": {"hard": {"requests.cpu": reserve["cpu"], "requests.memory": reserve["memory"]}}},
        {"apiVersion": "apps/v1", "kind": "Deployment",
         "metadata": {"name": name, "namespace": control.control_ns, "labels": labels},
         "spec": {"replicas": reservation, "strategy": {"type": "Recreate"},
                  "selector": {"matchLabels": {"app.kubernetes.io/name": name}},
                  "template": {"metadata": {"labels": labels}, "spec": {
                      "automountServiceAccountToken": False,
                      "affinity": {"nodeAffinity": {"requiredDuringSchedulingIgnoredDuringExecution": {
                          "nodeSelectorTerms": [{"matchExpressions": [
                              {"key": "node-role.kubernetes.io/control-plane", "operator": "DoesNotExist"}]}]}}},
                      "containers": [{"name": "reserve", "image": control.tools.cluster_config["images"]["helper"],
                                      "imagePullPolicy": "Never", "command": ["sleep", "2147483647"],
                                      "resources": {"requests": reserve, "limits": {"memory": reserve["memory"]}}}]}}}},
    ]
    # Bootstrap missing objects only. Never resize the reservation before handoff.
    missing = [obj for obj, existing in zip(control_objects, (quota, current)) if not existing]
    if missing:
        control.check_lease()
        control.cluster.apply(missing, dry_run=False)
    if not current:
        control.cluster.wait_workload("deployment", name, namespace=control.control_ns, replicas=reservation)
    setup_b2_contract(control)
    control.cluster.wait_for("Metrics API ready", lambda: metrics_available(control), timeout=150)
    result = {"reservation": name, "requests": reserve, "metrics": {"localRef": local}}
    control.save("lab", result)
    return result


def setup_b2_contract(control: Control) -> dict:
    subject = {"kind": "ServiceAccount", "name": control.controller, "namespace": control.control_ns}
    targets = control.targets
    objects = [
        {"apiVersion": "v1", "kind": "ServiceAccount",
         "metadata": {"name": control.controller, "namespace": control.control_ns, "labels": OWNER}},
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
         "metadata": {"name": "retail-capacity-writer", "namespace": control.namespace, "labels": OWNER},
         "rules": [
             {"apiGroups": ["apps"], "resources": ["deployments/scale"], "resourceNames": targets,
              "verbs": ["get", "patch", "update"]},
             {"apiGroups": [""], "resources": ["events", "resourcequotas"], "verbs": ["get", "list", "watch"]},
         ]},
        {"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "RoleBinding",
         "metadata": {"name": "retail-capacity-writer", "namespace": control.namespace, "labels": OWNER},
         "subjects": [subject],
         "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "Role", "name": "retail-capacity-writer"}},
    ]
    for obj in objects:
        existing = control.cluster.get_optional(obj["kind"].lower(), obj["metadata"]["name"], obj["metadata"].get("namespace"))
        require(not existing or existing["metadata"].get("labels", {}).get("course.retail/managed-by") == "environment",
               "Foreign controller RBAC object")
    control.check_lease()
    control.cluster.apply(objects, dry_run=False)
    result = {
        "namespace": control.control_ns, "deployment": control.controller, "serviceAccount": control.controller,
        "businessNamespace": control.namespace, "targets": targets,
        "requests": control.control_plane["controlRequests"], "strategy": "Recreate", "replicas": 1,
        "entrypoint": ["python", "-B", "-m", "autoscaler.main", "start", "--config", "<container-config-path>"],
        "shutdownContract": "SIGTERM-quiesce-before-exit",
        "status": "RBAC applied",
    }
    control.save("b2-contract", result)
    return result
