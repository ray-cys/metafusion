import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_phase26_builder_matrix import _config, _flags, _patch_identity, _show_meta

from helper import extraction_coverage, incremental, managed_poster_repair, state_db
from modules import builder, processing


@pytest.mark.parametrize("mode", ["plex", "kometa"])
def test_recurring_repair_lifecycle(tmp_path, mode):
    database = tmp_path / "state"
    scope = (mode, "plex", "shows")
    key = "21"
    poster = tmp_path / "Season01.jpg"
    output = "season 1 poster"
    target = {key: {output: str(poster)}}
    assert not managed_poster_repair.due_repairs(scope, path=database)
    db = state_db._connect(database)
    db.execute(
        "INSERT INTO media_state(cache_key, server_id,library_uuid,rating_key,payload) VALUES ('key','plex','shows','21','{}')"
    )
    db.execute(
        "INSERT INTO asset_ownership(cache_key, media_type,asset_type,season_number,destination) VALUES ('key','tv','season','1',?)",
        (str(poster),),
    )
    config = {
        "settings": {"mode": mode},
        "_coverage_inventory": {"Shows": [{"rating_key": key, "media_type": "tv"}]},
        "_findings_scopes": {"Shows": {"server_id": "plex", "library_uuid": "shows"}},
        "_coverage_items": {
            ("Shows", key): {"children": {"1": []}, "posters": {output: ["verified", str(poster)]}}
        },
    }

    def sample():
        result = extraction_coverage.collect_coverage(db, config, extraction_coverage.prepare_coverage(db, config))
        db.commit()
        return result["Shows"]

    sample()
    assert managed_poster_repair.due_repairs(scope, path=database) == target
    assert not managed_poster_repair.due_repairs((mode, "plex", "other"), path=database)
    config["_managed_repair_batches"] = {"Shows": target}
    sample()
    assert not managed_poster_repair.due_repairs(scope, path=database)
    poster.write_bytes(b"restored")
    sample()
    assert not managed_poster_repair.read_queue(db, scope)
    assert config["_native_observations"][-1][2:4] == ("verified", True)
    poster.unlink()
    config["_managed_repair_batches"].clear()
    sample()
    assert managed_poster_repair.due_repairs(scope, path=database) == target
    db.execute("DELETE FROM asset_ownership")
    db.commit()
    assert not managed_poster_repair.due_repairs(scope, path=database)
    sample()
    assert not managed_poster_repair.read_queue(db, scope)
    db.close()


def test_queue_is_bounded_and_nonregular_files_protected(tmp_path):
    db = state_db._connect(tmp_path / "db")
    queue = {}
    scope = ("kometa", "s", "l")
    for i in range(10):
        key = str(i)
        db.execute(
            "INSERT INTO media_state(cache_key,server_id,library_uuid,rating_key,payload) VALUES(?,'s','l',?,'{}')",
            (key, key),
        )
        db.execute(
            "INSERT INTO asset_ownership(cache_key,media_type,asset_type,destination) VALUES(?,'movie','poster',?)",
            (key, key),
        )
        queue[key] = {"rating": key, "output": "poster", "path": key, "due": 0}
    db.execute(
        "INSERT INTO application_state VALUES(?,?,CURRENT_TIMESTAMP)",
        (managed_poster_repair.queue_key(scope), json.dumps(queue)),
    )
    db.commit()
    assert len(managed_poster_repair.due_repairs(scope, path=tmp_path / "db")) == 8
    db.close()
    assert managed_poster_repair.file_state(tmp_path) == "deferred"
    path = tmp_path / "empty"
    path.touch()
    assert managed_poster_repair.file_state(path) == "empty"


def test_incremental_repair_uses_only_vacant_current_destinations(tmp_path, monkeypatch):
    config = _config(tmp_path)
    now = incremental.utc_now()
    item = SimpleNamespace(type="show", title="Example Show", ratingKey="20", updatedAt=now)
    meta = _show_meta()
    poster, season = tmp_path / "poster.jpg", tmp_path / "season0.jpg"
    config["_managed_repairs"] = {"20": {"poster": str(poster), "season 0 poster": str(season)}}
    flags = _flags(metadata_basic=True, background=False)
    cache = {
        "tv:plex:20": {
            "rating_key": "20",
            "plex_updated_at": now.isoformat(),
            "config_fingerprint": "ok",
            "poster_last_checked": now.isoformat(),
            "season_last_checked": now.isoformat(),
        }
    }
    (planned,) = incremental.plan_items(
        [item], cache, "ok", config=config, feature_flags=flags, now=now
    )
    assert planned.selection_causes == {"managed_poster_missing"}
    poster.write_bytes(b"manual replacement")

    def resolve(_config, _meta, asset_type, season_number=None):
        return poster if asset_type == "poster" else season

    monkeypatch.setattr(processing, "get_asset_path", resolve)
    monkeypatch.setattr(processing, "get_plex_metadata", AsyncMock(return_value=meta))
    _patch_identity(monkeypatch)
    config["plex"] = {}
    seen = []

    async def select(config, meta, images, *, asset_type, season_number=None, **kwargs):
        seen.append((asset_type, season_number))
        return None

    monkeypatch.setattr(builder, "_select_artwork_with_fallback", select)
    monkeypatch.setattr(processing, "build_tv", builder._build_tv)
    asyncio.run(
        processing.process_item(item, {}, config, feature_flags=flags, work_reasons=planned.reasons)
    )
    assert seen == [("season", 0)]
    assert poster.read_bytes() == b"manual replacement"
