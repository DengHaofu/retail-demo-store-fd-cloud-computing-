"""商城和实验台镜像准备，所有宿主操作由调用方注入。"""
from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import NotRequired, TypedDict

from lib.config import load, sha256_file
from lib.kubernetes.images import capabilities, require_archive_support, pull
from lib.storage import write_json_atomic

from . import ServiceError, require


class PreparedImages(TypedDict):
    images: list[dict]
    controller: NotRequired[dict]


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
    kind_load: Callable[..., dict[str, str]]
    run_logged: Callable[..., str]
    log: Callable[[str], None]
    save: Callable[[str, object], object]
    check_lease: Callable[[], None]


def locked_images(tools: ImageTools) -> PreparedImages:
    """读取已验证的镜像，验收期间不拉取或更新锁。"""
    return {"images": list(load(tools.image_lock_path)["images"])}


def _inspect(tools: ImageTools, ref: str) -> dict:
    try:
        output = tools.docker_run("image", "inspect", ref)
    except ServiceError as error:
        raise ServiceError(f"Image missing locally: {ref}") from error
    return json.loads(output)[0]


def _present(tools: ImageTools, ref: str) -> bool:
    try:
        tools.docker_run("image", "inspect", ref)
        return True
    except ServiceError:
        return False


def _pull(tools: ImageTools, ref: str) -> None:
    def attempt(*args, **kwargs):
        # 拉取可能持续数分钟。每次重试也必须重新确认写入资格。
        tools.check_lease()
        return tools.docker_run(*args, **kwargs)

    try:
        pull(attempt, ref, tools.cluster_config["docker"]["platform"],
             timeout=600, log=tools.log)
    except RuntimeError as error:
        raise ServiceError(str(error)) from error


def source_parts(name: str, source: str, old: dict | None) -> tuple[str, str]:
    tagged, _, pinned = source.partition("@")
    repo, _, tag = tagged.rpartition(":")
    require(repo and tag and "/" not in tag, f"Image reference needs a tag: {source}")
    if old:
        pull_ref = old["pullRef"]
        # Older locks kept the source tag only in localRef. Never relabel that digest as a new version.
        same_source = (old["sourceRef"] == source if "sourceRef" in old else
                       old["localRef"].rsplit("-", 1)[0] == f"retail-course/{name}:{tag}")
        require(same_source and pull_ref.startswith(repo + "@") and
                (not pinned or pull_ref == repo + "@" + pinned),
                f"Image source changed for {name}: {source}. Refresh its lock entry explicitly.")
    return repo, tag


def prepare_images(tools: ImageTools, *, mode: str = "fixed", reuse_retail: bool = False) -> PreparedImages:
    """核验镜像后返回稳定引用，失败抛出 ServiceError。验收可复用商城锁。

    仅 B2 构建并导入控制器镜像，控制器不进入商城镜像锁或商城身份。
    """
    prepared = locked_images(tools) if reuse_retail else _prepare_retail(tools)
    if mode == "autoscaler":
        from . import controller_image

        config = tools.control_plane.get("controller")
        require(isinstance(config, Mapping) and config.get("manifest"),
                "B2 dependency unavailable: T03 controller has not been delivered")
        prepared["controller"] = controller_image.prepare(tools, dict(config))
    return prepared


