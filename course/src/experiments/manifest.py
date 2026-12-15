"""实验身份与文件清单；三组对照的一致性检查以这些字段为输入。

``manifest.json`` 记录一组实验的身份字段与文件清单，是回溯入口（README
第 5 节）。三组对照之间只允许策略不同，其余条件必须逐项对上，检查直接以
:data:`MANIFEST_FIELDS` 的字段为输入。

字段分两类（见 :data:`CONDITION_FIELDS` 与 :data:`STRATEGY_FIELDS`）：
条件字段必须在三组之间完全一致，策略字段按对照设计各不相同。
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path

from lib.config import canonical_json, sha256_bytes
from lib.storage import write_json_atomic

MANIFEST_FIELDS: tuple[str, ...] = (
    "experimentId",  # 实验编号
    "mode",  # 模式
    "version",  # 版本
    "imageDigest",  # 镜像摘要
    "paramsSha256",  # 控制参数摘要
    "manifestSha256",  # 渲染后清单摘要（含探针、preStop、宽限期）
    "loadParams",  # 负载参数
    "nodeBudget",  # 节点预算
    "loadLocation",  # 压测位置
    "files",  # 文件清单
)

#: 三组对照之间必须逐项一致的条件字段。
CONDITION_FIELDS: tuple[str, ...] = (
    "version",
    "imageDigest",
    "loadParams",
    "nodeBudget",
    "loadLocation",
)

#: 随对照策略变化、不参与一致性比较的字段。
#:
#: ``manifestSha256`` 覆盖渲染后商城清单加目标模式对象（HPA/控制器），因此
#: 按模式不同；生命周期配置的一致性由 ``loadParams`` 之外的冻结流程保证，
#: 不在这里用该摘要做跨组比较。
STRATEGY_FIELDS: tuple[str, ...] = ("mode", "paramsSha256", "manifestSha256")

#: ``nodeBudget`` 里参与跨组比较的稳定条件。
#:
#: 完整预算快照含 ``observedAt``（采样时刻）、``categories``（Pod UID、实时
#: 用量）、``controlUsage``（瞬时 CPU/内存）等易变字段，整份比较会让同一环境
#: 的两次部署必然不匹配。跨组只比容量条件：节点数量与可分配量、业务配额、
#: 控制预留；快照本身仍留在 manifest 里作为证据。
BUDGET_CONDITION_KEYS: tuple[str, ...] = (
    "nodeCount",
    "allocatableCpuMilli",
    "allocatableMemoryBytes",
    "businessQuota",
    "controlReserved",
)

_NON_EMPTY_TEXT: tuple[str, ...] = (
    "experimentId", "mode", "version", "imageDigest",
    "paramsSha256", "manifestSha256", "loadLocation",
)
_NON_EMPTY_OBJECT: tuple[str, ...] = ("loadParams", "nodeBudget")


class ManifestError(ValueError):
    """manifest 字段缺失、类型错误或三组条件不一致。"""


def build(
    *,
    experiment_id: str,
    mode: str,
    version: str,
    image_digest: str,
    params_sha256: str,
    manifest_sha256: str,
    load_params: Mapping[str, object],
    node_budget: Mapping[str, object],
    load_location: str,
    files: Sequence[str],
) -> dict[str, object]:
    """按 :data:`MANIFEST_FIELDS` 组装 manifest 字典。

    逐项校验非空与格式；编号由 D 统一分配，这里只记录不生成。
    """
    manifest: dict[str, object] = {
        "experimentId": experiment_id,
        "mode": mode,
        "version": version,
        "imageDigest": image_digest,
        "paramsSha256": params_sha256,
        "manifestSha256": manifest_sha256,
        "loadParams": dict(load_params),
        "nodeBudget": dict(node_budget),
        "loadLocation": load_location,
        "files": [str(item) for item in files],
    }
    _check(manifest)
    return manifest


def write(manifest: Mapping[str, object], path: Path) -> Path:
    """把 manifest 原子写到 path（通常是 ``<id>/manifest.json``）并返回路径。

    与 ``lib.storage`` 的原子写规则一致，失败不留半截文件。
    """
    _check(manifest)
    return write_json_atomic(Path(path), dict(manifest))


def validate(manifests: Sequence[Mapping[str, object]]) -> None:
    """校验字段齐全与三组对照的条件一致性。

    每组先做单份校验，再逐字段比较 :data:`CONDITION_FIELDS`；``nodeBudget``
    只比较 :data:`BUDGET_CONDITION_KEYS` 里的稳定容量条件，采样时刻、Pod UID
    与实时用量不参与。错误信息带字段名与组别。只比较条件字段，不比较策略与
    结果。
    """
    if not manifests:
        raise ManifestError("no manifest to validate")
    for manifest in manifests:
        _check(manifest)
    baseline = manifests[0]
    base_id = baseline["experimentId"]
    for manifest in manifests[1:]:
        for field in CONDITION_FIELDS:
            if field == "nodeBudget":
                _compare_budget(baseline, manifest)
                continue
            if canonical_json(manifest[field]) != canonical_json(baseline[field]):
                raise ManifestError(
                    f"condition mismatch on {field}: "
                    f"{base_id}={canonical_json(baseline[field])} "
                    f"vs {manifest['experimentId']}={canonical_json(manifest[field])}"
                )


def _compare_budget(
    baseline: Mapping[str, object],
    other: Mapping[str, object],
) -> None:
    """只比较预算里的稳定容量条件；缺失的键跳过而不是当作不一致。"""
    left = baseline["nodeBudget"]
    right = other["nodeBudget"]
    if not isinstance(left, Mapping) or not isinstance(right, Mapping):
        raise ManifestError("nodeBudget: expected a JSON object in every group")
    for key in BUDGET_CONDITION_KEYS:
        if key not in left or key not in right:
            continue
        if canonical_json(left[key]) != canonical_json(right[key]):
            raise ManifestError(
                f"condition mismatch on nodeBudget.{key}: "
                f"{baseline['experimentId']}={canonical_json(left[key])} "
                f"vs {other['experimentId']}={canonical_json(right[key])}"
            )


def identity(manifest: Mapping[str, object]) -> str:
    """实验身份摘要：只取条件字段，用于判断两组是否真的可比。"""
    _check(manifest)
    payload = {field: manifest[field] for field in CONDITION_FIELDS}
    return sha256_bytes(canonical_json(payload).encode("utf-8"))


def _check(manifest: Mapping[str, object]) -> None:
    """单份 manifest 的字段齐全与类型校验。"""
    missing = [field for field in MANIFEST_FIELDS if field not in manifest]
    if missing:
        raise ManifestError(f"missing fields: {', '.join(missing)}")
    for field in _NON_EMPTY_TEXT:
        value = manifest[field]
        if not isinstance(value, str) or not value.strip():
            raise ManifestError(f"{field}: expected a non-empty string, got {value!r}")
    for field in _NON_EMPTY_OBJECT:
        value = manifest[field]
        if not isinstance(value, Mapping) or not value:
            raise ManifestError(f"{field}: expected a non-empty object, got {value!r}")
    files = manifest["files"]
    if not isinstance(files, Sequence) or isinstance(files, (str, bytes)):
        raise ManifestError(f"files: expected a list, got {files!r}")
    for item in files:
        if not isinstance(item, str) or not item.strip():
            raise ManifestError(f"files: every entry must be a non-empty string, got {item!r}")
