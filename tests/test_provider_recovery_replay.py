"""Replay durable output interruptions and inconsistent provider responses."""

import asyncio
import logging
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from plexapi.exceptions import NotFound
from test_phase26_processing_matrix import _Section
from test_phase27_coverage_closure_processing import (
    _config,
    _flags,
    _item,
    _meta,
    _patch_library_defaults,
)
from test_phase27_coverage_closure_providers import Cache, Session, TMDbResponse, _tmdb_config
from test_plex_metadata import EditableItem, identity, plex_config

from helper import state_db, tmdb
from helper.episode_identity import numbered_episode_rows
from helper.performance import log_performance_summary
from helper.plex_metadata import apply_plex_metadata
from helper.provider_retry import ProviderRetryState
from modules import processing


@pytest.mark.parametrize("interruption", ["write_error", "restart_before_save", "unchanged_external_edit"])
def test_yaml_recovery_replays_after_interruption(tmp_path, monkeypatch, interruption):
    _patch_library_defaults(monkeypatch)
    record_path = tmp_path / "retry.sqlite3"
    output_dir = tmp_path / "metadata"
    output_dir.mkdir()
    output = output_dir / "tv_metadata.yml"
    title = "Show (2020)"
    verified = {"metadata": {title: {"seasons": {1: {"episodes": {1: {"summary": "Recovered"}}}}}}}
    logger = logging.getLogger(__name__)
    show = _item(media_type="show", title="Show")
    show.leafCount = 1
    section = _Section([show])
    section.title = "TV Shows"
    section.type = "show"
    section.uuid = "tv"
    section._server = SimpleNamespace(machineIdentifier="server")
    config = _config(tmp_path, mode="kometa")
    config["_provider_retry_scope"] = ("server", "tv")
    run = config["_provider_retry_state"] = ProviderRetryState({}, path=record_path)
    queued = run.episodes.observe(("server", "tv", "1"), (1, 1), "verified", ("overview",))

    async def extract(*_args, **_kwargs):
        return {**_meta(show), "child_inventory_complete": True}

    real_write = processing.write_kometa_metadata
    if interruption == "unchanged_external_edit":
        real_write(output, verified, library_type="show")

    async def process(**kwargs):
        if interruption != "unchanged_external_edit":
            kwargs["consolidated_metadata"]["metadata"].update(verified["metadata"])
        receipt = config["_provider_retry_state"].episodes.receipt(queued)
        return {
            "metadata_action": "upgraded", "meta": _meta(show),
            "_episode_recovery_title": title,
            "_episode_recoveries": {(1, 1): (receipt, {"summary": "Recovered"})},
        }

    def interrupted_write(*_args, **_kwargs):
        assert queued in ProviderRetryState.load(logger, path=record_path).episodes.rows
        if interruption == "write_error":
            raise OSError("simulated storage error")
        raise asyncio.CancelledError

    real_verify = processing.verify_kometa_snapshot

    def interrupted_snapshot(path, snapshot):
        assert queued in ProviderRetryState.load(logger, path=record_path).episodes.rows
        path.write_text("metadata: {}\n", encoding="utf-8")
        real_verify(path, snapshot)

    monkeypatch.setattr(processing, "get_plex_metadata", extract)
    monkeypatch.setattr(processing, "process_item", process)
    if interruption == "unchanged_external_edit":
        monkeypatch.setattr(processing, "verify_kometa_snapshot", interrupted_snapshot)
    else:
        monkeypatch.setattr(processing, "write_kometa_metadata", interrupted_write)

    async def execute():
        await processing.process_library(section, config, feature_flags=_flags(metadata_basic=True, dry_run=False))

    error = asyncio.CancelledError if interruption == "restart_before_save" else processing.LibraryProcessingError
    with pytest.raises(error):
        asyncio.run(execute())

    restored = config["_provider_retry_state"] = ProviderRetryState.load(logger, path=record_path)
    assert queued in restored.episodes.rows
    monkeypatch.setattr(processing, "write_kometa_metadata", real_write)
    monkeypatch.setattr(processing, "verify_kometa_snapshot", real_verify)
    if interruption == "unchanged_external_edit":
        real_write(output, verified, library_type="show")
    asyncio.run(execute())
    assert "1" in restored.episodes.inventory[("server", "tv")]
    assert not restored.episodes.rows
    restored.save(logger)
    assert not ProviderRetryState.load(logger, path=record_path).episodes.rows
    assert "Recovered" in output.read_text(encoding="utf-8")


