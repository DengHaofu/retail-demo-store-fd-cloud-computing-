"""Deterministic build inputs for the local B2 image, independent of retail images."""
from __future__ import annotations

import os
import re
import tempfile
from pathlib import Path

from lib.config import canonical_json, load, sha256_bytes
from lib.kubernetes.images import archive_config_digests

from . import images, require
from .settings import SRC_ROOT

# Include the package initializers required by Python, but no host image,
# storage or config tooling. Keep this aligned with the T03 adapter imports.
_RUNTIME_LIB = {"lib/__init__.py", "lib/kubernetes/__init__.py", "lib/kubernetes/client.py",
                "lib/kubernetes/incluster.py", "lib/metrics/__init__.py"}


def build_inputs(src: Path, dockerfile: Path, lock: dict) -> tuple[str, dict[str, bytes]]:
    """Whitelist package code only. Never send the checkout or a kubeconfig to Docker."""
    files = {"Dockerfile": dockerfile.read_bytes()}
    for package in ("autoscaler", "lib"):
        for path in sorted((src / package).rglob("*.py")):
            rel = path.relative_to(src)
            if package == "lib" and rel.as_posix() not in _RUNTIME_LIB:
                continue
            if path.name.startswith("test_") or not all(part.isidentifier() for part in rel.with_suffix("").parts):
                continue
            if any(part in ("tests", "private", "__pycache__") for part in rel.parts):
                continue
            require(not path.is_symlink() and path.resolve().is_relative_to(src.resolve()), "Invalid build source")
            files["app/" + rel.as_posix()] = path.read_bytes()
    require("app/autoscaler/main.py" in files and "app/lib/kubernetes/incluster.py" in files,
            "Missing controller or in-cluster transport")
    # Match the repository's LF checkout even in a pre-existing Windows tree.
    files = {name: data.replace(b"\r\n", b"\n") for name, data in files.items()}
    hashes = {name: sha256_bytes(data) for name, data in files.items()}
    return sha256_bytes(canonical_json([lock, hashes]).encode()), files


def prepare(tools: images.ImageTools, config: dict) -> dict:
    lock_path = tools.resolve(config["imageLock"])
    lock = load(lock_path)
    require(set(lock) == {"repository", "platform", "baseImage"}, "Unexpected B2 image lock fields")
    platform, base = lock["platform"], lock["baseImage"]
    require(platform == tools.cluster_config["docker"]["platform"] == "linux/amd64", "B2 requires linux/amd64")
    require(re.fullmatch(r"docker.io/library/python:3\.12-slim@sha256:[0-9a-f]{64}", base),
            "B2 requires a pinned Python 3.12 slim base")
    source, files = build_inputs(SRC_ROOT, lock_path.with_name("Dockerfile"), lock)
    ref = f"{lock['repository']}:{source}"
    with tempfile.TemporaryDirectory(prefix="retail-b2-") as tmp:
        root = Path(tmp)
        if not images._present(tools, ref):
            for name, data in files.items():
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
            for path in root.rglob("*"):
                os.utime(path, (0, 0))
            tools.check_lease()
            tools.docker_run("build", "--platform", platform, "--provenance=false", "--load",
                           "--build-arg", "BASE_IMAGE=" + base, "--build-arg", "SOURCE_DATE_EPOCH=0",
                           "--label", "course.retail/source=" + source, "-t", ref, str(root), timeout=600)
        info = images._inspect(tools, ref)
        require(info["Os"] + "/" + info["Architecture"] == platform and
                (info["Config"].get("Labels") or {}).get("course.retail/source") == source,
                "B2 image platform or source mismatch")
        # Containerd's Docker Id may be an index digest. CRI compares the config bytes.
        archive = root / "controller.tar"
        tools.docker_run("image", "save", "--platform", platform, "-o", str(archive), ref, timeout=180)
        digest = archive_config_digests(archive).get(ref)
        require(digest, "Missing controller image config digest")
    image = {"name": "autoscaler", "localRef": ref, "configDigest": digest,
             "sourceSha256": source, **lock}
    if not images._node_images_ready(tools, [image]):
        tools.check_lease()
        require(tools.kind_load([ref]).get(ref) == digest, "Controller archive changed during import")
        require(images._node_images_ready(tools, [image]), "Controller image mismatch on worker")
    tools.save("controller-image", image)
    return image
