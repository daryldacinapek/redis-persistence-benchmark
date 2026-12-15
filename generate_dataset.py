#!/usr/bin/env python3
"""Deterministic e-commerce / fintech dataset for the Redis persistence benchmark.

Record i (0-based) is a pure function of (SEED, i):

  * even i -> STRING key  app:session:<i>  holding a compact JSON shopping session
  * odd  i -> HASH   key  app:account:<i>  holding a 7-field ledger account

Records are produced in chunks of 10,000 from numpy.random.default_rng([SEED, chunk]),
so any index range can be regenerated without generating the records before it.
That is what lets benchmark.py load 100k -> 500k -> 1M incrementally and rebuild
the exact expected state after a crash.

The reference state digest is SHA-256 over, in index order,
    key 0x1E type 0x1E canonical_value 0x0A
where a HASH's canonical value is its fields sorted by name and joined as
"field=value" with 0x1F. benchmark.py computes the same digest over what it
reads back from Redis after a crash.

Usage:
    python generate_dataset.py                      # manifest for 100k / 500k / 1M
    python generate_dataset.py --scales 100000      # one scale
    python generate_dataset.py --export-jsonl       # also dump every record (large)
"""
from __future__ import annotations

import argparse
import hashlib
import json
import random
import sys
import time
from functools import lru_cache
from pathlib import Path
from typing import Dict, Iterable, Iterator, List, Tuple, Union

import numpy as np

SEED = 42
CHUNK_SIZE = 10_000
DEFAULT_SCALES = (100_000, 500_000, 1_000_000)
KEY_PREFIX = "app:"
BASE_TS = 1_735_689_600          # 2025-01-01 00:00:00 UTC
TS_SPAN = 90 * 86_400            # 90 days of activity

CURRENCIES = ("MYR", "SGD", "USD", "EUR", "IDR", "THB")
DEVICES = ("android", "ios", "web", "pos-terminal")
COUNTRIES = ("MY", "SG", "ID", "TH", "VN", "PH")
SESSION_STATUS = ("browsing", "checkout", "paid", "abandoned", "refunded")
CHANNELS = ("organic", "ads", "referral", "email")
TIERS = ("basic", "silver", "gold", "platinum")
KYC_STATES = ("verified", "pending", "manual-review")
FIRST_NAMES = ("Aisyah", "Wei Jie", "Arjun", "Nurul", "Jason", "Mei Ling",
               "Hafiz", "Priya", "Daniel", "Siti", "Kumar", "Chloe")
LAST_NAMES = ("Tan", "Lim", "Abdullah", "Raj", "Wong", "Ismail",
              "Lee", "Ng", "Hassan", "Chong", "Muthu", "Ong")

Value = Union[str, Dict[str, str]]
Record = Tuple[str, str, Value]          # (key, "string" | "hash", value)
Expected = Tuple[str, str, str]          # (key, type, canonical value)


# --------------------------------------------------------------------------- keys
def key_for(i: int) -> str:
    return f"{KEY_PREFIX}session:{i:07d}" if i % 2 == 0 else f"{KEY_PREFIX}account:{i:07d}"


def type_for(i: int) -> str:
    return "string" if i % 2 == 0 else "hash"


# ---------------------------------------------------------------------- formatting
def _session_json(sid: int, user: int, cart: float, items: int, ccy: str, device: str,
                  country: str, status: str, channel: str, ts: int) -> str:
    # Hand-formatted so the byte layout never depends on json library settings.
    return ('{"session_id":%d,"user_id":%d,"cart_total":"%.2f","currency":"%s",'
            '"items":%d,"device":"%s","country":"%s","status":"%s","channel":"%s",'
            '"last_seen_ts":%d}' % (sid, user, cart, ccy, items, device, country,
                                    status, channel, ts))


def random_session_payload(rng: random.Random) -> str:
    """A fresh session value of realistic size, used for overwrite workloads."""
    return _session_json(
        rng.randrange(10_000_000), rng.randrange(100_000, 1_000_000),
        rng.uniform(1, 2500), rng.randrange(1, 15), rng.choice(CURRENCIES),
        rng.choice(DEVICES), rng.choice(COUNTRIES), rng.choice(SESSION_STATUS),
        rng.choice(CHANNELS), BASE_TS + rng.randrange(TS_SPAN))


# --------------------------------------------------------------------- generation
@lru_cache(maxsize=4)
def _chunk(c: int) -> Tuple[Record, ...]:
    rng = np.random.default_rng([SEED, c])
    n = CHUNK_SIZE
    user = rng.integers(100_000, 1_000_000, n).tolist()
    cart = np.round(rng.gamma(2.0, 85.0, n), 2).tolist()
    items = rng.integers(1, 15, n).tolist()
    ccy = rng.integers(0, len(CURRENCIES), n).tolist()
    dev = rng.integers(0, len(DEVICES), n).tolist()
    ctry = rng.integers(0, len(COUNTRIES), n).tolist()
    stat = rng.integers(0, len(SESSION_STATUS), n).tolist()
    chan = rng.integers(0, len(CHANNELS), n).tolist()
    ts = (BASE_TS + rng.integers(0, TS_SPAN, n)).tolist()
    balance = np.round(rng.lognormal(8.0, 1.2, n), 2).tolist()
    tier = rng.integers(0, len(TIERS), n).tolist()
    kyc = rng.integers(0, len(KYC_STATES), n).tolist()
    first = rng.integers(0, len(FIRST_NAMES), n).tolist()
    last = rng.integers(0, len(LAST_NAMES), n).tolist()

    out: List[Record] = []
    base = c * n
    for j in range(n):
        i = base + j
        if i % 2 == 0:
            out.append((key_for(i), "string", _session_json(
                i, user[j], cart[j], items[j], CURRENCIES[ccy[j]], DEVICES[dev[j]],
                COUNTRIES[ctry[j]], SESSION_STATUS[stat[j]], CHANNELS[chan[j]], ts[j])))
        else:
            out.append((key_for(i), "hash", {
                "account_id": f"ACC{i:09d}",
                "owner": f"{FIRST_NAMES[first[j]]} {LAST_NAMES[last[j]]}",
                "balance": f"{balance[j]:.2f}",
                "currency": CURRENCIES[ccy[j]],
                "tier": TIERS[tier[j]],
                "kyc": KYC_STATES[kyc[j]],
                "updated_ts": str(ts[j]),
            }))
    return tuple(out)


