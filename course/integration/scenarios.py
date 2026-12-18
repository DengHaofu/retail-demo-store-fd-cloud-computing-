"""T01 平台集成场景。部署、恢复及伸缩均经过独立 CLI 子进程。"""
from __future__ import annotations

import json
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import ExitStack, contextmanager
from typing import TYPE_CHECKING
from uuid import uuid4

from . import probes

if TYPE_CHECKING:
    from .platform import Platform


def _expect(condition: object, message: str) -> None:
    if not condition:
        raise AssertionError(message)


@contextmanager
def _cleanup(description: str, action: Callable[[], object]) -> Iterator[None]:
    """尽力恢复现场，原始错误与后续清理错误都交给 runner。"""
    failure = None
    try:
        yield
    except BaseException as error:
        failure = error
        raise
    finally:
        try:
            action()
        except Exception as cleanup:
            if failure is None:
                raise
            failure.add_note(f"{description}: {cleanup}")


def _status(env: Platform, mode: str) -> dict:
    snapshot = env.cli("status")
    recorded = snapshot["recordedState"]
    _expect(snapshot["mode"] == recorded["mode"] == mode and recorded["phase"] == "ready",
            f"Expected stable {mode} after platform operation")
    return snapshot


@contextmanager
def _exercise_mode(env: Platform, target: str) -> Iterator[dict]:
    """只在目标部署成功后安排回切。夹具和真实 CLI 各自持有 Lease。"""
    def revert():
        env.ensure_writable()
        _status(env, target)  # 交接间隙其他控制方已接管时，不能强制覆盖现场。
        env.cli("deploy", "fixed")

    deployment = env.cli("deploy", target)
    with _cleanup(f"Cannot restore fixed after {target}", revert):
        running = _status(env, target)
        _expect(deployment["mode"] == target and deployment["verification"]["passed"],
                f"Deployment did not verify {target}")
        yield running


def check_budget(env: Platform) -> dict:
    budget = _status(env, "fixed")["budget"]
    _expect(budget["passed"], "Insufficient shared budget")
    with env.mutation():
        result = probes.probe_budget(env.cluster, env.settings, env.catalog, check_write=env.check_lease,
                                     on_pending=lambda obj: env.save("budget-pending", obj))
    return {"passed": True, "budget": budget, **result}


def check_ownership(env: Platform) -> dict:
    """同身份 HPA 应复用。缺失控制器依赖与竞争部署均不得替换或夺取控制权。"""
    def hpa_uids():
        return probes.object_uids(env.cluster, env.namespace, "hpa")

    for _ in range(2):
        env.cli("deploy", "fixed")
        _status(env, "fixed")
    with _exercise_mode(env, "hpa"):
        before = hpa_uids()
        _expect(len(before) == len(env.settings.targets) > 0, "Missing HPA before repeated deployment")
        env.cli("deploy", "hpa")
        _expect(before == hpa_uids(), "Repeated deployment replaced HPA")
        missing = env.reject_missing()
        _status(env, "hpa")
        _expect(before == hpa_uids(), "Failed B2 request altered HPA ownership")
        env.compete()
        _status(env, "hpa")
        _expect(before == hpa_uids(), "Rejected concurrent operation changed controller ownership")
    return {"passed": True, "hpaUids": sorted(before), "b2Dependency": missing["error"]["message"],
            "sequence": ["fixed", "fixed", "hpa", "hpa", "autoscaler rejected preserving hpa",
                         "concurrent fixed rejected", "fixed"]}


def _verify_shared(env: Platform, fixture: dict) -> dict:
    tools = env.tools
    direct = []
    for service, path, key in (("carts", f"/carts/{fixture['customer']}/items", "cart"),
                               ("checkout", f"/checkout/{fixture['customer']}", "checkout")):
        for pod in probes.ready_pair(tools, service):
            actual = probes.service_http(tools, f"http://{pod['status']['podIP']}:8080{path}")
            _expect(actual == fixture[key], "Cross-replica state mismatch")
            direct.append({"service": service, "podUid": pod["metadata"]["uid"],
                           "node": pod["spec"]["nodeName"], "sameState": True})
    other = probes.service_http(tools, "http://carts/carts/t01-isolated-" + uuid4().hex + "/items")
    _expect(other == [], "Separate cart sessions share state")

    # 直连副本只能验证数据共享。接流必须由 Service 请求前后的逐 Pod 计数证明。
    receiving = []
    for service, url in (("catalog", "http://catalog/catalog/products"),
                         ("carts", f"http://carts/carts/{fixture['customer']}/items")):
        before = {p["metadata"]["uid"]: probes.metrics_count(tools, p, service)[0]
                  for p in probes.ready_pair(tools, service)}
        probes.burst(tools, url)
        for pod in probes.ready_pair(tools, service):
            uid = pod["metadata"]["uid"]
            _expect(uid in before, f"{service} Pod replaced during Service burst")
            count, raw = probes.metrics_count(tools, pod, service)
            env.save("metrics-" + uid, {"raw": raw})
            delta = count - before[uid]
            _expect(delta > 0, f"No Service traffic reached {pod['metadata']['name']}")
            receiving.append({"service": service, "podUid": uid, "node": pod["spec"]["nodeName"],
                              "businessRequests": delta})
    return {"passed": True, "sharedState": direct, "serviceTraffic": receiving, "sessionIsolation": True}


