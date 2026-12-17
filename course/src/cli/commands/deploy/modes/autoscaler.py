"""B2 deployment. Stage one immutable set of inputs before transferring control."""
from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass

from lib.config import canonical_json, params_sha256, require_keys, sha256_bytes

from .. import DeployContext, OWNER, require
from .. import controller_image, images
from . import assert_only_owner


@dataclass(frozen=True)
class Bundle:
    objects: list[dict]
    image: dict
    identity: dict


def _config(env: DeployContext) -> Mapping[str, object]:
    config = env.control_plane.get("controller")
    require(isinstance(config, Mapping) and config.get("manifest"),
            "B2 dependency unavailable: T03 controller has not been delivered")
    return config


def runtime_config(env: DeployContext, params: Mapping) -> str:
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
            and len(services) == len(env.targets)
            and {row.get("name") for row in services} == set(env.targets), "B2 targets mismatch or duplicate")
    bounds = env.params("hpa")
    for row in services:
        for key in ("minReplicas", "maxReplicas"):
            require(type(row.get(key)) is int and row[key] == bounds[key], f"B2/HPA {key} mismatch")
    runtime = dict(params, namespace=env.namespace)
    runtime.pop("reservationReplicas")
    return canonical_json(runtime)


def prepare(env: DeployContext) -> Bundle:
    config = _config(env)
    require(config.get("shutdownContract") == "SIGTERM-quiesce-before-exit", "Invalid B2 shutdown contract")
    params = env.params("autoscaler")
    text = runtime_config(env, params)
    digest = sha256_bytes(text.encode("utf-8"))
    objects = env.cluster.render_manifest(env.resolve(config["manifest"]))
    require(len(objects) == 1 and objects[0]["kind"] == "Deployment", "Expected one B2 Deployment")
    obj = objects[0]
    obj.pop("status", None)
    obj["metadata"].update(name=env.controller, namespace=env.control_ns)
    obj["metadata"].setdefault("labels", {}).update(OWNER)
    spec = obj["spec"]
    template = spec["template"]
    pod = template["spec"]
    require(spec.get("replicas") == 1 and spec["strategy"]["type"] == "Recreate"
            and len(pod["containers"]) == 1 and not pod.get("initContainers")
            and pod.get("terminationGracePeriodSeconds") == 60 and pod.get("automountServiceAccountToken"),
            "B2 requires a single Recreate process with ServiceAccount and 60s grace")
    pod["serviceAccountName"] = env.controller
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
    budget = env.control_plane["controlRequests"]
    container["resources"] = {"requests": budget, "limits": {"memory": budget["memory"]}}
    container["ports"] = [{"name": "http", "containerPort": params["httpPort"]}]
    name = env.controller + "-config"
    pod["volumes"][0]["configMap"]["name"] = name
    cm = {"apiVersion": "v1", "kind": "ConfigMap",
          "metadata": {"name": name, "namespace": env.control_ns, "labels": OWNER},
          "data": {"config.json": text}}
    image = controller_image.prepare(env, dict(config))
    container["image"] = image["localRef"]
    # Validate with the actual C parser from the built image, without cluster access.
    validator = ("from pathlib import Path\n"
                 "from autoscaler import main\n"
                 "if not hasattr(main, 'load_config'): raise SystemExit('B2 requires T03 controller sources')\n"
                 "main.load_config(Path('/dev/stdin'))")
    env.docker_run("run", "--rm", "--network", "none", "-i", image["localRef"], "python", "-B", "-c",
                   validator, stdin=text)
    template["metadata"].setdefault("annotations", {}).update({
        "course.retail/config-sha256": digest, "course.retail/image-digest": image["configDigest"]})
    return Bundle([cm, obj], image, {"controllerConfigSha256": digest,
                                     "controllerImageDigest": image["configDigest"],
                                     "paramsSha256": params_sha256(params)})


