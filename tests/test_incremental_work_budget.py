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


@pytest.mark.parametrize("collect_results,fail_second,fallback", [(True, False, False), (False, False, True), (False, True, False)])
def test_nested_edit_is_isolated_and_committed_even_without_replacement(monkeypatch, tmp_path, collect_results, fail_second, fallback):
    import yaml
    from test_processing import FakeSection, config, feature_flags, metadata_for

    flags = {**feature_flags(), "metadata_basic": True}
    cfg = config(tmp_path, mode="kometa")
    section = FakeSection([1, 2])
    section.type = "show"
    section.title = "Shows"
    path = tmp_path / "metadata/tv_metadata.yml"
    path.parent.mkdir()
    original = {"seasons": {1: {"episodes": {1: {"summary": "Original"}}}}}
    # An actual YAML anchor shares the episode object across both titles on load.
    path.write_text(yaml.safe_dump({"metadata": {f"Movie {i} (2020)": original for i in [1, 2]}}))

    async def meta(item, **kwargs):
        return {**metadata_for(item), "library_type": "tv"}

    async def edit(plex_item, existing_yaml_data, **kwargs):
        entry = existing_yaml_data["metadata"][f"Movie {plex_item} (2020)"]
        episode = entry["seasons"][1]["episodes"][1]
        assert episode["summary"] == "Original"
        if str(plex_item) == "1":
            episode["summary"] = "Edited episode"
        elif fail_second:
            episode["summary"] = "Discard this edit"
            raise RuntimeError("interrupted edit")
        return {"metadata_action": "skipped"}

    monkeypatch.setattr(processing, "get_plex_metadata", meta)
    monkeypatch.setattr(processing, "process_item", edit)
    # Use Plex-like objects for enabled-work selection.
    class Item:
        type = "show"
        def __init__(self, key):
            self.ratingKey = str(key)
        def __str__(self):
            return self.ratingKey
    section._items = [Item(1), Item(2)]
    cfg["_run_selection"] = {}
    async def hydrate(items):
        assert [item.ratingKey for item in items] == ["1", "2"]
        return ([], section._items) if fallback else (section._items, None)

    run = processing.process_library(section, cfg, feature_flags=flags, collect_item_results=collect_results,
                                     hydrate_planned_items=hydrate)
    if fail_second:
        with pytest.raises(processing.LibraryProcessingError, match="items failed"):
            asyncio.run(run)
    else:
        assert len(asyncio.run(run)) == (2 if collect_results else 0)
    assert cfg["_run_selection"]["Shows"]["causes"] == {"full_scan": 2}
    assert cfg["_run_selection"]["Shows"]["operations"] == {"metadata": 2}
    entries = yaml.safe_load(path.read_text())["metadata"]
    assert entries["Movie 1 (2020)"]["seasons"][1]["episodes"][1]["summary"] == "Edited episode"
    assert entries["Movie 2 (2020)"] == original


def test_raw_episode_released_and_extracted_evidence_reused(monkeypatch):
    import gc
    import weakref

    from helper import plex

    class Episode:
        parentIndex = 0
        index = 1
        ratingKey = "101"
        parentThumb = "/library/season-art"
        media = []
        title = "Special"
        guids = []

    refs = []
    def episodes():
        episode = Episode()
        refs.append(weakref.ref(episode))
        return [episode]

    show = SimpleNamespace(type="show", title="Demo", ratingKey="100", guids=[], episodes=episodes)
    monkeypatch.setattr(plex, "_plex_cache", {})
    meta = asyncio.run(plex.get_plex_metadata(show))
    gc.collect()
    assert refs[0]() is None
    assert meta["seasons_episodes"] == {0: [1]} and meta["child_inventory_complete"]
    assert meta["episode_evidence"][0, 1]["title"] == "Special"
    assert asyncio.run(plex.get_plex_metadata(show)) is meta and len(refs) == 1


