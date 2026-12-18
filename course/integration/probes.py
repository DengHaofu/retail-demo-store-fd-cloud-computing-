"""仅供真实平台验收使用的数据夹具、临时资源、接流和重启探针。"""
from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from datetime import datetime
from decimal import ROUND_CEILING, Decimal
from pathlib import Path
from typing import Literal
from uuid import uuid4

from cli.services import OWNER, probes as retail, require
from cli.services.manifests import Catalog
from cli.services.probes import ProbeTools, service_http
from cli.services.runtime import DEFAULT_EXECUTOR, utc_now
from cli.services.shared.resources import pod_ready
from cli.services.shared.settings import ProjectSettings
from lib import metrics
from lib.kubernetes import Cluster, KubernetesError, quantity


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
    quota = cluster.get("resourcequota", catalog.quota["metadata"]["name"], namespace=namespace)["status"]
    limit = quantity(quota["hard"]["requests.cpu"])
    rejected_name = "quota-reject-" + uuid4().hex[:8]
    check_write()
    try:
        cluster.create(_probe_pod(namespace, rejected_name, image, int(limit * 1000) + 1))
    except KubernetesError as error:
        require("exceeded quota" in str(error).lower(), "Expected a quota admission rejection")
        rejection = str(error)
    else:
        failure = AssertionError("Quota probe was admitted unexpectedly")
        try:
            check_write()
            cluster.delete("pod", rejected_name, namespace=namespace)
        except Exception as cleanup:
            failure.add_note(f"Cannot remove {rejected_name}: {cleanup}")
        raise failure
    require(cluster.get_optional("pod", rejected_name, namespace) is None, "Rejected Pod must not exist")

    # 请求量大于每个工作节点的可用量，仍小于整个命名空间剩余的配额。
    data = cluster.read_resources(namespace=namespace, deployments=catalog.business_services)
    workers = {node["name"] for node in settings.cluster_config["nodes"] if node["role"] == "worker"}
    maximum = max(quantity(node["freeCpuMilli"]) for node in data["nodeResources"] if node["name"] in workers)
    request = int(maximum.to_integral_value(rounding=ROUND_CEILING)) + 1
    free = limit - quantity(quota["used"].get("requests.cpu", "0"))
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
                condition.get("reason") == "Unschedulable" and "Insufficient cpu" in condition.get("message", "")
                for condition in conditions):
            return obj
        return False

    check_write()
    # 同名对象存在时 create 会失败，此时不能接管或清理别人的 Pod。
    cluster.create(pod)
    failure = None
    try:
        pending_pod = cluster.wait_for("Resource-limited Pending probe", pending, timeout=45)
        on_pending(pending_pod)
    except BaseException as error:
        failure = error
        raise
    finally:
        try:
            check_write()
            cluster.delete("pod", name, namespace=namespace, wait=True)
        except Exception as cleanup:
            if failure is None:
                raise
            failure.add_note(f"Cannot remove {name}: {cleanup}")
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


def restart_backend(cluster: Cluster, namespace: str, volume: Mapping[str, str], *,
                    check_write: Callable[[], None]) -> dict:
    """持锁发起后端重启，等待旧 Pod 全部退出并确认新副本就绪。"""
    kind, name = volume["kind"], volume["workload"]

    def uids() -> set[str]:
        return {pod["metadata"]["uid"] for pod in cluster.workload_pods(kind, name, namespace=namespace)}

    old = uids()
    require(old, f"No running backend to restart: {name}")
    check_write()
    cluster.run(["rollout", "restart", f"{kind}/{name}", "-n", namespace])

    def replaced() -> bool:
        current = uids()
        return bool(current) and current.isdisjoint(old)

    cluster.wait_for("Backend replacement", replaced, timeout=120)
    cluster.wait_workload(kind, name, namespace=namespace, replicas=1)
    new = uids()
    require(new and old.isdisjoint(new), f"Backend Pod not replaced: {name}")
    return {"backend": name, "oldPodUids": sorted(old), "newPodUids": sorted(new)}


def restart_snapshot(tools: ProbeTools) -> dict:
    return {"fingerprint": retail.catalog_fingerprint(tools), "counts": retail.data_counts(tools),
            "pvc": object_uids(tools.cluster, tools.namespace, "pvc")}


def wait_reservation(cluster: Cluster, settings: ProjectSettings, replicas: int | None = None) -> None:
    cluster.wait_workload("deployment", settings.control_plane["reservationDeployment"],
                          namespace=settings.control_ns, replicas=replicas)


def wait_recovery(cluster: Cluster, settings: ProjectSettings, catalog: Catalog) -> None:
    """节点恢复后先等待后端与业务工作负载，再允许读回测试数据。"""
    for workload in catalog.restore_volumes:
        cluster.wait_workload(workload["kind"], workload["workload"], namespace=catalog.namespace)
    for name in catalog.business_services:
        cluster.wait_workload("deployment", name, namespace=catalog.namespace)
    wait_reservation(cluster, settings)


