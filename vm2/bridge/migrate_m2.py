"""M2 migration for the bridge database (additive, idempotent).

  python3 migrate_m2.py --db /data/dsh/bridge/tasks.db --backup-dir /data/backups --check
  python3 migrate_m2.py --db /data/dsh/bridge/tasks.db --backup-dir /data/backups --apply

--check opens the database read-only and prints "applied" or "pending: <changes>"; it never writes.
--apply takes a consistent backup (sqlite3 backup API) first, applies the missing changes in one
transaction, then runs foreign_key_check and integrity_check. Stop the bridge before --apply.
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import store  # noqa: E402


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", required=True, type=Path)
    ap.add_argument("--backup-dir", required=True, type=Path)
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true")
    mode.add_argument("--apply", action="store_true")
    a = ap.parse_args(argv)
    if not a.db.is_file():
        print(f"error: {a.db} not found", file=sys.stderr)
        return 2

    if a.check:
        ro = sqlite3.connect(f"file:{a.db}?mode=ro", uri=True)
        todo = store.pending_changes(ro)
        ro.close()
        print("applied" if not todo else "pending: " + ", ".join(todo))
        return 0

    conn = store.connect(a.db)
    if not store.pending_changes(conn):
        print("applied (nothing to do)")
        return 0
    a.backup_dir.mkdir(parents=True, exist_ok=True)
    backup = a.backup_dir / f"pre-m2-tasks-{time.strftime('%Y%m%d-%H%M%S')}.db"
    dst = sqlite3.connect(backup)
    conn.backup(dst)
    dst.close()
    done = store.init_schema(conn)
    fk = conn.execute("PRAGMA foreign_key_check").fetchall()
    integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
    conn.close()
    if fk or integrity != "ok":
        print(f"error: checks failed after migration (foreign keys: {len(fk)} problems, integrity: {integrity}); "
              f"restore {backup}", file=sys.stderr)
        return 1
    print(f"applied: {', '.join(done)}; backup {backup}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
