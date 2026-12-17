"""操作锁与状态记录：deploy / stop / restore / scale 共用同一个集群 Lease。"""
from __future__ import annotations

import json
import time
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from threading import Event, Thread
from uuid import uuid4

from lib.kubernetes import Cluster, KubernetesError, quantity

from . import OWNER, ServiceError, require
from .settings import ProjectSettings


def _utc() -> datetime:
    return datetime.now(timezone.utc)


def ensure_namespace(cluster: Cluster, name: str, *, check_write: Callable[[], None] | None = None) -> None:
    """校验归属，缺失时仅在获得写入资格后创建命名空间。"""
    existing = cluster.get_optional("namespace", name)
    if existing:
        require(all(existing["metadata"].get("labels", {}).get(k) == v for k, v in OWNER.items()),
                f"Namespace ownership mismatch: {name}")
        return
    obj = {"apiVersion": "v1", "kind": "Namespace",
           "metadata": {"name": name, "labels": OWNER}}
    try:
        if check_write is not None:
            check_write()
        cluster.create(obj)
    except KubernetesError:
        existing = cluster.get_optional("namespace", name)
        require(existing and all(existing["metadata"].get("labels", {}).get(k) == v for k, v in OWNER.items()),
                f"Cannot establish namespace ownership: {name}")


def validate_cluster(cluster: Cluster, cluster_config: Mapping) -> list[dict]:
    """只读复核节点身份、可分配资源和就绪条件，失配则拒绝写操作。"""
    nodes = cluster.nodes()
    require({node["metadata"]["name"] for node in nodes} == {node["name"] for node in cluster_config["nodes"]},
            "Cluster node identity changed")
    for node in nodes:
        spec = next(item for item in cluster_config["nodes"] if item["name"] == node["metadata"]["name"])
        budget = cluster_config["budget"]
        expected_cpu = Decimal(str(spec["cpus"])) - quantity(budget["systemReserved"]["cpu"]) - quantity(budget["kubeReserved"]["cpu"])
        expected_memory = (spec["memoryMiB"] * 1024**2
                           - quantity(budget["systemReserved"]["memory"])
                           - quantity(budget["kubeReserved"]["memory"])
                           - quantity(budget["evictionHard"]["memory.available"]))
        allocatable = node["status"]["allocatable"]
        require(quantity(allocatable["cpu"]) == expected_cpu and quantity(allocatable["memory"]) == expected_memory,
                "Allocatable correction lost")
        require(any(condition["type"] == "Ready" and condition["status"] == "True"
                    for condition in node["status"]["conditions"]), "Node not Ready")
    return nodes