def place_order(tools: ProbeTools) -> tuple[str, set[str]]:
    """通过真实购物流程新增一笔订单，记录重启前的订单集合。"""
    created = retail.smoke(tools)["createdOrderId"]
    orders = retail.order_ids(tools)
    require(created in orders, "New order missing before restart")
    return created, orders


def assert_orders(tools: ProbeTools, expected: set[str]) -> None:
    require(retail.order_ids(tools) == expected, "Orders lost after restart")


def seed(tools: ProbeTools) -> dict:
    """为测试用户写入购物车和结算数据，返回快照供后续核对。"""
    customer = "t01-" + uuid4().hex
    product = service_http(tools, "http://catalog/catalog/products")[0]
    service_http(tools, f"http://carts/carts/{customer}/items", "POST",
                 {"itemId": product["id"], "quantity": 1, "unitPrice": int(product["price"])})
    item = {"id": product["id"], "name": product["name"], "quantity": 1, "price": int(product["price"])}
    address = {"firstName": "Course", "lastName": "Acceptance", "address1": "100 Main Street",
               "city": "Anytown", "state": "CA", "zip": "11111", "email": "t01@example.com"}
    checkout = service_http(tools, f"http://checkout/checkout/{customer}/update", "POST",
                            {"items": [item], "shippingAddress": address})
    cart = service_http(tools, f"http://carts/carts/{customer}/items")
    require(cart and cart[0]["itemId"] == product["id"], "Cart seed failed")
    return {"customer": customer, "cart": cart, "checkout": checkout, "product": product}


def assert_seed(tools: ProbeTools, fixture: dict) -> None:
    customer = fixture["customer"]
    require(service_http(tools, f"http://carts/carts/{customer}/items") == fixture["cart"],
            "Shared cart data changed")
    require(service_http(tools, f"http://checkout/checkout/{customer}") == fixture["checkout"],
            "Shared checkout data changed")


def metrics_count(tools: ProbeTools, pod: dict, service: str) -> tuple[float, str]:
    """返回单 Pod 上目标业务请求的累计计数与完整指标文本，供验收比较两次采样。"""
    path = metrics.metrics_path(service)
    text = service_http(tools, f"http://{pod['status']['podIP']}:8080{path}")
    counters = metrics.select(metrics.parse_text(text), metrics.request_counter_name(service))
    if not counters:
        raise metrics.MetricsError(f"no request counter series for {service}")

    # 新副本在 burst 前可能只有健康检查计数，尚未收到目标路由的请求。
    target = "/catalog/products" if service == "catalog" else "/carts/{customerId}/items"
    count = 0.0
    for sample in counters:
        if metrics.request_route(sample, service) != target:
            continue
        labels = sample["labels"]
        assert isinstance(labels, Mapping)
        # 仅兼容只带 path、不带 method 的旧 Catalog 样本。
        legacy = (service == "catalog" and "path" in labels
                  and not {"route", "url", "uri", "method"}.intersection(labels))
        if labels.get("method") == "GET" or legacy:
            count += float(sample["value"])
    return count, text


def burst(tools: ProbeTools, url: str, count: int = 100) -> dict:
    require(type(count) is int and count > 0, "burst count must be a positive integer")
    script = """
    const http = require('http'), count = Number(process.argv[2]);
    let issued = 0, ok = 0, errors = 0;
    function next() {
      if (issued >= count) return;
      issued++;
      function done(success) {
        if (success) ok++; else errors++;
        if (ok + errors === count) console.log(JSON.stringify({ok, errors}));
        else next();
      }
      http.get(process.argv[1], {agent:false}, response => {
        response.resume();
        response.on('end', () => done(response.statusCode === 200));
      }).on('error', () => done(false));
    }
    for (let i = 0; i < Math.min(8, count); i++) next();
    """
    tools.check_lease()
    result = json.loads(tools.cluster.exec(tools.namespace, DEFAULT_EXECUTOR, ["node", "-e", script, url, str(count)]))
    require(result["ok"] == count and result["errors"] == 0, "Service burst had failures")
    return result


def diagnostic_load_args(tools: ProbeTools, url: str, seconds: int, concurrency: int) -> list[str]:
    """复用与正式压测相同的执行位置，使用验收专用的有界请求脚本。"""
    options = {"url": url, "seconds": seconds, "concurrency": concurrency}
    script = Path(__file__).with_name("load.js").read_text(encoding="utf-8")
    return tools.cluster.base_args() + ["exec", "-n", tools.namespace, DEFAULT_EXECUTOR, "--",
                                        "node", "-e", script, json.dumps(options)]


def ready_pair(tools: ProbeTools, service: str) -> list[dict]:
    """只对两个不同的、可接流的副本取证，避免空列表通过验收。"""
    pods = [pod for pod in tools.cluster.workload_pods("deployment", service, namespace=tools.namespace)
            if not pod["metadata"].get("deletionTimestamp")]
    require(len(pods) == 2 and len({pod["metadata"]["uid"] for pod in pods}) == 2
            and all(pod_ready(pod) for pod in pods), f"Expected two ready {service} replicas")
    return pods
