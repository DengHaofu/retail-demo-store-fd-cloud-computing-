"""B2 deployment. Stage one immutable set of inputs before transferring control."""
from __future__ import annotations

import json
from collections.abc import Mapping

from lib.config import canonical_json, params_sha256, require_keys, sha256_bytes

from cli.services import OWNER, images, require
from cli.services.state import controller_snapshot
from . import Bundle, Control, assert_only_owner


def _config(control: Control) -> Mapping[str, object]:
    config = control.control_plane.get("controller")
    require(isinstance(config, Mapping) and config.get("manifest"),
            "B2 dependency unavailable: T03 controller has not been delivered")
    return config


def runtime_config(control: Control, params: Mapping) -> str:
    require_keys(params, ("reservationReplicas", "intervalSeconds", "httpPort", "metricsPort",
                          "requestTimeoutSeconds", "dryRun", "policy"), where="autoscaler")
    require("namespace" not in params and params["dryRun"] is False, "B2 requires derived namespace and live mode")
    require(type(params["reservationReplicas"]) is int and params["reservationReplicas"] == 0,
            "B2 must replace the reservation")
    for key in ("intervalSeconds", "requestTimeoutSeconds", "httpPort", "metricsPort"):
        require(type(params[key]) is int and params[key] > 0, f"Invalid B2 {key}")
    require(max(params["httpPort"], params["metricsPort"]) <= 65535, "Invalid B2 port")
    policy = params["policy"]
    require(isinstance(policy, dict), "Invalid policy")
    require_keys(policy, ("tolerance", "staleSeconds", "scaleUp", "scaleDown", "services"), where="policy")
    services = policy["services"]
    require(isinstance(services, list) and all(isinstance(row, dict) for row in services)
            and len(services) == len(control.targets)
            and {row.get("name") for row in services} == set(control.targets), "B2 targets mismatch or duplicate")
    bounds = control.params("hpa")
    for row in services:
        for key in ("minReplicas", "maxReplicas"):
            require(type(row.get(key)) is int and row[key] == bounds[key], f"B2/HPA {key} mismatch")
    runtime = dict(params, namespace=control.namespace)
    runtime.pop("reservationReplicas")
    return canonical_json(runtime)


def prepare(control: Control, image: dict) -> Bundle:
    config = _config(control)
    require(config.get("shutdownContract") == "SIGTERM-quiesce-before-exit", "Invalid B2 shutdown contract")
    params = control.params("autoscaler")
    text = runtime_config(control, params)
    digest = sha256_bytes(text.encode("utf-8"))
    objects = control.cluster.render_manifest(control.tools.resolve(config["manifest"]))
    require(len(objects) == 1 and objects[0]["kind"] == "Deployment", "Expected one B2 Deployment")
    obj = objects[0]
    obj.pop("status", None)
    obj["metadata"].update(name=control.controller, namespace=control.control_ns)
    obj["metadata"].setdefault("labels", {}).update(OWNER)
    spec = obj["spec"]
    template = spec["template"]
    pod = template["spec"]
    require(spec.get("replicas") == 1 and spec["strategy"]["type"] == "Recreate"
            and len(pod["containers"]) == 1 and not pod.get("initContainers")
            and pod.get("terminationGracePeriodSeconds") == 60 and pod.get("automountServiceAccountToken"),
            "B2 requires a single Recreate process with ServiceAccount and 60s grace")
    pod["serviceAccountName"] = control.controller
    container = pod["containers"][0]
    require(container.get("name") == "autoscaler" and all(
        container.get(probe, {}).get("httpGet", {}).get("path") == path
        and container[probe]["httpGet"]["port"] == "http"
        for probe, path in (("livenessProbe", "/healthz"), ("readinessProbe", "/readyz"))),
        "Invalid B2 container or probes")
    require(container["command"] == ["python", "-B", "-m", "autoscaler.main"]
            and container["args"] == ["start", "--config", "/etc/autoscaler/config.json"]
            and container["imagePullPolicy"] == "Never"
            and container["volumeMounts"] == [{"name": "config", "mountPath": "/etc/autoscaler", "readOnly": True}],
            "Invalid B2 entrypoint, image policy or config mount")
    budget = control.control_plane["controlRequests"]
    container["resources"] = {"requests": budget, "limits": {"memory": budget["memory"]}}
    container["ports"] = [{"name": "http", "containerPort": params["httpPort"]}]
    name = control.controller + "-config"
    pod["volumes"][0]["configMap"]["name"] = name
    cm = {"apiVersion": "v1", "kind": "ConfigMap",
          "metadata": {"name": name, "namespace": control.control_ns, "labels": OWNER},
          "data": {"config.json": text}}
    container["image"] = image["localRef"]
    # Validate with the actual C parser from the built image, without cluster access.
    validator = ("from pathlib import Path\n"
                 "from autoscaler import main\n"
                 "if not hasattr(main, 'load_config'): raise SystemExit('B2 requires T03 controller sources')\n"
                 "main.load_config(Path('/dev/stdin'))")
    control.tools.docker_run("run", "--rm", "--network", "none", "-i", image["localRef"], "python", "-B", "-c",
                   validator, stdin=text)
    template["metadata"].setdefault("annotations", {}).update({
        "course.retail/config-sha256": digest, "course.retail/image-digest": image["configDigest"]})
    return Bundle([cm, obj], image, {"controllerConfigSha256": digest,
                                     "controllerImageDigest": image["configDigest"],
                                     "paramsSha256": params_sha256(params)})


def check_access(control: Control) -> None:
    """Inspect effective grants, including other bindings to the controller account."""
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
        # Kubernetes grants all authenticated accounts access to self-reviews.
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
    return verify(control)


def verify(control: Control) -> dict:
    owner = assert_only_owner(control, "autoscaler")
    controller = control.cluster.get("deployment", control.controller, namespace=control.control_ns)
    pods = control.cluster.workload_pods("deployment", control.controller, namespace=control.control_ns)
    require(len(pods) == 1 and not pods[0]["metadata"].get("deletionTimestamp"), "B2 Pod is terminating")
    config = control.cluster.get("configmap", control.b2.objects[0]["metadata"]["name"], namespace=control.control_ns)
    require(config["data"] == control.b2.objects[0]["data"], "B2 ConfigMap drift")
    images.verify_running_images(control.tools, [control.b2.image], [controller], pods)
    state = snapshot(control, controller, pods)
    control.save("controller-runtime", state)
    require(state["healthy"] and state["ready"] == 1 and state["lastSuccessAt"]
            and state["configSha256"] == control.b2.identity["controllerConfigSha256"],
            "Controller unhealthy or loaded config differs from deployment")
    return {**owner, **control.b2.identity}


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
