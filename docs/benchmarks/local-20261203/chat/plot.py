"""Render the eight live chat and replay observations from the adjacent summary."""
import json
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.ticker import MaxNLocator


HERE = Path(__file__).resolve().parent
BG, INK, TEAL, BLUE, GRID = "#F5F8FA", "#162E45", "#007E76", "#788BA5", "#DEE6EC"
LABELS = {"login": "登录 401", "ledger": "账单流水", "login-and-ledger": "401 与账单",
          "access-and-ledger": "403 与账单"}


def main():
    data = json.loads((HERE / "summary.json").read_bytes())
    groups = data["groups"]
    plt.rcParams.update({"font.family": "sans-serif",
                         "font.sans-serif": ["Microsoft YaHei", "Noto Sans CJK SC", "SimHei"],
                         "axes.unicode_minus": False, "text.color": INK})
    fig = plt.figure(figsize=(12, 7.5), facecolor=BG)
    fig.text(.055, .905, "真实聊天与回执重发的耗时", fontsize=26, weight="bold")
    fig.text(.056, .856, f"{data['model']}   /   本机 Nginx 网关、单个 API 进程   /   每档 4 个场景，各测 1 次",
             fontsize=11.5, color="#475E72")

    rows, y_positions, headings = [], [], []
    y = 0
    for group in groups:
        headings.append((y, "串行" if group["concurrency"] == 1 else f"{group['concurrency']} 并发"))
        for row in group["rows"]:
            y += 1
            y_positions.append(y)
            rows.append(row)
        y += 1.45

    def panel(left, key, divisor, title, color, show_labels):
        ax = fig.add_axes([left, .228, .307, .525], facecolor=BG)
        values = [row[key] / divisor for row in rows]
        ax.set_title(title, loc="left", fontsize=15, weight="bold", color=color, pad=12)
        ax.set_xlim(0, max(values) * 1.20)
        ax.set_ylim(y_positions[-1] + .65, -.35)
        ax.xaxis.set_major_locator(MaxNLocator(nbins=5, integer=True))
        ax.grid(axis="x", color=GRID, linewidth=.8)
        ax.tick_params(axis="both", length=0, labelsize=10.5, labelcolor="#475E72", pad=6)
        ax.set_yticks(y_positions, [LABELS[row["case"]] for row in rows] if show_labels else [])
        for spine in ax.spines.values():
            spine.set_visible(False)
        ax.hlines(y_positions, 0, values, colors=color, linewidth=2, alpha=.5)
        ax.scatter(values, y_positions, s=55, color=color, zorder=3)
        for value, row_y in zip(values, y_positions):
            ax.annotate(f"{value:.2f}", (value, row_y), xytext=(7, 0), textcoords="offset points",
                        va="center", color=INK, fontsize=10.5)
        if show_labels:
            for row_y, label in headings:
                ax.text(-.045, row_y, label, transform=ax.get_yaxis_transform(), ha="right", va="center",
                        color=INK, weight="bold", fontsize=11.5)

    panel(.206, "fresh_ms", 1000, "首次处理（秒）", BLUE, True)
    panel(.613, "replay_ms", 1, "已提交请求的同号重发（毫秒）", TEAL, False)
    same = sum(row["same_body"] for row in rows)
    added = sum(group["replay_process_sdk_calls_delta"] for group in groups)
    fig.add_artist(plt.Line2D([.055, .94], [.163, .163], transform=fig.transFigure, color=GRID))
    fig.text(.055, .113, f"{same}/{len(rows)} 份重发回执与原回执完全一致，重发新增模型调用 {added} 次。",
             fontsize=13.5, color=TEAL, weight="bold")
    fig.text(.055, .065, "每行比较同一条请求。首次处理后，使用相同的会话、消息与请求编号重发，服务直接读取已保存的回执。",
             fontsize=10.5, color="#475E72")
    fig.savefig(HERE / "replay.png", dpi=160, facecolor=BG)
    plt.close(fig)


if __name__ == "__main__":
    main()
