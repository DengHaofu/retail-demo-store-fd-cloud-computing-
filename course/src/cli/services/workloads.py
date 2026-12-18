"""执行手动伸缩、停机和数据恢复。调用方提供检查操作锁和保存证据的回调。"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TypedDict
from uuid import uuid4

from lib.config import params_sha256
from lib.kubernetes import Cluster

from . import OWNER, ScaleRejected, require
from .manifests import Catalog
from .shared.resources import read_control_mode
from .shared.settings import ProjectSettings
from .state import INCOMPLETE_RESTORE_PHASES, status_mode


ScaleResult = TypedDict("ScaleResult", {
    "passed": bool, "service": str, "from": int, "to": int, "desired": int,
    "ready": int, "pods": list[str], "trigger": dict, "mode": str, "checkedAt": str,
})


class StopResult(TypedDict):
    passed: bool
    action: str
    namespace: str
    stoppedWorkloads: dict
    activePods: int
    pvc: dict
    nodesReady: dict
    namespaceRetained: bool
    clusterRetained: bool
    state: dict
    controlReservation: dict
    checkedAt: str


class RestoreResult(TypedDict):
    passed: bool
    mode: str
    dataCounts: dict[str, int]
    preservedPVCs: list[str]
    catalogFingerprint: str


@dataclass(frozen=True, kw_only=True)
class RecoveryProbes:
    """提供数据恢复所需的回调，用于操作 DynamoDB 表、统计业务数据和计算商品目录指纹。"""

    dynamodb_table_name: Callable[[], str]
    ensure_dynamodb_table: Callable[[], object]
    data_counts: Callable[[], dict[str, int]]
    catalog_fingerprint: Callable[[], str]


def scale_service(service: str, replicas: int, *, cluster: Cluster, settings: ProjectSettings,
                  catalog: Catalog, check_write: Callable[[], None], recorded: Mapping,
                  on_trigger: Callable[[dict], object]) -> ScaleResult:
    """在 fixed 模式下调整单个已登记服务的副本数。校验参数和控制权后，先记录触发信息再执行伸缩。"""
    check_write()
    namespace = catalog.namespace
    require(service in catalog.business_services, f"Service is not registered for scale: {service}")
    require(isinstance(replicas, int) and not isinstance(replicas, bool) and replicas >= 0,
            "replicas must be a non-negative integer")
    actual = read_control_mode(cluster, namespace, settings.control_ns, settings.controller, settings.targets)
    mode = status_mode(actual, recorded)
    if mode != "fixed":
        raise ScaleRejected(f"scale requires fixed mode without HPA or controller; current mode is {mode}")
    require(not cluster.get("hpa", namespace=namespace)["items"], "HPA exists; scale is not allowed")
    require(not cluster.workload_pods("deployment", settings.controller, namespace=settings.control_ns),
            "autoscaler is running; scale is not allowed")
    before = cluster.get("deployment", service, namespace=namespace)["spec"].get("replicas", 1)
    triggered = {
        "at": datetime.now(timezone.utc).isoformat(),
        "experimentId": None,
        "service": service,
        "from": before,
        "to": replicas,
        "by": "cli scale",
        "command": "scale",
    }
    check_write()
    on_trigger(triggered)
    check_write()
    cluster.scale("deployment", service, replicas, namespace=namespace)
    obj = cluster.wait_workload("deployment", service, namespace=namespace, replicas=replicas)
    return {
        "passed": True,
        "service": service,
        "from": before,
        "to": replicas,
        "desired": obj["spec"].get("replicas", 1),
        "ready": obj.get("status", {}).get("readyReplicas", 0),
        "pods": [pod["metadata"]["uid"] for pod in cluster.workload_pods(
            "deployment", service, namespace=namespace)],
        "trigger": triggered,
        "mode": mode,
        "checkedAt": datetime.now(timezone.utc).isoformat(),
    }


def _quiesce(cluster: Cluster, catalog: Catalog, stop_controllers: Callable[[], object],
             check_write: Callable[[], None]) -> None:
    check_write()
    stop_controllers()
    for workload in catalog.workloads:
        check_write()
        cluster.scale(workload["kind"], workload["name"], 0, namespace=catalog.namespace)
    for workload in catalog.workloads:
        cluster.wait_workload(workload["kind"], workload["name"], namespace=catalog.namespace, replicas=0)


def stop_workloads(*, cluster: Cluster, settings: ProjectSettings, catalog: Catalog,
                   check_write: Callable[[], None], stop_controllers: Callable[[], object],
                   reserve_fixed: Callable[[], None], read_state: Callable[[], dict],
                   record_phase: Callable[..., object]) -> StopResult:
    """停止自动伸缩和商城工作负载，保留数据卷并返回停机前的操作记录。

    停机检查通过后将阶段记为 stopped。若数据恢复尚未完成，则保留原恢复阶段并更新停机时间。
    """
    namespace = catalog.namespace
    _quiesce(cluster, catalog, stop_controllers, check_write)
    check_write()
    reserve_fixed()
    reservation = int(settings.params("fixed")["reservationReplicas"])
    pvc = cluster.get("pvc", namespace=namespace)["items"]
    expected = {volume["claim"] for volume in catalog.restore_volumes}
    require({claim["metadata"]["name"] for claim in pvc} == expected,
            "Unexpected PVC set while stopping")
    require(all(claim["status"]["phase"] == "Bound" for claim in pvc), "PVCs are not bound after stop")
    nodes = cluster.nodes()
    nodes_ready = {node["metadata"]["name"]: any(
        condition["type"] == "Ready" and condition["status"] == "True"
        for condition in node["status"]["conditions"]) for node in nodes}
    require(all(nodes_ready.values()), "Not all nodes are Ready")
    active = [pod for pod in cluster.get("pods", namespace=namespace)["items"]
              if not pod["metadata"].get("deletionTimestamp")
              and pod["status"]["phase"] not in ("Succeeded", "Failed")]
    require(not active, "Business Pods are still active")
    require(cluster.get_optional("namespace", namespace), "Business namespace was removed")
    require(cluster.get_optional("namespace", settings.control_ns), "Control namespace was removed")
    stopped = {}
    for workload in catalog.workloads:
        obj = cluster.get_optional(workload["kind"], workload["name"], namespace) or {}
        stopped[workload["name"]] = {
            "desired": (obj.get("spec") or {}).get("replicas", 0),
            "ready": (obj.get("status") or {}).get("readyReplicas", 0),
        }
    recorded = read_state().copy()
    checked_at = datetime.now(timezone.utc).isoformat()
    check_write()
    if recorded.get("phase") in INCOMPLETE_RESTORE_PHASES:
        record_phase(recorded["phase"], lastStopAt=checked_at)
    else:
        record_phase("stopped", mode="fixed", error=None, lastStopAt=checked_at)
    return {
        "passed": True,
        "action": "stop-retail-workloads",
        "state": recorded,
        "namespace": namespace,
        "stoppedWorkloads": stopped,
        "activePods": len(active),
        "pvc": {claim["metadata"]["name"]: {
            "uid": claim["metadata"]["uid"],
            "volume": claim["spec"]["volumeName"],
            "phase": claim["status"]["phase"],
        } for claim in pvc},
        "nodesReady": nodes_ready,
        "namespaceRetained": True,
        "clusterRetained": True,
        "controlReservation": {"replicas": reservation},
        "checkedAt": checked_at,
    }


def _volume_bindings(cluster: Cluster, namespace: str, expected: set[str]) -> dict[str, tuple[str, str]]:
    """检查已登记 PVC 的归属和绑定关系，返回每个 PVC 的 UID 和对应的 PV 名称。"""
    claims = cluster.get("pvc", namespace=namespace)["items"]
    require({claim["metadata"]["name"] for claim in claims} == expected,
            "Unexpected PVC set; refusing destructive recovery")
    bindings = {}
    for claim in claims:
        metadata = claim["metadata"]
        require(OWNER.items() <= metadata.get("labels", {}).items(), "Unowned PVC")
        require(not metadata.get("deletionTimestamp") and claim["status"]["phase"] == "Bound"
                and claim["spec"]["storageClassName"] == "standard", "Unexpected storage binding")
        volume = claim["spec"]["volumeName"]
        pv = cluster.get("pv", volume)
        require(not pv.get("metadata", {}).get("deletionTimestamp")
                and pv.get("status", {}).get("phase") == "Bound"
                and pv["spec"].get("storageClassName") == "standard", "Unexpected storage binding")
        ref = pv["spec"].get("claimRef") or {}
        require(ref.get("namespace") == namespace and ref.get("uid") == metadata["uid"]
                and ref.get("name") == metadata["name"], "PV ownership changed")
        bindings[metadata["name"]] = (metadata["uid"], volume)
    return bindings


def _remove_previous_jobs(cluster: Cluster, namespace: str, expected: set[str],
                          check_write: Callable[[], None]) -> None:
    for job in cluster.get("jobs", namespace=namespace)["items"]:
        name = job["metadata"]["name"]
        if not name.startswith("reset-") or not OWNER.items() <= job["metadata"].get("labels", {}).items():
            continue
        claims = [volume["persistentVolumeClaim"]["claimName"]
                  for volume in job["spec"]["template"]["spec"].get("volumes", [])
                  if "persistentVolumeClaim" in volume]
        require(len(claims) == 1 and claims[0] in expected, "Unexpected recovery Job volume")
        check_write()
        cluster.delete("job", name, namespace=namespace, wait=True, timeout=120)
    remaining = [pod for pod in cluster.get("pods", namespace=namespace)["items"]
                 if pod["status"]["phase"] not in ("Succeeded", "Failed")]
    require(not remaining, "Unexpected remaining Pods prevent safe data reset")


def _reset_volume(cluster: Cluster, namespace: str, claim: str, helper: str,
                  check_write: Callable[[], None]) -> None:
    name = "reset-" + claim + "-" + uuid4().hex[:6]
    job = {
        "apiVersion": "batch/v1", "kind": "Job",
        "metadata": {"name": name, "namespace": namespace, "labels": OWNER},
        "spec": {
            "backoffLimit": 0, "activeDeadlineSeconds": 90,
            "template": {"metadata": {"labels": OWNER}, "spec": {
                "restartPolicy": "Never", "automountServiceAccountToken": False,
                "containers": [{
                    "name": "reset", "image": helper,
                    "imagePullPolicy": "Never",
                    "command": ["sh", "-ec", "test -d /data && find /data -mindepth 1 -maxdepth 1 -exec rm -rf -- '{}' +"],
                    "resources": {"requests": {"cpu": "25m", "memory": "32Mi"},
                                  "limits": {"memory": "64Mi"}},
                    "volumeMounts": [{"name": "data", "mountPath": "/data"}],
                }],
                "volumes": [{"name": "data", "persistentVolumeClaim": {"claimName": claim}}],
            }},
        },
    }
    check_write()
    cluster.apply([job], dry_run=False)
    cluster.run(["wait", "-n", namespace, "--for=condition=complete",
                 "job/" + name, "--timeout=110s"], timeout=130)
    check_write()
    cluster.delete("job", name, namespace=namespace)


def _restart_baseline(cluster: Cluster, catalog: Catalog, replicas: Mapping[str, int],
                      ensure_table: Callable[[], object], check_write: Callable[[], None]) -> None:
    for volume in catalog.restore_volumes:
        kind, name = volume["kind"], volume["workload"]
        count = int(catalog.baseline_replicas[name])
        check_write()
        cluster.scale(kind, name, count, namespace=catalog.namespace)
        cluster.wait_workload(kind, name, namespace=catalog.namespace, replicas=count)
    check_write()
    ensure_table()
    for name in catalog.business_services:
        check_write()
        cluster.scale("deployment", name, replicas[name], namespace=catalog.namespace)
    for name in catalog.business_services:
        cluster.wait_workload("deployment", name, namespace=catalog.namespace, replicas=replicas[name])


def reset_business_data(*, cluster: Cluster, settings: ProjectSettings, catalog: Catalog,
                        check_write: Callable[[], None], stop_controllers: Callable[[], object],
                        reserve_fixed: Callable[[], None], probes: RecoveryProbes, recorded: Mapping,
                        record_phase: Callable[..., object]) -> RestoreResult:
    """清空已登记卷中的业务数据，将商城恢复到 fixed 模式。

    清理前再次核对卷绑定关系。恢复过程中若发生异常，尝试记录失败阶段并重新抛出原始异常。
    """
    check_write()
    namespace = catalog.namespace
    probes.dynamodb_table_name()
    expected = {volume["claim"] for volume in catalog.restore_volumes}
    bindings = _volume_bindings(cluster, namespace, expected)
    fingerprint = recorded.get("catalogFingerprint") or probes.catalog_fingerprint()
    fixed = settings.params("fixed")
    replicas = {name: int(fixed["replicas"][name] if name in settings.targets else catalog.baseline_replicas[name])
                for name in catalog.business_services}
    helper = settings.cluster_config["images"]["helper"]
    check_write()
    record_phase("restoring", mode=None, error=None, catalogFingerprint=fingerprint)
    try:
        _quiesce(cluster, catalog, stop_controllers, check_write)
        _remove_previous_jobs(cluster, namespace, expected, check_write)
        # 停机和等待期间卷可能被同名替换。清理前再次确认 PVC UID、PV 和绑定关系。
        require(_volume_bindings(cluster, namespace, expected) == bindings, "PVC/PV changed before reset")
        for volume in catalog.restore_volumes:
            _reset_volume(cluster, namespace, volume["claim"], helper, check_write)
        _restart_baseline(cluster, catalog, replicas, probes.ensure_dynamodb_table, check_write)
        check_write()
        reserve_fixed()
        counts = probes.data_counts()
        require(all(value == 0 for value in counts.values()), f"Restore did not empty business data: {counts}")
        require(probes.catalog_fingerprint() == fingerprint, "Fixed catalog changed")
        require(_volume_bindings(cluster, namespace, expected) == bindings, "Restore replaced PVC/PV")

        # 恢复流程只调整已有工作负载的副本数，因此只能沿用参数匹配的 fixed 部署摘要。
        hashes = {}
        if recorded.get("mode") == "fixed" and recorded.get("paramsSha256") == params_sha256(fixed):
            hashes = {key: recorded[key] for key in ("paramsSha256", "manifestSha256") if key in recorded}
        check_write()
        record_phase("ready", mode="fixed", error=None, lastResetAt=datetime.now(timezone.utc).isoformat(),
                     catalogFingerprint=fingerprint, **hashes)
        return {
            "passed": True, "mode": "fixed", "dataCounts": counts,
            "preservedPVCs": sorted(expected), "catalogFingerprint": fingerprint,
        }
    except Exception as error:
        try:
            check_write()
            record_phase("restore-failed", error=str(error))
        except Exception as diagnostic:
            error.add_note(f"Could not record restore-failed: {diagnostic}")
        raise
