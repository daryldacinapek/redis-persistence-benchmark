#!/usr/bin/env python3
"""Redis persistence trade-off benchmark (RDB vs AOF vs hybrid) with ACL RBAC.

Runs four experiment suites against the five containers in docker-compose.yml:

  1  Scalability   throughput, mean/P99 latency, CPU, RSS and disk footprint at
                   100k / 500k / 1M keys, for 80/20 and 50/50 read/write mixes,
                   with concurrent single-command clients and pipelined clients.
  2  Fork / CoW    BGSAVE or BGREWRITEAOF under concurrent write load at 500k
                   keys: copy-on-write memory, fork time, P99 latency during fork.
  3  Crash         200k keys + 10k acknowledged tracked writes, then docker kill
                   (SIGKILL); redis-check-rdb / redis-check-aof on the files left
                   behind; restart; RTO, RPO (lost acknowledged writes) and
                   SHA-256 state comparison.
  4  ACL RBAC      least-privilege policy matrix for default / app_client /
                   backup_operator / admin_user, plus auth and authorization
                   overhead.

Raw results go to results/*.csv (results/quick/ with --quick); a full copy of
the terminal output goes to results/benchmark_log_<timestamp>.txt.

Examples:
    python benchmark.py                       # full run, all experiments
    python benchmark.py --quick               # smoke test (~5-10 min)
    python benchmark.py --experiments 3 4     # selected experiments
    python benchmark.py --modes rdb hybrid    # selected persistence modes
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import platform
import random
import re
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd
import psutil
import redis
from redis.exceptions import (AuthenticationError, BusyLoadingError,
                              ConnectionError as RedisConnectionError,
                              NoPermissionError, RedisError, ResponseError,
                              TimeoutError as RedisTimeoutError)
from tabulate import tabulate

import generate_dataset as gd
from bench_config import (MB, MODE_BY_NAME, MODE_ORDER, MODES, REDIS_HOST,
                          RESULTS_DIR, USERS, PersistenceMode)

try:
    import docker
except ImportError:  # reported in docker_client()
    docker = None

OUT_DIR: Path = RESULTS_DIR
now = time.perf_counter

# =============================================================================
# Console helpers
# =============================================================================


class Tee:
    """Duplicate stdout into a log file so the full run can be archived."""

    def __init__(self, path: Path):
        self.stdout = sys.stdout
        self.file = open(path, "w", encoding="utf-8")
        self._lock = threading.Lock()

    def write(self, s: str) -> int:
        with self._lock:
            self.stdout.write(s)
            self.file.write(s)
        return len(s)

    def flush(self) -> None:
        self.stdout.flush()
        self.file.flush()

    def isatty(self) -> bool:
        return False

    def close(self) -> None:
        self.file.close()


def banner(title: str, char: str = "=") -> None:
    line = char * 100
    print(f"\n{line}\n  {title}\n{line}", flush=True)


def log(msg: str) -> None:
    print(f"  [{dt.datetime.now():%H:%M:%S}] {msg}", flush=True)


def show_table(rows, headers="keys", floatfmt=".2f") -> None:
    print(tabulate(rows, headers=headers, tablefmt="grid", floatfmt=floatfmt,
                   disable_numparse=False), flush=True)


def save_csv(rows: List[dict], name: str) -> Path:
    path = OUT_DIR / name
    pd.DataFrame(rows).to_csv(path, index=False)
    return path


def ordered(df: pd.DataFrame, col: str = "mode") -> pd.DataFrame:
    df = df.copy()
    df[col] = pd.Categorical(df[col], categories=MODE_ORDER, ordered=True)
    return df


# =============================================================================
# Docker and Redis plumbing
# =============================================================================
_DOCKER = None


def docker_client():
    global _DOCKER
    if _DOCKER is None:
        if docker is None:
            raise SystemExit("The 'docker' Python package is missing: pip install -r requirements.txt")
        try:
            _DOCKER = docker.from_env(timeout=600)
            _DOCKER.ping()
        except Exception as exc:  # noqa: BLE001
            raise SystemExit(f"Cannot reach the Docker daemon ({exc}).\n"
                             "Start Docker Desktop, then run: docker compose up -d")
    return _DOCKER


def get_container(mode: PersistenceMode):
    return docker_client().containers.get(mode.container)


def connect(mode: PersistenceMode, user: str = "admin_user", timeout: float = 300.0,
            password: Optional[str] = None) -> redis.Redis:
    kw = dict(host=REDIS_HOST, port=mode.port, decode_responses=True,
              socket_timeout=timeout, socket_connect_timeout=5)
    if user != "default":
        kw["username"] = user
        kw["password"] = password if password is not None else USERS[user]
    try:
        # lib_name/lib_version=None stops redis-py sending CLIENT SETINFO, which
        # app_client is not allowed to run and which would pollute the ACL LOG.
        return redis.Redis(lib_name=None, lib_version=None, **kw)
    except TypeError:  # older/newer redis-py without these arguments
        return redis.Redis(**kw)


def info_multi(r: redis.Redis, *sections: str) -> dict:
    return r.execute_command("INFO", *sections)


def bg_busy(r: redis.Redis) -> bool:
    p = r.info("persistence")
    return bool(int(p.get("rdb_bgsave_in_progress", 0)) or int(p.get("aof_rewrite_in_progress", 0))
                or int(p.get("aof_rewrite_scheduled", 0)))


def wait_bg_idle(r: redis.Redis, timeout: float = 1800.0) -> float:
    t0 = now()
    while bg_busy(r):
        if now() - t0 > timeout:
            raise TimeoutError("background save/rewrite did not finish")
        time.sleep(0.05)
    return now() - t0


def wait_ready(mode: PersistenceMode, t_ref: Optional[float] = None,
               timeout: float = 600.0) -> Tuple[float, float]:
    """Poll until Redis accepts connections and has finished loading.

    Returns (seconds until first successful reply, seconds until loading == 0),
    both measured from t_ref.
    """
    t_ref = t_ref if t_ref is not None else now()
    accepted: Optional[float] = None
    while True:
        if now() - t_ref > timeout:
            raise TimeoutError(f"{mode.container} not ready after {timeout:.0f}s")
        r = connect(mode, timeout=2.0)
        try:
            p = r.info("persistence")
            if accepted is None:
                accepted = now() - t_ref
            if int(p.get("loading", 0)) == 0:
                return accepted, now() - t_ref
        except (RedisConnectionError, RedisTimeoutError, BusyLoadingError, ResponseError, OSError):
            pass
        finally:
            try:
                r.close()
            except Exception:  # noqa: BLE001
                pass
        time.sleep(0.005)


def remove_volatile_dump(mode: PersistenceMode) -> None:
    """The 'none' mode must never reload a dump.rdb left by a manual BGSAVE."""
    try:
        get_container(mode).exec_run(["sh", "-c", "rm -f /data/dump.rdb /data/temp-*.rdb"])
    except Exception as exc:  # noqa: BLE001
        log(f"warning: could not remove dump.rdb in {mode.container}: {exc}")


def reset_instance(mode: PersistenceMode) -> None:
    """Empty the instance and compact its persistence files."""
    r = connect(mode)
    wait_bg_idle(r)
    r.flushall()
    wait_bg_idle(r)
    if mode.aof_enabled:
        try:
            r.bgrewriteaof()
        except ResponseError:
            pass
        time.sleep(0.1)
        wait_bg_idle(r)
    if not mode.rdb_enabled and not mode.aof_enabled:
        remove_volatile_dump(mode)
    r.config_resetstat()
    r.close()


def disk_footprint_mb(mode: PersistenceMode) -> float:
    path = mode.data_path
    if path.exists():
        total = 0
        for root, _dirs, files in os.walk(path):
            for f in files:
                try:
                    total += os.path.getsize(os.path.join(root, f))
                except OSError:
                    pass
        return total / MB
    try:
        out = get_container(mode).exec_run(["du", "-sb", "/data"]).output
        return int(out.split()[0]) / MB
    except Exception:  # noqa: BLE001
        return float("nan")


def load_range(mode: PersistenceMode, start: int, end: int, batch: int = 1000,
               user: str = "admin_user") -> Tuple[float, List[float], float]:
    """Pipeline records [start, end) into Redis.

    Returns (seconds spent in pipeline round trips, per-batch latencies, wall seconds).
    """
    if end <= start:
        return 0.0, [], 0.0
    r = connect(mode, user)
    pipe = r.pipeline(transaction=False)
    lats: List[float] = []
    pending = 0
    t_wall = now()
    for key, typ, val in gd.iter_records(start, end):
        if typ == "string":
            pipe.set(key, val)
        else:
            pipe.hset(key, mapping=val)
        pending += 1
        if pending == batch:
            t0 = now()
            pipe.execute()
            lats.append(now() - t0)
            pending = 0
    if pending:
        t0 = now()
        pipe.execute()
        lats.append(now() - t0)
    wall = now() - t_wall
    r.close()
    return float(sum(lats)), lats, wall


def lat_stats(lat_seconds) -> Dict[str, float]:
    a = np.asarray(lat_seconds, dtype=float) * 1000.0
    if a.size == 0:
        nan = float("nan")
        return dict(mean_latency_ms=nan, p50_latency_ms=nan, p95_latency_ms=nan,
                    p99_latency_ms=nan, max_latency_ms=nan)
    return dict(mean_latency_ms=float(a.mean()),
                p50_latency_ms=float(np.percentile(a, 50)),
                p95_latency_ms=float(np.percentile(a, 95)),
                p99_latency_ms=float(np.percentile(a, 99)),
                max_latency_ms=float(a.max()))


# =============================================================================
# Samplers
# =============================================================================
class InfoSampler(threading.Thread):
    """Polls INFO memory+persistence: RSS, copy-on-write size, fork state."""

    def __init__(self, mode: PersistenceMode, interval: float = 0.1):
        super().__init__(daemon=True)
        self.mode, self.interval = mode, interval
        self._stop_evt = threading.Event()
        self.samples: List[dict] = []

    def run(self) -> None:
        r = connect(self.mode, timeout=30)
        while not self._stop_evt.is_set():
            try:
                i = info_multi(r, "memory", "persistence")
                self.samples.append(dict(
                    t=now(), rss=int(i.get("used_memory_rss", 0)), used=int(i.get("used_memory", 0)),
                    cow=int(i.get("current_cow_size", 0)),
                    busy=int(i.get("rdb_bgsave_in_progress", 0)) or int(i.get("aof_rewrite_in_progress", 0))))
            except RedisError:
                pass
            self._stop_evt.wait(self.interval)
        r.close()

    def stop(self) -> None:
        self._stop_evt.set()
        self.join(timeout=10)

    def peak(self, k: str) -> float:
        return float(max((s[k] for s in self.samples), default=0))

    def mean(self, k: str) -> float:
        return float(np.mean([s[k] for s in self.samples])) if self.samples else float("nan")


class DockerMemSampler(threading.Thread):
    """Container (cgroup) memory from the Docker stats stream: parent + fork child."""

    def __init__(self, container):
        super().__init__(daemon=True)
        self.container = container
        self._stop_evt = threading.Event()
        self.samples: List[float] = []
        self.error: Optional[str] = None

    def run(self) -> None:
        try:
            for s in self.container.stats(stream=True, decode=True):
                if self._stop_evt.is_set():
                    break
                ms = s.get("memory_stats") or {}
                usage = ms.get("usage")
                st = ms.get("stats") or {}
                inactive = st.get("inactive_file", st.get("total_inactive_file", 0))
                if usage:
                    self.samples.append((usage - inactive) / MB)
        except Exception as exc:  # noqa: BLE001
            self.error = str(exc)

    def stop(self) -> None:
        self._stop_evt.set()
        self.join(timeout=3)

    def peak(self) -> float:
        return max(self.samples) if self.samples else float("nan")

    def mean(self) -> float:
        return float(np.mean(self.samples)) if self.samples else float("nan")


# =============================================================================
# Workload engine
# =============================================================================
@dataclass
class Workload:
    name: str
    read_ratio: float = 0.8
    access: str = "concurrent"   # concurrent | pipelined
    clients: int = 8
    pipeline: int = 1
    duration: float = 5.0
    op_kind: str = "kv"          # kv | lastsave


def _issue_ops(target, rng: random.Random, n_keys: int, wl: Workload, pool: List[str], count: int) -> None:
    for _ in range(count):
        if wl.op_kind == "lastsave":
            target.lastsave()
            continue
        i = rng.randrange(n_keys)
        key = gd.key_for(i)
        if rng.random() < wl.read_ratio:
            if i % 2 == 0:
                target.get(key)
            else:
                target.hgetall(key)
        elif i % 2 == 0:
            target.set(key, pool[rng.randrange(len(pool))])
        else:
            target.hset(key, mapping={"balance": f"{rng.uniform(10, 250000):.2f}",
                                      "updated_ts": str(gd.BASE_TS + rng.randrange(gd.TS_SPAN))})


def run_workload(mode: PersistenceMode, wl: Workload, n_keys: int, user: str = "default",
                 seed: int = 0, keep_raw: bool = False,
                 stop_event: Optional[threading.Event] = None) -> dict:
    """Closed-loop clients, one thread and one connection each.

    Runs for wl.duration seconds, or until stop_event is set if one is given
    (wl.duration is then only an upper bound).
    """
    results: List[Optional[dict]] = [None] * wl.clients
    barrier = threading.Barrier(wl.clients + 1)

    def worker(tid: int) -> None:
        rng = random.Random(seed * 7919 + tid)
        pool = [gd.random_session_payload(rng) for _ in range(128)]
        r = connect(mode, user)
        fatal = None
        try:
            r.ping()
        except Exception as exc:  # noqa: BLE001
            fatal = repr(exc)
        barrier.wait()
        if fatal:
            results[tid] = dict(starts=[], lats=[], ops=0, errors=1, fatal=fatal, t_begin=now(), t_end=now())
            return
        starts: List[float] = []
        lats: List[float] = []
        ops = errors = 0
        pipe = r.pipeline(transaction=False) if wl.access == "pipelined" else None
        t_begin = now()
        t_stop = t_begin + wl.duration
        while True:
            t0 = now()
            if t0 >= t_stop or (stop_event is not None and stop_event.is_set()):
                break
            try:
                if pipe is not None:
                    _issue_ops(pipe, rng, n_keys, wl, pool, wl.pipeline)
                    pipe.execute()
                    n = wl.pipeline
                else:
                    _issue_ops(r, rng, n_keys, wl, pool, 1)
                    n = 1
            except (RedisConnectionError, RedisTimeoutError) as exc:
                errors += 1
                fatal = repr(exc)
                break
            except ResponseError:
                errors += 1
                if pipe is not None:
                    pipe.reset()
                continue
            t1 = now()
            starts.append(t0)
            lats.append(t1 - t0)
            ops += n
        results[tid] = dict(starts=starts, lats=lats, ops=ops, errors=errors, fatal=fatal,
                            t_begin=t_begin, t_end=now())
        r.close()

    threads = [threading.Thread(target=worker, args=(t,), daemon=True) for t in range(wl.clients)]
    for t in threads:
        t.start()
    barrier.wait()
    for t in threads:
        t.join()

    res = [x for x in results if x is not None]
    starts = np.concatenate([np.asarray(x["starts"]) for x in res]) if res else np.array([])
    lats = np.concatenate([np.asarray(x["lats"]) for x in res]) if res else np.array([])
    total_ops = int(sum(x["ops"] for x in res))
    wall = max(x["t_end"] for x in res) - min(x["t_begin"] for x in res)
    out = dict(workload=wl.name, access=wl.access, clients=wl.clients,
               pipeline_depth=wl.pipeline if wl.access == "pipelined" else 1,
               duration_s=round(wall, 3), total_ops=total_ops,
               throughput_ops=total_ops / wall if wall > 0 else float("nan"),
               latency_unit="per_op" if wl.access == "concurrent" else "per_batch",
               errors=int(sum(x["errors"] for x in res)),
               fatal_errors="; ".join(sorted({x["fatal"] for x in res if x.get("fatal")})))
    out.update(lat_stats(lats))
    if keep_raw:
        out["_starts"], out["_lats"], out["_t_end"] = starts, lats, max(x["t_end"] for x in res)
    return out


def cpu_snapshot(r: redis.Redis) -> Tuple[float, float, float]:
    c = r.info("cpu")
    main = float(c["used_cpu_sys"]) + float(c["used_cpu_user"])
    children = float(c.get("used_cpu_sys_children", 0)) + float(c.get("used_cpu_user_children", 0))
    return main, children, now()


def measured_run(mode: PersistenceMode, wl: Workload, n_keys: int, user: str = "default",
                 seed: int = 0, sample_interval: float = 0.1) -> dict:
    admin = connect(mode)
    cpu0 = cpu_snapshot(admin)
    forks0 = int(admin.info("stats").get("total_forks", 0))
    sampler = InfoSampler(mode, sample_interval)
    sampler.start()
    res = run_workload(mode, wl, n_keys, user, seed)
    sampler.stop()
    cpu1 = cpu_snapshot(admin)
    forks1 = int(admin.info("stats").get("total_forks", 0))
    wall = cpu1[2] - cpu0[2]
    mem = admin.info("memory")
    res.update(cpu_pct=100.0 * (cpu1[0] - cpu0[0]) / wall,
               cpu_children_pct=100.0 * (cpu1[1] - cpu0[1]) / wall,
               peak_rss_mb=sampler.peak("rss") / MB,
               used_memory_mb=int(mem["used_memory"]) / MB,
               forks_during_run=forks1 - forks0,
               dbsize=admin.dbsize())
    admin.close()
    return res


# =============================================================================
# Experiment 1 - scalability
# =============================================================================
def exp_scalability(args, modes: Sequence[PersistenceMode]) -> None:
    banner("EXPERIMENT 1 | SCALABILITY: THROUGHPUT, LATENCY, CPU, MEMORY AND DISK")
    print(f"  scales={args.scales}  duration={args.duration}s  repeats={args.repeats}  "
          f"clients={args.clients}  pipeline_depth={args.pipeline}")
    workloads = []
    for wname, rr in (("mixed_80_20", 0.8), ("write_50_50", 0.5)):
        workloads.append(Workload(wname, rr, "concurrent", args.clients, 1, args.duration))
        workloads.append(Workload(wname, rr, "pipelined", args.clients, args.pipeline, args.duration))

    rows: List[dict] = []
    for mode in modes:
        banner(f"Exp 1 | mode={mode.name} ({mode.description}) | port {mode.port}", "-")
        reset_instance(mode)
        loaded = 0
        for scale in args.scales:
            busy_s, batch_lats, wall = load_range(mode, loaded, scale, args.load_batch)
            n_new = scale - loaded
            r = connect(mode)
            row = dict(experiment="scalability", mode=mode.name, scale=scale, repeat=0,
                       workload="bulk_load", access="pipelined", clients=1,
                       pipeline_depth=args.load_batch, duration_s=round(busy_s, 3),
                       total_ops=n_new, throughput_ops=n_new / busy_s if busy_s else float("nan"),
                       latency_unit="per_batch", errors=0, fatal_errors="", load_wall_s=round(wall, 3),
                       dbsize=r.dbsize(), used_memory_mb=int(r.info("memory")["used_memory"]) / MB,
                       disk_mb=disk_footprint_mb(mode))
            row.update(lat_stats(batch_lats))
            rows.append(row)
            log(f"{mode.name:<13} loaded {loaded:>9,} -> {scale:>9,} keys  "
                f"{row['throughput_ops']:>11,.0f} keys/s (pipelined)  dbsize={row['dbsize']:,}")
            loaded = scale
            for rep in range(1, args.repeats + 1):
                for idx, wl in enumerate(workloads):
                    wait_bg_idle(r)
                    seed = 100_000 * rep + 1_000 * idx + scale % 997
                    res = measured_run(mode, wl, scale, "default", seed)
                    res.update(experiment="scalability", mode=mode.name, scale=scale, repeat=rep,
                               disk_mb=disk_footprint_mb(mode))
                    rows.append(res)
                    log(f"{mode.name:<13} {scale:>9,} {wl.name:<11} {wl.access:<10} rep{rep}  "
                        f"{res['throughput_ops']:>10,.0f} ops/s  mean {res['mean_latency_ms']:7.3f} ms  "
                        f"p99 {res['p99_latency_ms']:8.3f} ms  cpu {res['cpu_pct']:5.1f}%  "
                        f"rss {res['peak_rss_mb']:7.1f} MB  disk {res['disk_mb']:7.1f} MB"
                        + (f"  ERRORS={res['errors']}" if res["errors"] else ""))
            r.close()
            save_csv(rows, "benchmark_scalability.csv")
        reset_instance(mode)

    path = save_csv(rows, "benchmark_scalability.csv")
    df = ordered(pd.DataFrame(rows))
    bench = df[df.workload != "bulk_load"]
    agg = (bench.groupby(["workload", "access", "scale", "mode"], observed=True)
           .agg(throughput=("throughput_ops", "mean"), tput_sd=("throughput_ops", "std"),
                mean_ms=("mean_latency_ms", "mean"), p99_ms=("p99_latency_ms", "mean"),
                cpu=("cpu_pct", "mean"), rss=("peak_rss_mb", "max"), disk=("disk_mb", "max"),
                forks=("forks_during_run", "sum"), errors=("errors", "sum"))
           .reset_index())
    for (wname, access), sub in agg.groupby(["workload", "access"], sort=False):
        unit = "per op" if access == "concurrent" else f"per {args.pipeline}-cmd batch"
        banner(f"SUMMARY Exp 1 | workload={wname} | access={access} | latency {unit} | mean of {args.repeats} repeat(s)", "-")
        show_table([[f"{int(x.scale):,}", x.mode, f"{x.throughput:,.0f}",
                     f"{(x.tput_sd if pd.notna(x.tput_sd) else 0):,.0f}", f"{x.mean_ms:.3f}", f"{x.p99_ms:.3f}",
                     f"{x.cpu:.1f}", f"{x.rss:.1f}", f"{x.disk:.1f}", int(x.forks), int(x.errors)]
                    for x in sub.itertuples()],
                   headers=["Keys", "Mode", "Throughput (ops/s)", "SD", "Mean (ms)", "P99 (ms)",
                            "CPU (%)", "Peak RSS (MB)", "Disk (MB)", "Forks", "Errors"])
    loads = df[df.workload == "bulk_load"]
    banner("SUMMARY Exp 1 | pipelined bulk load (incremental)", "-")
    show_table([[f"{int(x.scale):,}", x.mode, f"{x.total_ops:,}", f"{x.throughput_ops:,.0f}",
                 f"{x.p99_latency_ms:.2f}", f"{x.disk_mb:.1f}"] for x in loads.sort_values(["scale", "mode"]).itertuples()],
               headers=["Keys", "Mode", "Keys loaded", "Load rate (keys/s)", "P99 batch (ms)", "Disk after (MB)"])
    print(f"  -> {path}")


# =============================================================================
# Experiment 2 - fork copy-on-write stress
# =============================================================================
def exp_fork(args, modes: Sequence[PersistenceMode]) -> None:
    banner("EXPERIMENT 2 | BACKGROUND PERSISTENCE: FORK COPY-ON-WRITE MEMORY AND LATENCY")
    print(f"  keys={args.fork_scale:,}  baseline={args.fork_baseline_s}s  load runs until the job ends +{args.fork_tail_s}s  "
          f"trigger at +{args.fork_trigger_s}s  clients={args.clients}  workload=write_50_50 concurrent")
    rows: List[dict] = []
    for mode in modes:
        cmd = mode.fork_cmd
        banner(f"Exp 2 | mode={mode.name} | fork command={cmd}", "-")
        reset_instance(mode)
        load_range(mode, 0, args.fork_scale, args.load_batch)
        admin = connect(mode)
        wait_bg_idle(admin)
        cont = get_container(mode)

        # Phase A: steady-state baseline, no fork requested.
        wl_base = Workload("write_50_50", 0.5, "concurrent", args.clients, 1, args.fork_baseline_s)
        s_a, m_a = InfoSampler(mode, 0.02), DockerMemSampler(cont)
        s_a.start(); m_a.start()
        base = run_workload(mode, wl_base, args.fork_scale, "default", seed=7)
        s_a.stop(); m_a.stop()
        wait_bg_idle(admin)

        # Phase B: same load, fork triggered part-way through. The load keeps
        # running until the background job has finished (plus a short tail),
        # so latency and copy-on-write cover the whole fork lifetime.
        wl_fork = Workload("write_50_50", 0.5, "concurrent", args.clients, 1, 1800.0)
        load_stop = threading.Event()
        holder: Dict[str, dict] = {}
        th = threading.Thread(target=lambda: holder.update(
            res=run_workload(mode, wl_fork, args.fork_scale, "default", seed=8, keep_raw=True,
                             stop_event=load_stop)))
        s_b, m_b = InfoSampler(mode, 0.02), DockerMemSampler(cont)
        s_b.start(); m_b.start()
        forks_before = int(admin.info("stats").get("total_forks", 0))
        th.start()
        time.sleep(args.fork_trigger_s)
        t_trig = now()
        reply = admin.execute_command(cmd)
        while True:
            i = info_multi(admin, "persistence", "stats")
            busy = int(i.get("rdb_bgsave_in_progress", 0)) or int(i.get("aof_rewrite_in_progress", 0)) \
                or int(i.get("aof_rewrite_scheduled", 0))
            if not busy and int(i.get("total_forks", 0)) > forks_before:
                break
            if now() - t_trig > 1800:
                log("warning: background job still running after 1800 s")
                break
            time.sleep(0.01)
        t_done = now()
        time.sleep(args.fork_tail_s)
        load_stop.set()
        th.join()
        s_b.stop(); m_b.stop()
        res = holder["res"]

        pers, stats = admin.info("persistence"), admin.info("stats")
        last_cow = int(pers.get("rdb_last_cow_size" if cmd == "BGSAVE" else "aof_last_cow_size", 0))
        status = pers.get("rdb_last_bgsave_status" if cmd == "BGSAVE" else "aof_last_bgrewrite_status", "?")
        starts, lats = res["_starts"], res["_lats"]
        in_win = (starts >= t_trig) & (starts <= t_done)
        pre = starts < t_trig
        win_end = min(t_done, res["_t_end"])
        fork_s, pre_s = lat_stats(lats[in_win]), lat_stats(lats[pre])
        cow_peak = max(s_b.peak("cow"), last_cow) / MB
        baseline_rss = s_a.mean("rss") / MB
        peak_rss = s_b.peak("rss") / MB
        row = dict(
            experiment="fork_cow", mode=mode.name, scale=args.fork_scale, fork_command=cmd,
            fork_reply=str(reply), bg_status=status,
            baseline_throughput_ops=base["throughput_ops"], baseline_mean_ms=base["mean_latency_ms"],
            baseline_p99_ms=base["p99_latency_ms"],
            pre_fork_p99_ms=pre_s["p99_latency_ms"],
            fork_window_ops=int(in_win.sum()),
            fork_window_throughput_ops=(in_win.sum() / (win_end - t_trig)) if win_end > t_trig else float("nan"),
            fork_mean_ms=fork_s["mean_latency_ms"], fork_p99_ms=fork_s["p99_latency_ms"],
            fork_max_ms=fork_s["max_latency_ms"],
            p99_degradation_pct=100.0 * (fork_s["p99_latency_ms"] - base["p99_latency_ms"]) / base["p99_latency_ms"],
            fork_latency_ms=int(stats.get("latest_fork_usec", 0)) / 1000.0,
            bg_duration_ms=(t_done - t_trig) * 1000.0,
            window_truncated=bool(t_done > res["_t_end"]),
            baseline_rss_mb=baseline_rss, peak_rss_mb=peak_rss, cow_peak_mb=cow_peak,
            est_peak_total_mb=peak_rss + cow_peak,
            rss_spike_mb=peak_rss + cow_peak - baseline_rss,
            container_mem_baseline_mb=m_a.mean(), container_mem_peak_mb=m_b.peak(),
            container_mem_spike_mb=m_b.peak() - m_a.mean(),
            used_memory_mb=int(admin.info("memory")["used_memory"]) / MB,
            errors=base["errors"] + res["errors"])
        rows.append(row)
        log(f"{mode.name:<13} {cmd:<12} fork {row['fork_latency_ms']:7.2f} ms  bg {row['bg_duration_ms']:8.0f} ms  "
            f"RSS {baseline_rss:7.1f} -> {peak_rss:7.1f} MB  CoW {cow_peak:7.1f} MB  "
            f"P99 {row['baseline_p99_ms']:.3f} -> {row['fork_p99_ms']:.3f} ms  status={status}")
        save_csv(rows, "benchmark_fork_overhead.csv")
        admin.close()
        reset_instance(mode)
        if not mode.rdb_enabled and not mode.aof_enabled:
            remove_volatile_dump(mode)

    path = save_csv(rows, "benchmark_fork_overhead.csv")
    banner("SUMMARY Exp 2 | fork copy-on-write overhead under concurrent 50/50 write load", "-")
    show_table([[x["mode"], x["fork_command"], f"{x['fork_latency_ms']:.2f}", f"{x['bg_duration_ms']:.0f}",
                 f"{x['baseline_rss_mb']:.1f}", f"{x['peak_rss_mb']:.1f}", f"{x['cow_peak_mb']:.1f}",
                 f"{x['container_mem_baseline_mb']:.1f}", f"{x['container_mem_peak_mb']:.1f}",
                 f"{x['baseline_p99_ms']:.3f}", f"{x['fork_p99_ms']:.3f}", f"{x['p99_degradation_pct']:+.1f}",
                 x["bg_status"]] for x in rows],
               headers=["Mode", "Command", "Fork (ms)", "BG job (ms)", "Base RSS (MB)", "Peak RSS (MB)",
                        "CoW (MB)", "Cgroup base (MB)", "Cgroup peak (MB)", "Base P99 (ms)",
                        "Fork P99 (ms)", "P99 delta (%)", "Status"])
    print(f"  -> {path}")


# =============================================================================
# Experiment 3 - crash recovery, integrity, RTO and RPO
# =============================================================================
def run_validation(container, shell_cmd: str) -> Tuple[int, str]:
    """Run a one-shot redis:7.2 container sharing the crashed container's /data."""
    image = container.attrs["Config"]["Image"]
    v = docker_client().containers.run(image, ["sh", "-c", shell_cmd],
                                       volumes_from=[container.id], detach=True)
    try:
        rc = int(v.wait(timeout=900).get("StatusCode", -1))
        out = v.logs().decode("utf-8", errors="replace")
    finally:
        v.remove(force=True)
    return rc, out


