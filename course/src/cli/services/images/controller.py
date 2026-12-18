"""构建并核验 B2 控制器镜像，使用该镜像检查控制器配置。"""
from __future__ import annotations

import os
import re
import tempfile
from pathlib import Path

from lib.config import canonical_json, load, sha256_bytes
from lib.kubernetes.images import archive_config_digests

from .. import require
from ..shared.settings import SRC_ROOT
from . import runtime

# 只打包 T03 控制器运行所需的 lib 模块，包括 Python 包的初始化文件。
# 调整控制器依赖时同步更新此列表，避免引入宿主机管理镜像、存储和配置所用的工具。
_RUNTIME_LIB = {"lib/__init__.py", "lib/kubernetes/__init__.py", "lib/kubernetes/client.py",
                "lib/kubernetes/incluster.py", "lib/metrics/__init__.py"}


def build_inputs(src: Path, dockerfile: Path, lock: dict) -> tuple[str, dict[str, bytes]]:
    """收集构建所需的 Dockerfile 和 Python 源码，计算构建输入的摘要。

    仅将选定的文件交给 Docker，避免将整个仓库或 kubeconfig 复制到构建环境。
    """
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
    # 统一使用 LF 换行，避免 Windows 检出时的换行符转换改变源码摘要。
    files = {name: data.replace(b"\r\n", b"\n") for name, data in files.items()}
    hashes = {name: sha256_bytes(data) for name, data in files.items()}
    return sha256_bytes(canonical_json([lock, hashes]).encode()), files


def validate_controller_config(tools: runtime.ImageTools, image: dict, text: str) -> None:
    """在禁用网络的容器中，用目标 B2 镜像自带的解析器校验配置。"""
    validator = ("from pathlib import Path\n"
                 "from autoscaler import main\n"
                 "if not hasattr(main, 'load_config'): raise SystemExit('B2 requires T03 controller sources')\n"
                 "main.load_config(Path('/dev/stdin'))")
    tools.docker_run("run", "--rm", "--network", "none", "-i", image["localRef"], "python", "-B", "-c",
                   validator, stdin=text)


def prepare(tools: runtime.ImageTools, config: dict) -> dict:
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
        if not runtime.present(tools, ref):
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
        info = runtime.inspect_image(tools, ref)
        require(info["Os"] + "/" + info["Architecture"] == platform and
                (info["Config"].get("Labels") or {}).get("course.retail/source") == source,
                "B2 image platform or source mismatch")
        # Docker 返回的 ID 可能是镜像索引摘要。与节点上的 CRI 结果比对时需使用镜像配置摘要。
        archive = root / "controller.tar"
        tools.docker_run("image", "save", "--platform", platform, "-o", str(archive), ref, timeout=180)
        digest = archive_config_digests(archive).get(ref)
        require(digest, "Missing controller image config digest")
    image = {"name": "autoscaler", "localRef": ref, "configDigest": digest,
             "sourceSha256": source, **lock}
    if not runtime.node_images_ready(tools, [image]):
        tools.check_lease()
        require(tools.kind_load([ref]).get(ref) == digest, "Controller archive changed during import")
        require(runtime.node_images_ready(tools, [image]), "Controller image mismatch on worker")
    tools.save("controller-image", image)
    return image
