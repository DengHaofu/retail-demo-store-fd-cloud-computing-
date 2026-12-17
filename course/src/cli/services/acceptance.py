"""平台验收的集群探针。验收选择、进程生命周期及证据目录由命令负责。"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from decimal import ROUND_CEILING, Decimal
from typing import Literal
from uuid import uuid4

from lib.kubernetes import Cluster, KubernetesError, quantity, read_resources

from . import OWNER, require
from .manifests import Catalog
from .settings import ProjectSettings


def object_uids(cluster: Cluster, namespace: str, kind: Literal["pvc", "hpa"]) -> set[str]:
    """只读一组资源的身份，供验收对照，查询失败直接报告。"""
    return {item["metadata"]["uid"] for item in cluster.get(kind, namespace=namespace)["items"]}


def nodes_ready(cluster: Cluster, settings: ProjectSettings) -> bool:
    """重启后只要求登记节点全部 Ready，暂不检查待校正的 Allocatable。"""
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
                 check_write: Callable[[], None], on_pending: Callable[[Mapping], object],
                 read_inventory: Callable = read_resources) -> dict:
    """验证超配额被拒和单节点不足时 Pending。创建并清理临时 Pod，失锁即停止写入。"""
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
    data = read_inventory(kubeconfig=settings.kubeconfig_path, context=settings.context,
                          namespace=namespace, deployments=catalog.business_services, timeout_seconds=30)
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


def hpa_snapshot(cluster: Cluster, namespace: str, service: str) -> dict:
    """读取指定服务的副本、Pod 及 HPA，查询失败时由验收命令记录诊断。"""
    hpa = cluster.get_optional("hpa", service + "-cpu", namespace)
    obj = cluster.get("deployment", service, namespace=namespace)
    pods = cluster.workload_pods("deployment", service, namespace=namespace)
    return {"at": datetime.now(timezone.utc).isoformat(), "service": service, "desired": obj["spec"]["replicas"],
            "actual": obj.get("status", {}).get("replicas", 0),
            "ready": obj.get("status", {}).get("readyReplicas", 0),
            "pods": [{"uid": pod["metadata"]["uid"], "phase": pod["status"]["phase"],
                      "conditions": pod["status"].get("conditions", [])} for pod in pods],
            "hpa": hpa.get("status", {}) if hpa else None}


def check_shared_replicas(cluster: Cluster, namespace: str, fixture: Mapping, *,
                          check_write: Callable[[], None], read_http: Callable[[str], object],
                          metrics_count: Callable[[dict, str], tuple[float, str]],
                          burst: Callable[[str], object], on_metrics: Callable[[str, str], object]) -> dict:
    """短暂扩到双副本，检查共享状态、隔离和接流。无论成败，仅在仍持锁时恢复。"""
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
    """重启一个后端，等待旧 Pod 全部退出且新副本就绪。超时或失锁时停止验收。"""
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
