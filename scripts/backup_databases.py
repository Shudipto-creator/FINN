"""Online backup for the local SQLite databases (data/cfone.db, data/finndb.sqlite).

Uses sqlite3's online backup API, so the copy is transactionally consistent
even while the API is serving requests — never ``cp`` a live SQLite file.

Usage:
    python scripts/backup_databases.py [--target DIR] [--keep N]

Default target is ``data/backups/``; ``--keep N`` deletes backup sets older
than the N most recent (default 14). The script exits non-zero if a source
database exists but cannot be backed up, so cron / scheduled tasks fail loudly.
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = REPO_ROOT / "data"
SOURCES = ("cfone.db", "finndb.sqlite")


def backup_one(src: Path, target_dir: Path, stamp: str) -> Path | None:
    if not src.is_file():
        print(f"[skip] {src.name}: not present")
        return None
    out = target_dir / f"{src.stem}-{stamp}{src.suffix}"
    source = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
    dest = sqlite3.connect(out)
    try:
        source.backup(dest)  # consistent snapshot while the app keeps writing
    finally:
        dest.close()
        source.close()
    size_mb = out.stat().st_size / 1e6
    print(f"[ok]   {src.name} -> {out.name} ({size_mb:.1f} MB)")
    return out


def prune(target_dir: Path, keep: int) -> None:
    """Keep the newest `keep` backup sets per source database."""
    for name in SOURCES:
        stem = Path(name).stem  # e.g. cfone / finndb
        sets = sorted(target_dir.glob(f"{stem}-*"))
        for old in sets[:-keep] if keep > 0 else []:
            old.unlink()
            print(f"[prune] {old.name}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", default=str(DATA_DIR / "backups"))
    parser.add_argument("--keep", type=int, default=14, help="backup sets to retain per database")
    args = parser.parse_args()

    target_dir = Path(args.target)
    target_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")

    failures = 0
    for name in SOURCES:
        try:
            backup_one(DATA_DIR / name, target_dir, stamp)
        except sqlite3.Error as exc:
            failures += 1
            print(f"[fail] {name}: {exc}", file=sys.stderr)

    prune(target_dir, args.keep)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
