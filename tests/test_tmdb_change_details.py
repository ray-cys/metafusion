import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

from helper import state_db, tmdb_changes
from helper import tmdb_change_details as details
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
        {"changes": []},
        {"changes": [0]},
        {"changes": [{"key": "season", "items": [{"action": "updated"}]}]},
        {"changes": [{"key": [1], "items": [{"action": "updated"}]}]},
        {"changes": [{"key": "images"}]},
        {"changes": [{"key": "images", "items": [None]}]},
        {"changes": [{"key": "images", "items": [{"value": {"unknown": {}}}]}]},
        {"changes": [{"key": "overview", "items": [{}]}]},
    ):
        assert not details.change_work(response)
    assert details.change_work(
        {
            "changes": [
                {"key": "overview", "items": [{"action": "updated"}]},
                {
                    "key": "images",
                    "items": [{"value": {"poster": {}}}, {"value": {"backdrop": {}}}],
                },
            ]
        }
    ) == {"metadata", "poster", "background"}


def test_detail_budget_deduplicates_editions_and_prioritizes_shows(monkeypatch):
    rows = [{"rating_key": str(i), "tmdb_id": str(100 + i), "media_type": "movie"} for i in range(20)]
    rows.append({**rows[0], "rating_key": "alt"})
    shows = [{"rating_key": str(i), "tmdb_id": str(200 + i), "media_type": "tv"} for i in range(20)]
    event = {"key": "overview", "items": [{"time": "2026-11-29T02:00:00Z"}, {"action": "updated"}, {"time": "invalid"}]}
    window = {"evidence": {}}
    request = AsyncMock(side_effect=[{"changes": [event]}] * 11 + [TimeoutError()])
    monkeypatch.setattr(details, "tmdb_api_request", request)
    scope = {"Movies": {*[r["rating_key"] for r in rows]}, "TV": {*[r["rating_key"] for r in shows]}}
    plan = {"start_date": "2026-11-28", "end_date": "2026-11-29", "refresh_window": window}
    work, attempts = asyncio.run(details.classify_change_work({}, plan, {"Movies": rows, "TV": shows}, scope, None))
    assert attempts == request.await_count == 12
    endpoints = [call.args[1] for call in request.await_args_list]
    assert len(set(endpoints)) == 12
    assert sum(endpoint.startswith("tv/") for endpoint in endpoints) == 8
    assert len(window["evidence"]) == 11
    assert set(window["evidence"].values()) == {datetime(2026, 11, 29, 2, tzinfo=timezone.utc).timestamp()}
    assert all(lanes == ["metadata"] for library in work.values() for lanes in library.values())
    assert (("0" in work["Movies"]) == ("alt" in work["Movies"]))
    assert asyncio.run(details.classify_change_work({}, plan, {}, {}, None)) == ({}, 0)
    request.reset_mock(side_effect=True)
    request.return_value = {"changes": [event]}
    editions = [rows[0], rows[-1]]
    assert asyncio.run(details.classify_change_work({}, plan, {"Movies": editions}, {"Movies": {"0", "alt"}}, None)) == (
        {"Movies": {"0": ["metadata"], "alt": ["metadata"]}}, 1,
    )
    request.return_value = {"changes": [{"key": "overview"}]}
    assert asyncio.run(details.classify_change_work({}, plan, {"Movies": editions}, {"Movies": {"0", "alt"}}, None)) == ({}, 1)



