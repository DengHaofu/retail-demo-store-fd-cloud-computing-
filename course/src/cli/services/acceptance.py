"""执行平台验收，判断各项检查是否通过。

命令层负责选择验收项目、管理子进程和保存验收证据。
"""
from __future__ import annotations

import json
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from decimal import ROUND_CEILING, Decimal
from typing import Literal
from uuid import uuid4

from lib.kubernetes import Cluster, KubernetesError, quantity

from . import OWNER, ControllerUnavailable, ScaleRejected, ServiceError, probes, require
from .manifests import Catalog
from .runtime import DEFAULT_EXECUTOR, utc_now
from .shared.settings import ProjectSettings


def object_uids(cluster: Cluster, namespace: str, kind: Literal["pvc", "hpa"]) -> set[str]:
    """读取指定命名空间内某类资源的 UID，用于判断操作期间是否发生资源替换。"""
    return {item["metadata"]["uid"] for item in cluster.get(kind, namespace=namespace)["items"]}


def nodes_ready(cluster: Cluster, settings: ProjectSettings) -> bool:
    """检查重启后的节点名单和就绪状态。可分配资源留待预算校正后核对。"""
    nodes = cluster.nodes()
    expected = {node["name"] for node in settings.cluster_config["nodes"]}
    return ({node["metadata"]["name"] for node in nodes} == expected
            and all(any(condition["type"] == "Ready" and condition["status"] == "True"
                        for condition in node["status"].get("conditions", [])) for node in nodes))


def _probe_pod(namespace: str, name: str, image: str, cpu: int) -> dict:
    return {
        "apiVersion": "v1", "kind": "Pod",
        "metadata": {"name": name, "namespace": namespace, "labels": OWNER},
        "spec": {"restartPolicy": "Never", "automountServiceAccountToken": False,
                 "containers": [{"name": "probe", "image": image, "imagePullPolicy": "Never",
                                 "command": ["sleep", "60"],
                                 "resources": {"requests": {"cpu": f"{cpu}m", "memory": "16Mi"}}}]},
    }


def probe_budget(cluster: Cluster, settings: ProjectSettings, catalog: Catalog, *,
                 check_write: Callable[[], None], on_pending: Callable[[Mapping], object]) -> dict:
    """用临时 Pod 验证资源配额和调度限制。

    超过命名空间配额的请求应被拒绝。若配额足够，但没有工作节点能单独满足请求，
    Pod 应处于 Pending 状态。创建和清理临时 Pod 前都要检查操作锁。
    """
    namespace = catalog.namespace
    image = settings.cluster_config["images"]["helper"]
    rejected_name = "quota-reject-" + uuid4().hex[:8]
    check_write()
    try:
        cluster.create(_probe_pod(namespace, rejected_name, image, 4000))
    except KubernetesError as error:
        require("exceeded quota" in str(error).lower(), "Expected a quota admission rejection")
        rejection = str(error)
    else:
        check_write()
        cluster.delete("pod", rejected_name, namespace=namespace)
        raise AssertionError("Quota probe was admitted unexpectedly")
    require(cluster.get_optional("pod", rejected_name, namespace) is None, "Rejected Pod must not exist")

    # 请求量大于每个工作节点的可用量，仍小于整个命名空间剩余的配额。
    data = cluster.read_resources(namespace=namespace, deployments=catalog.business_services)
    workers = {node["name"] for node in settings.cluster_config["nodes"] if node["role"] == "worker"}
    maximum = max(quantity(node["freeCpuMilli"]) for node in data["nodeResources"] if node["name"] in workers)
    request = int(maximum.to_integral_value(rounding=ROUND_CEILING)) + 1
    quota = cluster.get("resourcequota", catalog.quota["metadata"]["name"], namespace=namespace)["status"]
    free = quantity(quota["hard"]["requests.cpu"]) - quantity(quota["used"].get("requests.cpu", "0"))
    require(Decimal(request) < free * 1000, "No safe aggregate-budget/per-node fragmentation probe available")
    name = "pending-probe-" + uuid4().hex[:8]
    pod = _probe_pod(namespace, name, image, request)
    pod["spec"]["affinity"] = {"nodeAffinity": {"requiredDuringSchedulingIgnoredDuringExecution": {
        "nodeSelectorTerms": [{"matchExpressions": [{"key": "node-role.kubernetes.io/control-plane",
                                                      "operator": "DoesNotExist"}]}]}}}

    def pending():
        obj = cluster.get("pod", name, namespace=namespace)
        conditions = obj["status"].get("conditions", [])
        if obj["status"]["phase"] == "Pending" and any(
                condition.get("reason") == "Unschedulable" and "Insufficient" in condition.get("message", "")
                for condition in conditions):
            return obj
        return False

    check_write()
    try:
        cluster.apply([pod], dry_run=False)
        pending_pod = cluster.wait_for("Resource-limited Pending probe", pending, timeout=45)
        on_pending(pending_pod)
    finally:
        check_write()
        cluster.delete("pod", name, namespace=namespace, wait=True)
    return {"quotaRejection": rejection, "pendingPodUid": pending_pod["metadata"]["uid"],
            "pendingCpuRequestMilli": request}


