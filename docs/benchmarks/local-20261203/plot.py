"""Regenerate the retrieval figure from the shareable summary, using Matplotlib."""
import json
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
from matplotlib import font_manager, pyplot as plt
from matplotlib.patches import Patch
from matplotlib.ticker import MaxNLocator


HERE = Path(__file__).resolve().parent
COLORS = {"contains_scan": "#788BA5", "revision_index": "#007E76"}
LABELS = {"contains_scan": "即时扫描", "revision_index": "倒排索引"}


def main():
    for family in ("Microsoft YaHei", "Noto Sans CJK SC", "Source Han Sans SC", "PingFang SC"):
        if any(font.name == family for font in font_manager.fontManager.ttflist):
            plt.rcParams["font.family"] = family
            break
    else:
        raise RuntimeError("Install a Simplified Chinese font to render the figure.")

    data = json.loads((HERE / "retrieval/summary.json").read_text(encoding="utf-8"))
    runs = {(run["chunks"], run["path"]): run["summary"] for run in data["runs"]}
    sizes = sorted({chunks for chunks, _ in runs})
    figure, axes = plt.subplots(2, 2, figsize=(13.8, 8.7))
    figure.set_facecolor("#F5F8FA")
    figure.subplots_adjust(left=.105, right=.97, top=.78, bottom=.115, wspace=.20, hspace=.48)
    figure.text(.055, .951, "知识库规模怎样影响检索效果", fontsize=24, weight="bold", color="#162E45")
    figure.text(.056, .896, "ServicePilot   /   本机 Docker · 4 个并发查询 · 24 道固定问题 · 预热后计时 3 轮",
                fontsize=12.5, color="#415873")
    figure.legend([Patch(facecolor=color) for color in COLORS.values()], list(LABELS.values()),
                  loc="upper right", bbox_to_anchor=(.973, .97), frameon=False, ncol=2, fontsize=11)

    metrics = (
        ("p95_ms", .001, "95% 的查询在多久内完成", "P95，秒", "{:.2f}"),
        ("macro_evidence_recall", 100, "前三条结果覆盖多少标注证据", "Recall@3，%", "{:.1f}%"),
        ("p50_ms", .001, "典型查询需要多久", "中位数，秒", "{:.2f}"),
        ("qps", 1, "每秒完成多少查询", "吞吐量，次/秒", "{:.3f}"),
    )
    for axis, (metric, scale, title, unit, template) in zip(axes.flat, metrics):
        axis.set_facecolor("#F5F8FA")
        axis.set_axisbelow(True)
        axis.grid(axis="x", color="#D7E1E7", linewidth=.8)
        axis.set_title(title, loc="left", pad=10, fontsize=15, weight="bold", color="#20374B")
        peak = 100 if metric == "macro_evidence_recall" else max(row[metric] * scale for row in runs.values())
        axis.set_xlim(0, peak * (1.12 if metric == "macro_evidence_recall" else 1.19))
        if metric == "macro_evidence_recall":
            axis.set_xticks([0, 25, 50, 75, 100])
        else:
            axis.xaxis.set_major_locator(MaxNLocator(nbins=5, min_n_ticks=3))
        for path, offset in zip(COLORS, (-.18, .18)):
            values = [runs[(size, path)][metric] * scale for size in sizes]
            positions = [index + offset for index in range(len(sizes))]
            bars = axis.barh(positions, values, height=.30, color=COLORS[path])
            axis.bar_label(bars, labels=[template.format(value) for value in values],
                           padding=4, fontsize=10.5, color="#243A4A")
        axis.set_yticks(range(len(sizes)), [f"{size:,} 片" for size in sizes])
        axis.invert_yaxis()
        axis.tick_params(axis="both", labelsize=10, colors="#415873", length=0, pad=4)
        axis.set_xlabel(unit, fontsize=10, color="#415873", labelpad=4)
        for spine in axis.spines.values():
            spine.set_visible(False)

    figure.text(.055, .035, f"每种规模每条路径 72 次计时。23 道有证据标注的题计入覆盖率。"
                f"计时含本地向量计算、Chroma HTTP 和发布版本检查。   /   {data['commit'][:7]}",
                fontsize=10, color="#415873")
    figure.savefig(HERE / "retrieval.png", dpi=145, facecolor=figure.get_facecolor())
    plt.close(figure)


if __name__ == "__main__":
    main()