def _prepare_retail(tools: ImageTools) -> PreparedImages:
    """校验/锁定渲染清单中的镜像，必要时拉取、打标签并导入工作节点。"""
    require(tools.kind_binary.is_file(), f"kind binary missing: {tools.kind_binary}")
    require(sha256_file(tools.kind_binary) == tools.cluster_config["kind"]["sha256"],
            "kind binary digest changed")
    try:
        facts = capabilities(tools.docker_run,
                             lambda *args, **kw: tools.run_logged([str(tools.kind_binary), *args], **kw),
                             tools.cluster_config["docker"]["platform"])
        tools.save("image-transport", facts)
        require_archive_support(facts)
    except RuntimeError as error:
        raise ServiceError(str(error)) from error
    previous = {image["name"]: image for image in load(tools.image_lock_path)["images"]} if tools.image_lock_path.exists() else {}
    sources = sorted(tools.container_images, key=lambda item: item["name"])
    parts = {item["name"]: source_parts(item["name"], item["image"], previous.get(item["name"]))
             for item in sources}
    locked = []
    for image in sources:
        name = str(image["name"])
        source = str(image["image"])
        old = previous.get(name)
        repo, tag = parts[name]
        ref = old["pullRef"] if old else source
        tools.log(f"Preparing {name}: {ref}")
        if not _present(tools, ref):
            _pull(tools, ref)
        info = _inspect(tools, ref)
        require(info["Os"] == "linux" and info["Architecture"] == "amd64", "Unexpected image platform")
        digests = {value for value in info.get("RepoDigests") or [] if value.startswith(repo + "@")}
        if old or "@" in source:
            digest = old["pullRef"] if old else repo + "@" + source.split("@", 1)[1]
            require(digest in digests,
                    f"Locked registry digest missing or changed for {name}: {digest}")
        else:
            require(len(digests) == 1, f"Missing or ambiguous registry digest for {name}")
            digest = next(iter(digests))
        local_ref = f"retail-course/{name}:{tag}-{digest.rsplit(':', 1)[1][:12]}"
        tools.check_lease()
        tools.docker_run("tag", digest, local_ref)
        locked.append({"name": name, "sourceRef": source, "pullRef": digest, "localRef": local_ref,
                       "configDigest": old.get("configDigest") if old else None})
        tools.save("images-progress", {"images": locked})
    if not _node_images_ready(tools, locked):
        tools.check_lease()
        configs = tools.kind_load([image["localRef"] for image in locked])
        for image in locked:
            config = configs.get(image["localRef"])
            require(config and image["configDigest"] in (None, config),
                    f"Archive config digest missing or changed for {image['name']}")
            image["configDigest"] = config
        require(_node_images_ready(tools, locked), "Worker image verification failed after import")
    value: PreparedImages = {"images": locked}
    if list(previous.values()) != locked:
        tools.check_lease()
        write_json_atomic(tools.image_lock_path, value)
    tools.save("images", value)
    return value


def _node_cache(tools: ImageTools, node: str) -> dict[str, dict]:
    rows = json.loads(tools.docker_run("exec", node, "crictl", "images", "-o", "json"))["images"]
    return {tag.removeprefix("docker.io/"): row for row in rows for tag in row.get("repoTags") or []}


def _node_images_ready(tools: ImageTools, locked: list[dict]) -> bool:
    """每台工作节点上的标签都必须指向单平台归档中的配置摘要。"""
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
    """核对实际工作负载、Pod 标签与 CRI 返回的配置或导入摘要。"""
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


def prepare_metrics(tools: ImageTools) -> dict:
    """准备锁定版本的 Metrics Server 镜像并导入控制平面。"""
    metric = tools.metrics_config
    path = tools.resolve(metric["manifest"])
    require(sha256_file(path) == metric["manifestSha256"], "Metrics manifest digest changed")
    ref = str(metric["image"])
    if not _present(tools, ref):
        _pull(tools, ref)
    info = _inspect(tools, ref)
    require(info["Os"] == "linux" and info["Architecture"] == "amd64", "Metrics image platform mismatch")
    require(ref in (info.get("RepoDigests") or []),
            f"Locked registry digest missing or changed for metrics-server: {ref}")
    local = f"retail-course/metrics-server:{metric['version']}-{ref.rsplit(':', 1)[1][:12]}"
    tools.check_lease()
    tools.docker_run("tag", ref, local)
    control_plane = [node["name"] for node in tools.cluster_config["nodes"] if node["role"] == "control-plane"]
    tools.check_lease()
    tools.kind_load([local], nodes=control_plane)
    result = {"pullRef": ref, "localRef": local}
    tools.save("lab-image", result)
    return result