def check_status(rc: int) -> str:
    return {0: "PASS", 3: "N/A"}.get(rc, f"FAIL(rc={rc})")


def last_line(text: str) -> str:
    lines = [ln.strip() for ln in text.strip().splitlines() if ln.strip()]
    return lines[-1][:160] if lines else ""


LOAD_RE = re.compile(r"DB loaded from (disk|append only file): ([0-9.]+) seconds")


def verify_state(mode: PersistenceMode, expected: List[gd.Expected], base_n: int, tracked_n: int) -> dict:
    r = connect(mode)
    h = hashlib.sha256()
    base_present = base_match = trk_present = trk_match = 0
    trk_ok = np.zeros(tracked_n, dtype=bool)
    for off in range(0, len(expected), 2000):
        batch = expected[off:off + 2000]
        p = r.pipeline(transaction=False)
        for key, typ, _ in batch:
            if typ == "string":
                p.get(key)
            else:
                p.hgetall(key)
        values = p.execute()
        for j, ((key, typ, canon), val) in enumerate(zip(batch, values)):
            got = (val if typ == "string" else (gd.canonical("hash", val) if val else None))
            idx = off + j
            present, match = got is not None, got == canon
            if idx < base_n:
                base_present += present
                base_match += match
            else:
                trk_present += present
                trk_match += match
                trk_ok[idx - base_n] = match
            h.update(gd.digest_line(key, typ, got if got is not None else "<missing>"))
    dbsize = r.dbsize()
    r.close()
    contiguous = int(np.argmin(trk_ok)) if not trk_ok.all() else tracked_n
    total = base_n + tracked_n
    matched = base_match + trk_match
    return dict(keys_recovered=dbsize, base_keys_matched=base_match,
                tracked_writes_recovered=trk_match,
                tracked_writes_lost=tracked_n - trk_match,
                rpo_loss_pct=100.0 * (tracked_n - trk_match) / tracked_n,
                last_contiguous_seq=contiguous - 1,
                dataset_loss_pct=100.0 * (total - matched) / total,
                checksum_match_pct=100.0 * matched / total,
                phantom_keys=dbsize - (base_present + trk_present),
                recovered_sha256=h.hexdigest())


