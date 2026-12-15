#!/usr/bin/env python3
"""Draw Fig. 1: (a) research process flow and (b) testbed architecture.

    python generate_architecture_figure.py   ->  figures/Fig1_Methodology_Architecture.png (+ .pdf)
"""
import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
from matplotlib.patches import FancyArrowPatch, FancyBboxPatch  # noqa: E402

from bench_config import FIGURES_DIR  # noqa: E402

INK = "#222222"
MUTED = "#555555"
EDGE = "#444444"
FILL = "#F2F2F2"
ACCENT = "#DCEAF7"   # light blue for experiment boxes
GOOD = "#E3F2EA"     # light green for validation
MODE_COLORS = ["#000000", "#E69F00", "#56B4E9", "#D55E00", "#009E73"]


def box(ax, x, y, w, h, text, fill=FILL, size=6.6, weight="normal", edge=EDGE, ls="-"):
    ax.add_patch(FancyBboxPatch((x, y), w, h, boxstyle="round,pad=0.004,rounding_size=0.012",
                                fc=fill, ec=edge, lw=0.7, ls=ls))
    ax.text(x + w / 2, y + h / 2, text, ha="center", va="center", fontsize=size, color=INK,
            weight=weight, linespacing=1.15)


def arrow(ax, x1, y1, x2, y2, style="-|>", ls="-", color=EDGE, rad=0.0):
    ax.add_patch(FancyArrowPatch((x1, y1), (x2, y2), arrowstyle=style, mutation_scale=7,
                                 lw=0.8, color=color, ls=ls, connectionstyle=f"arc3,rad={rad}"))


