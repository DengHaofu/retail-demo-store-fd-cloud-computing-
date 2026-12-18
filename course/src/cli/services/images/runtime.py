"""将镜像导入 kind 节点，检查节点缓存并核对运行中的容器所用的镜像。"""
from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from lib.config import sha256_file
from lib.kubernetes.images import load_archive, require_containerd

from .. import ServiceError, require
from ..shared.settings import COURSE_ROOT, ProjectSettings


@dataclass(frozen=True)
class ImageTools:
    """只暴露镜像传输与核验需要的配置、执行器和记录回调。"""

    cluster_config: Mapping
    control_plane: Mapping
    metrics_config: Mapping
    image_lock_path: Path
    kind_binary: Path
    container_images: Sequence[Mapping]
    resolve: Callable[[object], Path]
    docker_run: Callable[..., str]
    run_logged: Callable[..., str]
    log: Callable[[str], None]
    save: Callable[[str, object], object]
    check_lease: Callable[[], None]

    def kind_load(self, images: Sequence[str], nodes: Sequence[str] | None = None) -> dict[str, str]:
        """将镜像导入指定节点，默认导入所有工作节点。Metrics Server 使用控制平面节点。"""
        check_kind(self)
        workers = ([node["name"] for node in self.cluster_config["nodes"] if node["role"] == "worker"]
                   if nodes is None else list(nodes))
        self.log(f"Importing {len(images)} images into {','.join(workers)}")

        def run_kind(*args, **kwargs):
            self.check_lease()
            return self.run_logged([str(self.kind_binary), *args], **kwargs)

        try:
            return load_archive(
                self.docker_run, run_kind, list(images), str(self.cluster_config["cluster"]["name"]), workers,
                timeout=float(self.cluster_config["timeouts"].get("imageLoadSeconds", 180)),
                record=lambda facts: self.save("image-transport", facts),
            )
        except RuntimeError as error:
            raise ServiceError(str(error)) from error


def image_tools(settings: ProjectSettings, container_images: Sequence[Mapping], *,
                docker_run: Callable[..., str], run_logged: Callable[..., str],
                log: Callable[[str], None], save: Callable[[str, object], object],
                check_lease: Callable[[], None], controller_available: bool = True) -> ImageTools:
    """为本次操作准备镜像工具。控制权验收可以模拟缺少控制器配置的情况，原配置保持不变。"""
    plane = settings.control_plane if controller_available else {**settings.control_plane, "controller": None}
    return ImageTools(
        cluster_config=settings.cluster_config, control_plane=plane,
        metrics_config=settings.metrics_config, image_lock_path=settings.image_lock_path,
        kind_binary=COURSE_ROOT / str(settings.cluster_config["kind"]["binary"]),
        container_images=container_images, resolve=settings.resolve,
        docker_run=docker_run, run_logged=run_logged, log=log, save=save, check_lease=check_lease,
    )


def check_image_store(docker_run: Callable[..., str]) -> None:
    """检查宿主机上的 Docker 是否使用 containerd 镜像存储。"""
    driver_status = docker_run("info", "--format", "{{json .DriverStatus}}")
    try:
        require_containerd(json.loads(driver_status))
    except (ValueError, RuntimeError) as error:
        raise ServiceError(str(error)) from error


def check_kind(tools: ImageTools) -> None:
    require(tools.kind_binary.is_file(), f"kind binary missing: {tools.kind_binary}")
    require(sha256_file(tools.kind_binary) == tools.cluster_config["kind"]["sha256"],
            "kind binary digest changed")


def inspect_image(tools: ImageTools, ref: str) -> dict:
    try:
        output = tools.docker_run("image", "inspect", ref)
    except ServiceError as error:
        raise ServiceError(f"Image missing locally: {ref}") from error
    return json.loads(output)[0]


def present(tools: ImageTools, ref: str) -> bool:
    try:
        tools.docker_run("image", "inspect", ref)
        return True
    except ServiceError:
        return False


def _node_cache(tools: ImageTools, node: str) -> dict[str, dict]:
    rows = json.loads(tools.docker_run("exec", node, "crictl", "images", "-o", "json"))["images"]
    return {tag.removeprefix("docker.io/"): row for row in rows for tag in row.get("repoTags") or []}


def node_images_ready(tools: ImageTools, locked: list[dict]) -> bool:
    """检查每个工作节点上的镜像标签是否都指向预期的配置摘要。"""
    if any(not re.fullmatch(r"sha256:[0-9a-f]{64}", item.get("configDigest") or "") for item in locked):
        return False
    for node in tools.cluster_config["nodes"]:
        if node["role"] != "worker":
            continue
        try:
            cache = _node_cache(tools, node["name"])
        except ServiceError:
            return False
        for expected in locked:
            if cache.get(expected["localRef"], {}).get("id") != expected["configDigest"]:
                return False
    return True


def verify_running_images(tools: ImageTools, locked: list[dict], workloads: list, pods: list) -> None:
    """核对工作负载和 Pod 的镜像引用，再根据节点的 CRI 记录检查镜像配置摘要和容器的 imageID。"""
    expected = {item["name"]: item for item in locked}
    cache = {}
    for workload in workloads:
        for container in workload["spec"]["template"]["spec"]["containers"]:
            name = container["name"]
            require(name in expected and container["image"] == expected[name]["localRef"],
                    f"Workload image drift: {name}")
    for pod in pods:
        node = pod["spec"]["nodeName"]
        if node not in cache:
            cache[node] = _node_cache(tools, node)
        running = {c["name"]: c["imageID"] for c in pod["status"].get("containerStatuses", [])}
        for container in pod["spec"]["containers"]:
            name, tag = container["name"], container["image"]
            row = cache[node].get(tag, {})
            require(name in expected and tag == expected[name]["localRef"] and row.get("id")
                    and row["id"] == expected[name].get("configDigest")
                    and running.get(name) in [row["id"], *(row.get("repoDigests") or [])],
                    f"Running image drift: {node}/{name}")