def hpa_snapshot(cluster: Cluster, namespace: str, service: str, *, now: Callable[[], datetime] = utc_now) -> dict:
    """记录指定服务的副本数、Pod 状态和 HPA 状态，供扩缩容验收时比对。"""
    hpa = cluster.get_optional("hpa", service + "-cpu", namespace)
    obj = cluster.get("deployment", service, namespace=namespace)
    pods = cluster.workload_pods("deployment", service, namespace=namespace)
    return {"at": now().isoformat(), "service": service, "desired": obj["spec"]["replicas"],
            "actual": obj.get("status", {}).get("replicas", 0),
            "ready": obj.get("status", {}).get("readyReplicas", 0),
            "pods": [{"uid": pod["metadata"]["uid"], "phase": pod["status"]["phase"],
                      "conditions": pod["status"].get("conditions", [])} for pod in pods],
            "hpa": hpa.get("status", {}) if hpa else None}


def check_shared_replicas(cluster: Cluster, namespace: str, fixture: Mapping, *,
                          check_write: Callable[[], None], read_http: Callable[[str], object],
                          metrics_count: Callable[[dict, str], tuple[float, str]],
                          burst: Callable[[str], object], on_metrics: Callable[[str, str], object]) -> dict:
    """将三个服务各扩至两个副本，验证跨副本共享状态、会话隔离和请求分发。

    验收结束时尝试将各服务缩回一个副本。失去操作锁后停止写入。
    """
    services = ("catalog", "carts", "checkout")

    def resize(service: str, count: int) -> None:
        check_write()
        cluster.scale("deployment", service, count, namespace=namespace)
        cluster.wait_workload("deployment", service, namespace=namespace)

    try:
        for service in services:
            resize(service, 2)
        direct = []
        for service in ("carts", "checkout"):
            path = (f"/carts/{fixture['customer']}/items" if service == "carts"
                    else f"/checkout/{fixture['customer']}")
            for pod in cluster.workload_pods("deployment", service, namespace=namespace):
                actual = read_http(f"http://{pod['status']['podIP']}:8080{path}")
                require(actual == fixture["cart" if service == "carts" else "checkout"],
                        "Cross-replica state mismatch")
                direct.append({"service": service, "podUid": pod["metadata"]["uid"],
                               "node": pod["spec"]["nodeName"], "sameState": True})
        other = read_http("http://carts/carts/t01-isolated-" + uuid4().hex + "/items")
        require(other == [], "Separate cart sessions share state")
        receiving = []
        for service in ("catalog", "carts"):
            pods = cluster.workload_pods("deployment", service, namespace=namespace)
            before = {pod["metadata"]["uid"]: metrics_count(pod, service)[0] for pod in pods}
            url = ("http://catalog/catalog/products" if service == "catalog"
                   else f"http://carts/carts/{fixture['customer']}/items")
            burst(url)
            for pod in pods:
                count, raw = metrics_count(pod, service)
                on_metrics(pod["metadata"]["uid"], raw)
                delta = count - before[pod["metadata"]["uid"]]
                require(delta > 0, f"No Service traffic reached {pod['metadata']['name']}")
                receiving.append({"service": service, "podUid": pod["metadata"]["uid"],
                                  "node": pod["spec"]["nodeName"], "businessRequests": delta})
        return {"passed": True, "sharedState": direct, "serviceTraffic": receiving,
                "sessionIsolation": True,
                "scope": "Direct Pod reads prove shared state; separate Service requests and "
                         "per-Pod counters prove multi-instance routing."}
    finally:
        for service in reversed(services):
            resize(service, 1)


