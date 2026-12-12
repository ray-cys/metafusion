"""Publish a verified SQLite recovery point before an on-disk schema upgrade."""

import os
import sqlite3
from contextlib import closing, suppress
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile

from helper.build_info import build_info


def migration_snapshot(connection, path, version, version_query):
    path = Path(path)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-%f")
    commit = str(build_info()["commit"])[:12]
    commit = "".join(char for char in commit if char.isalnum()) or "unknown"
    destination = path.with_name(f"{path.name}.pre-v{version}-{stamp}-{commit}.bak")
    with NamedTemporaryFile(dir=path.parent, prefix=".migration-", delete=False) as temporary:
        scratch = Path(temporary.name)
    try:
        with closing(sqlite3.connect(scratch)) as backup:
            connection.backup(backup)
        with closing(sqlite3.connect(scratch.as_uri() + "?mode=ro", uri=True)) as verifier:
            if verifier.execute("PRAGMA quick_check").fetchall() != [("ok",)] or verifier.execute(
                version_query
            ).fetchone() != (version,):
                raise sqlite3.DatabaseError(f"Recovery point for {path} failed validation")
        os.chmod(scratch, 0o664)
        os.replace(scratch, destination)
    finally:
        scratch.unlink(missing_ok=True)
    for expired in sorted(
        path.parent.glob(f"{path.name}.pre-v*.bak"),
        key=lambda p: p.stat().st_mtime_ns,
        reverse=True,
    )[2:]:
        with suppress(OSError):
            expired.unlink()
    return destination
