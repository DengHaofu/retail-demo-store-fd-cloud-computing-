"""操作锁与状态记录：deploy / stop / restore / scale 共用同一个集群 Lease。"""
from __future__ import annotations

import json
import time
from datetime import datetime, timedelta
from threading import Event, Thread
from typing import TYPE_CHECKING
from uuid import uuid4

from . import OWNER, DeploymentError, require, utc

if TYPE_CHECKING:
    from . import DeployContext


class OperationLock:
    """集群 Lease 操作锁；续租失败或被发现抢占时停止写入。"""

    def __init__(self, env: "DeployContext") -> None:
        self.env = env
        self.name = str(env.control_plane["leaseName"])
        self.lease_seconds = int(env.control_plane["leaseSeconds"])
        self.renew_seconds = int(env.control_plane["renewSeconds"])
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
            self.env.validate_cluster()
            existing_business = self.env.cluster.get_optional("namespace", self.env.namespace)
            if existing_business:
                self.env.ensure_namespace(self.env.namespace)
            self.env.ensure_namespace(self.env.control_ns)
            try:
                self._take()
                break
            except DeploymentError as error:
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
        return self.env.cluster.get_optional("lease", self.name, self.env.control_ns)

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
            if spec.get("holderIdentity") and expiry and expiry > utc():
                raise DeploymentError("Another environment operation holds the cluster Lease")
        lease = {
            "apiVersion": "coordination.k8s.io/v1",
            "kind": "Lease",
            "metadata": {"name": self.name, "namespace": self.env.control_ns, "labels": OWNER},
            "spec": {
                "holderIdentity": self.holder,
                "leaseDurationSeconds": self.lease_seconds,
                "acquireTime": utc().isoformat(),
                "renewTime": utc().isoformat(),
            },
        }
        if existing:
            lease["metadata"]["resourceVersion"] = existing["metadata"]["resourceVersion"]
            self.env.cluster.replace(lease)
        else:
            self.env.cluster.create(lease)

    def _renew(self) -> None:
        while not self._stop.wait(self.renew_seconds):
            try:
                current = self._lease()
                require(current and current["spec"].get("holderIdentity") == self.holder,
                        "Lease taken by another operation")
                current["spec"]["renewTime"] = utc().isoformat()
                self.env.cluster.replace(current)
                self._last_success = time.monotonic()
            except Exception as error:  # 续租失败后，超时前仍允许收尾
                if "another operation" in str(error) or time.monotonic() - self._last_success >= self.lease_seconds:
                    self._error = str(error)
                    return

    def check(self) -> None:
        """长任务每个阶段前检查；租约丢失必须停止写入。"""
        if not self._held:
            raise DeploymentError("Cluster Lease is not held")
        require(not self._error and time.monotonic() - self._last_success < self.lease_seconds,
                f"Cluster Lease lost; stopping writes: {self._error}")

    def release(self) -> None:
        if not self._held:
            return
        self._held = False
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=35)
        try:
            current = self._lease()
            if current and current["spec"].get("holderIdentity") == self.holder:
                current["spec"]["holderIdentity"] = ""
                current["spec"]["renewTime"] = utc().isoformat()
                self.env.cluster.replace(current)
        except Exception as error:
            self.env.log(f"Lease release could not complete: {error}")

    def __enter__(self) -> "OperationLock":
        self.acquire()
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        self.release()


def _state_object(env: "DeployContext", value: dict) -> dict:
    name = str(env.control_plane["stateConfigMap"])
    return {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {"name": name, "namespace": env.control_ns, "labels": OWNER},
        "data": {"state": json.dumps(value, ensure_ascii=False, sort_keys=True)},
    }


def read_state(env: "DeployContext") -> dict:
    if not env.cluster.get_optional("namespace", env.control_ns):
        return {}
    existing = env.cluster.get_optional("configmap", str(env.control_plane["stateConfigMap"]), env.control_ns)
    if not existing:
        return {}
    raw = (existing.get("data") or {}).get("state", "{}")
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as error:
        raise DeploymentError(f"Corrupt environment state: {error}") from error
    return value if isinstance(value, dict) else {}


def write_state(env: "DeployContext", phase: str, **details: object) -> dict:
    """记录阶段与诊断字段；必须持有 Lease。"""
    env.check_lease()
    previous = read_state(env)
    if "mode" in details and details["mode"] != previous.get("mode"):
        # Stopping/restoring can change the owner without deploying the new mode.
        previous.pop("paramsSha256", None)
        previous.pop("manifestSha256", None)
        previous.pop("controllerConfigSha256", None)
        previous.pop("controllerImageDigest", None)
    value = {**previous, **details, "phase": phase, "updatedAt": utc().isoformat()}
    env.cluster.apply([_state_object(env, value)], dry_run=False)
    return value
