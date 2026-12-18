"""用独立配置调用公开 CLI，为不能经 CLI 完成的夹具操作提供租约和证据。"""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path

from cli.services import ServiceError, images, manifests, probes, require, rollout
from cli.services.runtime import Session
from cli.services.shared import guard
from cli.services.shared.settings import COURSE_ROOT, SRC_ROOT, ProjectSettings
from lib.storage import read_json, write_json_atomic


def _check_target(settings: ProjectSettings, confirmed: str) -> None:
    """拒绝在共享商城或使用共享部署记录的目录中启动。"""
    require(confirmed.startswith("dev-") and len(confirmed) > 4
            and confirmed == manifests.overlay_namespace(settings) and confirmed != settings.control_ns,
            "Confirm the isolated dev- business namespace from the overlay")
    name = settings.control_plane["stateConfigMap"]
    require(isinstance(name, str) and name.startswith("dev-") and len(name) > 4,
            "Use a dedicated dev- stateConfigMap for integration")


def _snapshot(settings: ProjectSettings, root: Path) -> Path:
    """冻结源码与部署配置，子进程只能改副本。kubeconfig 和 kind 仍从本机原路径读取。"""
    ignore = shutil.ignore_patterns("__pycache__", ".local", ".evidence", "private", "kubeconfig")
    shutil.copytree(SRC_ROOT, root / "src", ignore=ignore)
    deployment = root / "deploy"
    shutil.copytree(settings.deploy_dir, deployment, ignore=ignore)
    index = deployment / "index.json"
    # CLI 的证据路径相对其 REPO_ROOT（临时源码根目录的父目录，即本次验收目录）。
    write_json_atomic(index, {**settings.index, "clusterConfig": "cluster.json", "localConfig": "local.json"})
    write_json_atomic(deployment / "local.json", {"evidenceDir": str(root.parent / "commands")})
    cluster = settings.cluster_config
    write_json_atomic(deployment / "cluster.json", {
        **cluster,
        "kind": {**cluster["kind"], "binary": str(COURSE_ROOT / cluster["kind"]["binary"])},
        "workspace": {**cluster["workspace"], "stateDir": str(settings.kubeconfig_path.parents[1])},
    })
    return index


def _read_only(*args, **kwargs):
    raise ServiceError("Verification cannot mutate the deployment")


@contextmanager
def _process(args, **kwargs):
    """采样、转发或用户中断时都回收本地进程，保留最早的异常。"""
    process = subprocess.Popen(args, **kwargs)
    failure = None
    try:
        yield process
    except BaseException as error:
        failure = error
        raise
    finally:
        try:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
        except Exception as cleanup:
            if failure is None:
                raise
            failure.add_note(f"Cannot stop subprocess: {cleanup}")


@contextmanager
def open_platform(settings: ProjectSettings, confirmed: str, evidence: Path) -> Iterator[Platform]:
    _check_target(settings, confirmed)
    with tempfile.TemporaryDirectory(dir=evidence, prefix="course-") as temp:
        root = Path(temp)
        session = Session(_snapshot(settings, root), deployment=True)
        _check_target(session.settings, confirmed)
        require(session.settings.control_plane_path.is_relative_to(root / "deploy")
                and session.settings.image_lock_path.is_relative_to(root / "deploy"),
                "Integration requires private copies of control settings and image lock")
        yield Platform(session, confirmed, evidence, settings.cluster_config_path)