@pytest.mark.parametrize("behavior", ["confirmed", "locked", "moved", "gone", "season_fallback", "ambiguous"])
def test_scoped_plex_replay_confirms_only_the_verified_child(tmp_path, monkeypatch, behavior):
    monkeypatch.setattr(state_db, "STATE_DATABASE", tmp_path / "plex.sqlite3")
    config = plex_config()
    child = EditableItem(ratingKey="123", index=1, parentIndex=2, grandparentRatingKey="10", summary="",
                         originallyAvailableAt=datetime(2026, 1, 1, tzinfo=timezone.utc))
    if behavior == "locked":
        child._locks["summary"] = True
    if behavior == "moved":
        child.parentIndex = 3
    calls = []

    def lookup(path):
        calls.append(path)
        if behavior == "gone":
            raise NotFound("episode deleted")
        return child

    def season(*, season):
        calls.append(f"season:{season}")
        return SimpleNamespace(index=season, episodes=lambda: [child, child] if behavior == "ambiguous" else [child])

    def unexpected():
        raise AssertionError("scoped writes must avoid full-show children")

    item = EditableItem(ratingKey="10", seasons=unexpected, season=season, _server=SimpleNamespace(fetchItem=lookup))
    meta = identity()
    if behavior not in {"season_fallback", "ambiguous"}:
        meta["episode_evidence"] = {(2, 1): {"rating_key": "123"}}
    payload = {
        "seasons": {2: {"episodes": {1: {"fields": {"summary": "Recovered", "originallyAvailableAt": "2026-01-01"}}}}},
        "_episode_scope_only": True, "_count_episode_writes": True,
        "_episode_recovery_slots": {"episode:2:1": {"summary": "Recovered", "originallyAvailableAt": "2026-01-01"}},
    }
    result = asyncio.run(apply_plex_metadata(item, payload, config, meta))
    confirmed = behavior in {"confirmed", "season_fallback"}
    assert result["confirmed_episode_recoveries"] == ({"episode:2:1"} if confirmed else set())
    assert child.summary == ("Recovered" if confirmed else "")
    assert result.get("held_episode_recoveries", {}) == (
        {"episode:2:1": {"summary": "locked_skipped"}} if behavior == "locked" else {}
    )
    assert calls == (["season:2"] if behavior in {"season_fallback", "ambiguous"} else ["/library/metadata/123"])


def test_rate_limited_partial_season_does_not_erase_prior_provider_evidence(monkeypatch, caplog):
    cache = Cache()
    monkeypatch.setattr(tmdb, "tmdb_response_cache", cache)
    config = _tmdb_config()
    config["_provider_shapes"] = {}
    rows = [{"episode_number": number, "id": 400 + number} for number in range(1, 7)]
    baseline = {"id": 10, "episodes": rows}

    async def replay():
        route = "tv/100/season/1"
        first = await tmdb.tmdb_api_request(config, route, session=Session(TMDbResponse(payload=baseline)))
        assert first == baseline
        short = TMDbResponse(payload={"id": 10, "episodes": [rows[0]]})
        short.content.total_bytes = 101
        pending = await tmdb.tmdb_api_request(
            config, route, session=Session(TMDbResponse(status=429, headers={"Retry-After": "0"}), short),
            retries=2, refresh_cache=True, refresh_reason="episode_conflict",
        )
        assert pending is None
        assert await tmdb.tmdb_api_request(config, route, session=Session()) == baseline
        response = {"id": 10, "episodes": [*rows, {"episode_number": 2, "id": 4020}]}
        duplicate = await tmdb.tmdb_api_request(
            config, route, session=Session(TMDbResponse(payload=response)),
            retries=1, refresh_cache=True, refresh_reason="episode_conflict",
        )
        indexed, conflicts = numbered_episode_rows(duplicate)
        assert 2 not in indexed and conflicts == {2: ["402", "4020"]}

    asyncio.run(replay())
    tracker = config["_performance_tracker"]
    counters = tracker.snapshot()["counters"]
    assert counters["tmdb_rate_limits"] == 1
    assert counters["tmdb_refresh_attempts_episode_conflict"] == 3
    assert counters["tmdb_refresh_bytes_episode_conflict"] >= 101
    with caplog.at_level(logging.DEBUG):
        log_performance_summary(logging.getLogger(__name__), tracker)
    assert "TMDb forced refresh cost | Trigger: Episode conflicts | Attempts: 3" in caplog.text