def exp_crash(args, modes: Sequence[PersistenceMode]) -> None:
    banner("EXPERIMENT 3 | CRASH RECOVERY: SIGKILL, FILE INTEGRITY, RTO, RPO AND CHECKSUMS")
    base_n, tracked_n = args.crash_base_keys, args.crash_writes
    print(f"  base keys={base_n:,}  tracked acknowledged writes={tracked_n:,}  repeats={args.crash_repeats}")
    log("building expected post-crash state and reference SHA-256 ...")
    expected = gd.expected_crash_state(base_n, tracked_n)
    ref_digest = gd.digest_of(expected)
    log(f"reference sha256 = {ref_digest}")
    evid_dir = OUT_DIR / "integrity_checks"
    evid_dir.mkdir(parents=True, exist_ok=True)

    rows: List[dict] = []
    for rep in range(1, args.crash_repeats + 1):
        for mode in modes:
            banner(f"Exp 3 | repeat {rep}/{args.crash_repeats} | mode={mode.name} ({mode.description})", "-")
            reset_instance(mode)
            load_range(mode, 0, base_n, args.load_batch)
            admin = connect(mode)
            wait_bg_idle(admin)
            checkpoint_ms = 0.0
            if mode.checkpoint_cmd:
                t0 = now()
                admin.execute_command(mode.checkpoint_cmd)
                time.sleep(0.05)
                wait_bg_idle(admin)
                checkpoint_ms = (now() - t0) * 1000.0
                log(f"checkpoint {mode.checkpoint_cmd} completed in {checkpoint_ms:,.0f} ms")
            forks0 = int(admin.info("stats").get("total_forks", 0))

            # Stream tracked writes as the least-privilege application user.
            app = connect(mode, "app_client")
            lats = np.empty(tracked_n)
            t_stream = now()
            for s in range(tracked_n):
                t0 = now()
                app.set(gd.tracked_key(s), gd.tracked_value(s))
                lats[s] = now() - t0
            stream_s = now() - t_stream
            app.close()
            forks_stream = int(admin.info("stats").get("total_forks", 0)) - forks0
            admin.close()
            log(f"{tracked_n:,} tracked writes acknowledged in {stream_s:.2f} s "
                f"(mean {lats.mean() * 1000:.3f} ms); killing container NOW")

            # Crash: SIGKILL, no shutdown hook, no final save.
            cont = get_container(mode)
            kill_wall = int(time.time())
            cont.kill(signal="SIGKILL")
            cont.wait(timeout=120)

            rc_inv, inv = run_validation(cont, "find /data -type f -exec stat -c '%n|%s' {} + | sort")
            files = [ln.split("|") for ln in inv.splitlines() if "|" in ln]
            disk_mb = sum(int(sz) for _, sz in files) / MB
            rc_rdb, out_rdb = run_validation(
                cont, "if [ -f /data/dump.rdb ]; then redis-check-rdb /data/dump.rdb; "
                      "else echo 'NO dump.rdb (nothing to check)'; exit 3; fi")
            rc_aof, out_aof = run_validation(
                cont, "M=/data/appendonlydir/appendonly.aof.manifest; if [ -f $M ]; then redis-check-aof $M; "
                      "else echo 'NO AOF manifest (nothing to check)'; exit 3; fi")
            tag = f"{mode.name}_rep{rep}"
            (evid_dir / f"{tag}_files.txt").write_text(inv, encoding="utf-8")
            (evid_dir / f"{tag}_redis-check-rdb.txt").write_text(out_rdb, encoding="utf-8")
            (evid_dir / f"{tag}_redis-check-aof.txt").write_text(out_aof, encoding="utf-8")
            log(f"files at crash: {', '.join(f'{Path(n).name}={int(s) / MB:.1f}MB' for n, s in files) or 'none'}")
            log(f"redis-check-rdb: {check_status(rc_rdb):<10} {last_line(out_rdb)}")
            log(f"redis-check-aof: {check_status(rc_aof):<10} {last_line(out_aof)}")

            # Recovery: restart the same container and time until loading completes.
            t_start = now()
            cont.start()
            accept_s, ready_s = wait_ready(mode, t_start)
            time.sleep(0.5)
            logs = cont.logs(since=kill_wall).decode("utf-8", errors="replace")
            (evid_dir / f"{tag}_restart_log.txt").write_text(logs, encoding="utf-8")
            m = LOAD_RE.findall(logs)
            redis_load_ms = float(m[-1][1]) * 1000.0 if m else float("nan")
            truncated = bool(re.search(r"truncated|short read|Bad file format", logs, re.I))

            v = verify_state(mode, expected, base_n, tracked_n)
            row = dict(experiment="crash_recovery", mode=mode.name, repeat=rep, base_keys=base_n,
                       tracked_writes_acked=tracked_n, checkpoint_cmd=mode.checkpoint_cmd or "-",
                       checkpoint_ms=checkpoint_ms, tracked_write_throughput_ops=tracked_n / stream_s,
                       tracked_write_mean_ms=float(lats.mean() * 1000),
                       tracked_write_p99_ms=float(np.percentile(lats, 99) * 1000),
                       forks_during_stream=forks_stream, disk_mb_at_crash=disk_mb,
                       files_at_crash=";".join(f"{Path(n).name}:{s}" for n, s in files),
                       rdb_check=check_status(rc_rdb), rdb_check_summary=last_line(out_rdb),
                       aof_check=check_status(rc_aof), aof_check_summary=last_line(out_aof),
                       start_to_accept_ms=accept_s * 1000.0, rto_ms=ready_s * 1000.0,
                       redis_load_ms=redis_load_ms, load_warning=truncated,
                       reference_sha256=ref_digest)
            row.update(v)
            row["digest_match"] = v["recovered_sha256"] == ref_digest
            rows.append(row)
            log(f"RTO {row['rto_ms']:,.0f} ms (Redis load {redis_load_ms:,.1f} ms) | keys {v['keys_recovered']:,} | "
                f"lost acked writes {v['tracked_writes_lost']:,}/{tracked_n:,} ({v['rpo_loss_pct']:.2f}%) | "
                f"checksum match {v['checksum_match_pct']:.2f}% | digest {'MATCH' if row['digest_match'] else 'MISMATCH'}")
            save_csv(rows, "benchmark_crash_recovery.csv")
    for mode in modes:
        reset_instance(mode)

    path = save_csv(rows, "benchmark_crash_recovery.csv")
    df = ordered(pd.DataFrame(rows))
    agg = (df.groupby("mode", observed=True)
           .agg(rto=("rto_ms", "mean"), rto_sd=("rto_ms", "std"), load=("redis_load_ms", "mean"),
                lost=("tracked_writes_lost", "mean"), rpo=("rpo_loss_pct", "mean"),
                dloss=("dataset_loss_pct", "mean"), match=("checksum_match_pct", "mean"),
                digest=("digest_match", "all"), disk=("disk_mb_at_crash", "mean"),
                wlat=("tracked_write_mean_ms", "mean"),
                rdb=("rdb_check", lambda s: "/".join(sorted(set(s)))),
                aof=("aof_check", lambda s: "/".join(sorted(set(s)))))
           .reset_index())
    banner(f"SUMMARY Exp 3 | crash recovery (mean of {args.crash_repeats} repeat(s))", "-")
    show_table([[x.mode, f"{x.rto:,.0f}", f"{(x.rto_sd if pd.notna(x.rto_sd) else 0):,.0f}", f"{x.load:,.1f}",
                 f"{x.lost:,.0f}", f"{x.rpo:.2f}", f"{x.dloss:.2f}", f"{x.match:.2f}",
                 "MATCH" if x.digest else "MISMATCH", f"{x.disk:.1f}", f"{x.wlat:.3f}", x.rdb, x.aof]
                for x in agg.itertuples()],
               headers=["Mode", "RTO (ms)", "SD", "Load (ms)", "Lost writes", "RPO (%)", "Dataset loss (%)",
                        "Checksum (%)", "SHA-256", "Disk (MB)", "Write (ms)", "check-rdb", "check-aof"])
    print(f"  -> {path}\n  -> raw integrity evidence in {evid_dir}")


