"""按部署模式准备商城和 B2 控制器镜像。Metrics Server 镜像单独准备。"""
from __future__ import annotations

from collections.abc import Mapping
from typing import NotRequired, TypedDict

from lib.config import load, sha256_file
from lib.kubernetes.images import capabilities, require_archive_support, pull
from lib.storage import write_json_atomic

from .. import ControllerUnavailable, ServiceError, require
from ..shared.settings import mode_name
from . import controller, runtime
from .runtime import ImageTools


class PreparedImages(TypedDict):
    images: list[dict]
    controller: NotRequired[dict]


def locked_images(tools: ImageTools) -> PreparedImages:
    """从锁文件读取商城镜像信息，不拉取镜像，也不改写锁文件。"""
    return {"images": list(load(tools.image_lock_path)["images"])}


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
        # 旧版锁文件只在 localRef 中保留源标签。源版本变更后不能沿用旧摘要。
        same_source = (old["sourceRef"] == source if "sourceRef" in old else
                       old["localRef"].rsplit("-", 1)[0] == f"retail-course/{name}:{tag}")
        require(same_source and pull_ref.startswith(repo + "@") and
                (not pinned or pull_ref == repo + "@" + pinned),
                f"Image source changed for {name}: {source}. Refresh its lock entry explicitly.")
    return repo, tag


def prepare_images(tools: ImageTools, *, mode: str = "fixed", reuse_retail: bool = False) -> PreparedImages:
    """检查部署模式和控制器依赖，再准备该模式所需的镜像。

    普通部署在核对工作节点上的镜像后按需更新商城镜像锁。验收时复用锁文件，
    跳过商城镜像的拉取和导入。仅 autoscaler 模式需要另行准备控制器镜像。
    """
    target = mode_name(mode)
    config = None
    if target == "autoscaler":
        config = tools.control_plane.get("controller")
        if not isinstance(config, Mapping) or not config.get("manifest"):
            raise ControllerUnavailable("B2 dependency unavailable: T03 controller has not been delivered")
    prepared = locked_images(tools) if reuse_retail else _prepare_retail(tools)
    if config is not None:
        prepared["controller"] = controller.prepare(tools, dict(config))
    return prepared


def _prepare_retail(tools: ImageTools) -> PreparedImages:
    """核对商城镜像的来源和摘要，按需拉取镜像、添加标签并导入工作节点。"""
    runtime.check_kind(tools)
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
        if not runtime.present(tools, ref):
            _pull(tools, ref)
        info = runtime.inspect_image(tools, ref)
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
    if not runtime.node_images_ready(tools, locked):
        tools.check_lease()
        configs = tools.kind_load([image["localRef"] for image in locked])
        for image in locked:
            config = configs.get(image["localRef"])
            require(config and image["configDigest"] in (None, config),
                    f"Archive config digest missing or changed for {image['name']}")
            image["configDigest"] = config
        require(runtime.node_images_ready(tools, locked), "Worker image verification failed after import")
    value: PreparedImages = {"images": locked}
    if list(previous.values()) != locked:
        tools.check_lease()
        write_json_atomic(tools.image_lock_path, value)
    tools.save("images", value)
    return value


def prepare_metrics(tools: ImageTools) -> dict:
    """准备锁定版本的 Metrics Server 镜像并导入控制平面。"""
    metric = tools.metrics_config
    path = tools.resolve(metric["manifest"])
    require(sha256_file(path) == metric["manifestSha256"], "Metrics manifest digest changed")
    ref = str(metric["image"])
    if not runtime.present(tools, ref):
        _pull(tools, ref)
    info = runtime.inspect_image(tools, ref)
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