def restart_backend(cluster: Cluster, namespace: str, volume: Mapping[str, str], *,
                    check_write: Callable[[], None]) -> dict:
    """持锁发起后端重启，等待旧 Pod 全部退出并确认新副本就绪。"""
    kind, name = volume["kind"], volume["workload"]

    def uids() -> set[str]:
        return {pod["metadata"]["uid"] for pod in cluster.workload_pods(kind, name, namespace=namespace)}

    old = uids()
    check_write()
    cluster.run(["rollout", "restart", f"{kind}/{name}", "-n", namespace])

    def replaced() -> bool:
        current = uids()
        return bool(current) and current.isdisjoint(old)

    cluster.wait_for("Backend replacement", replaced, timeout=120)
    cluster.wait_workload(kind, name, namespace=namespace, replicas=1)
    return {"backend": name, "oldPodUids": sorted(old), "newPodUids": sorted(uids())}


def verify_persistence(tools: probes.ProbeTools, volumes: Sequence[Mapping], *,
                       sleep: Callable[[float], None] = time.sleep) -> dict:
    """写入购物车和结算数据并下单。每重启一个后端，就检查这些数据和订单是否保留。"""
    tools.check_lease()
    fixture = probes.seed(tools)
    tools.check_lease()
    shopping = probes.smoke(tools)
    orders = probes.order_ids(tools)
    require(shopping["createdOrderId"] in orders, "New order missing before backend restart")
    sleep(2)  # Redis 每秒将追加日志刷入磁盘，重启前留出写盘时间。
    results = []
    for volume in volumes:
        backend = restart_backend(tools.cluster, tools.namespace, volume, check_write=tools.check_lease)
        probes.assert_seed(tools, fixture)
        require(probes.order_ids(tools) == orders, "Orders lost after backend restart")
        results.append({**backend, "statePreserved": True})
    return {"passed": True, "backends": results, "shoppingOrderId": shopping["createdOrderId"],
            "fixtureCustomer": fixture["customer"]}


def _exercise_mode(mode: str, switch: Callable[[str], dict], check_write: Callable[[], None],
                   verify: Callable[[dict], dict]) -> tuple[dict, dict]:
    """切换到目标模式后执行验收，结束时若仍持锁则尝试切回 fixed。

    如果验收和切回 fixed 都失败，保留验收时的原始异常。
    """
    check_write()
    running = switch(mode)
    failure = None
    try:
        result = verify(running)
    except BaseException as error:
        failure = error
        raise
    finally:
        try:
            check_write()
            restored = switch("fixed")
        except Exception as cleanup:
            if failure is None:
                raise
            failure.add_note(f"Cannot restore fixed after {mode}: {cleanup}")
    return result, restored