# =============================================================================
# Experiment 4 - ACL RBAC governance
# =============================================================================
POLICY_TESTS = [
    # user, description, method, command, expected
    ("default", "SET app:* key", "exec", ("SET", "app:acl:default", "1"), "ALLOW"),
    ("default", "CONFIG GET save", "exec", ("CONFIG", "GET", "save"), "ALLOW"),
    ("default", "FLUSHALL", "dryrun", ("FLUSHALL",), "ALLOW"),
    ("app_client", "SET app:* key", "exec", ("SET", "app:acl:probe", "v1"), "ALLOW"),
    ("app_client", "GET app:* key", "exec", ("GET", "app:acl:probe"), "ALLOW"),
    ("app_client", "HSET app:* hash", "exec", ("HSET", "app:acl:acct", "balance", "10.00"), "ALLOW"),
    ("app_client", "PING", "exec", ("PING",), "ALLOW"),
    ("app_client", "GET key outside app:*", "exec", ("GET", "secret:payroll"), "DENY"),
    ("app_client", "BGSAVE", "exec", ("BGSAVE",), "DENY"),
    ("app_client", "BGREWRITEAOF", "exec", ("BGREWRITEAOF",), "DENY"),
    ("app_client", "CONFIG GET save", "exec", ("CONFIG", "GET", "save"), "DENY"),
    ("app_client", "KEYS * (@dangerous)", "exec", ("KEYS", "*"), "DENY"),
    ("app_client", "FLUSHALL", "dryrun", ("FLUSHALL",), "DENY"),
    ("app_client", "SHUTDOWN", "dryrun", ("SHUTDOWN",), "DENY"),
    ("app_client", "ACL SETUSER", "dryrun", ("ACL", "SETUSER", "rogue", "on"), "DENY"),
    ("backup_operator", "BGSAVE", "exec", ("BGSAVE",), "ALLOW"),
    ("backup_operator", "BGREWRITEAOF", "exec", ("BGREWRITEAOF",), "ALLOW"),
    ("backup_operator", "LASTSAVE", "exec", ("LASTSAVE",), "ALLOW"),
    ("backup_operator", "INFO persistence", "exec", ("INFO", "persistence"), "ALLOW"),
    ("backup_operator", "CONFIG GET appendonly", "exec", ("CONFIG", "GET", "appendonly"), "ALLOW"),
    ("backup_operator", "GET app:* key", "exec", ("GET", "app:acl:probe"), "DENY"),
    ("backup_operator", "SET app:* key", "exec", ("SET", "app:acl:probe", "tampered"), "DENY"),
    ("backup_operator", "CONFIG SET appendonly", "dryrun", ("CONFIG", "SET", "appendonly", "no"), "DENY"),
    ("backup_operator", "FLUSHALL", "dryrun", ("FLUSHALL",), "DENY"),
    ("backup_operator", "SHUTDOWN", "dryrun", ("SHUTDOWN",), "DENY"),
    ("backup_operator", "ACL SETUSER", "dryrun", ("ACL", "SETUSER", "rogue", "on"), "DENY"),
    ("admin_user", "CONFIG GET save", "exec", ("CONFIG", "GET", "save"), "ALLOW"),
    ("admin_user", "BGSAVE", "exec", ("BGSAVE",), "ALLOW"),
    ("admin_user", "SET app:* key", "exec", ("SET", "app:acl:admin", "1"), "ALLOW"),
    ("admin_user", "SHUTDOWN", "dryrun", ("SHUTDOWN",), "ALLOW"),
    ("admin_user", "ACL SETUSER", "dryrun", ("ACL", "SETUSER", "rogue", "on"), "ALLOW"),
    ("app_client", "AUTH wrong password", "auth", None, "DENY"),
    ("backup_operator", "AUTH wrong password", "auth", None, "DENY"),
    ("intruder", "AUTH unknown user", "auth", None, "DENY"),
]