def test_item_routing_keeps_other_due_work_and_plex_changes():
    now = datetime(2026, 12, 1, tzinfo=timezone.utc)
    cfg = {"_tmdb_change_work": {"1": ["metadata"]}, "image_upgrades": {"default_days": 30}}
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
    cfg["_managed_repairs"] = {"1": {"poster": "missing"}}
    assert reasons() == {"metadata", "poster", "repair_only_poster"}
    cfg.pop("_managed_repairs")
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
    combined = plan_items(
        [item], {"x": cached}, "f", change_rating_keys=["1"],
        config={"image_upgrades": {"default_days": 30}, "_tmdb_change_work": {"1": ["metadata"]}},
        feature_flags={"metadata_basic": True, "season": True}, now=now,
    )[0]
    assert combined.reasons == {"metadata", "season"} and combined.premiere_seasons == {2}
    cached["season_last_checked"] = now.isoformat()
    assert not plan()
    cached["season_last_checked"] = "unknown"
    assert not premiere_due_seasons(cached, now)


def test_episode_wake_events_require_specific_tmdb_ids_and_dated_changes():
    from datetime import datetime, timezone

    valid = {"action": "updated", "time": "2026-12-02T10:00:00Z"}
    payload = {"changes": [
        {"key": "name", "items": [valid | {"value": "A new show name"}]},
        {"key": "season", "items": [
            valid | {"value": {"season_id": 501}},
            valid | {"value": {"season_id": 502, "episode_id": 901}},
            valid | {"value": {"season_id": 503, "episode_id": []}},
            valid | {"value": {"season_number": 4}},
            valid | {"value": None},
            valid | {"value": {"season_id": 504}, "time": "malformed"},
            valid | {"value": {"season_id": 505}, "action": "deleted"},
        ]},
        {"key": "episode", "items": [valid | {"value": {"episode_id": "902"}}]},
        {"key": "episode", "items": None},
    ]}
    stamp = datetime(2026, 12, 2, 10, tzinfo=timezone.utc).timestamp()
    assert details.episode_gap_changes("tv/22", payload) == {
        ("22", "501", None): stamp,
        ("22", "502", "901"): stamp,
        ("22", None, "902"): stamp,
    }
    assert details.episode_gap_changes("movie/22", payload) == {}
    assert details.episode_gap_changes("tv/22", None) == {}


def test_show_change_aggregation_keeps_specific_wake_evidence_and_broad_processing(monkeypatch):
    season = {"key": "season", "items": [
        {"action": "updated", "time": "2026-12-02T10:00:00Z", "value": {"season_id": 501}},
    ]}
    monkeypatch.setattr(details, "tmdb_api_request", AsyncMock(return_value={"changes": [season]}))
    plan = {"start_date": "2026-12-02", "end_date": "2026-12-02"}
    shows = [{"rating_key": "1", "media_type": "tv", "tmdb_id": "22"}]
    assert asyncio.run(details.classify_change_work({}, plan, {"Shows": shows}, {"Shows": {"1"}}, None)) == ({}, 1)
    assert ("22", "501", None) in plan["episode_gap_changes"]


def test_complete_dated_proof_prioritizes_gaps_and_large_shows(monkeypatch):
    rows = [
        {"rating_key": str(i), "tmdb_id": str(200 + i), "media_type": "tv", "planning": {"childCount": i}}
        for i in range(20)
    ]
    retry = SimpleNamespace(episodes=SimpleNamespace(rows={"gap": {"source": ["200", "1", "2"]}}))
    plan = {"start_date": "2026-12-02", "end_date": "2026-12-03", "refresh_window": {"evidence": {}}}

    async def answer(config, route, **kw):
        items = [{"time": "2026-12-02T23:20:00Z", "action": "updated"}]
        if route == "tv/218/changes":
            items.append({"time": "2026-12-01T23:20:00Z"})
        return {"changes": [{"key": "overview", "items": items}]}

    request = AsyncMock(side_effect=answer)
    monkeypatch.setattr(details, "tmdb_api_request", request)
    work, count = asyncio.run(details.classify_change_work(
        {"_provider_retry_state": retry}, plan, {"TV": rows}, {"TV": {r["rating_key"] for r in rows}}, None
    ))
    assert count == 12
    assert request.await_args_list[0].args[1] == "tv/219/changes"
    assert "0" in work["TV"] and "1" not in work["TV"]
    assert "tv/219" in plan["refresh_window"]["verified"]
    assert "tv/218" not in plan["refresh_window"]["verified"]

    from helper.tmdb import _change_refresh_requested
    config = {"_tmdb_refresh_ids": {"tv": {"219", "218"}}, "_tmdb_top_level_change_ids": {"219"}}
    assert _change_refresh_requested(config, "tv/219")
    assert not _change_refresh_requested(config, "tv/219/season/2")
    assert _change_refresh_requested(config, "tv/218/season/2")