def check_shared(env: Platform) -> dict:
    """回退到每个服务原有的期望副本数，手动伸缩后的环境也能恢复。"""
    replicas = _status(env, "fixed")["replicas"]
    with env.mutation():
        fixture = probes.seed(env.tools)

    def resize(service: str, count: int):
        env.ensure_writable()
        env.cli("scale", "--service", service, "--replicas", str(count))

    with ExitStack() as cleanup:
        for service in ("catalog", "carts", "checkout"):
            initial = replicas[service]["desired"]
            if initial != 2:
                # scale 可能已修改副本，随后等待就绪超时。先记下原值。
                cleanup.enter_context(_cleanup(f"Cannot restore {service}",
                                               lambda s=service, n=initial: resize(s, n)))
                resize(service, 2)
        env.cli("status", "--check")
        with env.mutation():
            return _verify_shared(env, fixture)


def check_persistence(env: Platform) -> dict:
    with env.mutation():
        tools = env.tools
        fixture = probes.seed(tools)
        order_id, orders = probes.place_order(tools)
        time.sleep(2)  # Redis 每秒将追加日志刷入磁盘。
        results = []
        for volume in env.catalog.restore_volumes:
            backend = probes.restart_backend(env.cluster, env.namespace, volume, check_write=env.check_lease)
            probes.assert_seed(tools, fixture)
            probes.assert_orders(tools, orders)
            results.append({**backend, "statePreserved": True})
    _expect(results, "No persistent backend tested")
    return {"passed": True, "backends": results, "shoppingOrderId": order_id,
            "fixtureCustomer": fixture["customer"]}


def check_hpa(env: Platform, service: str) -> dict:
    """先验证 fixed 下的真实请求和副本，再按相同路由验证 HPA 接管与回落。"""
    _expect(env.metrics_available(), "Metrics unavailable")
    fixed = env.settings.params("fixed")["replicas"][service]
    minimum = env.settings.params("hpa")["minReplicas"]
    timeline = []

    def sample(phase: str) -> dict:
        row = probes.hpa_snapshot(env.cluster, env.namespace, service)
        timeline.append({"phase": phase, **row})
        env.save(service + "-timeline", timeline)
        if phase == "B0":
            _expect(row["desired"] == row["actual"] == row["ready"] == fixed and row["hpa"] is None,
                    "B0 changed under load")
        else:
            _expect(row["hpa"] is not None, f"{service} HPA missing")
        return row

    def load(phase: str, seconds: int, concurrency: int, interval: int) -> dict:
        def tick():
            env.check_lease()
            sample("B0" if phase == "B0" else "B1-load")
            time.sleep(interval)

        args = probes.diagnostic_load_args(env.tools, url, seconds, concurrency)
        env.check_lease()
        code, text = env.run_load(service + "-" + phase.lower(), args, tick)
        _expect(code == 0, f"{phase} diagnostic load failed")
        try:
            result = json.loads(text.strip().splitlines()[-1])
        except (ValueError, IndexError) as error:
            raise AssertionError(f"Invalid {phase} diagnostic load output") from error
        _expect(isinstance(result, dict) and type(result.get("completed")) is int,
                f"Invalid {phase} diagnostic load output")
        _expect(result["completed"] > 0, f"No real {phase} requests completed")
        return result

    with env.mutation():
        fixture = probes.seed(env.tools)
        url = ("http://catalog/catalog/products" if service == "catalog"
               else f"http://carts/carts/{fixture['customer']}/items")
        baseline = load("B0", 15, 32, 3)
        _expect(timeline, "No fixed replica samples under load")
    time.sleep(25)
    with _exercise_mode(env, "hpa") as running:
        initial = running["replicas"][service]["ready"]
        with env.mutation(mode="hpa"):
            actual = load("B1", 75, 64, 5)
        ready = [row["ready"] for row in timeline if row["phase"] == "B1-load"]
        _expect(ready and max(ready) > max(initial, minimum),
                f"Real traffic did not cause {service} HPA expansion")

        def down():
            row = sample("B1-idle")
            return row["desired"] == row["ready"] == row["actual"] == minimum

        env.cluster.wait_for("HPA downscale " + service, down, timeout=300)
    return {"passed": True, "service": service, "baselineLoad": baseline, "hpaLoad": actual,
            "initialReady": initial, "maxReady": max(ready), "timeline": timeline,
            "scope": "T01 CPU HPA diagnostic load from Checkout. Excluded from S0 and formal experiments."}