def classify_exec(r: redis.Redis, cmd: Tuple[str, ...]) -> Tuple[str, str]:
    try:
        r.execute_command(*cmd)
        return "ALLOW", "OK"
    except NoPermissionError as exc:
        return "DENY", f"NOPERM {exc}"
    except AuthenticationError as exc:
        return "DENY", f"AUTH {exc}"
    except ResponseError as exc:
        msg = str(exc)
        if "noperm" in msg.lower() or "no permissions" in msg.lower():
            return "DENY", msg
        return "ERROR", msg


def run_policy_matrix(mode: PersistenceMode) -> Tuple[List[dict], list]:
    admin = connect(mode)
    wait_bg_idle(admin)
    admin.acl_log_reset()
    rows = []
    for user, desc, method, cmd, expected in POLICY_TESTS:
        wait_bg_idle(admin)
        if method == "exec":
            r = connect(mode, user)
            actual, detail = classify_exec(r, cmd)
            r.close()
            shown = " ".join(cmd)
        elif method == "dryrun":
            reply = str(admin.execute_command("ACL", "DRYRUN", user, *cmd))
            actual = "ALLOW" if reply.strip().upper() == "OK" else "DENY"
            detail, shown = reply, "ACL DRYRUN " + user + " " + " ".join(cmd)
        else:  # auth with a wrong secret
            r = connect(mode, user, password="wrong-password-123")
            actual, detail = classify_exec(r, ("PING",))
            r.close()
            shown = f"AUTH {user} <wrong>"
        rows.append(dict(user=user, test=desc, method=method, command=shown, expected=expected,
                         actual=actual, passed=actual == expected, detail=detail[:200]))
    wait_bg_idle(admin)
    acl_log = admin.acl_log(count=200)
    admin.close()
    return rows, acl_log


