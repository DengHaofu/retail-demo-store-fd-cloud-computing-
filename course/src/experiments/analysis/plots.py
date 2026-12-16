"""把统计结果画成最终图；matplotlib 是可选依赖。

``course/src`` 的基础运行只依赖标准库（见 README 硬约束）。绘图需要
matplotlib，缺失时本模块整体不可用，但 ``analysis.summarize`` 仍会照常导出
CSV 与 summary.json——图表不是运行前提，只是交付材料。

只读 ``analysis.analyze()`` 的输出，不重新读 records，不推断单条请求。
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path

#: 中文字体候选，按优先级尝试；缺失时回退到 matplotlib 默认字体。
_CJK_FONTS: tuple[str, ...] = (
    "Microsoft YaHei",
    "SimHei",
    "Noto Sans CJK SC",
    "Source Han Sans SC",
    "WenQuanYi Micro Hei",
)

#: 目标服务配色，三组对照保持一致。
_COLORS: tuple[str, ...] = ("#1f77b4", "#d62728", "#2ca02c", "#9467bd")


class PlotUnavailable(RuntimeError):
    """matplotlib 未安装；调用方应降级为只导出 CSV。"""


def available() -> bool:
    """检查 matplotlib 是否可用，不抛异常。"""
    try:
        import matplotlib  # noqa: F401
    except ImportError:
        return False
    return True


def render(analysis: Mapping[str, object], *, output_dir: Path) -> Sequence[Path]:
    """生成最终图，返回写出的文件路径。

    ``output_dir`` 通常是 ``<id>/figures``。缺少 matplotlib 时抛
    :class:`PlotUnavailable`，由调用方决定是否降级。
    """
    try:
        import matplotlib
    except ImportError as error:
        raise PlotUnavailable(
            "matplotlib is not installed; install it to render figures "
            "(pip install matplotlib)") from error

    # 无显示环境也要能出图。
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    _apply_fonts(matplotlib)
    target = Path(output_dir)
    target.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    written.append(_plot_load(plt, analysis, target / "load-windows.png"))
    written.append(_plot_qps(plt, analysis, target / "cluster-qps.png"))
    written.append(_plot_outcomes(plt, analysis, target / "load-outcomes.png"))
    plt.close("all")
    return written


def _apply_fonts(matplotlib) -> None:
    """优先使用可用的中文字体；没有就退回默认，不让标题变方块。"""
    from matplotlib import font_manager

    installed = {font.name for font in font_manager.fontManager.ttflist}
    chosen = [name for name in _CJK_FONTS if name in installed]
    if chosen:
        matplotlib.rcParams["font.sans-serif"] = chosen + list(
            matplotlib.rcParams.get("font.sans-serif", []))
    matplotlib.rcParams["axes.unicode_minus"] = False


def _plot_load(plt, analysis: Mapping[str, object], path: Path) -> Path:
    """每窗口的发出量与完成量；无效窗口画成断点，不补零。"""
    windows = ((analysis.get("load") or {}).get("windows")) or []
    indices = [int(item["windowIndex"]) for item in windows]
    issued = [item["issued"] if item["valid"] else None for item in windows]
    completed = [item["completed"] if item["valid"] else None for item in windows]
    # issued 与 completed 在健康运行下完全相等，实线会把先画的线完全盖住；
    # 用不同线型 + 标记 + 虚线偏移表达，避免读者误以为只画了一条。
    overlapped = issued == completed

    figure, axes = plt.subplots(figsize=(10, 5))
    axes.plot(indices, issued, marker="o", linestyle="--", linewidth=1.6,
              markersize=7, label="发出 issued", color=_COLORS[0], zorder=3)
    axes.plot(indices, completed, marker="s", linestyle="-", linewidth=1.2,
              markersize=4, label="完成 completed", color=_COLORS[1], zorder=2)
    _shade_invalid(axes, windows)
    _mark_phases(axes, windows)
    axes.set_xlabel("窗口序号")
    axes.set_ylabel("流程数")
    title = "每窗口负载：发出与完成"
    if overlapped:
        title += "（两条曲线完全重合）"
    axes.set_title(title)
    axes.grid(True, alpha=0.3)
    axes.legend()
    figure.tight_layout()
    figure.savefig(path, dpi=150)
    plt.close(figure)
    return path


def _plot_qps(plt, analysis: Mapping[str, object], path: Path) -> Path:
    """目标服务的窗口 QPS 曲线；非目标服务没有 QPS，不画。"""
    services = ((analysis.get("cluster") or {}).get("services")) or {}
    targets = {name: slot for name, slot in services.items() if slot.get("target")}

    figure, axes = plt.subplots(figsize=(10, 5))
    if not targets:
        axes.text(0.5, 0.5, "没有目标服务 QPS 数据", ha="center", va="center",
                  transform=axes.transAxes)
    else:
        for position, name in enumerate(sorted(targets)):
            slot = targets[name]
            qps = slot.get("qps") or {}
            # 只画统计区间：均值柱 + 最小/最大误差棒，避免伪造逐窗口曲线。
            if qps.get("mean") is None:
                continue
            low = qps["mean"] - (qps.get("min") or 0)
            high = (qps.get("max") or 0) - qps["mean"]
            axes.bar(position, qps["mean"], color=_COLORS[position % len(_COLORS)],
                     yerr=[[low], [high]], capsize=6)
            # 样本数放在误差棒顶端之上，避免压在柱体或误差线上。
            top = max(qps.get("max") or 0, qps["mean"] + high)
            axes.text(position, top, f"n={qps.get('count')}", ha="center",
                      va="bottom", fontsize=9)
        axes.set_xticks(range(len(targets)))
        axes.set_xticklabels(sorted(targets))
        axes.set_ylabel("QPS")
        axes.set_title("目标服务窗口 QPS（均值与范围）")
        axes.grid(True, axis="y", alpha=0.3)
    figure.tight_layout()
    figure.savefig(path, dpi=150)
    plt.close(figure)
    return path


def _plot_outcomes(plt, analysis: Mapping[str, object], path: Path) -> Path:
    """五类结果计数堆叠柱；只统计有效窗口。"""
    totals = ((analysis.get("load") or {}).get("totals")) or {}
    kinds = ("success", "http4xx", "http5xx", "timeout", "connectError")
    labels = ("成功", "4xx", "5xx", "超时", "连接失败")
    values = [int(totals.get(kind) or 0) for kind in kinds]

    figure, axes = plt.subplots(figsize=(8, 5))
    axes.bar(labels, values, color=["#2ca02c", "#ff7f0e", "#d62728", "#9467bd", "#8c564b"])
    for position, value in enumerate(values):
        axes.text(position, value, str(value), ha="center", va="bottom")
    axes.set_ylabel("流程数")
    axes.set_title("结果分类计数（仅有效窗口）")
    axes.grid(True, axis="y", alpha=0.3)
    figure.tight_layout()
    figure.savefig(path, dpi=150)
    plt.close(figure)
    return path


def _shade_invalid(axes, windows: Sequence[Mapping[str, object]]) -> None:
    """无效窗口画竖线标记，提示这些位置没有可信数据。"""
    for item in windows:
        if not item["valid"]:
            axes.axvline(int(item["windowIndex"]), color="grey", linestyle=":", alpha=0.6)


def _mark_phases(axes, windows: Sequence[Mapping[str, object]]) -> None:
    """在阶段边界画淡竖线，便于对照四阶段。"""
    previous = None
    for item in windows:
        phase = item["phase"]
        if previous is not None and phase != previous:
            axes.axvline(int(item["windowIndex"]) - 0.5, color="black",
                         linestyle="--", alpha=0.2)
        previous = phase
