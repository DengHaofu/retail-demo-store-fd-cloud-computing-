"""为部署命令提供会话，管理操作锁并保存执行结果和诊断证据。"""
from __future__ import annotations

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

from lib.kubernetes import Cluster
from cli.services import ControllerUnavailable, ScaleRejected, ServiceError, images, require, state
from cli.services.shared import guard
from cli.services.shared.settings import ProjectSettings, REPO_ROOT
from cli.services.runtime import Session
from cli.services.manifests import Catalog, load_catalog
from lib.storage import write_json_atomic

DeploymentError = ServiceError


def utc() -> datetime:
    return datetime.now(timezone.utc)


def command_run(command: str, function):
    """在独立的部署上下文中执行命令，将结果或失败信息写入 result.json。"""
    env = DeployContext(command)
    try:
        # 在获取 Lease 前检查镜像存储。即使旧环境未满足镜像要求，也应能查看状态和停机。
        if command not in ("status", "status-check", "stop"):
            images.check_image_store(env.docker_run)
        result = function(env)
        if isinstance(result, dict):
            if "evidence" not in result:
                result["evidence"] = env.evidence_rel()
            if "version" not in result:
                # 部署后可能切换过工作区，因此只从部署记录中补充身份字段。
                recorded = result["recordedState"] if "recordedState" in result else env.state()
                mode = result.get("finalState", {}).get("mode", result.get("mode"))
                for field, value in state.deployment_identity(mode, recorded).items():
                    result.setdefault(field, value)
            env.save_result(result)
        return result
    except Exception as error:
        try:
            error.evidence = env.evidence_rel()  # type: ignore[attr-defined]
            env.save_result({"passed": False, "error": str(error), "evidence": env.evidence_rel()})
            if isinstance(error, guard.LeaseLost) or env.lease_lost:
                env.save("rejection", {"reason": "lease_lost"})
            elif isinstance(error, guard.LeaseBusy):
                env.save("lease-busy", {"reason": "lease_busy"})
            elif isinstance(error, ScaleRejected):
                env.save("rejection", {"reason": "scale_rejected"})
            elif isinstance(error, ControllerUnavailable):
                env.save("rejection", {"reason": "controller_unavailable"})
        except Exception:
            pass
        raise


class DeployContext:
    """在同一条命令中复用 Session，并从渲染后的清单中读取业务命名空间。"""

    def __init__(self, command: str, config_path: Path | None = None) -> None:
        self.session = Session(config_path, deployment=True, trace=self._trace)
        settings = self.settings
        stamp = utc().strftime("%Y%m%dT%H%M%S%fZ")
        slug = command.replace(" ", "-")
        self.evidence = settings.resolve(settings.local["evidenceDir"]) / f"{stamp}-{slug}"
        self.evidence.mkdir(parents=True)
        docker_context = str(settings.cluster_config["docker"]["context"])
        self.docker = ["docker", "--context", docker_context]
        self.env = dict(os.environ, DOCKER_CONTEXT=docker_context)
        self.seq = 0
        self._log_lock = threading.Lock()
        self._lease = None
        self.lease_lost = False
        self._catalog = None

    # ------------------------------------------------------------------ 基本属性
    @property
    def settings(self) -> ProjectSettings:
        return self.session.settings

    @property
    def cluster(self) -> Cluster:
        return self.session.cluster

    @property
    def namespace(self) -> str:
        return self.catalog().namespace

    def catalog(self) -> Catalog:
        """首次调用时渲染商城清单并缓存资源目录，后续调用复用该目录。"""
        if self._catalog is None:
            self._catalog = load_catalog(self.settings, self.cluster)
        return self._catalog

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
        """将最终结果写入固定的 result.json，覆盖同名文件。"""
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
        return guard.validate_cluster(self.cluster, self.settings.cluster_config)

    # ------------------------------------------------------------------ 端口转发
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
        except Exception as error:
            # 交接失败的恢复步骤也可能失锁。保留最初的异常，同时阻止调用方继续写。
            if not isinstance(error, guard.LeaseLost):
                try:
                    lock.check()
                except guard.LeaseLost as lost:
                    self.lease_lost = True
                    error.add_note(str(lost))
            raise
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