def measure_connect_auth(mode: PersistenceMode, user: str, n: int) -> List[float]:
    lats = []
    for _ in range(n):
        r = connect(mode, user, timeout=10)
        t0 = now()
        r.ping()  # TCP connect + (AUTH) + PING
        lats.append(now() - t0)
        r.close()
    return lats


def exp_acl(args, _modes: Sequence[PersistenceMode]) -> None:
    banner("EXPERIMENT 4 | ACCESS CONTROL: REDIS ACL RBAC ENFORCEMENT AND OVERHEAD")
    pmode, omode = MODE_BY_NAME[args.acl_policy_mode], MODE_BY_NAME[args.acl_overhead_mode]
    print(f"  policy matrix on {pmode.container}:{pmode.port}  |  overhead on {omode.container}:{omode.port}  "
          f"keys={args.acl_keys:,}  duration={args.acl_duration}s  repeats={args.acl_repeats}  "
          f"auth samples={args.auth_samples}")

    # --- A. least-privilege policy matrix ---------------------------------
    reset_instance(pmode)
    load_range(pmode, 0, min(args.acl_keys, 10_000), args.load_batch)
    policy, acl_log = run_policy_matrix(pmode)
    save_csv(policy, "benchmark_acl_policy.csv")
    log_entries = [{k: (v if isinstance(v, (int, float, str)) else str(v)) for k, v in e.items()} for e in acl_log]
    (OUT_DIR / "acl_log.json").write_text(json.dumps(log_entries, indent=2), encoding="utf-8")
    banner("Exp 4A | least-privilege policy matrix (exec = real command, dryrun = ACL DRYRUN as admin)", "-")
    show_table([[p["user"], p["test"], p["method"], p["expected"], p["actual"],
                 "PASS" if p["passed"] else "FAIL", p["detail"][:58]] for p in policy],
               headers=["User", "Test", "Method", "Expected", "Actual", "Result", "Server reply"])
    pol = pd.DataFrame(policy)
    per_user = pol.groupby("user", sort=False)["passed"].agg(n_pass="sum", n_total="count").reset_index()
    show_table([[u.user, f"{int(u.n_pass)}/{int(u.n_total)}", f"{100 * u.n_pass / u.n_total:.1f}"]
                for u in per_user.itertuples()],
               headers=["User", "Policies enforced", "Pass rate (%)"])
    denied_exec = int(((pol.actual == "DENY") & (pol.method != "dryrun")).sum())
    unauthorized = int(((pol.expected == "DENY") & (pol.actual == "ALLOW")).sum())
    print(f"  unauthorized executions: {unauthorized}   denied exec/auth attempts: {denied_exec}   "
          f"ACL LOG entries: {sum(int(e.get('count', 1)) for e in acl_log)}  -> {OUT_DIR / 'acl_log.json'}")
    reset_instance(pmode)

    # --- B. authentication / authorization overhead ------------------------
    reset_instance(omode)
    load_range(omode, 0, args.acl_keys, args.load_batch)
    kv_users = ["default", "app_client", "admin_user"]
    ls_users = ["default", "backup_operator"]
    conn_users = ["default", "app_client", "backup_operator", "admin_user"]
    rows: List[dict] = []
    for rep in range(1, args.acl_repeats + 1):
        k = (rep - 1) % len(kv_users)  # rotate order to spread drift evenly
        for user in kv_users[k:] + kv_users[:k]:
            wl = Workload("mixed_80_20", 0.8, "concurrent", args.clients, 1, args.acl_duration)
            res = run_workload(omode, wl, args.acl_keys, user, seed=500 + rep)
            res.update(user=user, repeat=rep)
            rows.append(res)
            log(f"{user:<16} mixed_80_20    rep{rep}  {res['throughput_ops']:>10,.0f} ops/s  "
                f"mean {res['mean_latency_ms']:.3f} ms  p99 {res['p99_latency_ms']:.3f} ms  errors {res['errors']}")
        for user in (ls_users if rep % 2 else ls_users[::-1]):
            wl = Workload("admin_lastsave", 1.0, "concurrent", args.clients, 1, args.acl_duration, op_kind="lastsave")
            res = run_workload(omode, wl, args.acl_keys, user, seed=600 + rep)
            res.update(user=user, repeat=rep)
            rows.append(res)
            log(f"{user:<16} admin_lastsave rep{rep}  {res['throughput_ops']:>10,.0f} ops/s  "
                f"mean {res['mean_latency_ms']:.3f} ms  p99 {res['p99_latency_ms']:.3f} ms  errors {res['errors']}")
        for user in conn_users[rep % 4:] + conn_users[:rep % 4]:
            lats = measure_connect_auth(omode, user, args.auth_samples)
            total = float(np.sum(lats))
            res = dict(workload="connect_auth_ping", access="sequential", clients=1, pipeline_depth=1,
                       duration_s=round(total, 3), total_ops=len(lats), throughput_ops=len(lats) / total,
                       latency_unit="per_connection", errors=0, fatal_errors="", user=user, repeat=rep)
            res.update(lat_stats(lats))
            rows.append(res)
            log(f"{user:<16} connect+auth   rep{rep}  {res['throughput_ops']:>10,.0f} conn/s  "
                f"mean {res['mean_latency_ms']:.3f} ms  p99 {res['p99_latency_ms']:.3f} ms")
        save_csv(rows, "benchmark_acl_rbac.csv")
    reset_instance(omode)

    df = pd.DataFrame(rows)
    df["experiment"] = "acl_rbac"
    agg = df.groupby(["workload", "user"], sort=False).agg(
        tput=("throughput_ops", "mean"), mean_ms=("mean_latency_ms", "mean"),
        p99_ms=("p99_latency_ms", "mean"), errors=("errors", "sum")).reset_index()
    base = agg[agg.user == "default"].set_index("workload")
    agg["tput_delta_pct"] = agg.apply(lambda x: 100 * (x.tput - base.loc[x.workload, "tput"]) / base.loc[x.workload, "tput"], axis=1)
    agg["latency_delta_ms"] = agg.apply(lambda x: x.mean_ms - base.loc[x.workload, "mean_ms"], axis=1)
    df = df.merge(agg[["workload", "user", "tput_delta_pct", "latency_delta_ms"]], on=["workload", "user"], how="left")
    df["within_5pct_budget"] = df["tput_delta_pct"].abs() < 5.0
    path = save_csv(df.to_dict("records"), "benchmark_acl_rbac.csv")
    banner(f"SUMMARY Exp 4B | ACL overhead vs unauthenticated default user (mean of {args.acl_repeats} repeat(s))", "-")
    show_table([[x.workload, x.user, f"{x.tput:,.0f}", f"{x.tput_delta_pct:+.2f}", f"{x.mean_ms:.3f}",
                 f"{x.latency_delta_ms:+.3f}", f"{x.p99_ms:.3f}", int(x.errors),
                 "-" if x.user == "default" else ("YES" if abs(x.tput_delta_pct) < 5 else "NO")]
                for x in agg.itertuples()],
               headers=["Workload", "User", "Throughput (ops/s)", "Delta (%)", "Mean (ms)",
                        "Delta mean (ms)", "P99 (ms)", "Errors", "< 5 % budget"])
    print(f"  -> {path}\n  -> {OUT_DIR / 'benchmark_acl_policy.csv'}")


