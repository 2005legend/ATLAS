#!/usr/bin/env python3
"""Add the Mission Control tables to eng.db. Additive: M1/M2 code keeps working on the migrated database.

    python migrate_m3.py --db /data/eng/eng.db --check
    python migrate_m3.py --db /data/eng/eng.db --backup-dir /data/eng/backups --apply      (service stopped)

The service also applies this at startup; run it by hand first so that a backup exists.
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
import time
from pathlib import Path

import m2_schema
from mission import schema


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", required=True, type=Path)
    ap.add_argument("--backup-dir", type=Path)
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true")
    mode.add_argument("--apply", action="store_true")
    a = ap.parse_args()
    if not a.db.is_file():
        print(f"no database at {a.db}", file=sys.stderr)
        return 2
    if a.check:
        c = sqlite3.connect(f"{a.db.resolve().as_uri()}?mode=ro", uri=True)
        todo = m2_schema.pending_changes(c) + schema.pending_changes(c)
        c.close()
        print("pending: " + ", ".join(todo) if todo else "nothing to do")
        return 0
    if a.backup_dir is None:
        ap.error("--apply needs --backup-dir")
    a.backup_dir.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(a.db, isolation_level=None, timeout=10)
    dest = a.backup_dir / f"pre-m3-eng-{time.strftime('%Y%m%d-%H%M%S')}.db"
    b = sqlite3.connect(dest)
    c.backup(b)
    ok = b.execute("PRAGMA integrity_check").fetchone()[0]
    b.close()
    if ok != "ok":
        print(f"backup {dest} failed its integrity check; nothing was changed", file=sys.stderr)
        return 1
    c.execute("BEGIN IMMEDIATE")
    try:
        m2_schema.ensure_m2_schema(c)
        schema.ensure(c)
        c.execute("COMMIT")
    except BaseException:
        c.execute("ROLLBACK")
        raise
    c.close()
    print(f"applied; backup: {dest}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
