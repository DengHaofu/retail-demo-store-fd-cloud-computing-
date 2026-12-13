"""deploy 内部步骤：按锁文件准备镜像并导入节点。"""
from __future__ import annotations

import json

from lib.config import load, sha256_file
from lib.kubernetes.images import capabilities, require_archive_support, pull
from lib.storage import write_json_atomic

from . import Environment, DeploymentError, require


def _inspect(env: Environment, ref: str) -> dict:
    try:
        output = env.docker_run("image", "inspect", ref)
    except DeploymentError as error:
        raise DeploymentError(f"Image missing locally: {ref}") from error
    return json.loads(output)[0]


def _present(env: Environment, ref: str) -> bool:
    try:
        env.docker_run("image", "inspect", ref)
        return True
    except DeploymentError:
        return False


def _pull(env: Environment, ref: str) -> None:
    try:
        pull(env.docker_run, ref, env.cluster_config["docker"]["platform"],
             timeout=600, log=env.log)
    except RuntimeError as error:
        raise DeploymentError(str(error)) from error


def prepare(env: Environment) -> dict:
    """校验/锁定渲染清单中的镜像，必要时拉取、打标签并导入工作节点。"""
    require(env.kind_binary.is_file(), f"kind binary missing: {env.kind_binary}")
    require(sha256_file(env.kind_binary) == env.cluster_config["kind"]["sha256"],
            "kind binary digest changed")
    try:
        facts = capabilities(env.docker_run,
                             lambda *args, **kw: env.run_logged([str(env.kind_binary), *args], **kw),
                             env.cluster_config["docker"]["platform"])
        env.save("image-transport", facts)
        require_archive_support(facts)
    except RuntimeError as error:
        raise DeploymentError(str(error)) from error
    previous = {image["name"]: image for image in load(env.image_lock_path)["images"]} if env.image_lock_path.exists() else {}
    locked = []
    for image in env.container_images:
        name = str(image["name"])
        source = str(image["image"])
        old = previous.get(name)
        ref = old["pullRef"] if old else source
        env.log(f"Preparing {name}: {ref}")
        if not _present(env, ref):
            _pull(env, ref)
        info = _inspect(env, ref)
        require(info["Os"] == "linux" and info["Architecture"] == "amd64", "Unexpected image platform")
        prefix = (source.split("@", 1)[0] if "@" in source else source.rsplit(":", 1)[0]) + "@"
        if old:
            # Docker's Id may be a config digest or an index/manifest digest,
            # depending on the image store. Only the registry reference is portable.
            digest = old["pullRef"]
            require(digest.startswith(prefix) and digest in info.get("RepoDigests", []),
                    f"Locked registry digest missing or changed for {name}: {digest}")
        else:
            digest = next((value for value in info.get("RepoDigests", []) if value.startswith(prefix)), None)
            require(digest, f"Missing registry digest for {name}")
        tag_source = source.rsplit("@", 1)[0] if "@" in source else source
        _, _, tag = tag_source.rpartition(":")
        require(tag and "/" not in tag, f"Image reference needs a tag: {source}")
        # 本地标签由 registry 清单摘要派生：跨存储驱动稳定，可作为节点缓存判据。
        local_ref = f"retail-course/{name}:{tag}-{digest.rsplit(':', 1)[1][:12]}"
        env.docker_run("tag", ref, local_ref)
        locked.append({"name": name, "pullRef": digest, "localRef": local_ref})
        env.save("images-progress", {"images": locked})
    value = {"images": locked}
    write_json_atomic(env.image_lock_path, value)
    if not _node_images_ready(env, locked):
        env.kind_load([image["localRef"] for image in locked])
    return env.save("images", value)  # type: ignore[return-value]


def _node_images_ready(env: Environment, locked: list[dict]) -> bool:
    """每个工作节点都已有带清单摘要的本地标签时跳过 kind load。

    本地标签由 ``pullRef`` 的清单摘要派生，因此"标签存在"即表示节点上已导入
    该摘要的内容。节点侧 ``crictl`` 的 ``id`` 是 config digest、``repoDigests``
    是导入时生成的内部摘要，两者都不能与 registry 清单摘要直接比较。
    """
    for node in env.cluster_config["nodes"]:
        if node["role"] != "worker":
            continue
        try:
            images = json.loads(env.docker_run("exec", node["name"], "crictl", "images", "-o", "json"))["images"]
        except DeploymentError:
            return False
        tags = {tag for image in images for tag in image.get("repoTags", [])}
        for expected in locked:
            if "docker.io/" + expected["localRef"] not in tags:
                return False
    return True


def prepare_metrics(env: Environment) -> dict:
    """准备锁定版本的 Metrics Server 镜像并导入控制平面。"""
    metric = env.metrics_config
    path = env.resolve(metric["manifest"])
    require(sha256_file(path) == metric["manifestSha256"], "Metrics manifest digest changed")
    ref = str(metric["image"])
    if not _present(env, ref):
        _pull(env, ref)
    info = _inspect(env, ref)
    require(info["Os"] == "linux" and info["Architecture"] == "amd64", "Metrics image platform mismatch")
    # 与业务镜像同口径：本地标签由 registry 清单摘要派生，不用存储相关的 Id。
    digest = next((value for value in info.get("RepoDigests", [])
                   if value.split("@", 1)[0] == ref.split("@", 1)[0]), None)
    require(digest, f"Missing registry digest for metrics-server: {ref}")
    local = f"retail-course/metrics-server:{metric['version']}-{digest.rsplit(':', 1)[1][:12]}"
    env.docker_run("tag", ref, local)
    control_plane = [node["name"] for node in env.cluster_config["nodes"] if node["role"] == "control-plane"]
    env.kind_load([local], nodes=control_plane)
    return env.save("lab-image", {"pullRef": digest, "localRef": local})  # type: ignore[return-value]
