"""Exercise released SQLite layouts in a candidate image using synthetic appdata."""

import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from extensions.formula1.state import Formula1State
from helper import state_db


def migrate(root, *, interrupt=False):
    if interrupt:
        initialize = state_db._initialize_schema

        def interrupt_migration(db):
            def on_statement(sql):
                if "CREATE TABLE IF NOT EXISTS application_state" in sql:
                    os._exit(75)

            db.set_trace_callback(on_statement)
            initialize(db)

        state_db._initialize_schema = interrupt_migration
    with closing(state_db._connect(root / "meta_db")) as db:
        assert db.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        assert db.execute("SELECT destination,checksum FROM asset_ownership").fetchone()[:] == (
            "manual.jpg",
            "previous",
        )
        assert db.execute("SELECT tmdb_id FROM identity_bindings").fetchone()[0] == "10"
        assert db.execute("SELECT source FROM cleanup_history").fetchone()[0] == "manual"
    with closing(Formula1State(root / "formula1_db")) as state:
        assert (
            state.connection.execute("SELECT title FROM show_bindings").fetchone()[0]
            == "Formula 1 (2025)"
        )


def application_job(root):
    import logging
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, patch

    import metafusion

    server = SimpleNamespace(machineIdentifier="fixture", version="1.43", friendlyName="Replay")
    section = SimpleNamespace(
        title="Movies",
        type="movie",
        key="1",
        uuid="movies",
        totalSize=0,
        all=lambda: [],
        _server=server,
    )
    config = metafusion.load_config_file(environ={"RUN_MODE": "kometa"}, create_if_missing=False)
    config["settings"].update(path=str(root / "kometa"), dry_run=False)
    config["cleanup"]["run_cleanup"] = False
    config["_execution"] = {"full_scan": True}
    with (
        patch.object(metafusion, "preflight_connectors", AsyncMock(return_value=server)),
        patch.object(
            metafusion,
            "connect_plex_library",
            return_value=([section], ["Movies"], [{"title": "Movies", "type": "movie"}]),
        ),
    ):
        assert metafusion.run_metafusion_job(config, logging.getLogger("upgrade-rehearsal"))


def rehearse(fixtures):
    with TemporaryDirectory() as folder:
        root = Path(folder)
        for filename, target in (
            ("core-v1.2.0.sql", "meta_db"),
            ("formula1-v1.7.0.sql", "formula1_db"),
        ):
            with closing(sqlite3.connect(root / target)) as db:
                db.executescript((fixtures / filename).read_text())
        (root / "kometa" / "assets").mkdir(parents=True)
        manual = root / "kometa" / "assets" / "manual.jpg"
        manual.write_bytes(b"operator-owned image")

        def run(*args):
            return subprocess.run([sys.executable, __file__, "open", str(root), *args]).returncode

        assert run("interrupt") == 75
        assert run() == 0
        with closing(sqlite3.connect(root / "meta_db")) as db:
            first = list(db.iterdump())
        snapshots = sorted(root.glob("*.bak"))
        assert any(p.name.startswith("formula1_db.pre-v1-") for p in snapshots)
        assert any(p.name.startswith("meta_db.pre-v7-") for p in snapshots)
        assert run() == 0
        with closing(sqlite3.connect(root / "meta_db")) as db:
            assert list(db.iterdump()) == first
        assert (
            sorted(root.glob("*.bak")) == snapshots
            and manual.read_bytes() == b"operator-owned image"
        )
        cache = root / "cache"
        cache.mkdir()
        (root / "meta_db").rename(cache / "meta_db.sqlite3")
        previous_outputs = None
        for _ in range(2):
            subprocess.run(
                [sys.executable, __file__, "job", str(root)],
                check=True,
                env={**os.environ, "CONFIG_DIR": str(root)},
            )
            assert manual.read_bytes() == b"operator-owned image"
            outputs = {
                p: p.read_bytes()
                for p in (root / "kometa").rglob("*")
                if p.is_file() and p.suffix in {".yml", ".jpg", ".png"}
            }
            if previous_outputs is not None:
                assert outputs == previous_outputs
            previous_outputs = outputs
        with closing(sqlite3.connect(cache / "meta_db.sqlite3")) as db:
            assert db.execute("SELECT checksum FROM asset_ownership").fetchone() == ("previous",)
            assert db.execute("SELECT tmdb_id FROM identity_bindings").fetchone() == ("10",)
            assert db.execute("SELECT source FROM cleanup_history").fetchone() == ("manual",)
        print(
            "Upgrade rehearsal passed: interrupted migration, restart, identity, ownership, history and repeat startup."
        )


if __name__ == "__main__":
    if sys.argv[1] == "job":
        application_job(Path(sys.argv[2]))
    elif sys.argv[1] == "open":
        migrate(Path(sys.argv[2]), interrupt="interrupt" in sys.argv[3:])
    else:
        rehearse(Path(sys.argv[1]))
