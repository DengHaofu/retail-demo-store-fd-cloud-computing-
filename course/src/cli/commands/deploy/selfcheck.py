"""T01 平台验收：预算、归属、共享状态、持久性、HPA、重启与恢复。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from copy import copy
from decimal import ROUND_CEILING
from pathlib import Path
from uuid import uuid4

from lib.kubernetes import quantity

from . import COURSE_ROOT, SRC_ROOT, DeploymentError, DeployContext, require, utc
from . import deploy, probes, restore as restore_module, scale, status
from .modes import live_mode, metrics_available

CHECKS = ("budget", "ownership", "shared", "persistence", "hpa-catalog",
          "hpa-carts", "restart", "restore")
DEFAULT_CHECKS = CHECKS
OPTIONAL_CHECKS = ("restart-desktop", "autoscaler")


def _data_empty(env: DeployContext) -> bool:
    return probes.data_counts(env) == {"orders": 0, "cartItems": 0, "checkoutKeys": 0}


def check_budget(env: DeployContext) -> dict:
    report = status.budget_snapshot(env)
    namespace = env.namespace
    quota_name = "quota-reject-" + uuid4().hex[:8]
    pod = {
        "apiVersion": "v1", "kind": "Pod",
        "metadata": {"name": quota_name, "namespace": namespace,
                     "labels": {"course.retail/managed-by": "environment"}},
        "spec": {"restartPolicy": "Never", "automountServiceAccountToken": False,
                 "containers": [{"name": "probe", "image": env.cluster_config["images"]["helper"],
                                 "imagePullPolicy": "Never", "command": ["sleep", "60"],
                                 "resources": {"requests": {"cpu": "4000m", "memory": "16Mi"}}}]},
    }
    try:
        env.cluster.create(pod)
    except Exception as error:
        require("exceeded quota" in str(error).lower(), "Expected a quota admission rejection")
        rejection = str(error)
    else:
        env.cluster.delete("pod", quota_name, namespace=namespace)
        raise AssertionError("Quota probe was admitted unexpectedly")
    require(env.cluster.get_optional("pod", quota_name, namespace) is None, "Rejected Pod must not exist")
    from lib.kubernetes import read_resources
    data = read_resources(kubeconfig=env.kubeconfig_path, context=env.context,
                          namespace=namespace, deployments=env.business_services, timeout_seconds=30)
    workers = {node["name"] for node in env.cluster_config["nodes"] if node["role"] == "worker"}
    maximum = max(quantity(node["freeCpuMilli"]) for node in data["nodeResources"] if node["name"] in workers)
    request = int(maximum.to_integral_value(rounding=ROUND_CEILING)) + 1
    quota_name = str(env.catalog().quota["metadata"]["name"])
    quota = env.cluster.get("resourcequota", quota_name, namespace=namespace)["status"]
    free = quantity(quota["hard"]["requests.cpu"]) - quantity(quota["used"].get("requests.cpu", "0"))
    require(request / 1000 < free, "No safe aggregate-budget/per-node fragmentation probe available")
    name = "pending-probe-" + uuid4().hex[:8]
    pod["metadata"]["name"] = name
    pod["spec"]["containers"][0]["resources"]["requests"]["cpu"] = str(request) + "m"
    pod["spec"]["affinity"] = {"nodeAffinity": {"requiredDuringSchedulingIgnoredDuringExecution": {
        "nodeSelectorTerms": [{"matchExpressions": [{"key": "node-role.kubernetes.io/control-plane",
                                                      "operator": "DoesNotExist"}]}]}}}
    try:
        env.cluster.apply([pod], dry_run=False)

        def pending():
            obj = env.cluster.get("pod", name, namespace=namespace)
            conditions = obj["status"].get("conditions", [])
            if obj["status"]["phase"] == "Pending" and any(
                    condition.get("reason") == "Unschedulable" and "Insufficient" in condition.get("message", "")
                    for condition in conditions):
                return obj
            return False

        pending_pod = env.cluster.wait_for("Resource-limited Pending probe", pending, timeout=45)
        env.save("budget-pending", pending_pod)
    finally:
        env.cluster.delete("pod", name, namespace=namespace, wait=True)
    return {"passed": True, "budget": report, "quotaRejection": rejection,
            "pendingPodUid": pending_pod["metadata"]["uid"], "pendingCpuRequestMilli": request}


def check_ownership(env: DeployContext) -> dict:
    deploy.switch(env, "fixed")
    deploy.switch(env, "fixed")
    deploy.switch(env, "hpa")
    deploy.switch(env, "hpa")
    before = env.cluster.get("hpa", namespace=env.namespace)["items"]
    # Inject a missing controller pointer only in this copy. The default suite
    # must exercise rejection without depending on the presence of T03 or Docker builds.
    unavailable = copy(env)
    unavailable._control_plane = {**env.control_plane, "controller": None}
    unavailable.__dict__.pop("b2", None)
    try:
        deploy.switch(unavailable, "autoscaler")
    except DeploymentError as error:
        require("not been delivered" in str(error), "Unexpected B2 failure")
        missing = str(error)
    else:
        raise AssertionError("Undelivered B2 must not start")
    after = env.cluster.get("hpa", namespace=env.namespace)["items"]
    require({item["metadata"]["uid"] for item in before} == {item["metadata"]["uid"] for item in after},
            "Failed B2 request altered HPA ownership")
    command = [sys.executable, "-B", "-m", "cli", "deploy", "fixed"]
    competing = subprocess.run(
        command, cwd=SRC_ROOT, capture_output=True, text=True, encoding="utf-8",
        env={**os.environ, "PYTHONIOENCODING": "utf-8"}, timeout=90,
    )
    require(competing.returncode != 0 and "Lease" in competing.stdout,
            "Concurrent operation was not rejected")
    env.save("competing-operation", {"exitCode": competing.returncode,
                                     "stdout": competing.stdout, "stderr": competing.stderr})
    require(live_mode(env) == "hpa", "Rejected concurrent operation changed controller ownership")
    deploy.switch(env, "fixed")
    return {"passed": True,
            "sequence": ["fixed", "fixed", "hpa", "hpa", "autoscaler rejected preserving hpa",
                         "concurrent fixed rejected", "fixed"],
            "b2Dependency": missing}


def check_shared(env: DeployContext) -> dict:
    fixture = probes.seed(env)
    try:
        for name in ("catalog", "carts", "checkout"):
            env.cluster.scale("deployment", name, 2, namespace=env.namespace)
            env.cluster.wait_workload("deployment", name, namespace=env.namespace)
        direct = []
        for service in ("carts", "checkout"):
            path = (f"/carts/{fixture['customer']}/items" if service == "carts"
                    else f"/checkout/{fixture['customer']}")
            for pod in env.cluster.workload_pods("deployment", service, namespace=env.namespace):
                actual = probes.service_http(env, f"http://{pod['status']['podIP']}:8080{path}")
                require(actual == fixture["cart" if service == "carts" else "checkout"],
                        "Cross-replica state mismatch")
                direct.append({"service": service, "podUid": pod["metadata"]["uid"],
                               "node": pod["spec"]["nodeName"], "sameState": True})
        other = probes.service_http(env, "http://carts/carts/t01-isolated-" + uuid4().hex + "/items")
        require(other == [], "Separate cart sessions share state")
        receiving = []
        for service in ("catalog", "carts"):
            pods = env.cluster.workload_pods("deployment", service, namespace=env.namespace)
            before = {pod["metadata"]["uid"]: probes.metrics_count(env, pod, service)[0] for pod in pods}
            url = ("http://catalog/catalog/products" if service == "catalog"
                   else f"http://carts/carts/{fixture['customer']}/items")
            probes.burst(env, url)
            for pod in pods:
                count, raw = probes.metrics_count(env, pod, service)
                env.save("metrics-" + pod["metadata"]["uid"], {"raw": raw})
                delta = count - before[pod["metadata"]["uid"]]
                require(delta > 0, f"No Service traffic reached {pod['metadata']['name']}")
                receiving.append({"service": service, "podUid": pod["metadata"]["uid"],
                                  "node": pod["spec"]["nodeName"], "businessRequests": delta})
        return {"passed": True, "sharedState": direct, "serviceTraffic": receiving,
                "sessionIsolation": True,
                "scope": "Direct Pod reads prove shared state; separate Service requests and "
                         "per-Pod counters prove multi-instance routing."}
    finally:
        for name in ("checkout", "carts", "catalog"):
            env.cluster.scale("deployment", name, 1, namespace=env.namespace)
            env.cluster.wait_workload("deployment", name, namespace=env.namespace)


def check_persistence(env: DeployContext) -> dict:
    fixture = probes.seed(env)
    shopping = probes.smoke(env)
    orders = probes.order_ids(env)
    time.sleep(2)  # Redis appendonly everysec must fsync before restart.
    results = []
    for volume in env.restore_volumes:
        before = env.cluster.workload_pods(volume["kind"], volume["workload"], namespace=env.namespace)
        env.cluster.run(["rollout", "restart", f"{volume['kind']}/{volume['workload']}", "-n", env.namespace])
        old = {pod["metadata"]["uid"] for pod in before}
        env.cluster.wait_for("Backend replacement", lambda: bool(
            env.cluster.workload_pods(volume["kind"], volume["workload"], namespace=env.namespace)
        ) and not any(pod["metadata"]["uid"] in old for pod in env.cluster.workload_pods(
            volume["kind"], volume["workload"], namespace=env.namespace)), timeout=120)
        env.cluster.wait_workload(volume["kind"], volume["workload"], namespace=env.namespace, replicas=1)
        probes.assert_seed(env, fixture)
        require(probes.order_ids(env) == orders, "Orders lost after backend restart")
        results.append({
            "backend": volume["workload"], "oldPodUids": sorted(old),
            "newPodUids": [pod["metadata"]["uid"] for pod in env.cluster.workload_pods(
                volume["kind"], volume["workload"], namespace=env.namespace)],
            "statePreserved": True,
        })
    return {"passed": True, "backends": results, "shoppingOrderId": shopping["createdOrderId"],
            "fixtureCustomer": fixture["customer"]}


def _load_process(env: DeployContext, url: str, seconds: int, concurrency: int, label: str):
    script = (Path(__file__).with_name("selfcheck_load.js")).read_text(encoding="utf-8")
    path = env.evidence / (label + "-load.log")
    output = path.open("w", encoding="utf-8")
    process = subprocess.Popen(
        env.cluster.base_args() + ["exec", "-n", env.namespace, "deployment/checkout", "--",
                                   "node", "-e", script,
                                   json.dumps({"url": url, "seconds": seconds, "concurrency": concurrency})],
        stdout=output, stderr=subprocess.STDOUT, env=env.env,
    )
    return process, output, path


def _snapshot(env: DeployContext, service: str) -> dict:
    hpa = env.cluster.get_optional("hpa", service + "-cpu", env.namespace)
    obj = env.cluster.get("deployment", service, namespace=env.namespace)
    pods = env.cluster.workload_pods("deployment", service, namespace=env.namespace)
    return {"at": utc().isoformat(), "service": service, "desired": obj["spec"]["replicas"],
            "actual": obj.get("status", {}).get("replicas", 0),
            "ready": obj.get("status", {}).get("readyReplicas", 0),
            "pods": [{"uid": pod["metadata"]["uid"], "phase": pod["status"]["phase"],
                      "conditions": pod["status"].get("conditions", [])} for pod in pods],
            "hpa": hpa.get("status", {}) if hpa else None}


def check_hpa(env: DeployContext, service: str) -> dict:
    require(metrics_available(env), "Metrics unavailable")
    fixture = probes.seed(env)
    url = ("http://catalog/catalog/products" if service == "catalog"
           else f"http://carts/carts/{fixture['customer']}/items")
    timeline = []
    process, stream, path = _load_process(env, url, 15, 32, service + "-b0")
    try:
        while process.poll() is None:
            env.check_lease()
            row = _snapshot(env, service)
            require(row["desired"] == env.params("fixed")["replicas"][service], "B0 changed under load")
            timeline.append({"phase": "B0", **row})
            time.sleep(3)
        require(process.returncode == 0, "B0 diagnostic load failed")
    finally:
        stream.close()
    baseline_load = json.loads(path.read_text(encoding="utf-8").strip().splitlines()[-1])
    require(baseline_load["completed"] > 0, "No real business requests completed")
    time.sleep(25)
    deploy.switch(env, "hpa")
    process, stream, path = _load_process(env, url, 75, 64, service + "-b1")
    expanded = False
    try:
        while process.poll() is None:
            env.check_lease()
            row = _snapshot(env, service)
            timeline.append({"phase": "B1-load", **row})
            env.save(service + "-timeline", timeline)
            if row["ready"] >= 2:
                expanded = True
            time.sleep(5)
        require(process.returncode == 0, "B1 diagnostic load failed")
    finally:
        stream.close()
    actual_load = json.loads(path.read_text(encoding="utf-8").strip().splitlines()[-1])
    require(actual_load["completed"] > 0, "No real B1 requests completed")
    try:
        require(expanded, f"Real traffic did not cause {service} HPA expansion; thresholds unchanged")

        def down():
            row = _snapshot(env, service)
            timeline.append({"phase": "B1-idle", **row})
            env.save(service + "-timeline", timeline)
            return row["desired"] == 1 and row["ready"] == 1 and row["actual"] == 1

        env.cluster.wait_for("HPA downscale " + service, down, timeout=300)
        return {"passed": True, "service": service, "baselineLoad": baseline_load,
                "hpaLoad": actual_load, "maxReady": max(row["ready"] for row in timeline),
                "timeline": timeline,
                "scope": "Real service CPU HPA wiring test, not S0 or sustainable throughput. "
                         "Generator runs as a bounded Node process in the fixed Checkout Pod."}
    finally:
        deploy.switch(env, "fixed")


def check_restart(env: DeployContext) -> dict:
    fingerprint = probes.catalog_fingerprint(env)
    counts = probes.data_counts(env)
    before = env.cluster.get("pvc", namespace=env.namespace)["items"]
    containers = json.loads(env.docker_run("inspect", *[node["name"] for node in env.cluster_config["nodes"]]))
    for container in containers:
        require(container["Config"]["Labels"].get("io.x-k8s.kind.cluster") == env.cluster_config["cluster"]["name"],
                "Container ownership mismatch")
    names = [node["name"] for node in env.cluster_config["nodes"]]
    try:
        env.run_logged([*env.docker, "stop", "--time", "20", *names], timeout=100)
    finally:
        env.run_logged([*env.docker, "start", *names], timeout=90)

    def ready():
        try:
            env.validate_cluster()
            return True
        except Exception:
            return False

    env.cluster.wait_for("Existing cluster restart", ready, timeout=180)
    for volume in env.restore_volumes:
        env.cluster.wait_workload(volume["kind"], volume["workload"], namespace=env.namespace)
    for name in env.business_services:
        env.cluster.wait_workload("deployment", name, namespace=env.namespace)
    env.cluster.wait_workload("deployment", env.reservation, namespace=env.control_ns)
    require(probes.catalog_fingerprint(env) == fingerprint and probes.data_counts(env) == counts,
            "Restart changed application data")
    after = env.cluster.get("pvc", namespace=env.namespace)["items"]
    require({claim["metadata"]["uid"] for claim in before} == {claim["metadata"]["uid"] for claim in after},
            "Restart replaced PVCs")
    env.cluster.wait_for("Metrics recovered", lambda: metrics_available(env), timeout=180)
    return {"passed": True, "sameContainers": True, "samePVCs": True, "sameData": counts,
            "scope": "Stop/start existing node containers; not a Windows or Docker Desktop reboot."}


def check_restore(env: DeployContext) -> dict:
    first = restore_module.restore_data(env)
    second = restore_module.restore_data(env)
    require(first["dataCounts"] == second["dataCounts"] == {"orders": 0, "cartItems": 0, "checkoutKeys": 0},
            "Restore is not idempotent")
    return {"passed": True, "first": first, "second": second}


def _wait_engine(env: DeployContext, timeout: float = 600) -> None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            env.run_logged(["docker", "info", "--format", "{{.ServerVersion}}"], timeout=30)
            return
        except Exception:
            time.sleep(5)
    raise AssertionError("Docker Desktop engine did not recover")


def _nodes_ready(env: DeployContext) -> bool:
    """重启后先只要求节点 Ready；Allocatable 可能因 VM Capacity 漂移，需要先重校。"""
    try:
        nodes = env.cluster.nodes()
    except Exception:
        return False
    expected = {node["name"] for node in env.cluster_config["nodes"]}
    return ({node["metadata"]["name"] for node in nodes} == expected
            and all(any(condition["type"] == "Ready" and condition["status"] == "True"
                        for condition in node["status"]["conditions"]) for node in nodes))


def _correct_budget(env: DeployContext) -> str:
    """Docker Desktop 重启可能改变 VM Capacity；按 kind skill 的 correct 命令重校预算。"""
    script = COURSE_ROOT / "skills/kind-cluster/scripts/kind_cluster.py"
    config = env.cluster_config_path
    require(script.is_file() and config.is_file(), "kind-cluster skill assets missing")
    output = env.run_logged([sys.executable, "-B", str(script), "correct", "--config", str(config)],
                            timeout=300)
    return output.strip().splitlines()[-1] if output.strip() else "correct completed"


def check_restart_desktop(env: DeployContext) -> dict:
    """宿主级破坏性检查：重启 Docker Desktop 后重校预算并核对容器、PVC、数据与指标恢复。"""
    require(live_mode(env) == "fixed", "restart-desktop requires a stable fixed mode")
    fixture = probes.seed(env)
    shopping = probes.smoke(env)
    counts = probes.data_counts(env)
    fingerprint = probes.catalog_fingerprint(env)
    before = env.cluster.get("pvc", namespace=env.namespace)["items"]
    env.run_logged(["docker", "desktop", "restart", "--timeout", "900"], timeout=960)
    _wait_engine(env)
    listing = env.docker_run("ps", "-a", "--filter", "label=io.x-k8s.kind.cluster=" + env.cluster_config["cluster"]["name"],
                             "--format", "{{.Names}} {{.State}}")
    stopped = [line.split()[0] for line in listing.splitlines() if line.strip() and not line.split()[1].startswith("running")]
    if stopped:
        env.docker_run("start", *stopped, timeout=120)
    env.cluster.wait_for("Nodes Ready after Docker Desktop restart", lambda: _nodes_ready(env), timeout=300)
    correction = _correct_budget(env)
    env.cluster.wait_for("Allocatable corrected after Docker Desktop restart", lambda: _cluster_ready(env), timeout=180)
    for volume in env.restore_volumes:
        env.cluster.wait_workload(volume["kind"], volume["workload"], namespace=env.namespace)
    for name in env.business_services:
        env.cluster.wait_workload("deployment", name, namespace=env.namespace)
    env.cluster.wait_workload("deployment", env.reservation, namespace=env.control_ns)
    env.cluster.wait_for("Metrics recovered", lambda: metrics_available(env), timeout=240)
    require(probes.catalog_fingerprint(env) == fingerprint, "Docker Desktop restart changed fixed catalog")
    require(probes.data_counts(env) == counts, "Docker Desktop restart changed application data")
    probes.assert_seed(env, fixture)
    after = env.cluster.get("pvc", namespace=env.namespace)["items"]
    require({claim["metadata"]["uid"] for claim in before} == {claim["metadata"]["uid"] for claim in after},
            "Docker Desktop restart replaced PVCs")
    return {"passed": True, "shoppingOrderId": shopping["createdOrderId"],
            "pvcUids": sorted(claim["metadata"]["uid"] for claim in after),
            "dataCounts": counts, "containersRestarted": stopped,
            "budgetCorrection": correction,
            "scope": "Docker Desktop + WSL restart only; a Windows host reboot is not executed. "
                     "The documented kind-cluster correct step runs before Allocatable validation."}


def _cluster_ready(env: DeployContext) -> bool:
    try:
        env.validate_cluster()
        return True
    except Exception:
        return False


def check_autoscaler(env: DeployContext) -> dict:
    """Exercise a real controller without resetting any business data."""
    require(live_mode(env) == "fixed", "Autoscaler acceptance requires fixed mode")
    deploy.verify(env)
    running = deploy.switch(env, "autoscaler")
    try:
        controller = running["controller"]
        require(controller["healthy"] and controller["ready"] == 1 and len(controller["pods"]) == 1
                and not running["hpas"] and controller["configSha256"] == running["recordedState"]["controllerConfigSha256"],
                "B2 runtime identity or ownership mismatch")
        env.cluster.wait_workload("deployment", env.reservation, namespace=env.control_ns, replicas=0)
        try:
            scale.scale_service(env, env.targets[0], 1)
        except DeploymentError as error:
            require("scale requires fixed mode" in str(error), "Unexpected scale failure")
        else:
            raise DeploymentError("scale accepted while B2 owned replicas")
    finally:
        restored = deploy.switch(env, "fixed")
    require(not restored["controller"]["pods"] and not restored["hpas"], "Controller shutdown not confirmed")
    env.cluster.wait_workload("deployment", env.reservation, namespace=env.control_ns, replicas=1)
    return {"passed": True, "controller": controller, "identity": running["recordedState"],
            "scaleRejected": True, "reservationRestored": True}


def _finalize(env: DeployContext) -> None:
    try:
        if live_mode(env) != "fixed":
            deploy.switch(env, "fixed")
        if not _data_empty(env):
            restore_module.restore_data(env)
    except Exception as error:
        env.log(f"Acceptance finalization did not complete: {error}")
        raise


def check(env: DeployContext, names: list[str] | None = None) -> dict:
    selected = list(names or DEFAULT_CHECKS)
    require(all(name in CHECKS or name in OPTIONAL_CHECKS for name in selected),
            "Unknown acceptance check: " + ", ".join(name for name in selected
                                                      if name not in CHECKS + OPTIONAL_CHECKS))
    if "autoscaler" in selected or "restart-desktop" in selected:
        require(len(selected) == 1, "Run each optional acceptance check separately")
    if selected == ["autoscaler"]:
        with env.mutation():
            env.validate_cluster()
            outcome = check_autoscaler(env)
            env.save("check-autoscaler", outcome)
            return {"passed": True, "checks": {"autoscaler": outcome}, "finalState": deploy.verify(env)}
    if selected == ["restart-desktop"]:
        env.validate_cluster()
        require(live_mode(env) == "fixed", "restart-desktop requires a stable fixed mode")
        outcome = check_restart_desktop(env)
        with env.mutation():
            if not _data_empty(env):
                restore_module.restore_data(env)
            deploy.verify(env)
        result = {"passed": True, "checks": {"restart-desktop": outcome},
                  "finalState": deploy.verify(env),
                  "finalDataCounts": probes.data_counts(env),
                  "dependencies": {"B2": "optional: status --check --checks autoscaler",
                                   "S0": "awaiting T05 capacity calibration and parameter freeze"},
                  "scope": "T01 platform acceptance only; no formal experiment number assigned."}
        env.save("check-restart-desktop", outcome)
        env.save_result(result)
        return result

    def run_checks() -> dict:
        require(live_mode(env) == "fixed", "Acceptance must start in stable fixed mode")
        deploy.verify(env)
        outcomes = {}
        failure: Exception | None = None
        try:
            for name in selected:
                env.log("Acceptance: " + name)
                try:
                    outcomes[name] = {
                        "budget": lambda: check_budget(env),
                        "ownership": lambda: check_ownership(env),
                        "shared": lambda: check_shared(env),
                        "persistence": lambda: check_persistence(env),
                        "hpa-catalog": lambda: check_hpa(env, "catalog"),
                        "hpa-carts": lambda: check_hpa(env, "carts"),
                        "restart": lambda: check_restart(env),
                        "restore": lambda: check_restore(env),
                    }[name]()
                except Exception as error:
                    outcomes[name] = {"passed": False, "error": str(error)}
                    try:
                        env.save(name + "-failure-status", status.snapshot(env))
                        env.save(name + "-failure-events",
                                 env.cluster.get("events", namespace=env.namespace))
                    except Exception:
                        pass
                    env.save("check-" + name, outcomes[name])
                    failure = error
                    break
                env.save("check-" + name, outcomes[name])
        finally:
            env.save("acceptance-progress", outcomes)
            try:
                _finalize(env)
            except Exception as error:
                env.save("finalize-error", {"error": str(error)})
                if failure is None:
                    failure = error
        if failure is not None:
            raise failure
        verification = deploy.verify(env)
        return {"passed": all(value["passed"] for value in outcomes.values()),
                "checks": outcomes, "finalState": verification,
                "finalDataCounts": probes.data_counts(env),
                "dependencies": {"B2": "optional: status --check --checks autoscaler",
                                 "S0": "awaiting T05 capacity calibration and parameter freeze"},
                "scope": "T01 platform acceptance only; no formal experiment number assigned."}

    with env.mutation():
        result = run_checks()
    env.save("result", result)
    return result
