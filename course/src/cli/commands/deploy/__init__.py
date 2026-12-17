"""部署命令共用的执行上下文，组合 Session 并管理证据、操作锁与状态。"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from lib.config import sha256_file
from lib.kubernetes import Cluster
from lib.kubernetes.images import require_containerd
from cli.services import ServiceError, guard, require
from cli.services.settings import (MODES as MODES, ProjectSettings, REPO_ROOT, COURSE_ROOT,
                                   SRC_ROOT as SRC_ROOT, mode_name)
from cli.services.runtime import Session
from cli.services.manifests import Catalog, render_raw
from lib.storage import write_json_atomic

DeploymentError = ServiceError


def utc() -> datetime:
    return datetime.now(timezone.utc)


def command_run(command: str, function):
    """构造 DeployContext 并执行；最终结果与失败都写规范 result.json。"""
    env = DeployContext(command)
    try:
        # Check before taking the Lease. Keep diagnostics and shutdown available on old installations.
        if command not in ("status", "stop"):
            driver_status = env.docker_run("info", "--format", "{{json .DriverStatus}}")
            try:
                require_containerd(json.loads(driver_status))
            except (ValueError, RuntimeError) as error:
                raise DeploymentError(str(error)) from error
        result = function(env)
        if isinstance(result, dict):
            if "evidence" not in result:
                result["evidence"] = env.evidence_rel()
            if "version" not in result:
                # A checkout may have changed since deployment. Report only recorded identity.
                recorded = result["recordedState"] if "recordedState" in result else env.state()
                mode = result.get("finalState", {}).get("mode", result.get("mode"))
                if mode is None or recorded.get("mode") == mode:
                    for field in ("version", "digest", "paramsSha256", "manifestSha256",
                                  "controllerImageDigest", "controllerConfigSha256"):
                        if field in recorded:
                            result.setdefault(field, recorded[field])
            env.save_result(result)
        return result
    except Exception as error:
        try:
            error.evidence = env.evidence_rel()  # type: ignore[attr-defined]
            env.save_result({"passed": False, "error": str(error), "evidence": env.evidence_rel()})
        except Exception:
            pass
        raise


class DeployContext:
    """一次部署相关命令的执行上下文，业务命名空间以渲染后的清单为准。"""

    def __init__(self, command: str, config_path: Path | None = None) -> None:
        self.command = command
        self.session = Session(config_path, deployment=True, trace=self._trace)
        settings = self.settings
        self.config_path = self.session.config_path
        self.deploy_dir = settings.deploy_dir
        self.config = settings.index
        self.cluster_config_path = settings.cluster_config_path
        self.cluster_config = settings.cluster_config
        self.local_path, self.local = settings.local_path, settings.local
        self.base_manifest, self.overlay = settings.base_manifest, settings.overlay
        self.image_lock_path, self.upstream = settings.image_lock_path, settings.upstream
        self.control_plane_path, self._control_plane = settings.control_plane_path, settings.control_plane
        self.metrics_path = settings.metrics_path
        self.targets_path = settings.targets_path

        stamp = utc().strftime("%Y%m%dT%H%M%S%fZ")
        slug = command.replace(" ", "-")
        self.evidence = self.resolve(self.local["evidenceDir"]) / f"{stamp}-{slug}"
        self.evidence.mkdir(parents=True)
        self.context = self.session.context
        self.kubeconfig_path = self.session.kubeconfig_path
        self.kind_binary = COURSE_ROOT / str(self.cluster_config["kind"]["binary"])
        self.docker = ["docker", "--context", str(self.cluster_config["docker"]["context"])]
        self.env = dict(os.environ, DOCKER_CONTEXT=str(self.cluster_config["docker"]["context"]))
        self.seq = 0
        self._log_lock = threading.Lock()
        self._lease = None
        self._catalog = None

    # ------------------------------------------------------------------ 基本属性
    @property
    def settings(self) -> ProjectSettings:
        return self.session.settings

    @property
    def cluster(self) -> Cluster:
        return self.session.cluster

    def resolve(self, path: object) -> Path:
        """解析相对 index.json 的路径。"""
        return self.settings.resolve(path)

    @property
    def namespace(self) -> str:
        return self.catalog().namespace

    @property
    def control_plane(self) -> Mapping[str, object]:
        return self._control_plane

    @property
    def metrics_config(self) -> Mapping[str, object]:
        return self.session.metrics_config

    @property
    def control_ns(self) -> str:
        return self.session.control_ns

    @property
    def reservation(self) -> str:
        return str(self._control_plane["reservationDeployment"])

    @property
    def controller(self) -> str:
        return self.session.controller

    @property
    def targets(self) -> list[str]:
        return list(self.session.targets)

    def params(self, mode: str) -> Mapping[str, object]:
        name = mode_name(mode)
        return self.settings.params(name)

    def catalog(self):
        """渲染后的商城对象目录；缓存一次，供命令派生集合与卷映射。"""
        if self._catalog is None:
            self._catalog = Catalog(render_raw(self.settings, self.cluster))
        return self._catalog

    @property
    def business_services(self) -> list[str]:
        return self.catalog().business_services

    @property
    def workloads(self) -> list[Mapping[str, object]]:
        return self.catalog().workloads

    @property
    def restore_volumes(self) -> list[Mapping[str, str]]:
        return self.catalog().restore_volumes

    @property
    def container_images(self) -> list[Mapping[str, str]]:
        return self.catalog().container_images

    @property
    def quota(self) -> Mapping:
        return self.catalog().quota

    @property
    def baseline_replicas(self) -> Mapping[str, int]:
        return self.catalog().baseline_replicas

    def evidence_rel(self) -> str:
        return str(self.evidence.relative_to(REPO_ROOT))

    def log(self, message: str) -> None:
        print(message, file=sys.stderr, flush=True)

    # ------------------------------------------------------------------ 日志与证据
    def _trace(self, args: Sequence[str], stdout: str, stderr: str, code: int) -> None:
        label = Path(args[0]).stem if args else "command"
        with self._log_lock:
            self.seq += 1
            sequence = self.seq
        text = [f"$ {' '.join(str(a) for a in args)}", stdout, stderr, f"[exit {code}]"]
        (self.evidence / f"{sequence:03d}-{label}.log").write_text("\n".join(text), encoding="utf-8")

    def run_logged(self, args: Sequence[str], *, stdin: str | None = None,
                   timeout: float = 120, env: Mapping[str, str] | None = None) -> str:
        """执行 docker/kind 等宿主命令并写入证据日志。"""
        label = Path(str(args[0])).stem if args else "command"
        with self._log_lock:
            self.seq += 1
            sequence = self.seq
        log = self.evidence / f"{sequence:03d}-{label}.log"
        try:
            result = subprocess.run(
                [str(a) for a in args], input=stdin, capture_output=True, text=True,
                encoding="utf-8", timeout=timeout, env=dict(env or self.env),
            )
        except subprocess.TimeoutExpired as error:
            log.write_text(f"$ {' '.join(str(a) for a in args)}\n[timeout after {timeout}s]\n"
                           f"stdout={error.stdout!r}\nstderr={error.stderr!r}\n", encoding="utf-8")
            raise DeploymentError(f"Command timed out; see {log.relative_to(REPO_ROOT)}") from error
        log.write_text("\n".join([
            f"$ {' '.join(str(a) for a in args)}", result.stdout, result.stderr, f"[exit {result.returncode}]",
        ]), encoding="utf-8")
        if result.returncode:
            raise DeploymentError(
                f"Command failed ({result.returncode}); {log.relative_to(REPO_ROOT)}\n{(result.stderr or result.stdout)[-1500:]}"
            )
        return result.stdout

    def docker_run(self, *args: str, timeout: float = 120, stdin: str | None = None) -> str:
        return self.run_logged([*self.docker, *args], timeout=timeout, stdin=stdin)

    def save(self, name: str, value: object) -> object:
        path = self.evidence / f"{name}.json"
        if path.exists():
            path = self.evidence / f"{name}-{time.monotonic_ns()}.json"
        write_json_atomic(path, value)
        return value

    def save_result(self, value: object) -> object:
        """规范结果文件：覆盖写 result.json，避免与快照混淆。"""
        write_json_atomic(self.evidence / "result.json", value)
        return value

    def write_text(self, name: str, text: str) -> Path:
        path = self.evidence / name
        path.write_text(text, encoding="utf-8")
        return path

    # ------------------------------------------------------------------ 集群校验
    def ensure_namespace(self, name: str) -> None:
        guard.ensure_namespace(self.cluster, name, check_write=self.check_lease)

    def validate_cluster(self) -> list[dict]:
        return guard.validate_cluster(self.cluster, self.cluster_config)

    # ------------------------------------------------------------------ 端口转发与 Kind
    @contextmanager
    def forward(self, resource: str = "service/ui", remote: int = 80) -> Iterator[str]:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = int(sock.getsockname()[1])
        log_path = self.evidence / f"forward-{port}.log"
        with log_path.open("w", encoding="utf-8") as log:
            process = subprocess.Popen(
                self.cluster.base_args() + ["-n", self.namespace, "port-forward",
                                            "--address=127.0.0.1", resource, f"{port}:{remote}"],
                stdout=log, stderr=subprocess.STDOUT, env=self.env,
            )
            try:
                for _ in range(150):
                    if process.poll() is not None:
                        raise DeploymentError(f"Port-forward exited; see {log_path.relative_to(REPO_ROOT)}")
                    try:
                        with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                            break
                    except OSError:
                        time.sleep(0.2)
                else:
                    raise DeploymentError(f"Port-forward readiness timed out; see {log_path.relative_to(REPO_ROOT)}")
                yield f"http://127.0.0.1:{port}"
            finally:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()

    def kind_load(self, images: Sequence[str], nodes: Sequence[str] | None = None) -> dict[str, str]:
        require(self.kind_binary.is_file(), f"kind binary missing: {self.kind_binary}")
        require(sha256_file(self.kind_binary) == self.cluster_config["kind"]["sha256"],
                "kind binary digest changed")
        workers = list(nodes or [node["name"] for node in self.cluster_config["nodes"] if node["role"] == "worker"])
        self.log(f"Importing {len(images)} images into {','.join(workers)}")
        from lib.kubernetes.images import load_archive

        def run_kind(*args, **kwargs):
            self.check_lease()
            return self.run_logged([str(self.kind_binary), *args], **kwargs)

        try:
            return load_archive(
                self.docker_run,
                run_kind,
                list(images), str(self.cluster_config["cluster"]["name"]), workers,
                timeout=float(self.cluster_config["timeouts"].get("imageLoadSeconds", 180)),
                record=lambda facts: self.save("image-transport", facts),
            )
        except RuntimeError as error:
            raise DeploymentError(str(error)) from error

    # ------------------------------------------------------------------ 操作锁与状态
    @contextmanager
    def mutation(self) -> Iterator[None]:
        if self._lease is not None:
            self.check_lease()
            yield
            return
        lock = guard.OperationLock(self.cluster, self.settings, self.namespace, log=self.log)
        lock.acquire()
        self._lease = lock
        try:
            yield
            self.check_lease()
        finally:
            self._lease = None
            lock.release()

    def check_lease(self) -> None:
        require(self._lease is not None, "Cluster Lease is not held")
        self._lease.check()

    def state(self, phase: str | None = None, **details: object) -> dict:
        if phase is None:
            return guard.read_state(self.cluster, self.settings)
        return guard.write_state(self.cluster, self.settings, self.check_lease, phase, **details)
