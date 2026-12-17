"""Verify PostgreSQL backup integrity via SHA-256 sidecar and pg_restore --list."""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

from scripts.backup_db import compute_sha256


def find_latest_dump(backup_dir: Path) -> Path:
    dumps = sorted(backup_dir.glob("*.dump"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not dumps:
        raise FileNotFoundError(f"No .dump backup files found in {backup_dir}")
    return dumps[0]


def verify_backup_file(dump_path: Path) -> dict[str, str | int]:
    if not dump_path.exists():
        raise FileNotFoundError(f"Backup file not found: {dump_path}")

    sha_path = dump_path.with_suffix(".dump.sha256")
    if not sha_path.exists():
        raise FileNotFoundError(f"Checksum file not found: {sha_path}")

    expected_line = sha_path.read_text(encoding="utf-8").strip()
    expected_digest = expected_line.split()[0].lower() if expected_line else ""
    actual_digest = compute_sha256(dump_path).lower()
    if not expected_digest or actual_digest != expected_digest:
        raise ValueError(f"SHA-256 checksum mismatch for {dump_path.name}")

    result = subprocess.run(
        ["pg_restore", "--list", str(dump_path)],
        check=True,
        capture_output=True,
        text=True,
    )
    toc_lines = [
        line for line in result.stdout.splitlines() if line.strip() and not line.lstrip().startswith(";")
    ]
    if not toc_lines:
        raise ValueError(f"Backup archive TOC is empty: {dump_path.name}")

    return {
        "file": str(dump_path),
        "sha256": actual_digest,
        "toc_entries": len(toc_lines),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify a PulseFit PostgreSQL backup dump.")
    parser.add_argument("dump_path", nargs="?", help="Path to .dump file (defaults to latest in BACKUP_DIRECTORY)")
    args = parser.parse_args(argv)

    try:
        target = (
            Path(args.dump_path)
            if args.dump_path
            else find_latest_dump(Path(os.environ.get("BACKUP_DIRECTORY", "./backups")))
        )
        summary = verify_backup_file(target)
        print(
            f"Backup verified: {summary['file']} "
            f"(sha256={summary['sha256']}, toc_entries={summary['toc_entries']})"
        )
        return 0
    except Exception as exc:
        print(f"Backup verification failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
