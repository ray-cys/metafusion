import asyncio
import sqlite3
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

from helper import state_db, tmdb_changes
from helper import tmdb_gap_rechecks as gaps
from helper.findings import publish_findings
from helper.incremental import plan_items, premiere_due_seasons


def test_checkpoint_independent_of_run_clock(tmp_path):
    now = datetime.now(timezone.utc) + timedelta(days=2)
    for checkpoint in (
        None,
        {},
        {"completed_at": ""},
        {"completed_at": (now + timedelta(days=1)).isoformat()},
    ):
        if checkpoint is not None:
            state_db.save_application_record(
                tmdb_changes.CHANGE_STATE_KEY, checkpoint, path=tmp_path / "db"
            )
        plan = tmdb_changes.prepare_tmdb_change_plan(
            {}, {("s", "u"): False}, now=now, path=tmp_path / "db"
        )
        assert plan["status"] == "baseline_required" and plan["force_full_scan"]


def test_change_shapes_and_fallback():
    for response in (
        None,
        {"total_pages": 2},
        {"changes": [0]},
        {"changes": [{"key": "season"}]},
        {"changes": [{"key": "images"}]},
        {"changes": [{"key": "images", "items": [None]}]},
    ):
        assert not gaps.change_work(response)
    assert gaps.change_work(
        {
            "changes": [
                {"key": "overview"},
                {
                    "key": "images",
                    "items": [{"value": {"poster": {}}}, {"value": {"backdrop": {}}}],
                },
            ]
        }
    ) == {"metadata", "poster", "background"}


def test_optional_details_use_scoped_open_findings_and_budget(tmp_path, monkeypatch):
    monkeypatch.setattr(state_db, "STATE_DATABASE", tmp_path / "db")
    assert gaps.open_gap_items({}) == set()
    cfg = {"_findings_scopes": {"Movies": {"server_id": "s", "library_uuid": "u"}}}
    rows = [{"rating_key": str(i), "tmdb_id": str(10 + i), "media_type": "movie"} for i in range(8)]
    cfg["_artwork_gaps"] = [
        {**r, "category": "artwork_missing", "library": "Movies", "asset_type": "poster"}
        for r in rows
    ]
    publish_findings(cfg, True, path=tmp_path / "db", base_dir=tmp_path)
    event = {"key": "overview", "items": [{"time": "2026-11-29T02:00:00Z"}, {}, {"time": "invalid"}]}
    request = AsyncMock(side_effect=[{"changes": [event]}] * 3 + [TimeoutError()])
    window = {"evidence": {}}
    monkeypatch.setattr(gaps, "tmdb_api_request", request)

    def run():
        return asyncio.run(
            gaps.refine_gap_work(
                cfg,
                {"start_date": "2026-11-28", "end_date": "2026-11-29", "refresh_window": window},
                {"Movies": rows},
                {"Movies": {r["rating_key"] for r in rows}},
                None,
            )
        )

    result = run()
    assert request.await_count == 4 and list(result["Movies"].values()) == [["metadata"]] * 3
    assert len(window["evidence"]) == 3
    assert set(window["evidence"].values()) == {datetime(2026, 11, 29, 2, tzinfo=timezone.utc).timestamp()}
    cfg["_findings_scopes"]["Movies"]["server_id"] = "other"
    assert run() == {} and request.await_count == 4

    def unavailable(_config):
        raise sqlite3.OperationalError()

    monkeypatch.setattr(gaps, "open_gap_items", unavailable)
    assert run() == {}


def test_item_routing_keeps_other_due_work_and_plex_changes():
    now = datetime(2026, 12, 1, tzinfo=timezone.utc)
    cfg = {"_tmdb_gap_work": {"1": ["metadata"]}, "image_upgrades": {"default_days": 30}}
    item = SimpleNamespace(type="movie", ratingKey="1", updatedAt="a")
    cached = {
        "rating_key": "1",
        "config_fingerprint": "f",
        "plex_updated_at": "a",
        "poster_last_checked": now.isoformat(),
        "background_last_checked": now.isoformat(),
    }

    def reasons():
        return plan_items(
            [item],
            {"x": cached},
            "f",
            config=cfg,
            now=now,
            change_rating_keys=["1"],
            feature_flags={"metadata_basic": True, "poster": True, "background": True},
        )[0].reasons

    assert reasons() == {"metadata"}
    cached.pop("poster_last_checked")
    assert reasons() == {"metadata", "poster"}
    item.updatedAt = "b"
    assert reasons() == {"metadata", "poster", "background"}


def test_moved_premiere_only_triggers_once():
    now = datetime(2026, 12, 1, tzinfo=timezone.utc)
    item = SimpleNamespace(type="show", ratingKey="1", updatedAt="a")
    cached = {
        "rating_key": "1",
        "config_fingerprint": "f",
        "plex_updated_at": "a",
        "season_last_checked": "2026-11-30T08:00:00+00:00",
        "season_gap_air_dates": {"2": "2026-12-03"},
    }

    def plan():
        return plan_items(
            [item],
            {"x": cached},
            "f",
            config={"image_upgrades": {"default_days": 30}},
            feature_flags={"season": True},
            now=now,
        )

    assert not plan()
    cached["season_gap_air_dates"]["2"] = "2026-12-01"
    assert plan()[0].reasons == {"season"}
    assert "season_premiere_due" in plan()[0].selection_causes
    cached["season_last_checked"] = now.isoformat()
    assert not plan()
    cached["season_last_checked"] = "unknown"
    assert not premiere_due_seasons(cached, now)
