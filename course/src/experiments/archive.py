"""归档目录布局与文件清单。

一次运行（run）的产物位于 ``<output>/<label>/attempt-N/``：每次尝试独立目录，
重试不追加到上一次的 records；其中 ``records/`` 是 CLI 的记录目录，
``raw/`` 是压测执行器原始输出，``manifest.json`` 是实验身份与文件清单。

本模块只处理路径布局与文件搬运，不调用 CLI、不读写记录内容。
"""
from __future__ import annotations

import shutil
from collections.abc import Mapping
from pathlib import Path


def attempt_dir(output_dir: Path, label: str, attempt: int) -> Path:
    """一次尝试的独立目录：重试不追加到上一次的 records。"""
    return Path(output_dir) / label / f"attempt-{attempt}"


def selected_attempt_dir(
    output_dir: Path,
    label: str,
    outcome: Mapping[str, object],
) -> Path | None:
    """定位该 run 选中的尝试目录；全部失败时取最后一次尝试。"""
    attempts = outcome.get("attempts") or []
    if not attempts:
        return None
    index = outcome.get("selectedAttempt") or len(attempts)
    return attempt_dir(output_dir, label, int(index))


def list_files(root: Path) -> list[str]:
    """列出目录下所有文件的相对路径；目录不存在返回空表。"""
    target = Path(root)
    if not target.is_dir():
        return []
    return sorted(str(path.relative_to(target)) for path in target.rglob("*")
                  if path.is_file())


def collect_archive(
    attempt_dir: Path | None,
    records_dir: Path | None,
) -> list[str]:
    """把该次尝试的记录收进归档目录，返回相对清单。

    矩阵可能把 ``recordsDir`` 指到归档目录之外；归档时把 records 与相邻的
    ``raw/`` 复制进 ``attempt-N/``，保证 manifest 里的文件能从归档打开。
    """
    if attempt_dir is None or records_dir is None:
        return []
    target = Path(attempt_dir)
    source = Path(records_dir)
    if not source.is_dir():
        return []
    # 已经在归档目录内：不需要搬运。
    try:
        source.resolve().relative_to(target.resolve())
        return list_files(target)
    except ValueError:
        pass
    destination = target / "records"
    if destination.exists():
        shutil.rmtree(destination)
    shutil.copytree(source, destination)
    raw_source = source.parent / "raw"
    if raw_source.is_dir():
        raw_destination = target / "raw"
        if raw_destination.exists():
            shutil.rmtree(raw_destination)
        shutil.copytree(raw_source, raw_destination)
    return list_files(target)