def verify_hpa(tools: probes.ProbeTools, settings: ProjectSettings, service: str, *,
               metrics_available: Callable[[], bool], switch: Callable[[str], dict], script: str,
               run_load: Callable[[str, list[str], Callable[[], None]], tuple[int, str]],
               sleep: Callable[[float], None] = time.sleep, now: Callable[[], datetime] = utc_now) -> dict:
    """检查 fixed 模式下的期望副本数是否稳定，再验证 HPA 能否在加压时扩容、撤载后缩容。"""
    require(service in ("catalog", "carts"), "Unsupported HPA probe target")
    require(metrics_available(), "Metrics unavailable")
    fixed = settings.params("fixed")["replicas"][service]
    minimum = settings.params("hpa")["minReplicas"]
    tools.check_lease()
    fixture = probes.seed(tools)
    url = ("http://catalog/catalog/products" if service == "catalog"
           else f"http://carts/carts/{fixture['customer']}/items")
    timeline = []

    def sample(phase: str) -> dict:
        tools.check_lease()
        row = hpa_snapshot(tools.cluster, tools.namespace, service, now=now)
        timeline.append({"phase": phase, **row})
        if phase == "B0":
            require(row["desired"] == fixed, "B0 changed under load")
        else:
            tools.save(service + "-timeline", timeline)
        return row

    def load(phase: str, seconds: int, concurrency: int, interval: int) -> dict:
        def tick():
            sample("B0" if phase == "B0" else "B1-load")
            sleep(interval)

        options = {"url": url, "seconds": seconds, "concurrency": concurrency}
        args = tools.cluster.base_args() + ["exec", "-n", tools.namespace, DEFAULT_EXECUTOR, "--",
                                             "node", "-e", script, json.dumps(options)]
        tools.check_lease()
        code, text = run_load(service + "-" + phase.lower(), args, tick)
        require(code == 0, f"{phase} diagnostic load failed")
        try:
            result = json.loads(text.strip().splitlines()[-1])
        except (ValueError, IndexError) as error:
            raise ServiceError(f"Invalid {phase} diagnostic load output") from error
        require(isinstance(result, dict) and type(result.get("completed")) is int,
                f"Invalid {phase} diagnostic load output")
        require(result["completed"] > 0, f"No real {phase} requests completed")
        return result

    def verify_expansion(_running: dict) -> dict:
        actual = load("B1", 75, 64, 5)
        require(any(row["phase"] == "B1-load" and row["ready"] > minimum for row in timeline),
                f"Real traffic did not cause {service} HPA expansion; thresholds unchanged")

        def down():
            row = sample("B1-idle")
            return row["desired"] == row["ready"] == row["actual"] == minimum

        tools.cluster.wait_for("HPA downscale " + service, down, timeout=300)
        return actual

    baseline = load("B0", 15, 32, 3)
    sleep(25)
    actual, _ = _exercise_mode("hpa", switch, tools.check_lease, verify_expansion)
    return {"passed": True, "service": service, "baselineLoad": baseline,
            "hpaLoad": actual, "maxReady": max(row["ready"] for row in timeline),
            "timeline": timeline,
            "scope": "Real service CPU HPA wiring test, not S0 or sustainable throughput. "
                     "Generator runs as a bounded Node process in the fixed Checkout Pod."}


def verify_ownership(cluster: Cluster, namespace: str, *, switch: Callable[[str], dict],
                     reject_missing: Callable[[], object], compete: Callable[[], bool],
                     live_mode: Callable[[], str], check_write: Callable[[], None]) -> dict:
    """验证重复切换模式后，HPA 仍能独占副本控制权。

    模拟 B2 依赖缺失和并发部署，确认两次请求都被拒绝，原有 HPA 未被替换。
    """
    def verify_rejections(_running: dict) -> dict:
        check_write()
        switch("hpa")
        before = object_uids(cluster, namespace, "hpa")
        check_write()
        try:
            reject_missing()
        except ControllerUnavailable as error:
            missing = str(error)
        else:
            raise ServiceError("Undelivered B2 must not start")
        require(before and before == object_uids(cluster, namespace, "hpa"),
                "Failed B2 request altered HPA ownership")
        check_write()
        require(compete(), "Concurrent operation was not rejected")
        require(live_mode() == "hpa" and before == object_uids(cluster, namespace, "hpa"),
                "Rejected concurrent operation changed controller ownership")
        return {"passed": True,
                "sequence": ["fixed", "fixed", "hpa", "hpa", "autoscaler rejected preserving hpa",
                             "concurrent fixed rejected", "fixed"],
                "b2Dependency": missing}

    for _ in range(2):
        check_write()
        switch("fixed")
    result, _ = _exercise_mode("hpa", switch, check_write, verify_rejections)
    return result


