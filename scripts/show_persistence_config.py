"""Ask each running Redis container for its live persistence settings.

    python scripts/show_persistence_config.py

Reads CONFIG GET and INFO from the five servers (as admin_user) and lists the
persistence files each one has on the host, so the five configurations of the
study can be checked against config/*.conf and docker-compose.yml.
"""
from __future__ import annotations

import sys
from pathlib import Path

import redis
from tabulate import tabulate

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from bench_config import MB, MODES, REDIS_HOST, USERS  # noqa: E402


def files_on_disk(path: Path) -> str:
    found = [p for p in path.rglob("*") if p.is_file()]
    if not found:
        return "(none)"
    total = sum(p.stat().st_size for p in found) / MB
    names = sorted({p.name.split(".")[0] if "appendonly" in p.name else p.name for p in found})
    names = ["appendonlydir/" if n == "appendonly" else n for n in names]
    return f"{', '.join(names)}  ({total:.1f} MB)"


rows = []
for m in MODES:
    r = redis.Redis(host=REDIS_HOST, port=m.port, username="admin_user", password=USERS["admin_user"],
                    decode_responses=True, socket_timeout=5)
    cfg = {}
    for key in ("save", "appendonly", "appendfsync", "aof-use-rdb-preamble", "maxmemory"):
        cfg.update(r.config_get(key))
    info = r.info("persistence")
    server = r.info("server")
    rows.append([m.name, m.container, m.port, server["redis_version"],
                 repr(cfg["save"]) if cfg["save"] == "" else cfg["save"], cfg["appendonly"],
                 cfg["appendfsync"] if cfg["appendonly"] == "yes" else "-",
                 cfg["aof-use-rdb-preamble"] if cfg["appendonly"] == "yes" else "-",
                 info["rdb_last_bgsave_status"], info.get("aof_last_write_status", "-")
                 if cfg["appendonly"] == "yes" else "-",
                 r.dbsize(), files_on_disk(m.data_path)])
    acl_users = r.acl_users()

print(tabulate(rows, ["Mode", "Container", "Port", "Redis", "save", "appendonly", "appendfsync",
                      "rdb-preamble", "last BGSAVE", "AOF write", "Keys", "Files in ./data/<mode>"],
               tablefmt="simple", disable_numparse=True))
print(f"\nACL users loaded from config/users.acl: {', '.join(sorted(acl_users))}")