def test_verified_child_change_keeps_season_ids_separate_from_top_level_proof(monkeypatch):
    from helper.tmdb import _change_refresh_requested

    event = {
        "time": "2026-12-03T02:00:00Z", "action": "updated", "value": {"season_id": 55, "episode_id": 70},
    }

    def response(groups, **kw):
        return {"changes": groups, **kw}

    group = {"key": "episode", "items": [event]}
    invalid = [
        None, {}, {"changes": [None]}, response([group], total_pages=2),
        response([{"key": "episode", "items": []}]),
        response([{"key": "episode", "items": [None]}]),
        response([{"key": "season", "items": [{**event, "action": "deleted"}]}]),
        response([{"key": "episode", "items": [{**event, "value": {"episode_id": 70}}]}]),
        response([{"key": "episode", "items": [{**event, "value": {"season_id": 55}}]}]),
        response([group, {"key": "unknown", "items": [event]}]),
    ]
    assert all(not details._scoped_season_ids("tv/22", entry) for entry in invalid)
    assert not details._scoped_season_ids("movie/22", response([group]))
    assert details._scoped_season_ids("tv/22", response([group])) == {"55": None}

    rows = [{"rating_key": "1", "tmdb_id": "22", "media_type": "tv"}]
    request = AsyncMock(return_value=response([group]))
    monkeypatch.setattr(details, "tmdb_api_request", request)
    plan = {"start_date": "2026-12-03", "end_date": "2026-12-03", "refresh_window": {"evidence": {}}}
    asyncio.run(details.classify_change_work({}, plan, {"TV": rows}, {"TV": {"1"}}, None))
    window = plan["refresh_window"]
    assert window["season_ids"] == {"22": {"55": None}}
    assert window["verified"] == {"tv/22"}
    catalogue = {1: {"id": 44}, 2: {"id": 55}}
    assert details.verified_season_numbers({"55": None}, catalogue) == {2}
    assert details.verified_season_numbers({"55": None}, {**catalogue, 3: {"id": 55}}) is None
    assert details.verified_season_numbers({"55": None}, {**catalogue, 3: {}}) is None
    assert details.verified_season_numbers({"56": None}, catalogue) is None
    assert details.verified_season_numbers({}, catalogue) is None
    config = {"_tmdb_refresh_ids": {"tv": {"22", "23"}}, "_tmdb_season_refresh": ("22", {"2"})}
    assert _change_refresh_requested(config, "tv/22")
    assert _change_refresh_requested(config, "tv/22/season/2/episode/1")
    assert not _change_refresh_requested(config, "tv/22/season/1")
    assert _change_refresh_requested(config, "tv/23/season/1")


def test_displaced_episode_requires_unique_ids_and_distinct_live_binding():
    from helper.episode_identity import displaced_episode_by_guid

    target = (1, 2)
    source = (2, 3)
    episode = {"id": 40}
    evidence = {target: {"tmdb_id": "40"}}
    inventory = {1: [2], 2: []}
    catalogue = {2: ({3: episode}, {})}

    def lookup(plex=inventory, local=evidence, remote=catalogue):
        return displaced_episode_by_guid(target, plex, local, remote)

    assert lookup() == (source, episode)
    assert not lookup(plex={1: [2, 2]})
    assert not lookup(local={})
    assert not lookup(local={**evidence, (2, 2): {"tmdb_id": "40"}})
    assert not lookup(remote={2: ({3: episode}, {8: ["40"]})})
    assert not lookup(remote={2: ({3: episode}, {}), 3: ({1: episode}, {})})
    assert not lookup(remote={1: ({2: episode}, {})})
    assert not lookup(plex={**inventory, 2: [3]})
    assert lookup(plex={**inventory, 2: [3]}, local={**evidence, source: {"tmdb_id": "41"}}) == (source, episode)