def check_autoscaler(env: Platform) -> dict:
    settings = env.settings
    with _exercise_mode(env, "autoscaler") as running:
        controller = running["controller"]
        identity = running["recordedState"]
        _expect(controller["healthy"] and controller["ready"] == 1 and len(controller["pods"]) == 1
                and not running["hpas"] and identity["controllerImageDigest"] and controller["configSha256"]
                and controller["configSha256"] == identity["controllerConfigSha256"],
                "B2 runtime identity or ownership mismatch")
        probes.wait_reservation(env.cluster, settings, replicas=0)
        env.reject_scale(settings.targets[0], 1)
    restored = _status(env, "fixed")
    _expect(not restored["controller"]["pods"] and not restored["hpas"], "Controller shutdown not confirmed")
    probes.wait_reservation(env.cluster, settings, replicas=1)
    return {"passed": True, "controller": controller, "identity": identity,
            "scaleRejected": True, "reservationRestored": True}


def data_empty(counts: Mapping) -> bool:
    return counts == {"orders": 0, "cartItems": 0, "checkoutKeys": 0}


def check_restore(env: Platform) -> dict:
    first, second = env.cli("restore"), env.cli("restore")
    _expect(all(row["mode"] == "fixed" and data_empty(row["dataCounts"]) for row in (first, second)),
            "Restore is not idempotent")
    return {"passed": True, "first": first, "second": second}


def _verify_recovery(env: Platform, before: dict, metrics_timeout: int) -> None:
    cluster = env.cluster
    cluster.wait_for("Existing cluster restart", env.validate_cluster, timeout=180)
    probes.wait_recovery(cluster, env.settings, env.catalog)
    after = probes.restart_snapshot(env.tools)
    _expect(after["fingerprint"] == before["fingerprint"] and after["counts"] == before["counts"],
            "Restart changed application data")
    _expect(after["pvc"] == before["pvc"], "Restart replaced PVCs")
    cluster.wait_for("Metrics recovered", env.metrics_available, timeout=metrics_timeout)


def check_restart(env: Platform) -> dict:
    """核对 kind 归属。集群 API 将暂时不可用，停节点前释放 Lease。"""
    with env.mutation():
        before = probes.restart_snapshot(env.tools)
        config = env.settings.cluster_config
        names = [node["name"] for node in config["nodes"]]
        containers = json.loads(env.docker_run("inspect", *names))
        _expect(names and len(containers) == len(names) and all(
            c["Config"]["Labels"].get("io.x-k8s.kind.cluster") == config["cluster"]["name"]
            for c in containers), "Container ownership mismatch")
    env.ensure_writable()
    with _cleanup("Cannot restart nodes", lambda: env.docker_run("start", *names, timeout=90)):
        env.docker_run("stop", "--time", "20", *names, timeout=100)
    _verify_recovery(env, before, metrics_timeout=180)
    return {"passed": True, "sameContainers": True, "samePVCs": True, "sameData": before["counts"]}


def check_restart_desktop(env: Platform) -> dict:
    """重启 Docker Desktop 后启动原集群的节点并按配置校正预算。"""
    with env.mutation():
        fixture = probes.seed(env.tools)
        order_id, orders = probes.place_order(env.tools)
        before = probes.restart_snapshot(env.tools)
    env.ensure_writable()
    env.run_logged(["docker", "desktop", "restart", "--timeout", "900"], timeout=960)
    end = time.monotonic() + 600
    while time.monotonic() < end:
        try:
            env.run_logged(["docker", "info", "--format", "{{.ServerVersion}}"], timeout=30)
            break
        except Exception:
            time.sleep(5)
    else:
        raise TimeoutError("Docker Desktop engine did not recover")
    config = env.settings.cluster_config
    listing = env.docker_run("ps", "-a", "--filter", "label=io.x-k8s.kind.cluster=" + config["cluster"]["name"],
                             "--format", "{{.Names}} {{.State}}")
    names = {node["name"] for node in config["nodes"]}
    states = dict(line.split() for line in listing.splitlines() if line.strip())
    _expect(names and names <= states.keys(), "Missing configured kind node after restart")
    stopped = sorted(name for name in names if states[name] != "running")
    if stopped:
        env.docker_run("start", *stopped, timeout=120)
    env.cluster.wait_for("Nodes Ready after Docker Desktop restart",
                         lambda: probes.nodes_ready(env.cluster, env.settings), timeout=300)
    correction = env.correct_budget().strip()
    _verify_recovery(env, before, metrics_timeout=240)
    probes.assert_seed(env.tools, fixture)
    probes.assert_orders(env.tools, orders)
    return {"passed": True, "shoppingOrderId": order_id,
            "pvcUids": sorted(before["pvc"]), "dataCounts": before["counts"], "containersRestarted": stopped,
            "budgetCorrection": correction.splitlines()[-1] if correction else "correct completed",
            "scope": "Docker Desktop + WSL restart only. Windows host reboot excluded."}


def run_case(env: Platform, name: str) -> dict:
    """由 runner 校验场景组合，这里只执行一项。"""
    handlers = {
        "budget": check_budget,
        "ownership": check_ownership,
        "shared": check_shared,
        "persistence": check_persistence,
        "hpa-catalog": lambda p: check_hpa(p, "catalog"),
        "hpa-carts": lambda p: check_hpa(p, "carts"),
        "restart": check_restart,
        "restore": check_restore,
        "restart-desktop": check_restart_desktop,
        "autoscaler": check_autoscaler,
    }
    return handlers[name](env)