class OperationLock:
    """集群 Lease 操作锁；续租失败或被发现抢占时停止写入。"""

    def __init__(self, cluster: Cluster, settings: ProjectSettings, namespace: str,
                 *, log: Callable[[str], None]) -> None:
        self.cluster = cluster
        self.settings = settings
        self.namespace = namespace
        self.control_ns = settings.control_ns
        self.log = log
        self.name = str(settings.control_plane["leaseName"])
        self.lease_seconds = int(settings.control_plane["leaseSeconds"])
        self.renew_seconds = int(settings.control_plane["renewSeconds"])
        self.holder = str(uuid4())
        self._last_success = 0.0
        self._error: str | None = None
        self._stop = Event()
        self._thread: Thread | None = None
        self._held = False

    def acquire(self, *, timeout_seconds: float | None = None) -> None:
        """获取锁；已有有效持有者时立即拒绝，不等待。"""
        deadline = time.monotonic() + (timeout_seconds or 0)
        while True:
            validate_cluster(self.cluster, self.settings.cluster_config)
            existing_business = self.cluster.get_optional("namespace", self.namespace)
            if existing_business:
                ensure_namespace(self.cluster, self.namespace)
            ensure_namespace(self.cluster, self.control_ns)
            try:
                self._take()
                break
            except ServiceError as error:
                if "holds the cluster Lease" not in str(error):
                    raise
                if time.monotonic() >= deadline:
                    raise
                time.sleep(1)
        self._held = True
        self._last_success = time.monotonic()
        self._error = None
        self._stop.clear()
        self._thread = Thread(target=self._renew, name="environment-lease", daemon=True)
        self._thread.start()

    def _lease(self) -> dict | None:
        return self.cluster.get_optional("lease", self.name, self.control_ns)

    def _take(self) -> None:
        existing = self._lease()
        if existing:
            require(all(existing["metadata"].get("labels", {}).get(k) == v for k, v in OWNER.items()),
                    "Foreign Lease")
            spec = existing.get("spec", {})
            stamp = spec.get("renewTime") or spec.get("acquireTime")
            expiry = None
            if stamp:
                expiry = datetime.fromisoformat(stamp.replace("Z", "+00:00")) + timedelta(
                    seconds=int(spec.get("leaseDurationSeconds", 60)))
            if spec.get("holderIdentity") and expiry and expiry > _utc():
                raise ServiceError("Another environment operation holds the cluster Lease")
        lease = {
            "apiVersion": "coordination.k8s.io/v1",
            "kind": "Lease",
            "metadata": {"name": self.name, "namespace": self.control_ns, "labels": OWNER},
            "spec": {
                "holderIdentity": self.holder,
                "leaseDurationSeconds": self.lease_seconds,
                "acquireTime": _utc().isoformat(),
                "renewTime": _utc().isoformat(),
            },
        }
        if existing:
            lease["metadata"]["resourceVersion"] = existing["metadata"]["resourceVersion"]
            self.cluster.replace(lease)
        else:
            self.cluster.create(lease)

    def _renew(self) -> None:
        while not self._stop.wait(self.renew_seconds):
            try:
                current = self._lease()
                require(current and current["spec"].get("holderIdentity") == self.holder,
                        "Lease taken by another operation")
                current["spec"]["renewTime"] = _utc().isoformat()
                self.cluster.replace(current)
                self._last_success = time.monotonic()
            except Exception as error:  # 续租失败后，超时前仍允许收尾
                if "another operation" in str(error) or time.monotonic() - self._last_success >= self.lease_seconds:
                    self._error = str(error)
                    return

    def check(self) -> None:
        """长任务每个阶段前检查；租约丢失必须停止写入。"""
        if not self._held:
            raise ServiceError("Cluster Lease is not held")
        require(not self._error and time.monotonic() - self._last_success < self.lease_seconds,
                f"Cluster Lease lost; stopping writes: {self._error}")

    def release(self) -> None:
        if not self._held:
            return
        self._held = False
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=35)
        if self._error or time.monotonic() - self._last_success >= self.lease_seconds:
            return
        try:
            current = self._lease()
            if current and current["spec"].get("holderIdentity") == self.holder:
                current["spec"]["holderIdentity"] = ""
                current["spec"]["renewTime"] = _utc().isoformat()
                self.cluster.replace(current)
        except Exception as error:
            self.log(f"Lease release could not complete: {error}")

    def __enter__(self) -> "OperationLock":
        self.acquire()
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        self.release()


def _state_object(settings: ProjectSettings, value: dict) -> dict:
    name = str(settings.control_plane["stateConfigMap"])
    return {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {"name": name, "namespace": settings.control_ns, "labels": OWNER},
        "data": {"state": json.dumps(value, ensure_ascii=False, sort_keys=True)},
    }


def read_state(cluster: Cluster, settings: ProjectSettings) -> dict:
    """只读操作记录。未安装返回空字典，损坏的状态不可用于部署。"""
    if not cluster.get_optional("namespace", settings.control_ns):
        return {}
    existing = cluster.get_optional("configmap", str(settings.control_plane["stateConfigMap"]), settings.control_ns)
    if not existing:
        return {}
    raw = (existing.get("data") or {}).get("state", "{}")
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as error:
        raise ServiceError(f"Corrupt environment state: {error}") from error
    require(isinstance(value, dict), "Corrupt environment state: expected an object")
    return value


def write_state(cluster: Cluster, settings: ProjectSettings, check_write: Callable[[], None],
                phase: str, **details: object) -> dict:
    """记录阶段与诊断字段；必须持有 Lease。"""
    check_write()
    previous = read_state(cluster, settings)
    if "mode" in details and details["mode"] != previous.get("mode"):
        # Stopping/restoring can change the owner without deploying the new mode.
        previous.pop("paramsSha256", None)
        previous.pop("manifestSha256", None)
        previous.pop("controllerConfigSha256", None)
        previous.pop("controllerImageDigest", None)
    value = {**previous, **details, "phase": phase, "updatedAt": _utc().isoformat()}
    check_write()
    cluster.apply([_state_object(settings, value)], dry_run=False)
    return value
