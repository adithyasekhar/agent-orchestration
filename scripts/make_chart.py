"""results/eval.png: scenarios passed (v1 vs v2) and cost per scenario, multi-agent vs single agent."""
import json
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt

ROOT = Path(__file__).resolve().parents[1]
INK, MUTED, GRID = "#1f2328", "#59636e", "#e6e8eb"
V1, V2 = "#84b9f3", "#257de0"
MODES = [("supervisor", "Multi-agent\n(supervisor)"), ("single", "Single agent\n(all tools)")]

v1 = json.loads((ROOT / "results/eval_v1.json").read_text(encoding="utf-8"))["summary"]
v2 = json.loads((ROOT / "results/eval.json").read_text(encoding="utf-8"))["summary"]

plt.rcParams.update({"font.size": 10, "axes.edgecolor": GRID, "axes.labelcolor": MUTED, "xtick.color": MUTED,
                     "ytick.color": INK, "font.family": "DejaVu Sans"})
fig, (a, b) = plt.subplots(1, 2, figsize=(10.5, 3.4), gridspec_kw={"width_ratios": [1.35, 1], "wspace": 0.55})

ys = range(len(MODES))
for i, (m, _) in enumerate(MODES):
    for off, data, col, lab in ((-0.19, v1, V1, "v1: first run"), (0.19, v2, V2, "v2: after fixes")):
        val = data[m]["passed"]
        a.barh(i + off, val, height=0.34, color=col, edgecolor="white", linewidth=2, label=lab if i == 0 else None)
        a.text(val + 0.3, i + off, f"{val}/27", va="center", fontsize=9, color=INK)
a.set_yticks(list(ys), [l for _, l in MODES]); a.invert_yaxis()
a.set_xlim(0, 30); a.set_xticks([0, 9, 18, 27])
a.set_xlabel("Scenarios passed (all checks)")
a.set_title("Scenario suite: 27 scenarios, graded on database state", loc="left", fontsize=11, color=INK)
a.legend(frameon=False, loc="upper center", bbox_to_anchor=(0.45, -0.2), ncol=2, fontsize=9, handlelength=1)

for i, (m, _) in enumerate(MODES):
    calls = v2[m]["llm_calls_mean"]
    b.barh(i, calls, height=0.42, color=V2, edgecolor="white", linewidth=2)
    per = v2[m]["cost_usd_total"] / v2[m]["scenarios"]
    b.text(calls + 0.15, i, f"{calls:.1f}  (${per:.4f}/scenario, {v2[m]['latency_s_median']:.1f} s median)", va="center",
           fontsize=9, color=INK)
b.set_yticks(list(ys), [l for _, l in MODES]); b.invert_yaxis()
b.set_xlim(0, 13); b.set_xticks(range(0, 13, 2)); b.set_xlabel("Model calls per scenario (v2)")
b.set_title("Cost of coordination", loc="left", fontsize=11, color=INK)

for ax in (a, b):
    ax.grid(axis="x", color=GRID, linewidth=0.8); ax.set_axisbelow(True)
    for s in ("top", "right", "left"):
        ax.spines[s].set_visible(False)
    ax.tick_params(axis="y", length=0)
fig.savefig(ROOT / "results/eval.png", dpi=160, bbox_inches="tight", facecolor="white")
print("chart written")