def test_real_mixed_season_and_show_events_require_matching_number_hints():
    groups = [
        {"key": "season", "items": [{"action": "updated", "time": "2026-12-03T02:00:00Z",
                                      "value": {"season_id": 55, "season_number": 2}}]},
        {"key": "alternative_titles", "items": [{"action": "added", "time": "2026-12-04T02:00:00Z",
                                                 "value": {"title": "Alternative"}}]},
        {"key": "images", "items": [{"action": "added", "time": "2026-12-04T03:00:00Z",
                                     "value": {"poster": {"file_path": "/poster.jpg"}}}]},
    ]
    ids = details._scoped_season_ids("tv/22", {"changes": groups})
    assert ids == {"55": 2}
    assert details.verified_season_numbers(ids, {2: {"id": 55}}) == {2}
    assert details.verified_season_numbers(ids, {3: {"id": 55}}) is None
    group = {"key": "season", "items": [{"action": "updated", "value": {"season_id": 55, "season_number": 3}}]}
    assert details._scoped_season_ids("tv/22", {"changes": [*groups, group]}) == {}
    group["items"][0]["value"]["season_number"] = True
    assert details._scoped_season_ids("tv/22", {"changes": [group]}) == {}


def test_unclassified_probe_rotation_survives_checkpoint(tmp_path, monkeypatch):
    now = datetime.now(timezone.utc)
    path = tmp_path / "state.db"
    state_db.save_application_record(tmdb_changes.CHANGE_STATE_KEY, {"completed_at": now.isoformat()}, path=path)
    rows = [{"rating_key": str(i), "tmdb_id": str(100 + i), "media_type": "movie"} for i in range(30)]
    inventory = {"Movies": rows}
    selected = {"Movies": {row["rating_key"] for row in rows}}
    request = AsyncMock(return_value={"changes": []})
    monkeypatch.setattr(details, "tmdb_api_request", request)

    def run(when):
        plan = tmdb_changes.prepare_tmdb_change_plan({}, {("s", "u"): False}, now=when, path=path)
        assert asyncio.run(details.classify_change_work({}, plan, inventory, selected, None)) == ({}, 12)
        tmdb_changes.commit_tmdb_change_checkpoint(plan, {}, path=path)
        routes = {call.args[1] for call in request.await_args_list}
        request.reset_mock()
        return routes

    first = run(now)
    second = run(now)
    assert first.isdisjoint(second)
    tomorrow = tmdb_changes.prepare_tmdb_change_plan(
        {}, {("s", "u"): False}, now=now + timedelta(days=1), path=path,
    )
    assert not tomorrow["unclassified_probes"]


def test_detail_probe_diagnostics_leave_fallback_unchanged(monkeypatch):
    base = {"action": "updated", "time": "2026-12-08T01:00:00Z"}
    answers = [
        {"changes": []},
        {"changes": [{"key": "unknown_field", "items": [base]}]},
        {"changes": [{"key": "overview"}]},
        {"changes": [{"key": "overview", "items": [base]}]},
        {"changes": [{"key": "season", "items": [{**base, "value": {"season_id": 5}}]}]},
        TimeoutError(), RuntimeError("provider failed"),
    ]
    request = AsyncMock(side_effect=answers)
    monkeypatch.setattr(details, "tmdb_api_request", request)
    inventory = {"TV": [{"media_type": "tv", "tmdb_id": str(i), "rating_key": str(i)} for i in range(1, 8)]}
    plan = {"start_date": "2026-12-08", "end_date": "2026-12-08", "refresh_window": {"evidence": {}}}
    work, count = asyncio.run(details.classify_change_work(
        {}, plan, inventory, {"TV": {str(i) for i in range(1, 8)}}, None,
    ))
    assert count == 7 and len(work["TV"]) == 1
    assert details._probe_outcome({"changes": [None]}, set(), {}) == "incomplete"
    assert plan["probe_outcomes"] == dict.fromkeys(
        ("empty", "unsupported", "incomplete", "classified", "season_scoped", "timeout", "request_error"), 1,
    )