def test_processing_hands_unchanged_document_to_reconciliation(monkeypatch, tmp_path):
    import yaml
    from test_kometa_reconciliation import setup
    from test_processing import FakeSection, config, feature_flags

    from helper import kometa_reconciliation

    reconciliation_config, path, _entry, records = setup(tmp_path)
    # Both manual and owned entries already have canonical key order.
    shared = {}
    section = FakeSection([])
    asyncio.run(processing.process_library(section, config(tmp_path, mode="kometa"),
                                          feature_flags=feature_flags(), unchanged_documents=shared))
    assert path in shared
    reads = []
    original = yaml.safe_load

    def counted(source):
        reads.append(source)
        return original(source)

    monkeypatch.setattr(yaml, "safe_load", counted)
    reconciliation_config["_readback_documents"] = {}
    for manual_edit in (False, True):
        if manual_edit:
            path.write_text(path.read_text().replace("manual addition retained", "manual addition revised"))
        kometa_reconciliation.reconcile_kometa_metadata(reconciliation_config, records, complete=True,
                                                        unchanged_documents=shared)
        summary = reconciliation_config["_readback_documents"]["movie"]["Owned"]["summary"]
        assert summary == ("manual addition revised" if manual_edit else "manual addition retained")
        assert len(reads) == int(manual_edit)


def test_destination_diagnostics_use_one_snapshot_and_recheck_new_owner(tmp_path):
    import copy

    from helper.diagnostics import write_destination_history_report
    from helper.io import sha256_file
    from helper.state_db import MediaStateStore

    store = MediaStateStore(tmp_path / "meta_db")
    try:
        assets = tmp_path / "assets"
        assets.mkdir()
        old, new = assets / "old.jpg", assets / "new.jpg"
        old.write_bytes(b"original")
        new.write_bytes(b"replacement")
        store["movie:1"] = {"poster_path": str(new), "poster_checksum": sha256_file(new)}
        store.flush()
        queries = []
        store._connection.set_trace_callback(queries.append)
        snapshot = dict(store.items())
        cfg = {"settings": {"path": str(tmp_path)}}
        assert write_destination_history_report(store, snapshot=snapshot, config=cfg) is None
        assert sum("SELECT cache_key, payload FROM media_state" in q for q in queries) == 1
        entry = store["movie:1"]
        entry["destination_history"] = [{"asset_type": "poster", "previous_destination": str(old),
                                         "new_destination": str(new), "previous_checksum": sha256_file(old)}]
        store["movie:1"] = entry
        snapshot = dict(store.items())
        original = copy.deepcopy(snapshot)
        store["movie:2"] = {"poster_path": str(old)}
        store["movie:1"] = {**entry, "title": "New title"}
        write_destination_history_report(store, snapshot=snapshot, config=cfg, base_dir=tmp_path)
        assert old.read_bytes() == b"original" and snapshot == original
        assert store["movie:1"]["title"] == "New title"
        assert "still claimed" in store["movie:1"]["destination_history"][0]["reconciliation_reason"]
    finally:
        store.close()


@pytest.mark.parametrize("cached_time", ["2026-12-01T03:19:49", "2026-12-01T03:19:49Z", "2026-12-01T11:19:49+08:00"])
def test_same_plex_timestamp_never_forces_metadata_or_artwork(cached_time):
    item = SimpleNamespace(ratingKey="1", type="movie", updatedAt=datetime(2026, 12, 1, 3, 19, 49, tzinfo=timezone.utc).replace(tzinfo=None))
    now = datetime(2026, 12, 1, 20, tzinfo=timezone.utc)
    cached = {"rating_key": "1", "plex_updated_at": cached_time, "config_fingerprint": "stable",
              "poster_last_checked": now.isoformat()}
    def plan():
        return incremental.plan_items([item], {}, "stable", now=now, config={"image_upgrades": {"default_days": 30}},
                                      feature_flags={"metadata_basic": True, "poster": True},
                                      cache_by_rating_key={"1": cached})
    assert not plan()
    item.updatedAt = item.updatedAt.replace(second=50)
    assert plan()[0].selection_causes == {"plex_updated_at_changed"}


def test_due_episode_gap_selects_metadata_without_artwork():
    now = datetime(2026, 12, 2, 13, 0, tzinfo=timezone.utc)
    item = SimpleNamespace(ratingKey="1", type="show", updatedAt=now)
    cached = {"plex_updated_at": now.isoformat(), "config_fingerprint": "stable",
              "poster_last_checked": now.isoformat(), "season_last_checked": now.isoformat()}
    [work] = incremental.plan_items(
        [item], {}, "stable", now=now, config={"_episode_gap_due": {"1"}},
        feature_flags={"metadata_basic": True}, cache_by_rating_key={"1": cached},
    )
    assert work.reasons == {"metadata"}
    assert work.selection_causes == {"episode_gap_retry_due"}