def check_access(env: DeployContext) -> None:
    """Inspect effective grants, including other bindings to the controller account."""
    subject = f"system:serviceaccount:{env.control_ns}:{env.controller}"
    review = {"apiVersion": "authorization.k8s.io/v1", "kind": "SelfSubjectRulesReview",
              "spec": {"namespace": env.namespace}}
    result = env.cluster.run(["create", "--raw=/apis/authorization.k8s.io/v1/selfsubjectrulesreviews",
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
                and names and names <= set(env.targets), "Unexpected controller write permission")
        if "patch" in rule["verbs"]:
            writable.update(names)
    require(writable == set(env.targets), "Missing target scale permissions")
    for resource in ("nodes", "pods", "deployments.apps", "resourcequotas",
                     "pods.metrics.k8s.io", "nodes.metrics.k8s.io"):
        args = ["auth", "can-i", "list", resource, "--as", subject, "-n", env.namespace]
        require(env.cluster.run(args).strip() == "yes", f"Missing controller read permission: {resource}")


def check(env: DeployContext) -> Mapping[str, object]:
    for obj in env.b2.objects:
        existing = env.cluster.get_optional(obj["kind"].lower(), obj["metadata"]["name"], env.control_ns)
        require(not existing or OWNER.items() <= existing["metadata"].get("labels", {}).items(),
                "Foreign B2 resource")
    hard = env.cluster.get("resourcequota", env.control_plane["controlQuotaName"], namespace=env.control_ns)["spec"]["hard"]
    require(hard == {"requests." + k: v for k, v in env.control_plane["controlRequests"].items()},
            "B2 control budget mismatch")
    check_access(env)
    env.cluster.apply(env.b2.objects, dry_run=True)
    return {"passed": True, "mode": "autoscaler", **env.b2.identity}


def start(env: DeployContext) -> Mapping[str, object]:
    bundle = env.b2
    env.check_lease()
    env.cluster.apply(bundle.objects, dry_run=False)
    env.cluster.wait_workload("deployment", env.controller, namespace=env.control_ns, replicas=1)
    return verify(env)


def verify(env: DeployContext) -> dict:
    owner = assert_only_owner(env, "autoscaler")
    controller = env.cluster.get("deployment", env.controller, namespace=env.control_ns)
    pods = env.cluster.workload_pods("deployment", env.controller, namespace=env.control_ns)
    require(len(pods) == 1 and not pods[0]["metadata"].get("deletionTimestamp"), "B2 Pod is terminating")
    config = env.cluster.get("configmap", env.b2.objects[0]["metadata"]["name"], namespace=env.control_ns)
    require(config["data"] == env.b2.objects[0]["data"], "B2 ConfigMap drift")
    images.verify_running_images(env, [env.b2.image], [controller], pods)
    state = snapshot(env, controller, pods)
    env.save("controller-runtime", state)
    require(state["healthy"] and state["ready"] == 1 and state["lastSuccessAt"]
            and state["configSha256"] == env.b2.identity["controllerConfigSha256"],
            "Controller unhealthy or loaded config differs from deployment")
    return {**owner, **env.b2.identity}


def stop(env: DeployContext) -> Mapping[str, object]:
    env.check_lease()
    controller = env.cluster.get_optional("deployment", env.controller, env.control_ns)
    if controller:
        require(OWNER.items() <= controller["metadata"].get("labels", {}).items(), "Foreign B2 Deployment")
        env.cluster.scale("deployment", env.controller, 0, namespace=env.control_ns)
        env.cluster.wait_workload("deployment", env.controller, namespace=env.control_ns, replicas=0)
    require(not env.cluster.workload_pods("deployment", env.controller, namespace=env.control_ns),
            "B2 shutdown not confirmed")
    return {"mode": "fixed", "controllerStopped": bool(controller)}


def snapshot(env: DeployContext, controller: dict | None, pods: list) -> dict:
    spec = controller["spec"] if controller else {}
    observed = controller.get("status", {}) if controller else {}
    state = {"desired": spec.get("replicas", 0), "actual": observed.get("replicas", 0),
             "ready": observed.get("readyReplicas", 0), "pods": [p["metadata"]["uid"] for p in pods],
             "healthy": None, "configSha256": None, "lastSuccessAt": None, "lastExecution": None}
    if not pods and not state["desired"]:
        return state
    state["healthy"] = False
    if len(pods) != 1:
        return {**state, "error": "Expected one controller Pod"}
    pod = pods[0]
    try:
        container = pod["spec"]["containers"][0]
        state.update(image=container["image"], imageID=pod["status"]["containerStatuses"][0]["imageID"])
        port = container["ports"][0]["containerPort"]
        path = f"/api/v1/namespaces/{env.control_ns}/pods/{pod['metadata']['name']}:{port}/proxy/"
        info = env.cluster.get_raw(path + "status")
        cycle = info.get("lastCycle") or {}
        execution = cycle.get("execution") or {}
        state.update(configSha256=info["configSha256"], lastSuccessAt=info["lastSuccessAt"],
                     lastCycle=cycle, lastExecution=execution)
        state["healthy"] = (env.cluster.get_raw(path + "healthz")["ok"]
                            and env.cluster.get_raw(path + "readyz")["ok"]
                            and cycle.get("ok") is True
                            and not any(result.get("status") == "failed" for result in execution.values()))
    except Exception as error:
        state["error"] = str(error)
    return state


def status(env: DeployContext) -> Mapping[str, object]:
    controller = env.cluster.get_optional("deployment", env.controller, env.control_ns)
    pods = env.cluster.workload_pods("deployment", env.controller, namespace=env.control_ns) if controller else []
    return {"mode": "autoscaler", "controller": snapshot(env, controller, pods)}
