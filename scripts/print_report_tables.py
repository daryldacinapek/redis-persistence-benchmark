"""Print Tables II, III and IV of the report straight from the result CSVs.

    python scripts/print_report_tables.py                 # uses results/
    python scripts/print_report_tables.py results/quick   # any other results folder
    python scripts/print_report_tables.py --only 3        # just one table (2, 3 or 4)

Nothing is hard-coded: every value is recomputed from the raw per-run rows, so the
output can be compared line by line with the tables in the IEEE report.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd
from tabulate import tabulate

ROOT = Path(__file__).resolve().parent.parent
_args = sys.argv[1:]
ONLY = {"2", "3", "4"}
if "--only" in _args:
    i = _args.index("--only")
    ONLY = set(_args[i + 1].split(","))
    del _args[i:i + 2]
RES = Path(_args[0]) if _args else ROOT / "results"
MODES = ["none", "rdb", "aof-everysec", "aof-always", "hybrid"]


def banner(title: str) -> None:
    print("\n" + "=" * 104 + f"\n  {title}\n" + "=" * 104)


def table2() -> None:
    d = pd.read_csv(RES / "benchmark_scalability.csv")
    d = d[d.workload != "bulk_load"]
    g = d.groupby(["mode", "workload", "access", "scale"]).mean(numeric_only=True)
    # disk is the largest footprint seen in the three runs, as in the benchmark's own summary
    g["disk_mb"] = d.groupby(["mode", "workload", "access", "scale"]).disk_mb.max()
    top = int(d.scale.max())
    rows = []
    for m in MODES:
        w = lambda s, col="throughput_ops", wl="write_50_50", ac="concurrent": g.loc[(m, wl, ac, s), col]
        ref = g.loc[("none", "write_50_50", "concurrent", top), "throughput_ops"]
        delta = "ref." if m == "none" else f"{(w(top) / ref - 1) * 100:+.1f}"
        rows.append([m] + [f"{w(s):,.0f}" for s in sorted(d.scale.unique())] + [
            delta, f"{w(top, wl='mixed_80_20'):,.0f}", f"{w(top, 'mean_latency_ms'):.2f}",
            f"{w(top, 'p99_latency_ms'):.2f}", f"{w(top, 'cpu_pct'):.1f}",
            f"{w(top, ac='pipelined'):,.0f}", f"{w(top, 'disk_mb'):.1f}"])
    scales = [f"W50 {s // 1000}k" for s in sorted(d.scale.unique())]
    hdr = ["Mode"] + scales + [f"vs none %", "M80 top", "mean ms", "P99 ms", "CPU %", "Pipelined", "Disk MB"]
    banner(f"TABLE II  Scalability, throughput (ops/s) and latency  |  top scale = {top:,} records, "
           f"mean of {d.repeat.nunique()} runs")
    print(tabulate(rows, hdr, tablefmt="simple", stralign="right", disable_numparse=True))


def table3() -> None:
    c = pd.read_csv(RES / "benchmark_crash_recovery.csv")
    f = pd.read_csv(RES / "benchmark_fork_overhead.csv").set_index("mode")
    rows = []
    for m in MODES:
        x = c[c["mode"] == m]
        checks = "+".join(k for k, col in (("RDB", "rdb_check"), ("AOF", "aof_check")) if (x[col] == "PASS").all())
        load = x.redis_load_ms.mean()
        rows.append([m, f"{x.rto_ms.mean():,.0f} ± {x.rto_ms.std():.0f}",
                     "n/a" if pd.isna(load) else f"{load:,.0f}",
                     f"{x.tracked_writes_lost.mean():,.0f}", f"{x.dataset_loss_pct.mean():.2f}",
                     "MATCH" if x.digest_match.all() else "MISMATCH", (checks + " pass") if checks else "no files",
                     f"{x.disk_mb_at_crash.mean():.1f}", f.loc[m, "fork_command"],
                     f"{f.loc[m, 'fork_latency_ms']:.2f}", f"{f.loc[m, 'bg_duration_ms'] / 1000:.1f}",
                     f"{f.loc[m, 'cow_peak_mb']:.1f}", f"{f.loc[m, 'container_mem_peak_mb']:.1f}",
                     f"{f.loc[m, 'p99_degradation_pct']:+.1f}"])
    hdr = ["Mode", "RTO ms", "Load ms", "Lost", "Loss %", "SHA-256", "File check", "Disk MB",
           "Fork cmd", "Fork ms", "BG s", "CoW MB", "Cgroup MB", "P99 %"]
    banner(f"TABLE III  Crash recovery ({len(c) // len(MODES)} repeats, {int(c.tracked_writes_acked.iloc[0]):,} "
           f"tracked writes) and fork copy-on-write ({int(f.scale.iloc[0]):,} records)")
    print(tabulate(rows, hdr, tablefmt="simple", stralign="right", disable_numparse=True))


def table4() -> None:
    p = pd.read_csv(RES / "benchmark_acl_policy.csv")
    r = pd.read_csv(RES / "benchmark_acl_rbac.csv")
    g = r.groupby(["user", "workload"]).mean(numeric_only=True)
    rows = []
    for u in ["default", "app_client", "backup_operator", "admin_user", "intruder"]:
        x = p[p.user == u]

        def cell(wl: str, unit: str = "") -> str:
            if (u, wl) not in g.index:
                return "-"
            v = g.loc[(u, wl)]
            tag = "ref." if u == "default" else f"{v.tput_delta_pct:+.2f}%"
            return f"{v.throughput_ops:,.0f}{unit} ({tag})"

        rows.append([u, f"{int(x.passed.sum())}/{len(x)}", int((x.actual == "DENY").sum()),
                     cell("mixed_80_20"), cell("admin_lastsave"), cell("connect_auth_ping"),
                     "-" if (u, "connect_auth_ping") not in g.index else f"{g.loc[(u, 'connect_auth_ping')].mean_latency_ms:.2f}"])
    hdr = ["Identity", "Policies", "Denied", "Mixed 80/20 ops/s", "LASTSAVE ops/s", "Connect+AUTH conn/s", "Conn ms"]
    banner(f"TABLE IV  Redis ACL RBAC  |  {int(p.passed.sum())}/{len(p)} policy cases passed, "
           f"unauthorized executions = {int(((p.expected == 'DENY') & (p.actual == 'ALLOW')).sum())}")
    print(tabulate(rows, hdr, tablefmt="simple", stralign="right", disable_numparse=True))


if __name__ == "__main__":
    print(f"results folder: {RES}")
    if "2" in ONLY:
        table2()
    if "3" in ONLY:
        table3()
    if "4" in ONLY:
        table4()
