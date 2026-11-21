"""Offline M2 migration CLI.

`--check` opens the database read-only and prints what is missing; `--apply` writes a
timestamped `pre-m2-*.db` backup next to the database (or in `--backup-dir`) before
adding anything. Both are safe to run while the service is stopped.
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

import m2_schema


def _readonly(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)


def _backup(path: Path, backup_dir: Path, stamp: str) -> Path:
    backup_dir.mkdir(parents=True, exist_ok=True)
    target = backup_dir / f"pre-m2-{stamp}.db"
    src = sqlite3.connect(str(path))
    try:
        dst = sqlite3.connect(str(target))
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()
    return target


def _verify(conn: sqlite3.Connection) -> list[str]:
    problems = [f"foreign key: {row}" for row in conn.execute("PRAGMA foreign_key_check")]
    integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
    if integrity != "ok":
        problems.append(f"integrity: {integrity}")
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="additive M2 schema for the engineering service")
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--backup-dir", type=Path, default=None)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="report pending changes without writing")
    mode.add_argument("--apply", action="store_true", help="back up, then apply the schema")
    args = parser.parse_args(argv)

    if not args.db.exists():
        print(f"database not found: {args.db}", file=sys.stderr)
        return 2

    if not args.apply:
        try:
            conn = _readonly(args.db)
        except sqlite3.Error as exc:
            print(f"cannot open {args.db}: {exc}", file=sys.stderr)
            return 2
        try:
            changes = m2_schema.pending_changes(conn)
        finally:
            conn.close()
        if changes and changes[0].startswith("tasks table missing"):
            print(f"{args.db}: {changes[0]}", file=sys.stderr)
            return 2
        print("pending: " + (", ".join(changes) if changes else "none"))
        return 0

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    backup_dir = args.backup_dir or args.db.parent
    try:
        backup = _backup(args.db, backup_dir, stamp)
    except sqlite3.Error as exc:
        print(f"backup failed: {exc}", file=sys.stderr)
        return 1
    print(f"backup: {backup}")

    conn = sqlite3.connect(str(args.db), isolation_level=None)
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        try:
            conn.execute("BEGIN IMMEDIATE")
            m2_schema.ensure_m2_schema(conn)
            conn.execute("COMMIT")
        except (RuntimeError, sqlite3.Error) as exc:
            conn.execute("ROLLBACK")
            print(f"migration failed (schema unchanged, backup kept): {exc}", file=sys.stderr)
            return 1
        problems = _verify(conn)
    finally:
        conn.close()
    if problems:
        print("applied, but verification failed: " + "; ".join(problems), file=sys.stderr)
        return 1
    print(f"applied: {args.db}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