def verify_autoscaler(cluster: Cluster, settings: ProjectSettings, *, live_mode: Callable[[], str],
                      verify: Callable[[], dict], switch: Callable[[str], dict],
                      scale: Callable[[str, int], object], check_write: Callable[[], None]) -> dict:
    """检查 B2 控制器的身份和独占控制权，切回 fixed 后确认预留资源已恢复。全程保留业务数据。"""
    require(live_mode() == "fixed", "Autoscaler acceptance requires fixed mode")
    verify()
    reservation = settings.control_plane["reservationDeployment"]

    def verify_running(running: dict) -> dict:
        controller = running["controller"]
        require(controller["healthy"] and controller["ready"] == 1 and len(controller["pods"]) == 1
                and not running["hpas"] and controller["configSha256"] == running["recordedState"]["controllerConfigSha256"],
                "B2 runtime identity or ownership mismatch")
        cluster.wait_workload("deployment", reservation, namespace=settings.control_ns, replicas=0)
        check_write()
        try:
            scale(settings.targets[0], 1)
        except ScaleRejected:
            pass
        else:
            raise ServiceError("scale accepted while B2 owned replicas")
        return {"controller": controller, "identity": running["recordedState"], "scaleRejected": True}

    result, restored = _exercise_mode("autoscaler", switch, check_write, verify_running)
    require(not restored["controller"]["pods"] and not restored["hpas"], "Controller shutdown not confirmed")
    cluster.wait_workload("deployment", reservation, namespace=settings.control_ns, replicas=1)
    return {"passed": True, **result, "reservationRestored": True}


def data_empty(counts: Mapping) -> bool:
    return counts == {"orders": 0, "cartItems": 0, "checkoutKeys": 0}


def verify_restore(restore: Callable[[], dict]) -> dict:
    """连续执行两次数据恢复，确认两次操作后业务数据均为空。"""
    first, second = restore(), restore()
    require(data_empty(first["dataCounts"]) and data_empty(second["dataCounts"]), "Restore is not idempotent")
    return {"passed": True, "first": first, "second": second}


def _restart_snapshot(tools: probes.ProbeTools) -> dict:
    return {"fingerprint": probes.catalog_fingerprint(tools), "counts": probes.data_counts(tools),
            "pvc": object_uids(tools.cluster, tools.namespace, "pvc")}


def _verify_recovery(tools: probes.ProbeTools, settings: ProjectSettings, catalog: Catalog, before: dict, *,
                     validate_cluster: Callable[[], list], metrics_available: Callable[[], bool],
                     metrics_timeout: int) -> None:
    cluster = tools.cluster
    cluster.wait_for("Existing cluster restart", validate_cluster, timeout=180)
    for workload in catalog.restore_volumes:
        cluster.wait_workload(workload["kind"], workload["workload"], namespace=tools.namespace)
    for name in catalog.business_services:
        cluster.wait_workload("deployment", name, namespace=tools.namespace)
    cluster.wait_workload("deployment", settings.control_plane["reservationDeployment"], namespace=settings.control_ns)
    after = _restart_snapshot(tools)
    require(after["fingerprint"] == before["fingerprint"] and after["counts"] == before["counts"],
            "Restart changed application data")
    require(after["pvc"] == before["pvc"], "Restart replaced PVCs")
    cluster.wait_for("Metrics recovered", metrics_available, timeout=metrics_timeout)


