# Evaluating Snapshot (RDB) and Append-Only File (AOF) Persistence Trade-offs in Redis

**SEG2102 Database Management Systems, Final Assessment (Sunway University)**
Topic area: DBMS backup and recovery techniques.

This repository is a reproducible testbed for comparing five Redis 7.2 persistence configurations. It looks at four things: model design, data integrity, scalability and access control. Everything runs locally with Docker Compose and Python, and every number in the report comes from the CSV files this code writes.

| Pillar | What is measured | Experiment |
|---|---|---|
| Model design | volatile RAM vs binary RDB snapshot vs RESP command log (AOF) vs hybrid RDB-preamble AOF; STRING (JSON) and HASH records | all |
| Data integrity | RPO (acknowledged writes lost), `redis-check-rdb` / `redis-check-aof` exit status, per-key and SHA-256 state comparison after `SIGKILL` | 3 |
| Scalability | throughput, mean and P99 latency, CPU, RSS, disk footprint at 100k / 500k / 1M keys; fork copy-on-write memory and latency during `BGSAVE` / `BGREWRITEAOF` | 1, 2 |
| Access control | Redis ACL RBAC policy matrix (34 checks), unauthorized execution count, ACL LOG, authentication and authorization overhead | 4 |

---

## Demo video

[![Watch the code demonstration](https://img.youtube.com/vi/3jKwYKCxo8w/hqdefault.jpg)](https://youtu.be/3jKwYKCxo8w)

**Watch on YouTube: https://youtu.be/3jKwYKCxo8w** (11 min 42 s). Our group runs the code in this repository and explains the output. Click a time to jump to that part.

| Time | Chapter | Demo segment |
|---|---|---|
| [0:00](https://youtu.be/3jKwYKCxo8w?t=0) | Introduction | - |
| [0:27](https://youtu.be/3jKwYKCxo8w?t=27) | Experimental environment and Docker testbed | 1 |
| [1:48](https://youtu.be/3jKwYKCxo8w?t=108) | Deterministic dataset (seed 42) | 2 |
| [2:42](https://youtu.be/3jKwYKCxo8w?t=162) | Experiment 1: scalability, throughput and tail latency | 3 |
| [4:28](https://youtu.be/3jKwYKCxo8w?t=268) | Experiment 2: fork copy-on-write | 4 |
| [5:35](https://youtu.be/3jKwYKCxo8w?t=335) | Experiment 3: crash recovery with docker kill | 5 |
| [6:56](https://youtu.be/3jKwYKCxo8w?t=416) | Experiment 4: Redis ACL access control | 6 |
| [8:41](https://youtu.be/3jKwYKCxo8w?t=521) | Figures from the GraphDB notebook | 7 |
| [10:20](https://youtu.be/3jKwYKCxo8w?t=620) | Key results | - |
| [10:49](https://youtu.be/3jKwYKCxo8w?t=649) | Stored results behind the report, and closing | 8 |

To rerun any segment yourself, start the containers (section 4), then run the command below with a segment number from 1 to 8. Run segment 1 first, because segment 8 compares the result files with the hashes that segment 1 saves. Segment 7 also needs `pip install nbclient nbformat ipykernel`.

```powershell
powershell -ExecutionPolicy Bypass -File scripts\demo\run_demo.ps1 -Segment 1
```

The live experiments in the video use the smaller `--quick` profile and write only to `results/quick/`. The report's numbers come from the full run, whose tables are printed after the live output.

---

## 1. Architecture

```
 host (Windows / macOS / Linux)
 +------------------------------------------------------------------------------+
 |  Python 3.10+                                                                |
 |   generate_dataset.py  -- seed 42, chunked numpy RNG --> records + SHA-256    |
 |   benchmark.py         -- redis-py clients (threads) + Docker SDK            |
 |        | Exp1 scalability | Exp2 fork CoW | Exp3 crash/recovery | Exp4 ACL    |
 |        v                                                                     |
 |   results/*.csv  -->  generate_ieee_figures.py  -->  figures/Fig2..Fig5.png  |
 +------------------------------|-----------------------------------------------+
                                | 127.0.0.1:6381-6385 (RESP, ACL auth)
 +------------------------------v-----------------------------------------------+
 | Docker Compose: 5 x redis:7.2, each mem_limit 2g, cpus 2.0, users.acl        |
 |  redis-none         :6381  save ""        appendonly no                       |
 |  redis-rdb          :6382  save 60 1000   appendonly no                       |
 |  redis-aof-everysec :6383  save ""        appendonly yes  fsync everysec      |
 |  redis-aof-always   :6384  save ""        appendonly yes  fsync always        |
 |  redis-hybrid       :6385  save 60 1000   appendonly yes  everysec + preamble |
 |        |  bind mounts ./data/<mode>  ->  /data (dump.rdb, appendonlydir/)     |
 +------------------------------------------------------------------------------+
   Exp 3 only: docker kill (SIGKILL) -> one-shot redis:7.2 validation container
   (volumes_from the crashed one) runs redis-check-rdb / redis-check-aof ->
   docker start -> RTO timer stops when INFO persistence reports loading:0
```

### ACL roles (`config/users.acl`)

| User | Rule | Intent |
|---|---|---|
| `default` | `on nopass ~* &* +@all` | unauthenticated baseline, deliberately over-privileged so ACL overhead can be measured against it (disable it in production) |
| `admin_user` | `on >... ~* &* +@all` | full administrative and persistence control |
| `backup_operator` | `on >... resetkeys -@all +bgsave +bgrewriteaof +lastsave +info +ping +config\|get` | can trigger and monitor backups, cannot read or write any key |
| `app_client` | `on >... ~app:* -@all +@read +@write +@hash +@string +ping -@dangerous -bgsave -bgrewriteaof -config -flushall -flushdb -shutdown` | application worker limited to `app:*` keys, no persistence or admin commands |

> **Design note.** `backup_operator` does **not** get `+@admin`. In Redis 7, `@admin` includes `CONFIG SET`, `ACL SETUSER`, `SHUTDOWN` and `DEBUG`, so a backup role holding it could grant itself any permission. The role is given the five commands it needs plus read-only `CONFIG GET`. Experiment 4 checks that `CONFIG SET`, `ACL SETUSER`, `FLUSHALL` and `SHUTDOWN` are refused for this user.
>
> The passwords in `users.acl` are lab-only values. Ports are published on `127.0.0.1` only.

---

## 2. Repository layout

```
redis-persistence-benchmark/
├── docker-compose.yml          5 Redis 7.2 services, identical limits
├── config/
│   ├── redis-none.conf         volatile baseline
│   ├── redis-rdb.conf          snapshot only
│   ├── redis-aof-everysec.conf AOF, fsync every second
│   ├── redis-aof-always.conf   AOF, fsync every write
│   ├── redis-hybrid.conf       RDB + AOF with RDB preamble
│   └── users.acl               RBAC users
├── bench_config.py             ports, containers, paths, credentials (shared)
├── generate_dataset.py         deterministic dataset + SHA-256 manifest
├── benchmark.py                experiments 1-4, CSV output, ASCII summaries
├── generate_ieee_figures.py    300-DPI IEEE figures (PNG + PDF)
├── generate_architecture_figure.py  Fig. 1 methodology and architecture diagram
├── run_all.ps1                 one-shot runner for Windows PowerShell
├── scripts/
│   ├── print_report_tables.py    prints report Tables II-IV from results/*.csv
│   ├── show_persistence_config.py live CONFIG GET / INFO of all five servers
│   ├── evidence/                 run_evidence.ps1, capture_step.ps1, capture_window.ps1
│   └── demo/                     run_demo.ps1 (video segments 1-8) and its helper scripts
├── requirements.txt
├── datasets/                   dataset_manifest.json, sample_records.json
├── results/                    CSVs, run log, run_metadata.json, integrity_checks/
├── notebooks/GraphDB.ipynb     draws the five report figures fig1-fig5 (values taken from results/*.csv)
├── figures/                    fig1-fig5 used in the report; Fig1-Fig5 + FigS1 from the scripts
├── screenshots/                6 captures of the real commands running (section 7)
└── data/                       container bind mounts (git-ignored)
```

---

## 3. Prerequisites

* **Docker Desktop** (Windows/macOS) or Docker Engine + Compose v2 (Linux). Give Docker at least **6 GB RAM** and 4 CPUs (Settings → Resources). Only one container holds a large dataset at a time, but each can use up to 2 GB.
* **Python 3.10 or newer** (tested with 3.13).
* About **5 GB free disk**. The 1M-key AOF files are several hundred MB per mode.

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```
(macOS/Linux: `source .venv/bin/activate`.)

---

## 4. Running

```powershell
docker compose up -d
```
```powershell
docker compose ps
```
All five containers should show `running (healthy)`.

```powershell
python generate_dataset.py
```
Writes `datasets/dataset_manifest.json` with the record counts and reference SHA-256 digest for each scale, and the reference digest of the crash-test state.

**Smoke test first (about 5-10 minutes, writes to `results/quick/`):**
```powershell
python benchmark.py --quick
```

**Full run (about 40-90 minutes, depending on disk speed; `aof-always` is the slowest):**
```powershell
python benchmark.py
```

**Figures:**
```powershell
python generate_ieee_figures.py
```

Useful options:

| Command | Effect |
|---|---|
| `python benchmark.py --experiments 3 4` | run selected experiments only |
| `python benchmark.py --modes rdb hybrid` | restrict to some persistence modes |
| `python benchmark.py --repeats 5 --duration 10` | more repeats / longer runs in Exp 1 |
| `python benchmark.py --crash-repeats 5` | more crash trials |
| `python generate_ieee_figures.py --workload mixed_80_20 --access pipelined` | change the workload shown in Fig. 2 |
| `python generate_ieee_figures.py --results-dir results/quick --out-dir figures/quick` | figures from the smoke test |

Partial CSVs are saved after every mode and repeat, so an interrupted run keeps what it finished. Stop and clean up with `docker compose down`. Deleting `data/` removes all persistence files.

---

## 5. Experiment protocol

**Dataset.** Record *i* is a pure function of seed 42 and *i*. Even indices are `STRING` keys `app:session:<i>` holding a ~230-byte JSON shopping session. Odd indices are `HASH` keys `app:account:<i>` holding a 7-field ledger account. Scales are 100,000 / 500,000 / 1,000,000 records, loaded incrementally (100k → 500k → 1M) with 1,000-command pipelines.

**Exp 1: scalability.** For each mode and scale: 8 closed-loop client threads, each on its own connection, run for 5 s. Four workloads: {80/20 read/write, 50/50} × {concurrent single commands, 50-command pipelines}, 3 repeats each. Before every run the harness waits until no background save or rewrite is in progress. Writes overwrite existing keys, so dataset size stays constant. Metrics: throughput, mean/P50/P95/P99/max latency, Redis CPU % (from `INFO cpu`), peak RSS (sampled every 100 ms), disk footprint of `./data/<mode>`, forks during the run. Output: `results/benchmark_scalability.csv`.

**Exp 2: fork copy-on-write.** Load 500k keys. Phase A runs 5 s of concurrent 50/50 writes without a fork (baseline). Phase B runs the same load, issues the mode's background job at +2 s, and keeps the load running until the job finishes (plus 1 s): `BGSAVE` for none/rdb, `BGREWRITEAOF` for the AOF and hybrid modes. `INFO` is sampled every 20 ms for `used_memory_rss` and `current_cow_size`, and the Docker stats stream gives cgroup memory (parent + child). Latency percentiles are computed over the operations issued while the job was running. Output: `results/benchmark_fork_overhead.csv`.

**Exp 3: crash recovery.** For each mode, 3 repeats:
1. Reset and load 200,000 base keys. Run the mode's native checkpoint: `BGSAVE` (rdb) or `BGREWRITEAOF` (AOF and hybrid). none has no checkpoint.
2. As `app_client`, issue 10,000 sequential `SET app:crash:seq:<n>` writes. Each one is acknowledged before the next is sent.
3. `docker kill` (SIGKILL) immediately after the last acknowledgment. Redis gets no shutdown hook and no final save.
4. A one-shot `redis:7.2` container mounts the crashed container's `/data` and runs `redis-check-rdb` and `redis-check-aof` (manifest) on the files exactly as left. Output is saved to `results/integrity_checks/`.
5. `docker start`. **RTO** is measured from the start call until `INFO persistence` reports `loading:0`. Redis's own load time is parsed from the container log.
6. All 210,000 expected keys are read back. **RPO** is the number of acknowledged tracked writes that are missing or wrong. The checksum match % is the share of expected keys with byte-identical values. The SHA-256 of the recovered state is compared with the reference.

Output: `results/benchmark_crash_recovery.csv`.

**Exp 4: ACL RBAC.** (A) 34 policy checks on `redis-hybrid`. Safe commands (`SET`, `GET`, `BGSAVE`, `CONFIG GET`, `KEYS`, ...) are executed for real. Destructive ones (`FLUSHALL`, `SHUTDOWN`, `CONFIG SET`, `ACL SETUSER`) are evaluated with `ACL DRYRUN` so they cannot harm the instance. Wrong-password and unknown-user logins are also attempted. `ACL LOG` is exported to `results/acl_log.json`. (B) Overhead on `redis-none` with 100k keys:
* the 80/20 KV workload as `default`, `app_client` and `admin_user`;
* a `LASTSAVE` loop as `default` and `backup_operator`;
* 500 sequential connect + AUTH + PING handshakes per user.

The order of users rotates between repeats. Outputs: `results/benchmark_acl_policy.csv` and `results/benchmark_acl_rbac.csv`.

**Reading the crash results correctly.** `docker kill` kills the Redis *process*. The Docker VM's kernel and page cache survive. Data that Redis had already passed to `write()` but not yet `fsync`ed is therefore still on disk after the restart. This experiment captures loss from *missing snapshots or logs* (none, rdb). It does not capture the up-to-1-second window that `appendfsync everysec` exposes on a power or kernel failure. Showing that window would need a host-level crash (for example, powering off a VM), which is listed as future work. Report AOF-everysec RPO from this test as "process crash".

---

## 6. Expected outputs

| File | Content |
|---|---|
| `results/benchmark_scalability.csv` | one row per mode × scale × workload × access × repeat, plus bulk-load rows |
| `results/benchmark_fork_overhead.csv` | one row per mode: fork time, job duration, RSS, CoW, cgroup memory, P99 before and during the fork |
| `results/benchmark_crash_recovery.csv` | one row per mode × repeat: check-rdb/check-aof status, RTO, load time, lost writes, checksum %, SHA-256 |
| `results/benchmark_acl_policy.csv` | 34 policy checks: expected vs actual, server reply |
| `results/benchmark_acl_rbac.csv` | throughput/latency per user and workload, delta vs default, < 5 % budget flag |
| `results/integrity_checks/*.txt` | raw `redis-check-*` output, file inventory and restart log for every crash |
| `results/run_metadata.json` | host, Docker and Redis versions, all run parameters |
| `results/benchmark_log_<timestamp>.txt` | full copy of the terminal output |
| `figures/Fig2_Scalability_Throughput_Latency.png` | (a) throughput, (b) P99 vs scale, write-heavy concurrent by default |
| `figures/Fig3_Crash_Recovery_RTO_RPO.png` | (a) RTO, (b) lost writes, (c) disk footprint, with integrity status |
| `figures/Fig4_Fork_CoW_Memory_Overhead.png` | (a) baseline vs peak memory, (b) P99 before vs during fork |
| `figures/Fig5_ACL_RBAC_Overhead.png` | (a) throughput, (b) mean latency per ACL identity, with policy pass rates |
| `figures/FigS1_Scalability_All_Workloads.png` | supplementary grid of all four workload combinations |
| `figures/fig1_architecture.png` ... `fig5_acl_overhead.png` | the five figures printed in the report, drawn by `notebooks/GraphDB.ipynb` |

---

## 7. Execution evidence

Each image below is a real capture of a Windows Terminal window on our machine (15 Dec 2026), running the commands shown in it against the five live containers. They were produced by `scripts/evidence/capture_step.ps1`, which opens a terminal, runs `scripts/evidence/run_evidence.ps1 -Step N`, and saves the window once the commands have finished. Anyone can reproduce them:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\evidence\run_evidence.ps1 -Step 1
```

Steps 4 and 5 use the `--quick` profile, so they write only to `results/quick/`. The first step records a SHA-256 hash of every committed CSV in `results/`, and the last step checks the hashes again. They were byte-identical, so the screenshots did not change the data behind the report.

### 1. Docker Compose testbed, five persistence modes and ACL users (Model Design)

![Docker environment and persistence configuration](screenshots/01_docker_environment_and_configs.png)

- Docker 29.10.1 and Compose v5.8.1. All five `redis:7.2` containers are `healthy` and published only on `127.0.0.1:6381-6385`.
- `docker stats` shows the identical **2 GiB** memory limit on every container.
- `scripts/show_persistence_config.py` asks each server for its *live* settings with `CONFIG GET`:
  - **none:** `save ""`, AOF off
  - **rdb:** `save 60 1000`, AOF off
  - **aof-everysec** and **aof-always:** AOF on, pure RESP log (`aof-use-rdb-preamble no`)
  - **hybrid:** RDB save points plus AOF with the RDB preamble
- `ACL LIST` shows the four users from `config/users.acl`. Passwords are stored only as SHA-256 hashes. `app_client` is restricted to `~app:*`, and `backup_operator` can reach no keys at all.

### 2. Deterministic dataset generation and SHA-256 reference digests (Data Integrity)

![Dataset generation](screenshots/02_dataset_generation.png)

- `generate_dataset.py` (seed 42) builds the 100k, 500k and 1M scales, half `STRING` session records and half `HASH` ledger accounts.
- It prints one SHA-256 state digest per scale, plus the crash-test reference digest for 200,000 base keys and 10,000 tracked writes.
- A second run produces identical digests for all three scales (`True`). The last command shows one record of each type.

### 3. Redis ACL RBAC enforced live with `redis-cli` (Access Control)

![ACL RBAC with redis-cli](screenshots/03_acl_rbac_live_redis_cli.png)

**`app_client`**
- Can `SET` and `GET` keys under `app:*`.
- Gets `NOPERM` for:
  - a key outside its pattern (`payroll:secret`)
  - `BGSAVE`, `CONFIG GET` and `FLUSHALL`

**`backup_operator`**
- Can run `BGSAVE` and `LASTSAVE`.
- Is refused when it tries to:
  - read application data (`GET app:...`)
  - switch persistence off (`CONFIG SET appendonly no`)
  - grant itself `+@all` (`ACL SETUSER`). This privilege-escalation path is the reason the role does not get `+@admin`.

**Wrong password:** rejected with `WRONGPASS`.

**`ACL LOG`:** recorded exactly the **8** denials issued in this window.

### 4. Crash recovery: SIGKILL, file integrity, RTO, RPO and SHA-256 (Data Integrity)

![Crash recovery after docker kill](screenshots/04_crash_recovery_sigkill.png)

Command: `python benchmark.py --quick --experiments 3`. The quick profile uses 20,000 base keys and 1,000 tracked writes, killed with `docker kill`.

For every mode the run:
1. takes a checkpoint (`BGSAVE` or `BGREWRITEAOF`);
2. streams acknowledged writes;
3. kills the container;
4. checks the files with `redis-check-rdb` and `redis-check-aof` in a separate container;
5. restarts Redis and compares the recovered state.

**Results**
- **none:** comes back empty.
- **rdb:** restores its valid snapshot (`redis-check-rdb: PASS`) but loses all 1,000 writes made after it, a digest `MISMATCH`.
- **aof-everysec, aof-always and hybrid:** lose **0** writes, pass `redis-check-aof`, and the recovered SHA-256 `MATCH`es the reference.
- **RTO:** hybrid recovers faster than the pure AOF modes (717 ms against 886 ms), because it loads an RDB-format base file.

This is the same pattern as the full run in Table III of the report.

### 5. Fork copy-on-write during BGSAVE / BGREWRITEAOF (Scalability)

![Fork copy-on-write overhead](screenshots/05_fork_cow_background_save.png)

Command: `python benchmark.py --quick --experiments 2`. It loads 50,000 keys, runs a concurrent 50/50 write load, and triggers each mode's background job in the middle of the load. The pre-flight table at the top again confirms each container's configuration and its 2.0 G / 2.00 CPU limits.

**Results**
- **Fork time:** the `fork()` call itself takes about 1.1 to 1.5 ms.
- **Copy-on-write:** writes served during the job duplicate 7.9 to 10.3 MB of pages, and container memory rises from about 18 MB to 25.6–28.6 MB.
- **Latency:** P99 rises by 9% to 17% while the job runs.

The full 500,000-record run in the report shows the same effect at larger scale: 89 to 104 MB of copy-on-write.

### 6. Report Tables II-IV and figures regenerated from the committed CSVs

![Report tables and figures](screenshots/06_report_tables_and_figures.png)

- `scripts/print_report_tables.py` recomputes Tables II, III and IV of the report from the raw per-run rows in `results/*.csv`; no number is hard-coded.
- `generate_ieee_figures.py` redraws Fig. 2–5 and Fig. S1 from the same files.
- The final command shows that the result CSVs were byte-identical before and after all six evidence runs.

### Figures used in the report

The report prints the five figures below. They are drawn by `notebooks/GraphDB.ipynb`, whose plotted values are the means and SDs of the rows in `results/*.csv` (the same numbers as Tables II to IV). `generate_ieee_figures.py` draws earlier versions of Fig. 2 to Fig. 5 straight from the CSVs, named `Fig2_...` to `Fig5_...`, which you can use to cross-check them.

![Fig. 1](figures/fig1_architecture.png)
![Fig. 2](figures/fig2_scalability.png)
![Fig. 3](figures/fig3_crash_recovery.png)
![Fig. 4](figures/fig4_fork_cow.png)
![Fig. 5](figures/fig5_acl_overhead.png)

---

## 8. Threats to validity

* **Single host.** Clients and all five servers share one machine. Client threads compete with Redis for CPU, and Python's GIL caps how many requests the client can drive. Absolute ops/s therefore understate what Redis can do; compare modes relative to one another.
* **Docker Desktop file sharing.** On Windows and macOS, `./data` bind mounts go through the Docker VM's file-sharing layer, which makes `fsync` far slower than on native Linux ext4 or NVMe. This mostly affects `aof-always` and fork/rewrite timings. Record the platform (it is in `run_metadata.json`). For native-disk numbers, clone the repository inside the WSL2 file system (`\\wsl$\...`) or run it on Linux.
* **Synthetic workload.** Keys are chosen uniformly at random. Production traffic is usually skewed (Zipfian), which concentrates copy-on-write on hot pages.
* **Single node.** No replication or Redis Cluster. Replica-based durability and failover are out of scope.
* **Process crash only.** See the note in section 5.

## 9. Troubleshooting

| Symptom | Fix |
|---|---|
| `Cannot reach the Docker daemon` | start Docker Desktop, wait for "Engine running" |
| `Container redis-xxx not found` | run `docker compose up -d` from this folder |
| `MISCONF ... stop-writes-on-bgsave-error` | the RDB file could not be written; check free disk space and Docker file-sharing permissions for this folder |
| `OOM command not allowed` | the container hit `maxmemory 1600mb`; increase Docker Desktop memory or use smaller `--scales` |
| `WRONGPASS` everywhere | `config/users.acl` and `bench_config.py` passwords differ; run `docker compose restart` after editing the ACL file |
| very slow `aof-always` | expected on Docker Desktop bind mounts (section 8) |