# =============================================================================
# Pre-flight and main
# =============================================================================
def preflight(modes: Sequence[PersistenceMode]) -> dict:
    banner("PRE-FLIGHT | containers, Redis versions and effective persistence configuration")
    dc = docker_client()
    rows, versions = [], {}
    for mode in modes:
        try:
            cont = get_container(mode)
        except Exception as exc:  # noqa: BLE001
            raise SystemExit(f"Container {mode.container} not found ({exc}). Run: docker compose up -d")
        if cont.status != "running":
            log(f"starting {mode.container} (status was {cont.status})")
            cont.start()
        wait_ready(mode, timeout=120)
        r = connect(mode)
        cfg = {}
        for p in ("save", "appendonly", "appendfsync", "aof-use-rdb-preamble", "maxmemory"):
            cfg.update(r.config_get(p))
        ver = r.info("server")["redis_version"]
        versions[mode.name] = ver
        users = ",".join(r.execute_command("ACL", "USERS"))
        hc = cont.attrs["HostConfig"]
        aof_on = cfg.get("appendonly") == "yes"  # fsync/preamble settings only matter when AOF is on
        rows.append([mode.name, mode.container, mode.port, ver, cfg.get("save") or '""', cfg.get("appendonly"),
                     cfg.get("appendfsync") if aof_on else "- (AOF off)",
                     cfg.get("aof-use-rdb-preamble") if aof_on else "- (AOF off)",
                     f"{hc.get('Memory', 0) / MB / 1024:.1f}G", f"{hc.get('NanoCpus', 0) / 1e9:.1f}", users])
        r.close()
    show_table(rows, headers=["Mode", "Container", "Port", "Redis", "save", "appendonly", "appendfsync",
                              "rdb-preamble", "Mem limit", "CPUs", "ACL users"])
    info = dc.info()
    return dict(docker_server=info.get("ServerVersion"), docker_os=info.get("OperatingSystem"),
                docker_kernel=info.get("KernelVersion"), docker_ncpu=info.get("NCPU"),
                docker_mem_gb=round(info.get("MemTotal", 0) / 1024 ** 3, 2), redis_versions=versions)


