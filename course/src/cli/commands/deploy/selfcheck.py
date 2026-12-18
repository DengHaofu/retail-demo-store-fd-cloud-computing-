"""按所选项目执行平台验收，管理子进程和操作锁，并保存验收证据。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

from cli.services import acceptance, probes, require
from cli.services.shared.settings import COURSE_ROOT, REPO_ROOT, SRC_ROOT
from lib.storage import read_json

from . import DeployContext, deploy, status, workloads
from .operations import live_mode, metrics_available, probe_tools

CHECKS = ("budget", "ownership", "shared", "persistence", "hpa-catalog",
          "hpa-carts", "restart", "restore")
DEFAULT_CHECKS = CHECKS
OPTIONAL_CHECKS = ("restart-desktop", "autoscaler")


def _data_empty(env: DeployContext) -> bool:
    return acceptance.data_empty(probes.data_counts(probe_tools(env)))


def check_budget(env: DeployContext) -> dict:
    report = status.budget_snapshot(env)
    probe = acceptance.probe_budget(
        env.cluster, env.settings, env.catalog(), check_write=env.check_lease,
        on_pending=lambda pod: env.save("budget-pending", pod),
    )
    return {"passed": True, "budget": report, **probe}


def _competing_deploy(env: DeployContext) -> bool:
    """另起进程执行 deploy fixed。只有命令失败且证据表明发生租约冲突时，才返回 True。"""
    competing = subprocess.run(
        [sys.executable, "-B", "-m", "cli", "deploy", "fixed"],
        cwd=SRC_ROOT, capture_output=True, text=True, encoding="utf-8",
        env={**os.environ, "PYTHONIOENCODING": "utf-8"}, timeout=90,
    )
    env.save("competing-operation", {"exitCode": competing.returncode,
                                     "stdout": competing.stdout, "stderr": competing.stderr})
    if competing.returncode != 1:
        return False
    try:
        payload = json.loads(competing.stdout)
        error = payload["error"]
        if (payload["ok"] is not False or payload["command"] != "deploy" or error["code"] != "runtime"):
            return False
        evidence = read_json(REPO_ROOT / error["evidence"] / "lease-busy.json")
        return isinstance(evidence, dict) and evidence.get("reason") == "lease_busy"
    except (OSError, ValueError, TypeError, KeyError):
        return False


def check_ownership(env: DeployContext) -> dict:
    return acceptance.verify_ownership(
        env.cluster, env.namespace, switch=lambda mode: deploy.switch(env, mode),
        reject_missing=lambda: deploy.switch(env, "autoscaler", controller_available=False),
        compete=lambda: _competing_deploy(env), live_mode=lambda: live_mode(env), check_write=env.check_lease,
    )


def check_shared(env: DeployContext) -> dict:
    probe = probe_tools(env)
    env.check_lease()
    return acceptance.check_shared_replicas(
        env.cluster, env.namespace, probes.seed(probe), check_write=env.check_lease,
        read_http=lambda url: probes.service_http(probe, url),
        metrics_count=lambda pod, service: probes.metrics_count(probe, pod, service),
        burst=lambda url: probes.burst(probe, url),
        on_metrics=lambda uid, raw: env.save("metrics-" + uid, {"raw": raw}),
    )


def check_persistence(env: DeployContext) -> dict:
    return acceptance.verify_persistence(probe_tools(env), env.catalog().restore_volumes)


def _run_load(env: DeployContext, label: str, args: list[str], tick: Callable[[], None]) -> tuple[int, str]:
    """前台执行诊断负载，保留原始输出并在异常时回收进程。"""
    path = env.evidence / (label + "-load.log")
    with path.open("w", encoding="utf-8") as output:
        process = subprocess.Popen(args, stdout=output, stderr=subprocess.STDOUT, env=env.env)
        try:
            while process.poll() is None:
                tick()
        except BaseException as error:
            try:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
            except Exception as cleanup:
                error.add_note(f"Cannot stop diagnostic load: {cleanup}")
            raise
    return process.returncode, path.read_text(encoding="utf-8")


def check_hpa(env: DeployContext, service: str) -> dict:
    return acceptance.verify_hpa(
        probe_tools(env), env.settings, service, metrics_available=lambda: metrics_available(env),
        switch=lambda mode: deploy.switch(env, mode), sleep=time.sleep,
        script=Path(__file__).with_name("selfcheck_load.js").read_text(encoding="utf-8"),
        run_load=lambda label, args, tick: _run_load(env, label, args, tick),
    )


def check_restart(env: DeployContext) -> dict:
    return acceptance.verify_restart(
        probe_tools(env), env.settings, env.catalog(), docker=env.docker_run,
        validate_cluster=env.validate_cluster, metrics_available=lambda: metrics_available(env),
    )


def check_restore(env: DeployContext) -> dict:
    return acceptance.verify_restore(lambda: workloads.restore_data(env))


def _correct_budget(env: DeployContext) -> str:
    script = COURSE_ROOT / "skills/kind-cluster/scripts/kind_cluster.py"
    config = env.settings.cluster_config_path
    require(script.is_file() and config.is_file(), "kind-cluster skill assets missing")
    return env.run_logged([sys.executable, "-B", str(script), "correct", "--config", str(config)], timeout=300)


def check_restart_desktop(env: DeployContext) -> dict:
    # 写入测试数据时需要持锁。重启期间集群 API 不可用，因此先释放 Lease。
    probe = probe_tools(env)
    with env.mutation():
        require(live_mode(env) == "fixed", "restart-desktop requires a stable fixed mode")
        before = acceptance.prepare_desktop_restart(probe)
    return acceptance.verify_desktop_restart(
        probe, env.settings, env.catalog(), before, run=env.run_logged, docker=env.docker_run,
        correct_budget=lambda: _correct_budget(env), validate_cluster=env.validate_cluster,
        metrics_available=lambda: metrics_available(env),
    )


def check_autoscaler(env: DeployContext) -> dict:
    return acceptance.verify_autoscaler(
        env.cluster, env.settings, live_mode=lambda: live_mode(env), verify=lambda: deploy.verify(env),
        switch=lambda mode: deploy.switch(env, mode),
        scale=lambda service, count: workloads.scale_service(env, service, count),
        check_write=env.check_lease,
    )


def _finalize(env: DeployContext) -> None:
    try:
        env.check_lease()
        if live_mode(env) != "fixed":
            deploy.switch(env, "fixed")
        if not _data_empty(env):
            workloads.restore_data(env)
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
                workloads.restore_data(env)
            deploy.verify(env)
        result = {"passed": True, "checks": {"restart-desktop": outcome},
                  "finalState": deploy.verify(env),
                  "finalDataCounts": probes.data_counts(probe_tools(env)),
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
                "finalDataCounts": probes.data_counts(probe_tools(env)),
                "dependencies": {"B2": "optional: status --check --checks autoscaler",
                                 "S0": "awaiting T05 capacity calibration and parameter freeze"},
                "scope": "T01 platform acceptance only; no formal experiment number assigned."}

    with env.mutation():
        result = run_checks()
    env.save("result", result)
    return result
