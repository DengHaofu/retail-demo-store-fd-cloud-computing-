"""T01 平台验收：预算、归属、共享状态、持久性、HPA、重启与恢复。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from copy import copy
from pathlib import Path

from cli.services import acceptance

from . import COURSE_ROOT, SRC_ROOT, DeploymentError, DeployContext, require
from . import deploy, probes, restore as restore_module, scale, status
from .operations import live_mode, metrics_available

CHECKS = ("budget", "ownership", "shared", "persistence", "hpa-catalog",
          "hpa-carts", "restart", "restore")
DEFAULT_CHECKS = CHECKS
OPTIONAL_CHECKS = ("restart-desktop", "autoscaler")


def _data_empty(env: DeployContext) -> bool:
    return probes.data_counts(env) == {"orders": 0, "cartItems": 0, "checkoutKeys": 0}


def check_budget(env: DeployContext) -> dict:
    report = status.budget_snapshot(env)
    probe = acceptance.probe_budget(
        env.cluster, env.settings, env.catalog(), check_write=env.check_lease,
        on_pending=lambda pod: env.save("budget-pending", pod),
    )
    return {"passed": True, "budget": report, **probe}


def check_ownership(env: DeployContext) -> dict:
    deploy.switch(env, "fixed")
    deploy.switch(env, "fixed")
    deploy.switch(env, "hpa")
    deploy.switch(env, "hpa")
    before = acceptance.object_uids(env.cluster, env.namespace, "hpa")
    # Inject a missing controller pointer only in this copy. The default suite
    # must exercise rejection without depending on the presence of T03 or Docker builds.
    unavailable = copy(env)
    unavailable._control_plane = {**env.control_plane, "controller": None}
    try:
        deploy.switch(unavailable, "autoscaler")
    except DeploymentError as error:
        require("not been delivered" in str(error), "Unexpected B2 failure")
        missing = str(error)
    else:
        raise AssertionError("Undelivered B2 must not start")
    after = acceptance.object_uids(env.cluster, env.namespace, "hpa")
    require(before == after, "Failed B2 request altered HPA ownership")
    command = [sys.executable, "-B", "-m", "cli", "deploy", "fixed"]
    env.check_lease()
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
    env.check_lease()
    return acceptance.check_shared_replicas(
        env.cluster, env.namespace, probes.seed(env), check_write=env.check_lease,
        read_http=lambda url: probes.service_http(env, url),
        metrics_count=lambda pod, service: probes.metrics_count(env, pod, service),
        burst=lambda url: probes.burst(env, url),
        on_metrics=lambda uid, raw: env.save("metrics-" + uid, {"raw": raw}),
    )


def check_persistence(env: DeployContext) -> dict:
    env.check_lease()
    fixture = probes.seed(env)
    env.check_lease()
    shopping = probes.smoke(env)
    orders = probes.order_ids(env)
    time.sleep(2)  # Redis appendonly everysec must fsync before restart.
    results = []
    for volume in env.restore_volumes:
        backend = acceptance.restart_backend(env.cluster, env.namespace, volume, check_write=env.check_lease)
        probes.assert_seed(env, fixture)
        require(probes.order_ids(env) == orders, "Orders lost after backend restart")
        results.append({**backend, "statePreserved": True})
    return {"passed": True, "backends": results, "shoppingOrderId": shopping["createdOrderId"],
            "fixtureCustomer": fixture["customer"]}


def _load_process(env: DeployContext, url: str, seconds: int, concurrency: int, label: str):
    env.check_lease()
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


def check_hpa(env: DeployContext, service: str) -> dict:
    require(metrics_available(env), "Metrics unavailable")
    env.check_lease()
    fixture = probes.seed(env)
    url = ("http://catalog/catalog/products" if service == "catalog"
           else f"http://carts/carts/{fixture['customer']}/items")
    timeline = []
    process, stream, path = _load_process(env, url, 15, 32, service + "-b0")
    try:
        while process.poll() is None:
            env.check_lease()
            row = acceptance.hpa_snapshot(env.cluster, env.namespace, service)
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
            row = acceptance.hpa_snapshot(env.cluster, env.namespace, service)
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
            row = acceptance.hpa_snapshot(env.cluster, env.namespace, service)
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
        env.check_lease()
        deploy.switch(env, "fixed")


def check_restart(env: DeployContext) -> dict:
    fingerprint = probes.catalog_fingerprint(env)
    counts = probes.data_counts(env)
    before = acceptance.object_uids(env.cluster, env.namespace, "pvc")
    containers = json.loads(env.docker_run("inspect", *[node["name"] for node in env.cluster_config["nodes"]]))
    for container in containers:
        require(container["Config"]["Labels"].get("io.x-k8s.kind.cluster") == env.cluster_config["cluster"]["name"],
                "Container ownership mismatch")
    names = [node["name"] for node in env.cluster_config["nodes"]]
    env.check_lease()
    try:
        env.run_logged([*env.docker, "stop", "--time", "20", *names], timeout=100)
    finally:
        # 恢复刚停掉的宿主节点容器，API 离线时仍须执行。后续集群写入另行确认租约。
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
    after = acceptance.object_uids(env.cluster, env.namespace, "pvc")
    require(before == after,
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
    # 写入测试数据时持锁，重启期间 API 不可用，先归还 Lease。
    with env.mutation():
        require(live_mode(env) == "fixed", "restart-desktop requires a stable fixed mode")
        fixture = probes.seed(env)
        shopping = probes.smoke(env)
        counts = probes.data_counts(env)
        fingerprint = probes.catalog_fingerprint(env)
        before = acceptance.object_uids(env.cluster, env.namespace, "pvc")
    env.run_logged(["docker", "desktop", "restart", "--timeout", "900"], timeout=960)
    _wait_engine(env)
    listing = env.docker_run("ps", "-a", "--filter", "label=io.x-k8s.kind.cluster=" + env.cluster_config["cluster"]["name"],
                             "--format", "{{.Names}} {{.State}}")
    stopped = [line.split()[0] for line in listing.splitlines() if line.strip() and not line.split()[1].startswith("running")]
    if stopped:
        env.docker_run("start", *stopped, timeout=120)
    env.cluster.wait_for("Nodes Ready after Docker Desktop restart",
                         lambda: acceptance.nodes_ready(env.cluster, env.settings), timeout=300)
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
    after = acceptance.object_uids(env.cluster, env.namespace, "pvc")
    require(before == after,
            "Docker Desktop restart replaced PVCs")
    return {"passed": True, "shoppingOrderId": shopping["createdOrderId"],
            "pvcUids": sorted(after),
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
        env.check_lease()
        restored = deploy.switch(env, "fixed")
    require(not restored["controller"]["pods"] and not restored["hpas"], "Controller shutdown not confirmed")
    env.cluster.wait_workload("deployment", env.reservation, namespace=env.control_ns, replicas=1)
    return {"passed": True, "controller": controller, "identity": running["recordedState"],
            "scaleRejected": True, "reservationRestored": True}


def _finalize(env: DeployContext) -> None:
    try:
        env.check_lease()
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
                    env.check_lease()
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
