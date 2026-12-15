#!/usr/bin/env python3
"""Build the IEEE-style figures from the benchmark CSVs (300 DPI PNG + vector PDF).

    python generate_ieee_figures.py                         # reads results/
    python generate_ieee_figures.py --results-dir results/quick
    python generate_ieee_figures.py --workload mixed_80_20 --access pipelined

Figures (written to figures/):
    Fig2_Scalability_Throughput_Latency   (a) throughput, (b) P99 latency vs dataset scale
    Fig3_Crash_Recovery_RTO_RPO           (a) RTO, (b) lost acknowledged writes, (c) disk footprint
    Fig4_Fork_CoW_Memory_Overhead         (a) baseline vs peak memory, (b) P99 before vs during fork
    Fig5_ACL_RBAC_Overhead                (a) throughput, (b) mean latency per ACL user
    FigS1_Scalability_All_Workloads       supplementary: every workload / access combination

Each plot has one y-scale (no twin axes). Colours are Okabe-Ito, and every
series also has its own marker or hatch so the figures still read in greyscale.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import matplotlib.transforms as mtransforms  # noqa: E402
import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

try:
    import seaborn as sns  # noqa: E402
except ImportError:  # seaborn is optional; only used for the base style
    sns = None

from bench_config import FIGURES_DIR, MODE_ORDER, RESULTS_DIR, USER_ORDER  # noqa: E402

# Okabe-Ito, fixed order per persistence mode (never re-assigned by rank).
MODE_STYLE = {
    "none":         dict(color="#000000", marker="o", ls="-",  hatch="",     label="none (volatile)"),
    "rdb":          dict(color="#E69F00", marker="s", ls="--", hatch="//",   label="RDB snapshot"),
    "aof-everysec": dict(color="#56B4E9", marker="^", ls="-.", hatch="\\\\", label="AOF everysec"),
    "aof-always":   dict(color="#D55E00", marker="D", ls=":",  hatch="xx",   label="AOF always"),
    "hybrid":       dict(color="#009E73", marker="v", ls="-",  hatch="..",   label="Hybrid RDB+AOF"),
}
USER_STYLE = {
    "default":         dict(color="#999999", hatch="",   label="default (no auth)"),
    "app_client":      dict(color="#0072B2", hatch="//", label="app_client"),
    "backup_operator": dict(color="#E69F00", hatch="..", label="backup_operator"),
    "admin_user":      dict(color="#CC79A7", hatch="xx", label="admin_user"),
}
SHORT = {"none": "none", "rdb": "RDB", "aof-everysec": "AOF-1s", "aof-always": "AOF-alw", "hybrid": "Hybrid"}
TEXT = "#222222"
GRID = "#D9D9D9"
DOUBLE_COL = 7.16   # IEEE two-column width (inches)


def set_ieee_style() -> None:
    if sns is not None:
        sns.set_theme(style="ticks")
    plt.rcParams.update({
        "font.family": "serif",
        "font.serif": ["Times New Roman", "Times", "Nimbus Roman", "DejaVu Serif"],
        "mathtext.fontset": "dejavuserif",
        "font.size": 8, "axes.titlesize": 8.5, "axes.labelsize": 8,
        "xtick.labelsize": 7.5, "ytick.labelsize": 7.5, "legend.fontsize": 7.5,
        "axes.edgecolor": "#555555", "axes.linewidth": 0.6, "axes.labelcolor": TEXT,
        "xtick.color": TEXT, "ytick.color": TEXT, "text.color": TEXT,
        "axes.grid": True, "grid.color": GRID, "grid.linewidth": 0.5, "axes.axisbelow": True,
        "axes.spines.top": False, "axes.spines.right": False,
        "lines.linewidth": 1.6, "lines.markersize": 5,
        "hatch.linewidth": 0.6, "hatch.color": "#FFFFFF",
        "savefig.dpi": 300, "savefig.bbox": "tight", "savefig.pad_inches": 0.03,
    })


def save(fig, name: str, out: Path) -> None:
    out.mkdir(parents=True, exist_ok=True)
    fig.savefig(out / f"{name}.png", dpi=300)
    fig.savefig(out / f"{name}.pdf")
    plt.close(fig)
    print(f"  wrote {out / (name + '.png')}  (+ .pdf)")


def fmt_scale(n: int) -> str:
    return f"{n // 1_000_000}M" if n >= 1_000_000 and n % 1_000_000 == 0 else f"{n // 1000}k"


def fmt_num(v: float) -> str:
    if not np.isfinite(v):
        return "n/a"
    if abs(v) >= 10_000:
        return f"{v / 1000:.0f}k"
    if abs(v) >= 1000:
        return f"{v / 1000:.1f}k"
    if abs(v) >= 100:
        return f"{v:.0f}"
    if abs(v) >= 10:
        return f"{v:.1f}"
    return f"{v:.2f}"


def modes_in(df: pd.DataFrame):
    return [m for m in MODE_ORDER if m in set(df["mode"])]


def maybe_log(ax, values) -> bool:
    v = np.asarray([x for x in values if np.isfinite(x) and x > 0])
    if v.size and v.max() / v.min() > 25:
        ax.set_yscale("log")
        return True
    return False


def label_line_ends(ax, items, x_text: float) -> None:
    """Direct-label line ends, nudging labels apart in axes-fraction space."""
    ax.figure.canvas.draw()
    to_ax = ax.transAxes.inverted()
    placed = []
    for x, y, text in items:
        _, fy = to_ax.transform(ax.transData.transform((x, y)))
        placed.append([fy, text])
    placed.sort()
    gap = 0.075
    for i in range(1, len(placed)):
        placed[i][0] = max(placed[i][0], placed[i - 1][0] + gap)
    overflow = placed[-1][0] - 0.98 if placed else 0
    if overflow > 0:
        for p in placed:
            p[0] -= overflow
    trans = mtransforms.blended_transform_factory(ax.transData, ax.transAxes)
    for fy, text in placed:
        ax.text(x_text, fy, text, transform=trans, fontsize=6.5, va="center", ha="left", color=TEXT)


def bar_labels(ax, bars, values, fmt=fmt_num, rotation=0, fontsize=6.5) -> None:
    for b, v in zip(bars, values):
        if not np.isfinite(v):
            continue
        ax.annotate(fmt(v), (b.get_x() + b.get_width() / 2, b.get_height()), xytext=(0, 2),
                    textcoords="offset points", ha="center", va="bottom", fontsize=fontsize,
                    rotation=rotation, color=TEXT)


def read(results: Path, name: str):
    p = results / name
    if not p.exists():
        print(f"  skip: {p} not found")
        return None
    return pd.read_csv(p)


# ----------------------------------------------------------------------- Fig. 2
def scal_agg(df: pd.DataFrame, workload: str, access: str) -> pd.DataFrame:
    sel = df[(df.workload == workload) & (df.access == access)]
    return (sel.groupby(["mode", "scale"])
            .agg(tput=("throughput_ops", "mean"), tput_sd=("throughput_ops", "std"),
                 p99=("p99_latency_ms", "mean"), p99_sd=("p99_latency_ms", "std"))
            .reset_index())


def plot_scal_panel(ax, g: pd.DataFrame, scales, metric: str, ylabel: str, label_ends=True) -> None:
    xs = np.arange(len(scales))
    ends = []
    for m in modes_in(g):
        sub = g[g["mode"] == m].set_index("scale").reindex(scales)
        st = MODE_STYLE[m]
        sd = sub[f"{metric}_sd"].fillna(0).to_numpy()
        ax.errorbar(xs, sub[metric].to_numpy(), yerr=sd, color=st["color"], marker=st["marker"],
                    ls=st["ls"], capsize=2, elinewidth=0.6, markersize=4.5, label=st["label"],
                    markeredgecolor="white", markeredgewidth=0.5)
        ends.append((xs[-1], sub[metric].to_numpy()[-1], fmt_num(sub[metric].to_numpy()[-1])))
    ax.set_xticks(xs, [fmt_scale(s) for s in scales])
    ax.set_xlim(-0.25, len(scales) - 1 + (0.55 if label_ends else 0.25))
    ax.set_xlabel("Dataset Scale (keys)")
    ax.set_ylabel(ylabel)
    maybe_log(ax, g[metric].to_numpy())
    if label_ends:
        label_line_ends(ax, [e for e in ends if np.isfinite(e[1])], xs[-1] + 0.1)


def fig2(results: Path, out: Path, workload: str, access: str) -> None:
    df = read(results, "benchmark_scalability.csv")
    if df is None:
        return
    df = df[df.workload != "bulk_load"]
    scales = sorted(df.scale.unique())
    g = scal_agg(df, workload, access)
    if g.empty:
        print(f"  skip Fig2: no rows for workload={workload} access={access}")
        return
    fig, (a, b) = plt.subplots(1, 2, figsize=(DOUBLE_COL, 2.7))
    plot_scal_panel(a, g, scales, "tput", "Throughput (ops/sec)")
    unit = "per op" if access == "concurrent" else "per batch"
    plot_scal_panel(b, g, scales, "p99", f"P99 Tail Latency (ms, {unit})")
    a.set_title("(a) Throughput", loc="left")
    b.set_title("(b) 99th-percentile tail latency", loc="left")
    h, l = a.get_legend_handles_labels()
    fig.legend(h, l, loc="upper center", ncol=5, frameon=False, bbox_to_anchor=(0.5, 1.07))
    fig.tight_layout(w_pad=2.5)
    save(fig, "Fig2_Scalability_Throughput_Latency", out)


def figS1(results: Path, out: Path) -> None:
    df = read(results, "benchmark_scalability.csv")
    if df is None:
        return
    df = df[df.workload != "bulk_load"]
    combos = [(w, a) for w in ("mixed_80_20", "write_50_50") for a in ("concurrent", "pipelined")
              if not df[(df.workload == w) & (df.access == a)].empty]
    if not combos:
        return
    scales = sorted(df.scale.unique())
    fig, axes = plt.subplots(2, len(combos), figsize=(DOUBLE_COL, 4.4), squeeze=False)
    for j, (w, acc) in enumerate(combos):
        g = scal_agg(df, w, acc)
        plot_scal_panel(axes[0, j], g, scales, "tput", "Throughput (ops/sec)" if j == 0 else "", label_ends=False)
        plot_scal_panel(axes[1, j], g, scales, "p99", "P99 Latency (ms)" if j == 0 else "", label_ends=False)
        axes[0, j].set_title(f"{w.replace('_', ' ')} / {acc}", fontsize=7.5)
        axes[0, j].set_xlabel("")
    h, l = axes[0, 0].get_legend_handles_labels()
    fig.legend(h, l, loc="upper center", ncol=5, frameon=False, bbox_to_anchor=(0.5, 1.04))
    fig.tight_layout()
    save(fig, "FigS1_Scalability_All_Workloads", out)


# ----------------------------------------------------------------------- Fig. 3
def fig3(results: Path, out: Path) -> None:
    df = read(results, "benchmark_crash_recovery.csv")
    if df is None:
        return
    for col in ("rdb_check", "aof_check"):  # pandas parses the literal "N/A" as NaN
        df[col] = df[col].fillna("N/A").astype(str)
    g = (df.groupby("mode")
         .agg(rto=("rto_ms", "mean"), rto_sd=("rto_ms", "std"), load=("redis_load_ms", "mean"),
              lost=("tracked_writes_lost", "mean"), acked=("tracked_writes_acked", "first"),
              dloss=("dataset_loss_pct", "mean"), disk=("disk_mb_at_crash", "mean"),
              rdb=("rdb_check", lambda s: "/".join(sorted(set(s)))),
              aof=("aof_check", lambda s: "/".join(sorted(set(s))))))
    modes = [m for m in MODE_ORDER if m in g.index]
    g = g.loc[modes]
    x = np.arange(len(modes))
    colors = [MODE_STYLE[m]["color"] for m in modes]
    hatches = [MODE_STYLE[m]["hatch"] for m in modes]

    def integrity_tag(m):
        r, a = g.loc[m, "rdb"], g.loc[m, "aof"]
        parts = [f"rdb:{r}" if r != "N/A" else "", f"aof:{a}" if a != "N/A" else ""]
        return "\n".join(p for p in parts if p) or "no files"

    ticks = [f"{SHORT[m]}\n{integrity_tag(m)}" for m in modes]
    fig, axes = plt.subplots(1, 3, figsize=(DOUBLE_COL, 3.0))
    a, b, c = axes

    w = 0.38
    b1 = a.bar(x - w / 2, g.rto, w, yerr=g.rto_sd.fillna(0), color=colors, hatch=hatches,
               edgecolor="white", linewidth=0.6, capsize=2, error_kw=dict(elinewidth=0.6), label="Total RTO")
    b2 = a.bar(x + w / 2, g.load.fillna(0), w, color=colors, alpha=0.45, edgecolor="white",
               linewidth=0.6, label="Redis load phase")
    for bar, v, sd in zip(b1, g.rto, g.rto_sd.fillna(0)):
        a.annotate(fmt_num(v), (bar.get_x() + bar.get_width() / 2, v + sd), xytext=(0, 1.5),
                   textcoords="offset points", ha="center", va="bottom", fontsize=5.5)
    bar_labels(a, b2, g.load.to_numpy(), fontsize=5.5)
    a.set_ylabel("Recovery Time Objective, RTO (ms)")
    a.set_title("(a) RTO after SIGKILL", loc="left")
    a.set_ylim(0, float(np.nanmax((g.rto + g.rto_sd.fillna(0)).to_numpy())) * 1.4)
    a.legend(handles=[plt.Rectangle((0, 0), 1, 1, fc="#777777"), plt.Rectangle((0, 0), 1, 1, fc="#777777", alpha=0.45)],
             labels=["Restart to ready", "Dataset load (log)"], frameon=False, fontsize=6.5, loc="upper left")

    bars = b.bar(x, g.lost, 0.6, color=colors, hatch=hatches, edgecolor="white", linewidth=0.6)
    for bar, lost, dl in zip(bars, g.lost, g.dloss):
        b.annotate(f"{lost:,.0f}\n{dl:.1f}%", (bar.get_x() + bar.get_width() / 2, bar.get_height()),
                   xytext=(0, 2), textcoords="offset points", ha="center", va="bottom", fontsize=5.5)
    b.text(0.98, 0.98, "label: lost writes /\n% of whole dataset lost", transform=b.transAxes,
           ha="right", va="top", fontsize=5.5, color="#555555")
    acked = int(g.acked.max())
    b.set_ylabel(f"Lost Acknowledged Writes (of {acked:,})")
    b.set_ylim(0, max(acked, float(g.lost.max())) * 1.25)
    b.set_title("(b) Data loss, RPO", loc="left")

    bars = c.bar(x, g.disk, 0.6, color=colors, hatch=hatches, edgecolor="white", linewidth=0.6)
    bar_labels(c, bars, g.disk.to_numpy(), fontsize=5.5)
    c.set_ylabel("Disk Footprint at Crash (MB)")
    c.set_title("(c) Persistence files on disk", loc="left")

    for ax in axes:
        ax.set_xticks(x, ticks, fontsize=5.5)
        ax.margins(y=0.15)
    fig.tight_layout(w_pad=1.5)
    save(fig, "Fig3_Crash_Recovery_RTO_RPO", out)


# ----------------------------------------------------------------------- Fig. 4
def fig4(results: Path, out: Path) -> None:
    df = read(results, "benchmark_fork_overhead.csv")
    if df is None:
        return
    g = df.groupby("mode").mean(numeric_only=True)
    cmds = df.groupby("mode")["fork_command"].first()
    modes = [m for m in MODE_ORDER if m in g.index]
    g = g.loc[modes]
    x = np.arange(len(modes))
    cmd_short = {"BGSAVE": "BGSAVE", "BGREWRITEAOF": "AOF rewrite"}
    ticks = [f"{SHORT[m]}\n{cmd_short.get(cmds[m], cmds[m])}\nfork {g.loc[m, 'fork_latency_ms']:.1f} ms" for m in modes]
    has_cgroup = g["container_mem_peak_mb"].notna().any()

    fig, (a, b) = plt.subplots(1, 2, figsize=(DOUBLE_COL, 2.9))
    series = [("baseline_rss_mb", "Baseline RSS", 1.0, ""),
              ("est_peak_total_mb", "Peak RSS + CoW (est.)", 1.0, "//")]
    if has_cgroup:
        series.append(("container_mem_peak_mb", "Peak container memory", 1.0, "xx"))
    w = 0.8 / len(series)
    for k, (col, lab, _alpha, hatch) in enumerate(series):
        shade = ["#BBBBBB", "#555555", "#0072B2"][k]
        bars = a.bar(x - 0.4 + w * (k + 0.5), g[col], w, color=shade, hatch=hatch,
                     edgecolor="white", linewidth=0.6, label=lab)
        bar_labels(a, bars, g[col].to_numpy(), fontsize=5.5, rotation=90 if len(series) > 2 else 0)
    a.set_ylabel("Memory (MB)")
    a.set_title("(a) Fork copy-on-write memory", loc="left")
    a.legend(frameon=False, fontsize=6.5, loc="upper left")
    a.set_ylim(0, float(np.nanmax(g[[c for c, *_ in series]].to_numpy())) * 1.6)

    w = 0.38
    b1 = b.bar(x - w / 2, g.baseline_p99_ms, w, color="#BBBBBB", edgecolor="white", linewidth=0.6,
               label="Steady state (no fork)")
    b2 = b.bar(x + w / 2, g.fork_p99_ms, w, color=[MODE_STYLE[m]["color"] for m in modes],
               hatch=[MODE_STYLE[m]["hatch"] for m in modes], edgecolor="white", linewidth=0.6,
               label="During BGSAVE / BGREWRITEAOF")
    bar_labels(b, b1, g.baseline_p99_ms.to_numpy(), fontsize=6)
    for bar, v, d in zip(b2, g.fork_p99_ms, g.p99_degradation_pct):
        b.annotate(f"{fmt_num(v)}\n({d:+.0f}%)", (bar.get_x() + bar.get_width() / 2, bar.get_height()),
                   xytext=(0, 2), textcoords="offset points", ha="center", va="bottom", fontsize=5.8)
    b.set_ylabel("P99 Write Latency (ms)")
    b.set_title("(b) Tail latency during fork", loc="left")
    b.legend(frameon=False, fontsize=6.5, loc="upper left")
    b.set_ylim(0, float(np.nanmax(g[["baseline_p99_ms", "fork_p99_ms"]].to_numpy())) * 1.45)
    for ax in (a, b):
        ax.set_xticks(x, ticks, fontsize=6)
    fig.tight_layout(w_pad=2)
    save(fig, "Fig4_Fork_CoW_Memory_Overhead", out)


# ----------------------------------------------------------------------- Fig. 5
def fig5(results: Path, out: Path) -> None:
    df = read(results, "benchmark_acl_rbac.csv")
    if df is None:
        return
    pol = read(results, "benchmark_acl_policy.csv")
    rates = {}
    if pol is not None:
        for u, s in pol.groupby("user")["passed"]:
            rates[u] = (int(s.sum()), int(s.count()))

    g = df.groupby(["workload", "user"]).agg(tput=("throughput_ops", "mean"), tput_sd=("throughput_ops", "std"),
                                             mean_ms=("mean_latency_ms", "mean"),
                                             mean_sd=("mean_latency_ms", "std")).reset_index()
    wl_order = [w for w in ("mixed_80_20", "admin_lastsave", "connect_auth_ping") if w in set(g.workload)]
    wl_label = {"mixed_80_20": "App KV 80/20\n(ops/s)", "admin_lastsave": "Backup LASTSAVE\n(ops/s)",
                "connect_auth_ping": "Connect+AUTH+PING\n(conn/s)"}
    base = g[g.user == "default"].set_index("workload")

    fig, (a, b) = plt.subplots(1, 2, figsize=(DOUBLE_COL, 3.0))
    users_present = [u for u in USER_ORDER if u in set(g.user)]
    slot = 0.8 / max(1, len(users_present))
    handles = {}
    for wi, wl in enumerate(wl_order):
        sub = g[g.workload == wl].set_index("user")
        us = [u for u in users_present if u in sub.index]
        for k, u in enumerate(us):
            st = USER_STYLE[u]
            xpos = wi - 0.4 + slot * (k + 0.5) + (len(users_present) - len(us)) * slot / 2
            for ax, col, sdcol in ((a, "tput", "tput_sd"), (b, "mean_ms", "mean_sd")):
                bar = ax.bar(xpos, sub.loc[u, col], slot * 0.95, yerr=np.nan_to_num(sub.loc[u, sdcol]),
                             color=st["color"], hatch=st["hatch"], edgecolor="white", linewidth=0.6,
                             capsize=1.5, error_kw=dict(elinewidth=0.5))
                handles[u] = bar
                v = sub.loc[u, col]
                ref = base.loc[wl, col] if wl in base.index else np.nan
                # default shows its absolute value; other users show the delta vs default
                txt = fmt_num(v) if u == "default" or not np.isfinite(ref) else f"{100 * (v - ref) / ref:+.1f}%"
                top = v + float(np.nan_to_num(sub.loc[u, sdcol]))  # clear the error bar
                ax.annotate(txt, (xpos, top), xytext=(0, 2), textcoords="offset points", ha="center",
                            va="bottom", fontsize=5.2, rotation=90 if len(us) > 3 and u != "default" else 0)
    for ax in (a, b):
        ax.set_xticks(np.arange(len(wl_order)), [wl_label[w] for w in wl_order], fontsize=6.5)
        ax.margins(y=0.25)
    a.set_ylabel("Throughput (ops/sec or connections/sec)")
    a.set_title("(a) Throughput by ACL identity", loc="left")
    b.set_ylabel("Mean Latency (ms)")
    b.set_title("(b) Mean latency by ACL identity", loc="left")
    fig.text(0.5, -0.02, "Bar labels: absolute value for default; change relative to default for ACL users.",
             ha="center", fontsize=6, color="#555555")
    labels = []
    for u in users_present:
        r = rates.get(u)
        labels.append(USER_STYLE[u]["label"] + (f"  [policies {r[0]}/{r[1]} enforced]" if r else ""))
    fig.legend([handles[u] for u in users_present], labels, loc="upper center", ncol=2, frameon=False,
               bbox_to_anchor=(0.5, 1.1), fontsize=6.8)
    fig.tight_layout(w_pad=2)
    save(fig, "Fig5_ACL_RBAC_Overhead", out)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--results-dir", type=Path, default=RESULTS_DIR)
    ap.add_argument("--out-dir", type=Path, default=FIGURES_DIR)
    ap.add_argument("--workload", default="write_50_50", choices=["mixed_80_20", "write_50_50"],
                    help="workload shown in Fig. 2")
    ap.add_argument("--access", default="concurrent", choices=["concurrent", "pipelined"],
                    help="client access pattern shown in Fig. 2")
    args = ap.parse_args()
    set_ieee_style()
    print(f"Reading {args.results_dir.resolve()}  ->  writing {args.out_dir.resolve()}")
    fig2(args.results_dir, args.out_dir, args.workload, args.access)
    fig3(args.results_dir, args.out_dir)
    fig4(args.results_dir, args.out_dir)
    fig5(args.results_dir, args.out_dir)
    figS1(args.results_dir, args.out_dir)
    return 0


if __name__ == "__main__":
    sys.exit(main())
