"""Shared configuration for the Redis persistence benchmark.

Every script imports its ports, container names, data paths and ACL
credentials from here, so docker-compose.yml, config/*.conf and the Python
code stay consistent.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

PROJECT_ROOT = Path(__file__).resolve().parent
RESULTS_DIR = PROJECT_ROOT / "results"
FIGURES_DIR = PROJECT_ROOT / "figures"
DATA_DIR = PROJECT_ROOT / "data"
DATASETS_DIR = PROJECT_ROOT / "datasets"

REDIS_HOST = os.environ.get("REDIS_HOST", "127.0.0.1")

MB = 1024 * 1024


@dataclass(frozen=True)
class PersistenceMode:
    name: str                       # label used in CSVs and figures
    port: int                       # host port published by docker compose
    container: str                  # container_name in docker-compose.yml
    data_subdir: str                # ./data/<data_subdir> bind mount
    rdb_enabled: bool               # automatic save points configured
    aof_enabled: bool               # appendonly yes
    fsync: str                      # appendfsync policy ("-" when AOF is off)
    rdb_preamble: bool              # aof-use-rdb-preamble yes
    checkpoint_cmd: Optional[str]   # native compaction / snapshot command

    @property
    def data_path(self) -> Path:
        return DATA_DIR / self.data_subdir

    @property
    def fork_cmd(self) -> str:
        """Background command used to stress fork copy-on-write (Exp. 2)."""
        return self.checkpoint_cmd or "BGSAVE"

    @property
    def description(self) -> str:
        parts = []
        parts.append("RDB save 60 1000" if self.rdb_enabled else "no RDB save points")
        if self.aof_enabled:
            parts.append(f"AOF fsync={self.fsync}")
            parts.append("RDB preamble" if self.rdb_preamble else "pure RESP log")
        else:
            parts.append("AOF off")
        return ", ".join(parts)


MODES = [
    PersistenceMode("none", 6381, "redis-none", "none",
                    False, False, "-", False, None),
    PersistenceMode("rdb", 6382, "redis-rdb", "rdb",
                    True, False, "-", False, "BGSAVE"),
    PersistenceMode("aof-everysec", 6383, "redis-aof-everysec", "aof_everysec",
                    False, True, "everysec", False, "BGREWRITEAOF"),
    PersistenceMode("aof-always", 6384, "redis-aof-always", "aof_always",
                    False, True, "always", False, "BGREWRITEAOF"),
    PersistenceMode("hybrid", 6385, "redis-hybrid", "hybrid",
                    True, True, "everysec", True, "BGREWRITEAOF"),
]
MODE_BY_NAME = {m.name: m for m in MODES}
MODE_ORDER = [m.name for m in MODES]

# Lab-only credentials. They must match config/users.acl.
# The containers publish their ports on 127.0.0.1 only.
USERS = {
    "default": None,                      # unauthenticated baseline
    "admin_user": "AdminPass2026",
    "backup_operator": "BackupPass2026",
    "app_client": "AppClientPass2026",
}
USER_ORDER = ["default", "app_client", "backup_operator", "admin_user"]