class Platform:
    def __init__(self, session: Session, confirmed: str, evidence: Path, cluster_config_path: Path):
        self.settings = session.settings
        self.cluster = session.cluster
        self.catalog = manifests.load_catalog(self.settings, self.cluster)
        self.namespace = self.catalog.namespace
        require(self.namespace == confirmed, "Rendered business namespace changed")
        self.cluster_config_path = cluster_config_path
        self.src = self.settings.deploy_dir.parent / "src"
        self.evidence = evidence
        self.env = dict(os.environ, DOCKER_CONTEXT=self.settings.cluster_config["docker"]["context"],
                        PYTHONIOENCODING="utf-8", PYTHONPATH=str(self.src))
        self.tools = probes.ProbeTools(
            cluster=self.cluster, namespace=self.namespace, check_lease=self.check_lease,
            forward=self._forward, save=self.save, write_text=self._write_text,
        )
        self._lease: guard.OperationLock | None = None
        self._blocked = False
        self._seq = 0
        self._control = rollout.Control(
            cluster=self.cluster, namespace=self.namespace, control_plane=self.settings.control_plane,
            targets=self.settings.targets, params=self.settings.params, check_lease=_read_only, save=self.save,
            tools=images.image_tools(self.settings, self.catalog.container_images, docker_run=self.docker_run,
                                     run_logged=self.run_logged, log=self.log, save=self.save, check_lease=_read_only),
        )

    @staticmethod
    def log(message: str) -> None:
        print(message, file=sys.stderr, flush=True)

    def _path(self, name: str) -> Path:
        self._seq += 1
        return self.evidence / f"{self._seq:03d}-{name}"

    def save(self, name: str, value: object) -> object:
        write_json_atomic(self._path(f"{name}.json"), value)
        return value

    def _write_text(self, name: str, text: str) -> Path:
        path = self._path(name)
        path.write_text(text, encoding="utf-8")
        return path

    def verify_fixed(self) -> dict:
        """状态检查后另核对当前固定基线、镜像和部署身份，不用运行健康替代部署一致性。"""
        images.check_image_store(self.docker_run)
        status = self.cli("status", "--check")
        record = status["recordedState"]
        require(status.get("passed") is True and status.get("checks") and status["mode"] == "fixed"
                and record.get("phase") == "ready", "Integration requires a ready fixed deployment")
        expected = manifests.render_manifest(
            "fixed", images.locked_images(self._control.tools), catalog=self.catalog, control=self._control,
            version=self.settings.upstream["tag"],
        )
        require(all(record.get(k) == v for k, v in expected.identity.items()),
                "The recorded deployment does not match this integration environment")
        result = rollout.verify_deployment(rollout.Rollout(
            control=self._control, catalog=self.catalog, validate_cluster=self.validate_cluster,
            snapshot=lambda: status, read_state=lambda: record, ensure_table=_read_only,
            ensure_namespace=_read_only, record_phase=_read_only,
        ))
        require(result["mode"] == "fixed", "Control mode changed during verification")
        return result

    def validate_cluster(self) -> list[dict]:
        return guard.validate_cluster(self.cluster, self.settings.cluster_config)

    def metrics_available(self) -> bool:
        return rollout.metrics_available(self._control)

    def ensure_writable(self) -> None:
        require(not self._blocked, "Write authority lost, refusing further changes")

    def check_lease(self) -> None:
        self.ensure_writable()
        require(self._lease is not None, "Fixture write outside mutation")
        try:
            self._lease.check()
        except Exception:
            self._blocked = True
            raise

    @contextmanager
    def mutation(self, *, mode: str = "fixed") -> Iterator[None]:
        """仅在夹具写入时持锁。竞争测试以外的 CLI 写入由其子进程自行持锁。"""
        self.ensure_writable()
        require(self._lease is None, "Nested integration mutation")
        lock = guard.OperationLock(self.cluster, self.settings, self.namespace, log=self.log)
        try:
            lock.acquire()
        except Exception:
            self._blocked = True
            raise
        self._lease = lock
        try:
            self.check_lease()
            # CLI 与夹具分别持锁，交接间隙可能发生模式切换。漂移时禁止执行逆操作。
            self._blocked = True
            recorded = guard.read_state(self.cluster, self.settings)
            require(recorded.get("phase") == "ready" and recorded.get("mode") == mode
                    and rollout.live_mode(self._control) == mode, "Control mode changed before fixture operation")
            self._blocked = False
            self.check_lease()
            yield
        except BaseException as error:
            try:
                self.check_lease()
            except Exception as lost:
                error.add_note(str(lost))
            raise
        else:
            self.check_lease()
        finally:
            self._lease = None
            lock.release()

    def _refusal(self, error: dict) -> str | None:
        directory = (self.evidence / error["evidence"]).resolve()
        require(directory.is_relative_to(self.evidence / "commands") and directory.is_dir(),
                "Unexpected CLI evidence path")
        busy = directory / "lease-busy.json"
        if busy.is_file():
            require(read_json(busy) == {"reason": "lease_busy"}, "Invalid busy evidence")
            return "lease_busy"
        rejection = directory / "rejection.json"
        if rejection.is_file():
            reason = read_json(rejection)["reason"]
            require(reason in ("lease_lost", "scale_rejected", "controller_unavailable"),
                    "Invalid rejection evidence")
            return reason
        return None

    def _invoke(self, args: Sequence[str], *, rejection: str | None = None) -> dict:
        command = " ".join(args[:2]) if args[0] in ("query", "load") else args[0]
        writing = args[0] not in ("status", "query", "events")
        if writing:
            self.ensure_writable()
            if rejection == "lease_busy":
                self.check_lease()
            else:
                require(self._lease is None, "Release the fixture lease before running the CLI")
            # 超时、中断或无法判断子进程结果时不再写入，防止收尾覆盖新控制方。
            self._blocked = True
        result = subprocess.run(
            [sys.executable, "-B", "-m", "cli", *args], cwd=self.src, env=self.env, capture_output=True,
            text=True, encoding="utf-8", timeout=90 if rejection == "lease_busy" else 1800,
        )
        self.save("cli", {"args": list(args), "exitCode": result.returncode,
                          "stdout": result.stdout, "stderr": result.stderr})
        payload = json.loads(result.stdout)
        require(isinstance(payload, dict) and payload.get("schemaVersion") == 1
                and payload.get("command") == command, f"Invalid CLI response for {command}")
        if result.returncode == 0 and payload.get("ok") is True:
            require(rejection is None, f"Expected a runtime refusal: {rejection}")
        else:
            error = payload.get("error") or {}
            require(result.returncode == 1 and payload.get("ok") is False and error.get("code") == "runtime"
                    and error.get("evidence"), f"CLI {command} failed: {error}")
            reason = self._refusal(error)
            if writing and reason not in ("lease_busy", "lease_lost"):
                # 业务失败（例如伸缩后等待超时）仍允许后续通过 CLI 重新持锁回退。
                self._blocked = False
            require(rejection and reason == rejection, f"CLI {command} failed: {error}")
        if writing:
            self._blocked = False
        return payload

    def cli(self, *args: str) -> dict:
        return self._invoke(args)

    def compete(self) -> dict:
        with self.mutation(mode="hpa"):
            return self._invoke(("deploy", "fixed"), rejection="lease_busy")

    def reject_scale(self, service: str, count: int) -> dict:
        return self._invoke(("scale", "--service", service, "--replicas", str(count)), rejection="scale_rejected")

    def reject_missing(self) -> dict:
        """修改临时副本内的配置，使用正常的 deploy 入口验证缺失的 B2 依赖。"""
        path = self.settings.control_plane_path
        original = read_json(path)
        try:
            write_json_atomic(path, {**original, "controller": {}})
            return self._invoke(("deploy", "autoscaler"), rejection="controller_unavailable")
        finally:
            write_json_atomic(path, original)

    def run_logged(self, args: Sequence[str], *, timeout: float = 120, stdin: str | None = None) -> str:
        result = subprocess.run(args, timeout=timeout, input=stdin, env=self.env,
                                capture_output=True, text=True, encoding="utf-8", errors="replace")
        self.save("host", {"args": list(args), "exitCode": result.returncode,
                           "stdout": result.stdout, "stderr": result.stderr})
        require(not result.returncode, f"{args[0]} failed: {result.stderr[-1000:]}")
        return result.stdout

    def docker_run(self, *args: str, **kwargs) -> str:
        return self.run_logged(["docker", "--context", self.env["DOCKER_CONTEXT"], *args], **kwargs)

    def correct_budget(self) -> str:
        script = COURSE_ROOT / "skills/kind-cluster/scripts/kind_cluster.py"
        return self.run_logged([sys.executable, "-B", str(script), "correct",
                                "--config", str(self.cluster_config_path)], timeout=300)

    def run_load(self, label: str, args: list[str], tick: Callable[[], None]) -> tuple[int, str]:
        path = self._path(label + "-load.log")
        with path.open("w", encoding="utf-8") as log, _process(
            args, stdout=log, stderr=subprocess.STDOUT, env=self.env,
        ) as process:
            deadline = time.monotonic() + 300
            while process.poll() is None:
                require(time.monotonic() < deadline, "Diagnostic load timed out")
                tick()
        return process.returncode, path.read_text(encoding="utf-8")

    @contextmanager
    def _forward(self, resource: str = "service/ui", remote: int = 80) -> Iterator[str]:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        args = [*self.cluster.base_args(), "-n", self.namespace, "port-forward",
                "--address=127.0.0.1", resource, f"{port}:{remote}"]
        with self._path("forward.log").open("w", encoding="utf-8") as log, _process(
            args, stdout=log, stderr=subprocess.STDOUT, env=self.env,
        ) as process:
            for _ in range(150):
                require(process.poll() is None, "Port forwarding exited early")
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                        break
                except OSError:
                    time.sleep(0.2)
            else:
                raise ServiceError("Port forwarding timed out")
            yield f"http://127.0.0.1:{port}"
