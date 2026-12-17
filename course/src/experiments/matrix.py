"""实验矩阵：结构校验与加载。

矩阵声明了本次实验的编号、各组的模式与计划，以及用于核对漂移的条件声明。
``conditions`` 只是**声明**，实际值从每次部署的 stdout 读取并与它核对；
对不上就报告漂移，不用声明值覆盖实际值。
"""
from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path

#: 矩阵必填字段；``mode`` 属于每条 run，不在顶层。
MATRIX_FIELDS: tuple[str, ...] = ("experimentId", "runs")


class MatrixError(ValueError):
    """矩阵文件缺失、结构非法或与 manifest 字段对不上。"""


def load_matrix(path: Path) -> Mapping[str, object]:
    """读取并校验实验矩阵 JSON（只读文件，不调用子进程）。

    矩阵结构::

        {
          "experimentId": "E01",
          "conditions": {          # 三组共用，用于声明预期条件
            "version": "v1.6.3",
            "imageDigest": "sha256:...",
            "loadParams": {...},
            "nodeBudget": {...},
            "loadLocation": "pod/checkout-xxx"
          },
          "runs": [
            {"label": "B0", "mode": "fixed", "paramsSha256": "...",
             "manifestSha256": "...", "plan": "plans/b0.json",
             "restore": true},
            ...
          ]
        }

    ``conditions`` 只是**声明**，实际值从每次部署的 stdout 读取并与它核对；
    对不上就报告漂移，不用声明值覆盖实际值。
    """
    target = Path(path)
    try:
        text = target.read_text(encoding="utf-8")
    except FileNotFoundError as error:
        raise MatrixError(f"Missing matrix file: {target}") from error
    except OSError as error:
        raise MatrixError(f"Cannot read matrix file: {target}: {error}") from error
    try:
        data = json.loads(text)
    except json.JSONDecodeError as error:
        raise MatrixError(f"Invalid JSON in {target}: {error}") from error
    if not isinstance(data, dict):
        raise MatrixError(f"Matrix must be a JSON object: {target}")
    missing = [field for field in MATRIX_FIELDS if field not in data]
    if missing:
        raise MatrixError(f"{target}: missing fields: {', '.join(missing)}")
    for field in ("experimentId",):
        value = data[field]
        if not isinstance(value, str) or not value.strip():
            raise MatrixError(f"{field}: expected a non-empty string, got {value!r}")
    conditions = data.get("conditions")
    if not isinstance(conditions, Mapping):
        raise MatrixError("conditions: expected a JSON object")
    runs = data["runs"]
    if not isinstance(runs, list) or not runs:
        raise MatrixError("runs: expected a non-empty list")
    labels: list[str] = []
    for index, run in enumerate(runs):
        where = f"runs[{index}]"
        if not isinstance(run, Mapping):
            raise MatrixError(f"{where}: expected a JSON object")
        for field in ("label", "mode"):
            value = run.get(field)
            if not isinstance(value, str) or not value.strip():
                raise MatrixError(f"{where}.{field}: expected a non-empty string")
        label = str(run["label"])
        if label in labels:
            raise MatrixError(f"{where}.label: duplicate label {label!r}")
        labels.append(label)
        for field in ("paramsSha256", "manifestSha256"):
            value = run.get(field)
            if not isinstance(value, str) or not value.strip():
                raise MatrixError(f"{where}.{field}: expected a non-empty string")
        # 正式实验必须有压测计划，否则无法判断采集是否完整。
        plan = run.get("plan")
        if not isinstance(plan, str) or not plan.strip():
            raise MatrixError(f"{where}.plan: formal runs require a load plan")
        restore = run.get("restore", False)
        if not isinstance(restore, bool):
            raise MatrixError(f"{where}.restore: expected a boolean")
    return data