def test_rollover_probes_add_bounded_work_only_when_primary_pass_proves_changes(monkeypatch):
    inventory = {"TV": [{"media_type": "tv", "tmdb_id": str(i), "rating_key": str(i),
                         "planning": {"seasonCount": "10"} if i % 2 else {"seasonCount": True, "leafCount": "60"}}
                        for i in range(1, 32)]}
    keys = {"TV": {row["rating_key"] for row in inventory["TV"]}}
    valid = {"changes": [{"key": "overview", "items": [{"time": "2026-12-08T01:00:00Z"}]}]}
    for answer, checkpoint, expected in (
        (valid, "2026-12-08T23:00:00Z", 24),
        ({"changes": []}, "2026-12-08T23:00:00Z", 12),
        (valid, "2026-12-09T01:00:00Z", 12),
    ):
        request = AsyncMock(return_value=answer)
        monkeypatch.setattr(details, "tmdb_api_request", request)
        plan = {"start_date": "2026-12-08", "end_date": "2026-12-09", "previous_checkpoint": checkpoint,
                "refresh_window": {"previous": {"query": 123}, "evidence": {}}}
        _, count = asyncio.run(details.classify_change_work({}, plan, inventory, keys, None))
        assert count == request.await_count == expected


def test_probe_cost_ignores_invalid_counts_and_prefers_actual_seasons():
    assert details._show_probe_cost({"seasonCount": "0", "childCount": 4, "leafCount": 370}) == 4
    assert details._show_probe_cost({"seasonCount": "invalid", "leafCount": "0"}) == 0
    assert details._show_probe_cost({"seasonCount": "-4", "leafCount": "٣٠"}) == 0


def test_empty_detail_backoff_persists_without_changing_fallback_or_other_windows(monkeypatch, tmp_path):
    now = datetime(2026, 12, 13, 10, tzinfo=timezone.utc)
    path = tmp_path / "state"
    state_db.save_application_record(tmdb_changes.CHANGE_STATE_KEY, {"completed_at": now.isoformat()}, path=path)
    request = AsyncMock(return_value={"changes": []})
    monkeypatch.setattr(details, "tmdb_api_request", request)
    monkeypatch.setattr(details.time, "time", lambda: now.timestamp())
    inventory = {"TV": [{"rating_key": "1", "tmdb_id": "2", "media_type": "tv"}]}
    scope = {"TV": {"1"}}

    def run(when):
        plan = tmdb_changes.prepare_tmdb_change_plan({}, {("s", "u"): False}, now=when, path=path)
        work, count = asyncio.run(details.classify_change_work({}, plan, inventory, scope, None))
        assert work == {} and not plan["refresh_window"]["verified"]
        return plan, count

    first, count = run(now)
    assert count == 1
    tmdb_changes.commit_tmdb_change_checkpoint(first, {}, path=path)
    deferred, count = run(now + timedelta(hours=2))
    assert count == 0 and deferred["probe_outcomes"] == {"deferred_empty": 1}
    changed_window = {**deferred, "start_date": "2026-12-11"}
    assert asyncio.run(details.classify_change_work({}, changed_window, inventory, scope, None)) == ({}, 1)
    now += timedelta(hours=6)
    assert run(now)[1] == 1