def main() -> None:
    plt.rcParams.update({"font.family": "serif",
                         "font.serif": ["Times New Roman", "Times", "DejaVu Serif"]})
    fig = plt.figure(figsize=(7.16, 3.9))
    ax = fig.add_axes([0, 0, 1, 1])
    ax.set_xlim(0, 1)
    ax.set_ylim(0, 1)
    ax.axis("off")

    # ---------------- (a) process flow -----------------------------------
    ax.text(0.01, 0.975, "(a) Research process", fontsize=8, weight="bold", va="top", color=INK)
    steps = [
        ("1. Objectives O1 to O4", FILL),
        ("2. Literature extraction\n20 peer-reviewed studies", FILL),
        ("3. Evaluation pillars: model design,\nintegrity, scalability, access control", FILL),
        ("4. Deterministic dataset (seed 42)\nSTRING + HASH, SHA-256 digests", FILL),
        ("5. Docker testbed: 5 x Redis 7.2\n2 GB RAM, 2 CPUs each", FILL),
        ("6. Persistence configs + ACL roles", FILL),
        ("7. Experiments E1 to E4", ACCENT),
        ("8. Validation: check-rdb / check-aof,\nSHA-256 state match, 3 repeats", GOOD),
        ("9. Analysis, Tables II to V, Fig. 2 to 5", FILL),
    ]
    x, w, h, top, gap = 0.02, 0.30, 0.078, 0.925, 0.0255
    ys = []
    for i, (label, fill) in enumerate(steps):
        y = top - (i + 1) * h - i * gap
        ys.append(y)
        box(ax, x, y, w, h, label, fill=fill, size=6.3)
        if i:
            arrow(ax, x + w / 2, ys[i - 1], x + w / 2, y + h)

    # ---------------- (b) architecture -----------------------------------
    X0 = 0.37
    ax.text(X0, 0.975, "(b) Testbed architecture", fontsize=8, weight="bold", va="top", color=INK)

    # Host harness
    box(ax, X0, 0.745, 0.60, 0.19, "", fill="#FAFAFA", edge=MUTED, ls="--")
    ax.text(X0 + 0.008, 0.925, "Host: Windows 11, Python 3.13 harness", fontsize=6.2, color=MUTED, va="top")
    hb = [("generate_dataset.py\nrecords + digests", 0.385, 0.13, FILL),
          ("benchmark.py\nE1 scale | E2 fork\nE3 crash | E4 ACL", 0.535, 0.20, ACCENT),
          ("generate_ieee_figures.py\nresults/*.csv to Fig. 2 to 5", 0.755, 0.20, FILL)]
    for label, bx, bw, fill in hb:
        box(ax, bx, 0.765, bw, 0.12, label, fill=fill, size=6.1)
    arrow(ax, 0.515, 0.825, 0.535, 0.825)
    arrow(ax, 0.735, 0.825, 0.755, 0.825)

    # Docker engine
    box(ax, X0, 0.055, 0.60, 0.615, "", fill="#FAFAFA", edge=MUTED, ls="--")
    ax.text(X0 + 0.008, 0.66, "Docker Desktop (WSL2) with docker compose",
            fontsize=6.2, color=MUTED, va="top")
    modes = [("redis-none", ":6381", 'save ""\nAOF off'),
             ("redis-rdb", ":6382", "save 60 1000\nAOF off"),
             ("redis-aof-\neverysec", ":6383", "AOF on\nfsync 1 s"),
             ("redis-aof-\nalways", ":6384", "AOF on\nfsync each write"),
             ("redis-hybrid", ":6385", "save 60 1000\nAOF + RDB\npreamble")]
    cw, cg = 0.108, 0.0085
    cx0 = X0 + 0.012
    for i, (name, port, cfg) in enumerate(modes):
        cx = cx0 + i * (cw + cg)
        ax.add_patch(FancyBboxPatch((cx, 0.335), cw, 0.29, boxstyle="round,pad=0.004,rounding_size=0.01",
                                    fc="#FFFFFF", ec=MODE_COLORS[i], lw=1.3))
        ax.text(cx + cw / 2, 0.595, name, ha="center", va="top", fontsize=6.0, weight="bold", color=INK,
                linespacing=1.25)
        ax.text(cx + cw / 2, 0.525, port, ha="center", va="top", fontsize=5.8, color=MUTED)
        ax.text(cx + cw / 2, 0.47, cfg, ha="center", va="top", fontsize=5.6, color=INK, linespacing=1.1)
        box(ax, cx, 0.235, cw, 0.065, f"./data/{['none', 'rdb', 'aof_everysec', 'aof_always', 'hybrid'][i]}",
            fill=FILL, size=5.2)
        arrow(ax, cx + cw / 2, 0.335, cx + cw / 2, 0.30, style="<|-|>")
    ax.text(X0 + 0.30, 0.215, "bind mounts: dump.rdb, appendonlydir/ (base + incr + manifest); redis.conf and users.acl read-only",
            ha="center", va="top", fontsize=5.6, color=MUTED)
    # E3 crash path
    box(ax, X0 + 0.012, 0.075, 0.27, 0.085, "E3: docker kill (SIGKILL), then docker start;\nRTO timer stops at loading:0",
        fill="#FBE9E1", size=5.8)
    box(ax, X0 + 0.305, 0.075, 0.283, 0.085,
        "One-shot validation container (volumes_from):\nredis-check-rdb, redis-check-aof", fill=GOOD, size=5.8)

    # Client traffic arrow host -> containers
    arrow(ax, 0.635, 0.765, 0.635, 0.628, style="<|-|>")
    ax.text(0.645, 0.705, "RESP over 127.0.0.1, ACL AUTH,\n8 client threads, pipelines of 50",
            fontsize=5.8, color=MUTED, va="center")

    out = FIGURES_DIR
    out.mkdir(parents=True, exist_ok=True)
    fig.savefig(out / "Fig1_Methodology_Architecture.png", dpi=300, bbox_inches="tight", pad_inches=0.02)
    fig.savefig(out / "Fig1_Methodology_Architecture.pdf", bbox_inches="tight", pad_inches=0.02)
    print(f"wrote {out / 'Fig1_Methodology_Architecture.png'} (+ .pdf)")


if __name__ == "__main__":
    main()
