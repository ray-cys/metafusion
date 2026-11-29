import asyncio
import json
import logging
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from extensions.formula1 import facts
from extensions.formula1.championship_cleanup import subset_hold
from extensions.formula1.state import Formula1State
from helper import application_followup as followup
from helper import provider_shape
from helper.inventory_guard import suspicious_loss
from helper.migration_snapshot import migration_snapshot


def test_small_and_mixed_inventory(tmp_path):
    assert suspicious_loss(6, 6) and suspicious_loss(6, 3)
    assert not suspicious_loss(6, 1) and not suspicious_loss(0, 0)
    with closing(Formula1State(tmp_path / "extension")) as state:
        rows = [(year, "sports", str(year), "dir") for year in range(2020, 2026)]
        state.connection.executemany(
            "INSERT INTO championship_outputs(year,scope,rating_key,metadata_dir) VALUES(?,?,?,?)",
            rows,
        )
        events = []

        def run(years, execution):
            return subset_hold(
                state, "sports", years, {"other sport"}, execution, events, writable=True
            )

        assert run([], {}) == (True, False)
        token = events[-1][-1]["token"]
        assert run([], {"full_scan": True, "accept_inventory_drop": token}) == (False, True)
        assert run([], {}) == (False, False)
        assert run(range(2020, 2026), {}) == (False, False)
        assert run([], {}) == (True, False)


def test_snapshots_are_verified_and_bound_to_version(tmp_path):
    db_path = tmp_path / "core"
    with closing(sqlite3.connect(db_path)) as db:
        with pytest.raises(sqlite3.DatabaseError, match="validation"):
            migration_snapshot(db, db_path, 7, "PRAGMA user_version")
    assert not list(tmp_path.glob("*.bak"))
    f1_path = tmp_path / "f1"
    with closing(sqlite3.connect(f1_path)) as db:
        db.executescript(Path("tests/fixtures/upgrade/formula1-v1.7.0.sql").read_text())
    with closing(Formula1State(f1_path)) as state:
        assert state.connection.execute("SELECT version FROM schema_info").fetchone()[0] == 2
    assert len(list(tmp_path.glob("*.bak"))) == 1


def test_provider_signals_require_independent_fresh_evidence():
    config = {"_provider_shapes": {}, "_native_observations": []}
    old = {"id": 1, "episodes": [1]}
    for key in (1, 1, 2, 3):
        data, cache = provider_shape.protect_tmdb(config, f"tv/{key}/season/1", {"id": 1}, old)
        assert not cache and data["episodes"] == [1]
    provider_shape.publish_shapes(config)
    assert len(config["_native_observations"]) == 1 and not config["_native_observations"][0][3]
    sparse = {"id": 12, "episodes": [1, 2, 3, 4]}
    recovered, cache = provider_shape.protect_tmdb(
        config, "tv/12/season/1", {"id": 12, "episodes": [1]}, sparse
    )
    assert recovered == sparse and not cache
    config["_provider_shapes"] = {}
    for key in (1, 2, 3):
        assert provider_shape.protect_tmdb(config, f"tv/{key}/season/1", old, None)[1]
    provider_shape.publish_shapes(config)
    assert config["_native_observations"][-1][3]
    assert provider_shape.protect_tmdb(config, "search/movie", {}, {}) == ({}, True)
    assert provider_shape.protect_tmdb(config, "movie/1", {"overview": ""}, {})[0]["overview"] == ""


def test_f1_preserves_verified_fields(monkeypatch):
    old = facts.CircuitFacts(5, 60, 300, circuit_history="established history")
    config = {
        "providers": {"formula1_url": "https://example.invalid", "retries": 0},
        "_provider_shapes": {},
    }
    state = SimpleNamespace(
        cache_get=lambda *a, **kw: facts.asdict(old) if kw.get("allow_expired") else None
    )
    monkeypatch.setattr(facts, "_get", AsyncMock(return_value="new page"))
    monkeypatch.setattr(facts, "_identity_matches", lambda *args: True)
    race = SimpleNamespace(year=2026)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(facts, "parse_official_facts", lambda doc: facts.CircuitFacts(5, 61, 305))
        result, source = asyncio.run(facts._load_official_facts(None, state, config, race, "test"))
        assert result.lap_count == 61 and result.circuit_history == old.circuit_history
        assert source == "stale-cache"
    assert asyncio.run(facts._load_official_facts(None, state, config, race, "test"))[0] == old


def test_receipt_gates_changed_output_readback(tmp_path, monkeypatch):
    records = {}
    monkeypatch.setattr(followup, "load_application_record", records.get)
    monkeypatch.setattr(followup, "save_application_record", records.__setitem__)
    root = tmp_path / ".metafusion"
    root.mkdir()
    (root / "kometa-coordinator.json").touch()
    receipt = root / "kometa-success.json"
    server = SimpleNamespace(machineIdentifier="server", fetchItem=lambda key: key)
    section = SimpleNamespace(title="Movies", uuid="movies", _server=server)
    cfg = {
        "settings": {"path": str(tmp_path)},
        "_execution": {"targeted": True},
        "_metadata_provenance_records": [
            {"library": "elsewhere"},
            {"library": "Movies", "rating_key": "1", "action": "updated"},
        ],
        "_artwork_evaluations": [
            {"library": "Movies", "rating_key": "1", "action": "upgraded", "destination": "/poster"}
        ],
    }
    inventories = {"Movies": [{"rating_key": "1"}, {"rating_key": "2"}]}

    async def verify(sections, config, keys, session):
        for lightweight in (True, False, False):
            items = await followup.verification_inventory(
                section, config, None, records_only=lightweight
            )
            assert items == (inventories["Movies"] if lightweight else [1])
        return (
            [{"plex_rating_key": "1", "status": "applied"}],
            [{"plex_rating_key": "1", "destination": "/poster", "status": artwork_status}],
        )

    def run():
        asyncio.run(
            followup.verify_changed(
                cfg,
                [SimpleNamespace(title="other"), section],
                inventories,
                None,
                verify,
                logging.getLogger(),
            )
        )

    artwork_status = "not_selected"
    run()
    cfg.update(_execution={}, _metadata_provenance_records=[], _artwork_evaluations=[])
    run()
    assert "_native_observations" not in cfg
    receipt.write_text(json.dumps({"started_ns": time.time_ns()}))
    run()
    assert not cfg["_native_observations"][-1][3]
    artwork_status = "selected"
    receipt.write_text(json.dumps({"started_ns": time.time_ns()}))
    run()
    assert cfg["_native_observations"][-1][3] and not next(iter(records.values()))
    receipt.write_text("broken")
    run()