def verify_restart(tools: probes.ProbeTools, settings: ProjectSettings, catalog: Catalog, *,
                   docker: Callable[..., str], validate_cluster: Callable[[], list],
                   metrics_available: Callable[[], bool]) -> dict:
    """核对 kind 节点容器的归属，重启这些容器后检查 PVC、业务数据和指标。"""
    before = _restart_snapshot(tools)
    config = settings.cluster_config
    names = [node["name"] for node in config["nodes"]]
    containers = json.loads(docker("inspect", *names))
    require(len(containers) == len(names) and all(
        container["Config"]["Labels"].get("io.x-k8s.kind.cluster") == config["cluster"]["name"]
        for container in containers), "Container ownership mismatch")
    tools.check_lease()
    failure = None
    try:
        docker("stop", "--time", "20", *names, timeout=100)
    except BaseException as error:
        failure = error
        raise
    finally:
        # 即使集群 API 暂时不可用，也要尝试重新启动节点。后续写入集群前仍须检查 Lease。
        try:
            docker("start", *names, timeout=90)
        except Exception as recovery:
            if failure is None:
                raise
            failure.add_note(f"Cannot restart nodes: {recovery}")
    _verify_recovery(tools, settings, catalog, before, validate_cluster=validate_cluster,
                     metrics_available=metrics_available, metrics_timeout=180)
    return {"passed": True, "sameContainers": True, "samePVCs": True, "sameData": before["counts"],
            "scope": "Stop/start existing node containers; not a Windows or Docker Desktop reboot."}


def prepare_desktop_restart(tools: probes.ProbeTools) -> dict:
    """在持锁阶段准备 Desktop 重启验收样本，重启前由调用方归还 Lease。"""
    tools.check_lease()
    fixture = probes.seed(tools)
    tools.check_lease()
    shopping = probes.smoke(tools)
    return {**_restart_snapshot(tools), "fixture": fixture, "shoppingOrderId": shopping["createdOrderId"]}


def verify_desktop_restart(tools: probes.ProbeTools, settings: ProjectSettings, catalog: Catalog, before: dict, *,
                           run: Callable[..., str], docker: Callable[..., str], correct_budget: Callable[[], str],
                           validate_cluster: Callable[[], list], metrics_available: Callable[[], bool],
                           monotonic: Callable[[], float] = time.monotonic,
                           sleep: Callable[[float], None] = time.sleep) -> dict:
    """重启 Docker Desktop，恢复节点并校正资源预算，再核对业务数据和持久卷是否保持不变。"""
    run(["docker", "desktop", "restart", "--timeout", "900"], timeout=960)
    end = monotonic() + 600
    while monotonic() < end:
        try:
            run(["docker", "info", "--format", "{{.ServerVersion}}"], timeout=30)
            break
        except Exception:
            sleep(5)
    else:
        raise ServiceError("Docker Desktop engine did not recover")
    config = settings.cluster_config
    listing = docker("ps", "-a", "--filter", "label=io.x-k8s.kind.cluster=" + config["cluster"]["name"],
                     "--format", "{{.Names}} {{.State}}")
    names = {node["name"] for node in config["nodes"]}
    stopped = [name for name, state in (line.split() for line in listing.splitlines() if line.strip())
               if name in names and state != "running"]
    if stopped:
        docker("start", *stopped, timeout=120)
    tools.cluster.wait_for("Nodes Ready after Docker Desktop restart",
                           lambda: nodes_ready(tools.cluster, settings), timeout=300)
    correction = correct_budget().strip()
    _verify_recovery(tools, settings, catalog, before, validate_cluster=validate_cluster,
                     metrics_available=metrics_available, metrics_timeout=240)
    probes.assert_seed(tools, before["fixture"])
    return {"passed": True, "shoppingOrderId": before["shoppingOrderId"],
            "pvcUids": sorted(before["pvc"]), "dataCounts": before["counts"], "containersRestarted": stopped,
            "budgetCorrection": correction.splitlines()[-1] if correction else "correct completed",
            "scope": "Docker Desktop + WSL restart only; a Windows host reboot is not executed. "
                     "The documented kind-cluster correct step runs before Allocatable validation."}
