"""Automated PostgreSQL backup utility with SHA-256 verification sidecar and retention pruning."""
from __future__ import annotations

import hashlib
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path


def normalize_pg_url(database_url: str) -> str:
    if database_url.startswith("postgresql+psycopg://"):
        return "postgresql://" + database_url[len("postgresql+psycopg://") :]
    if database_url.startswith("postgresql+psycopg2://"):
        return "postgresql://" + database_url[len("postgresql+psycopg2://") :]
    return database_url


def compute_sha256(file_path: Path) -> str:
    digest = hashlib.sha256()
    with file_path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65_536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def prune_old_backups(backup_dir: Path, retention_days: int, *, now: datetime | None = None) -> list[Path]:
    if retention_days <= 0:
        return []
    cutoff_ts = ((now or datetime.now(UTC)) - timedelta(days=retention_days)).timestamp()
    removed: list[Path] = []
    for dump_file in sorted(backup_dir.glob("*.dump")):
        try:
            if dump_file.stat().st_mtime < cutoff_ts:
                dump_file.unlink()
                removed.append(dump_file)
                sha_file = dump_file.with_suffix(".dump.sha256")
                if sha_file.exists():
                    sha_file.unlink()
                    removed.append(sha_file)
        except OSError:
            continue
    return removed


def run_backup(
    *,
    database_url: str | None = None,
    backup_dir: Path | None = None,
    retention_days: int | None = None,
    timestamp: datetime | None = None,
) -> Path:
    raw_url = database_url or os.environ.get("DATABASE_URL", "")
    if not raw_url:
        raise RuntimeError("DATABASE_URL must be set to create a PostgreSQL backup.")
    pg_url = normalize_pg_url(raw_url)
    if not pg_url.startswith(("postgresql://", "postgres://")):
        raise RuntimeError("pg_dump backups require a PostgreSQL DATABASE_URL.")

    target_dir = backup_dir or Path(os.environ.get("BACKUP_DIRECTORY", "./backups"))
    target_dir.mkdir(parents=True, exist_ok=True)
    ts_label = (timestamp or datetime.now(UTC)).strftime("%Y%m%dT%H%M%SZ")
    dump_path = target_dir / f"pulsefit_{ts_label}.dump"

    subprocess.run(
        [
            "pg_dump",
            "--format=custom",
            "--compress=6",
            f"--file={dump_path}",
            pg_url,
        ],
        check=True,
        capture_output=True,
        text=True,
    )

    checksum = compute_sha256(dump_path)
    sha_path = dump_path.with_suffix(".dump.sha256")
    sha_path.write_text(f"{checksum}  {dump_path.name}\n", encoding="utf-8")

    effective_retention = (
        retention_days
        if retention_days is not None
        else int(os.environ.get("BACKUP_RETENTION_DAYS", "14"))
    )
    prune_old_backups(target_dir, effective_retention, now=timestamp)
    return dump_path


def main() -> int:
    try:
        dump_path = run_backup()
        print(f"Backup created successfully: {dump_path}")
        return 0
    except Exception as exc:
        print(f"Backup failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