def iter_records(start: int, end: int) -> Iterator[Record]:
    """Yield records with index in [start, end). Values must not be mutated."""
    if end <= start:
        return
    for c in range(start // CHUNK_SIZE, (end - 1) // CHUNK_SIZE + 1):
        recs = _chunk(c)
        base = c * CHUNK_SIZE
        lo = max(start, base) - base
        hi = min(end, base + CHUNK_SIZE) - base
        yield from recs[lo:hi]


# ---------------------------------------------------------------------- integrity
def canonical(typ: str, value: Value) -> str:
    if typ == "string":
        return value  # type: ignore[return-value]
    return "\x1f".join(f"{k}={v}" for k, v in sorted(value.items()))  # type: ignore[union-attr]


def digest_line(key: str, typ: str, canon: str) -> bytes:
    return f"{key}\x1e{typ}\x1e{canon}\n".encode("utf-8")


def digest_of(entries: Iterable[Expected]) -> str:
    h = hashlib.sha256()
    for key, typ, canon in entries:
        h.update(digest_line(key, typ, canon))
    return h.hexdigest()


def tracked_key(seq: int) -> str:
    return f"{KEY_PREFIX}crash:seq:{seq:06d}"


def tracked_value(seq: int) -> str:
    txn = hashlib.sha256(f"{SEED}:txn:{seq}".encode()).hexdigest()[:16]
    amount = ((seq * 7919) % 100_000) / 100
    return '{"seq":%d,"txn":"%s","amount":"%.2f","currency":"MYR"}' % (seq, txn, amount)


def expected_crash_state(base_n: int, tracked_n: int) -> List[Expected]:
    """Exact state a durable store must hold after the crash experiment."""
    out: List[Expected] = [(k, t, canonical(t, v)) for k, t, v in iter_records(0, base_n)]
    out.extend((tracked_key(s), "string", tracked_value(s)) for s in range(tracked_n))
    return out


def scale_manifest(n: int) -> dict:
    h = hashlib.sha256()
    payload = strings = hashes = 0
    t0 = time.perf_counter()
    for key, typ, val in iter_records(0, n):
        canon = canonical(typ, val)
        h.update(digest_line(key, typ, canon))
        payload += len(key) + len(canon)
        if typ == "string":
            strings += 1
        else:
            hashes += 1
    return {
        "records": n,
        "string_keys": strings,
        "hash_keys": hashes,
        "logical_payload_mb": round(payload / 1024 / 1024, 2),
        "sha256": h.hexdigest(),
        "generation_s": round(time.perf_counter() - t0, 2),
    }


# ---------------------------------------------------------------------------- CLI
def main() -> int:
    from bench_config import DATASETS_DIR

    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--scales", type=int, nargs="+", default=list(DEFAULT_SCALES))
    ap.add_argument("--sample", type=int, default=6, help="records written to sample_records.json")
    ap.add_argument("--export-jsonl", action="store_true",
                    help="write every record of each scale to datasets/records_<n>.jsonl")
    args = ap.parse_args()

    DATASETS_DIR.mkdir(parents=True, exist_ok=True)
    print("=" * 96)
    print(f" DETERMINISTIC DATASET GENERATOR  (seed={SEED}, chunk={CHUNK_SIZE:,})")
    print("=" * 96)

    manifest = {"seed": SEED, "chunk_size": CHUNK_SIZE, "key_prefix": KEY_PREFIX, "scales": {}}
    rows = []
    for n in args.scales:
        m = scale_manifest(n)
        manifest["scales"][str(n)] = m
        rows.append([f"{n:,}", f"{m['string_keys']:,}", f"{m['hash_keys']:,}",
                     m["logical_payload_mb"], m["sha256"][:24] + "...", m["generation_s"]])
        if args.export_jsonl:
            path = DATASETS_DIR / f"records_{n}.jsonl"
            with open(path, "w", encoding="utf-8") as fh:
                for key, typ, val in iter_records(0, n):
                    fh.write(json.dumps({"key": key, "type": typ, "value": val}) + "\n")
            print(f"  wrote {path}")

    crash = expected_crash_state(200_000, 10_000)
    manifest["crash_reference"] = {"base_keys": 200_000, "tracked_writes": 10_000,
                                   "sha256": digest_of(crash)}

    sample = [{"key": k, "type": t, "value": v} for k, t, v in iter_records(0, args.sample)]
    (DATASETS_DIR / "sample_records.json").write_text(json.dumps(sample, indent=2), encoding="utf-8")
    (DATASETS_DIR / "dataset_manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    try:
        from tabulate import tabulate
        print(tabulate(rows, headers=["Records", "STRING", "HASH", "Payload (MB)",
                                      "SHA-256 state digest", "Gen (s)"], tablefmt="grid"))
    except ImportError:
        for r in rows:
            print(r)
    print(f"  crash reference (200,000 base + 10,000 tracked) sha256 = {manifest['crash_reference']['sha256']}")
    print(f"  manifest -> {DATASETS_DIR / 'dataset_manifest.json'}")
    print(f"  sample   -> {DATASETS_DIR / 'sample_records.json'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