PROFILES = {
    "full": dict(scales=[100_000, 500_000, 1_000_000], duration=5.0, repeats=3, clients=8, pipeline=50,
                 load_batch=1000, fork_scale=500_000, fork_baseline_s=5.0, fork_tail_s=1.0,
                 fork_trigger_s=2.0, crash_base_keys=200_000, crash_writes=10_000, crash_repeats=3,
                 acl_keys=100_000, acl_duration=5.0, acl_repeats=3, auth_samples=500),
    "quick": dict(scales=[10_000, 50_000, 100_000], duration=2.0, repeats=1, clients=4, pipeline=50,
                  load_batch=1000, fork_scale=50_000, fork_baseline_s=2.0, fork_tail_s=0.5,
                  fork_trigger_s=1.0, crash_base_keys=20_000, crash_writes=1_000, crash_repeats=1,
                  acl_keys=10_000, acl_duration=2.0, acl_repeats=1, auth_samples=100),
}


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Redis RDB / AOF / hybrid persistence and ACL benchmark",
                                 formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    ap.add_argument("--experiments", type=int, nargs="+", default=[1, 2, 3, 4], choices=[1, 2, 3, 4])
    ap.add_argument("--modes", nargs="+", default=MODE_ORDER, choices=MODE_ORDER)
    ap.add_argument("--quick", action="store_true", help="small smoke-test profile, results in results/quick/")
    ap.add_argument("--scales", type=int, nargs="+")
    ap.add_argument("--duration", type=float, help="seconds per workload run (Exp 1)")
    ap.add_argument("--repeats", type=int, help="repeats per workload (Exp 1)")
    ap.add_argument("--clients", type=int, help="concurrent client threads")
    ap.add_argument("--pipeline", type=int, help="commands per pipelined batch")
    ap.add_argument("--load-batch", type=int)
    ap.add_argument("--fork-scale", type=int)
    ap.add_argument("--fork-baseline-s", type=float)
    ap.add_argument("--fork-tail-s", type=float, help="seconds of load kept after the fork job ends")
    ap.add_argument("--fork-trigger-s", type=float)
    ap.add_argument("--crash-base-keys", type=int)
    ap.add_argument("--crash-writes", type=int)
    ap.add_argument("--crash-repeats", type=int)
    ap.add_argument("--acl-keys", type=int)
    ap.add_argument("--acl-duration", type=float)
    ap.add_argument("--acl-repeats", type=int)
    ap.add_argument("--auth-samples", type=int)
    ap.add_argument("--acl-policy-mode", default="hybrid", choices=MODE_ORDER)
    ap.add_argument("--acl-overhead-mode", default="none", choices=MODE_ORDER)
    args = ap.parse_args()
    profile = PROFILES["quick" if args.quick else "full"]
    for k, v in profile.items():
        if getattr(args, k) is None:
            setattr(args, k, v)
    return args


def main() -> int:
    global OUT_DIR
    args = parse_args()
    OUT_DIR = RESULTS_DIR / "quick" if args.quick else RESULTS_DIR
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    tee = Tee(OUT_DIR / f"benchmark_log_{stamp}.txt")
    sys.stdout = tee
    t_all = now()
    try:
        banner("REDIS PERSISTENCE TRADE-OFF BENCHMARK  |  RDB vs AOF vs HYBRID  |  ACL RBAC  |  SEG2102")
        print(f"  started {dt.datetime.now():%Y-%m-%d %H:%M:%S}  profile={'quick' if args.quick else 'full'}  "
              f"experiments={args.experiments}  modes={args.modes}")
        print(f"  host: {platform.platform()} | Python {platform.python_version()} | "
              f"{psutil.cpu_count(logical=False)} cores / {psutil.cpu_count()} threads | "
              f"{psutil.virtual_memory().total / 1024 ** 3:.1f} GB RAM | redis-py {redis.__version__}")
        modes = [MODE_BY_NAME[m] for m in args.modes]
        env = preflight(modes)
        meta = dict(started=dt.datetime.now().isoformat(timespec="seconds"), args=vars(args),
                    host_platform=platform.platform(), python=platform.python_version(),
                    host_cpu_physical=psutil.cpu_count(logical=False), host_cpu_logical=psutil.cpu_count(),
                    host_ram_gb=round(psutil.virtual_memory().total / 1024 ** 3, 2),
                    redis_py=redis.__version__, dataset_seed=gd.SEED, **env)
        (OUT_DIR / "run_metadata.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")

        suites = {1: exp_scalability, 2: exp_fork, 3: exp_crash, 4: exp_acl}
        for e in sorted(set(args.experiments)):
            t0 = now()
            suites[e](args, modes)
            log(f"experiment {e} finished in {(now() - t0) / 60:.1f} min")
        banner(f"ALL DONE in {(now() - t_all) / 60:.1f} min  |  results in {OUT_DIR}")
        print("  next: python generate_ieee_figures.py" + (" --results-dir results/quick" if args.quick else ""))
        return 0
    except KeyboardInterrupt:
        print("\n  interrupted - partial CSVs were saved after every mode/repeat")
        return 130
    finally:
        sys.stdout = tee.stdout
        tee.close()


if __name__ == "__main__":
    sys.exit(main())
