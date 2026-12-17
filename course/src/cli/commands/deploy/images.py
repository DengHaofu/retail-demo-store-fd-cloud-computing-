"""deploy 内部步骤：按锁文件准备镜像并导入节点。"""
from __future__ import annotations

import json
import re

from lib.config import load, sha256_file
from lib.kubernetes.images import capabilities, require_archive_support, pull
from lib.storage import write_json_atomic

from . import DeployContext, DeploymentError, require


def _inspect(env: DeployContext, ref: str) -> dict:
    try:
        output = env.docker_run("image", "inspect", ref)
    except DeploymentError as error:
        raise DeploymentError(f"Image missing locally: {ref}") from error
    return json.loads(output)[0]


def _present(env: DeployContext, ref: str) -> bool:
    try:
        env.docker_run("image", "inspect", ref)
        return True
    except DeploymentError:
        return False


def _pull(env: DeployContext, ref: str) -> None:
    try:
        pull(env.docker_run, ref, env.cluster_config["docker"]["platform"],
             timeout=600, log=env.log)
    except RuntimeError as error:
        raise DeploymentError(str(error)) from error


def _source_parts(name: str, source: str, old: dict | None) -> tuple[str, str]:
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


def prepare(env: DeployContext) -> dict:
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
    sources = sorted(env.container_images, key=lambda item: item["name"])
    parts = {item["name"]: _source_parts(item["name"], item["image"], previous.get(item["name"]))
             for item in sources}
    locked = []
    for image in sources:
        name = str(image["name"])
        source = str(image["image"])
        old = previous.get(name)
        repo, tag = parts[name]
        ref = old["pullRef"] if old else source
        env.log(f"Preparing {name}: {ref}")
        if not _present(env, ref):
            _pull(env, ref)
        info = _inspect(env, ref)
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
        env.docker_run("tag", digest, local_ref)
        locked.append({"name": name, "sourceRef": source, "pullRef": digest, "localRef": local_ref,
                       "configDigest": old.get("configDigest") if old else None})
        env.save("images-progress", {"images": locked})
    if not _node_images_ready(env, locked):
        configs = env.kind_load([image["localRef"] for image in locked])
        for image in locked:
            config = configs.get(image["localRef"])
            require(config and image["configDigest"] in (None, config),
                    f"Archive config digest missing or changed for {image['name']}")
            image["configDigest"] = config
        require(_node_images_ready(env, locked), "Worker image verification failed after import")
    value = {"images": locked}
    if list(previous.values()) != locked:
        write_json_atomic(env.image_lock_path, value)
    return env.save("images", value)  # type: ignore[return-value]


def _node_cache(env: DeployContext, node: str) -> dict[str, dict]:
    rows = json.loads(env.docker_run("exec", node, "crictl", "images", "-o", "json"))["images"]
    return {tag.removeprefix("docker.io/"): row for row in rows for tag in row.get("repoTags") or []}


def _node_images_ready(env: DeployContext, locked: list[dict]) -> bool:
    """每台工作节点上的标签都必须指向单平台归档中的配置摘要。"""
    if any(not re.fullmatch(r"sha256:[0-9a-f]{64}", item.get("configDigest") or "") for item in locked):
        return False
    for node in env.cluster_config["nodes"]:
        if node["role"] != "worker":
            continue
        try:
            cache = _node_cache(env, node["name"])
        except DeploymentError:
            return False
        for expected in locked:
            if cache.get(expected["localRef"], {}).get("id") != expected["configDigest"]:
                return False
    return True


def verify_running_images(env: DeployContext, locked: list[dict], workloads: list, pods: list) -> None:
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
            cache[node] = _node_cache(env, node)
        running = {c["name"]: c["imageID"] for c in pod["status"].get("containerStatuses", [])}
        for container in pod["spec"]["containers"]:
            name, tag = container["name"], container["image"]
            row = cache[node].get(tag, {})
            require(name in expected and tag == expected[name]["localRef"] and row.get("id")
                    and row["id"] == expected[name].get("configDigest")
                    and running.get(name) in [row["id"], *(row.get("repoDigests") or [])],
                    f"Running image drift: {node}/{name}")


def prepare_metrics(env: DeployContext) -> dict:
    """准备锁定版本的 Metrics Server 镜像并导入控制平面。"""
    metric = env.metrics_config
    path = env.resolve(metric["manifest"])
    require(sha256_file(path) == metric["manifestSha256"], "Metrics manifest digest changed")
    ref = str(metric["image"])
    if not _present(env, ref):
        _pull(env, ref)
    info = _inspect(env, ref)
    require(info["Os"] == "linux" and info["Architecture"] == "amd64", "Metrics image platform mismatch")
    require(ref in (info.get("RepoDigests") or []),
            f"Locked registry digest missing or changed for metrics-server: {ref}")
    local = f"retail-course/metrics-server:{metric['version']}-{ref.rsplit(':', 1)[1][:12]}"
    env.docker_run("tag", ref, local)
    control_plane = [node["name"] for node in env.cluster_config["nodes"] if node["role"] == "control-plane"]
    env.kind_load([local], nodes=control_plane)
    return env.save("lab-image", {"pullRef": ref, "localRef": local})  # type: ignore[return-value]
