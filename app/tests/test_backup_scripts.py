from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import backup_db, verify_backup


def test_normalize_pg_url() -> None:
    assert backup_db.normalize_pg_url("postgresql+psycopg://u:p@db:5433/gwcsys") == "postgresql://u:p@db:5433/gwcsys"
    assert backup_db.normalize_pg_url("postgresql+psycopg2://u:p@db/app") == "postgresql://u:p@db/app"
    assert backup_db.normalize_pg_url("postgresql://u:p@db/app") == "postgresql://u:p@db/app"


def test_run_backup_and_verify_integrity(tmp_path: Path, monkeypatch) -> None:
    commands: list[list[str]] = []

    def fake_run(cmd, check=True, capture_output=True, text=True):
        commands.append(cmd)
        if cmd[0] == "pg_dump":
            file_arg = next(arg for arg in cmd if arg.startswith("--file="))
            out_file = Path(file_arg.split("=", 1)[1])
            out_file.write_bytes(b"PGDMP-TEST-ARCHIVE-DATA")
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if cmd[0] == "pg_restore":
            return SimpleNamespace(
                returncode=0,
                stdout="; Archive header\n123; 0 0 TABLE public users postgres\n124; 0 0 TABLE public gyms postgres\n",
                stderr="",
            )
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(backup_db.subprocess, "run", fake_run)
    monkeypatch.setattr(verify_backup.subprocess, "run", fake_run)

    # Create an old backup that should be pruned (> 14 days old)
    old_dump = tmp_path / "pulsefit_20250101T000000Z.dump"
    old_sha = tmp_path / "pulsefit_20250101T000000Z.dump.sha256"
    old_dump.write_bytes(b"OLD")
    old_sha.write_text("abc  old.dump\n", encoding="utf-8")
    now = datetime(2026, 12, 15, 12, 0, 0, tzinfo=UTC)
    old_ts = (now - timedelta(days=20)).timestamp()
    os.utime(old_dump, (old_ts, old_ts))

    dump_path = backup_db.run_backup(
        database_url="postgresql+psycopg://postgres:secret@localhost:5433/gwcsys",
        backup_dir=tmp_path,
        retention_days=14,
        timestamp=now,
    )

    assert dump_path.exists()
    assert dump_path.with_suffix(".dump.sha256").exists()
    assert not old_dump.exists()
    assert not old_sha.exists()
    assert commands[0][0] == "pg_dump"
    assert commands[0][-1] == "postgresql://postgres:secret@localhost:5433/gwcsys"

    summary = verify_backup.verify_backup_file(dump_path)
    assert summary["toc_entries"] == 2

    # Tampering with dump file causes verification failure
    dump_path.write_bytes(b"CORRUPTED")
    with pytest.raises(ValueError, match="checksum mismatch"):
        verify_backup.verify_backup_file(dump_path)
