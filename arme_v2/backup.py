"""Safe SQLite backup helper with rotation.

Uses SQLite's online backup API so WAL databases can be copied without stopping
the process. Old snapshots are rotated by count; the live database is never deleted.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import Settings, load_settings
from .db import Database
from .logging_utils import get_logger

log = get_logger("arme_v2.backup")


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def list_backups(backups_dir: Path) -> list[Path]:
    if not backups_dir.exists():
        return []
    files = [p for p in backups_dir.glob("arme_v2-*.db") if p.is_file()]
    return sorted(files, key=lambda p: p.name)


def rotate_backups(backups_dir: Path, keep: int) -> list[str]:
    keep = max(1, int(keep))
    removed: list[str] = []
    backups = list_backups(backups_dir)
    extra = backups[:-keep] if len(backups) > keep else []
    for path in extra:
        path.unlink(missing_ok=True)
        wal = Path(str(path) + "-wal")
        shm = Path(str(path) + "-shm")
        wal.unlink(missing_ok=True)
        shm.unlink(missing_ok=True)
        removed.append(path.name)
    return removed


def create_backup(db: Database, settings: Settings, *, keep: int | None = None) -> dict[str, Any]:
    settings.backups_dir.mkdir(parents=True, exist_ok=True)
    dest = settings.backups_dir / f"arme_v2-{_stamp()}.db"
    # Avoid clobbering if two backups land in the same second.
    suffix = 1
    while dest.exists():
        dest = settings.backups_dir / f"arme_v2-{_stamp()}-{suffix}.db"
        suffix += 1
    db.backup_to(dest)
    keep_n = settings.backup_keep if keep is None else keep
    removed = rotate_backups(settings.backups_dir, keep_n)
    log.info(
        "SQLite backup created",
        extra={"extra_fields": {"path": str(dest), "rotated": removed, "keep": keep_n}},
    )
    return {
        "backup_path": str(dest),
        "backup_name": dest.name,
        "bytes": dest.stat().st_size,
        "kept": keep_n,
        "rotated": removed,
        "backups": [p.name for p in list_backups(settings.backups_dir)],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Create a rotated SQLite backup of the ARME v2 database")
    parser.add_argument("--keep", type=int, default=None, help="How many backup files to retain")
    args = parser.parse_args(argv)
    settings = load_settings()
    db = Database(settings.db_path)
    result = create_backup(db, settings, keep=args.keep)
    print(result["backup_path"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