@pytest.mark.parametrize("outcome", ["transient", "confirmed", "policy"])
def test_plex_item_closes_only_confirmed_recovery(tmp_path, monkeypatch, outcome, caplog):
    confirmed = outcome == "confirmed"
    record_path = tmp_path / "retry.sqlite3"
    logger = logging.getLogger(__name__)
    config = _config(tmp_path)
    config["settings"]["dry_run"] = False
    state = config["_provider_retry_state"] = ProviderRetryState({}, path=record_path)
    item = _item(media_type="show", title="Show")
    key = state.episodes.observe(("server", "tv", "1"), (1, 1), "exact", ("overview",))
    proof = {"summary": "Recovered"}

    async def extract(*_args, **_kwargs):
        return {**_meta(item), "episode_evidence": {(1, 1): {"rating_key": "21", "tmdb_id": "201"}}}

    async def build(*_args, **_kwargs):
        return {
            "metadata_action": "skipped", "_episode_recoveries": {(1, 1): (state.episodes.receipt(key), proof)},
            "plex_candidate": {"seasons": {1: {"episodes": {1: {"fields": proof}}}}},
        }

    async def apply(_item, candidate, _config, _meta):
        assert candidate["_episode_recovery_slots"] == {"episode:1:1": proof}
        assert key in ProviderRetryState.load(logger, path=record_path).episodes.rows
        return {
            "writes": int(confirmed), "failures": 0,
            "confirmed_episode_recoveries": {"episode:1:1"} if confirmed else set(),
            "held_episode_recoveries": (
                {"episode:1:1": {"summary": "locked_skipped"}} if outcome == "policy" else {}
            ),
        }

    monkeypatch.setattr(processing, "get_plex_metadata", extract)
    monkeypatch.setattr(processing, "build_tv", build)
    monkeypatch.setattr(processing, "apply_plex_metadata", apply)
    with caplog.at_level(logging.INFO):
        asyncio.run(processing.process_item(item, {}, config, feature_flags=_flags(
            metadata_basic=True, plex_metadata=True, dry_run=False,
        )))
    assert (key not in state.episodes.rows) is confirmed
    if outcome == "policy":
        state.save(logger)
        held = ProviderRetryState.load(logger, path=record_path).episodes.rows[key]["policy_hold"]
        assert held["reasons"] == {"summary": "locked_skipped"}
        assert "Plex metadata held by policy" in caplog.text
        assert "Locked Plex field" in caplog.text


def test_checkpoint_and_acknowledgement_ignore_superseded_claims(tmp_path, monkeypatch):
    from helper import provider_retry

    retry = ProviderRetryState({}, path=tmp_path / "retry.sqlite3")
    item = ("server", "tv", "1")
    queue = retry.episodes
    key = queue.observe(item, (1, 1), "first", ("overview",))
    first = queue.receipt(key)
    saved = []
    monkeypatch.setattr(provider_retry, "save_provider_retry_changes", lambda rows, **_kwargs: saved.append(rows))
    retry.checkpoint([first])
    retry.checkpoint([first])
    assert len(saved) == 1
    queue.observe(item, (1, 1), "replacement", ("name",))
    retry.checkpoint([first])
    queue.acknowledge([first])
    assert queue.rows[key]["signature"] == "replacement"
    assert len(saved) == 1
    assert not list(processing._confirmed_yaml_recoveries(
        {"metadata": {}}, [("Show", {(1, 1): (first, {"summary": "Unwritten"})})],
    ))


def test_missing_overview_waits_for_air_date_unless_provider_has_a_new_event():
    from datetime import datetime, timezone

    from helper.provider_retry import EpisodeRecoveryQueue, episode_overview_retry_after

    now = datetime(2026, 12, 3, tzinfo=timezone.utc).timestamp()
    episode = {"air_date": "2026-12-04"}
    assert episode_overview_retry_after(episode, ("name", "overview")) is None
    assert episode_overview_retry_after({}, ("overview",)) is None
    retry_at = episode_overview_retry_after(episode, ("overview",))
    assert retry_at == now + 86400
    queue = EpisodeRecoveryQueue({}, now)
    item = ("server", "library", "show")
    key = queue.observe(item, (1, 2), "gap", ("overview",), source=("10", "20", "30"), not_before=retry_at)
    queue.reserve([item])
    assert not queue.claim(key, 24, 2)
    assert queue.wake({("10", "20", "30"): now - 10}) == 1
    assert queue.claim(key, 24, 2)
