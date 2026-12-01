"""Offline replays for the number of lookups, provider requests and poster evaluations."""

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_phase26_builder_matrix import _config, _flags, _patch_identity, _show_meta
from test_standalone_readback import Session

from helper import application_followup as follow
from helper import incremental
from modules import builder, processing


def test_unchanged_library_reuses_one_snapshot():
    item = SimpleNamespace(ratingKey="20", type="show", updatedAt="a")
    flags = {"metadata_basic": True, "season": True}
    clock = datetime(2026, 12, 1, tzinfo=timezone.utc)
    config = {"image_upgrades": {"default_days": 30}}
    state = {
        "rating_key": "20",
        "plex_updated_at": "a",
        "config_fingerprint": "f",
        "season_last_checked": clock.isoformat(),
    }
    reads = []

    class Store:
        def entries_for_scope(self, server, library, rating_keys):
            reads.append((server, library, rating_keys))
            return {"tv:20": state}

    store = Store()
    options = {"now": clock, "server_id": "server", "library_uuid": "tv", "feature_flags": flags}

    def replay(**kwargs):
        plan = incremental.plan_items([item], store, "f", config=config, **options, **kwargs)
        return (
            plan,
            *(
                fn([item], store, plan, config, **options, **kwargs)
                for fn in (
                    incremental.artwork_schedule_summary,
                    incremental.metadata_schedule_summary,
                )
            ),
        )

    baseline = replay()
    assert not baseline[0] and len(reads) == 3
    reads.clear()
    snapshot = incremental.scoped_cache_by_rating_key(
        store, [item], server_id="server", library_uuid="tv"
    )
    assert replay(cache_by_rating_key=snapshot) == baseline
    assert reads == [("server", "tv", ["20"])]
    state["season_gap_air_dates"] = {"10": "2026-12-01"}
    state["season_last_checked"] = "2026-11-30"
    plan = replay(cache_by_rating_key=snapshot)[0]
    assert plan[0].premiere_seasons == {10}
    counts = incremental.artwork_schedule_summary(
        [item],
        store,
        plan,
        config,
        **options,
        live_seasons={"20": [8, 9, 10]},
        cache_by_rating_key=snapshot,
    )["season_poster"]
    assert (counts["forced"], counts["not_due"]) == (1, 2)
    state["season_last_checked"] = "2026-01-01"
    broader = replay(cache_by_rating_key=snapshot)[0][0]
    assert "season_refresh_due" in broader.selection_causes and not broader.premiere_seasons


@pytest.mark.parametrize("complete,expected", [(True, [10]), (False, [8, 9, 10])])
def test_one_premiere_limits_only_verified_artwork_inventory(
    monkeypatch, tmp_path, complete, expected
):
    _patch_identity(monkeypatch)
    config = _config(tmp_path)
    meta = _show_meta(
        plex_seasons=[8, 9, 10],
        seasons_episodes={8: [1], 9: [1], 10: [1]},
        child_inventory_complete=complete,
    )
    flags = _flags(season=True, poster=False, background=False)
    state = {
        builder.cache_key_for_meta(meta): {
            "season_last_checked": "2025-01-01",
            "season_gap_air_dates": {"10": "2025-01-02", "11": "2099-01-01"},
        }
    }
    fetches, evaluations, writes = [], [], []

    async def fetch(config, endpoint, **kwargs):
        fetches.append(int(endpoint.rsplit("/", 1)[1]))
        return {"air_date": "2099-01-02", "images": {}}

    async def select(*args, **kwargs):
        evaluations.append(kwargs["season_number"])
        return None

    async def write(*args, **kwargs):
        writes.append(kwargs)

    monkeypatch.setattr(processing, "get_plex_metadata", AsyncMock(return_value=meta))
    monkeypatch.setattr(builder, "tmdb_api_request", fetch)
    monkeypatch.setattr(builder, "_select_artwork_with_fallback", select)
    monkeypatch.setattr(builder, "load_cache", lambda: state)
    monkeypatch.setattr(processing, "load_cache", lambda: state)
    monkeypatch.setattr(processing, "meta_cache_async", write)
    monkeypatch.setattr(builder, "meta_cache_async", write)
    result = asyncio.run(
        processing.process_item(
            SimpleNamespace(type="show", ratingKey="20"),
            {},
            config,
            feature_flags=flags,
            premiere_seasons={10},
            work_reasons={"season"},
            existing_assets=set(),
        )
    )
    assert sorted(fetches) == sorted(evaluations) == expected
    assert sorted(result["season_poster_actions"]) == expected
    if complete:
        assert {"10": "2099-01-02", "11": "2099-01-01"} in [
            w.get("season_gap_air_dates") for w in writes
        ]
    assert not any(w.get("season_checked") for w in writes)


def test_episode_readback_reuses_parents_until_next_pass():
    prefix = "/library/metadata/"
    session = Session(
        {
            prefix + "1/children": b'<M><D index="1" ratingKey="2"/></M>',
            prefix
            + "2/children": b'<M><E index="1" ratingKey="3"/><E index="2" ratingKey="4"/></M>',
            prefix + "3": b'<M><E title="One"/></M>',
            prefix + "4": b'<M><E title="Two"/></M>',
        }
    )
    config = {"plex": {"url": "http://plex", "token": "private"}, "_readback_parent_cache": {}}
    for index, title in [(1, "One"), (2, "Two")]:
        node = asyncio.run(follow.plex_node(config, session, "1", f"episode:1:{index}"))
        assert node.get("title") == title
    assert len(session.calls) == 4 and len(set(session.calls)) == 4
    config["_readback_parent_cache"] = {}
    session.routes.pop(prefix + "2/children")
    with pytest.raises(KeyError):
        asyncio.run(follow.plex_node(config, session, "1", "episode:1:2"))
    assert "2" not in config["_readback_parent_cache"]


def test_yaml_opening_read_and_concurrent_edit(monkeypatch, tmp_path):
    from pathlib import Path

    from modules.kometa import write_kometa_metadata

    path = tmp_path / "movie_metadata.yml"
    path.write_text("metadata: {}\n")
    reads = []
    read_bytes = Path.read_bytes

    def read(p):
        reads.append(p)
        return read_bytes(p)

    monkeypatch.setattr(Path, "read_bytes", read)
    document, snapshot = processing._read_existing_metadata(path, True)
    assert reads == [path]
    edited = "metadata: {} # user edit\n"
    path.write_text(edited)
    with pytest.raises(RuntimeError, match="changed while"):
        write_kometa_metadata(path, document, expected_snapshot=snapshot)
    assert path.read_text() == edited
