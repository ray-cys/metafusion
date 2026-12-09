import asyncio

from test_phase27_coverage_closure_providers import Cache, Session, TMDbResponse, _tmdb_config

from helper import tmdb


def test_changed_queries_refresh_once_across_editions_and_reset_next_run(monkeypatch):
    cache = Cache()
    monkeypatch.setattr(tmdb, "tmdb_response_cache", cache)
    monkeypatch.setattr(cache, "configure", lambda *a, **kw: None, raising=False)
    config = _tmdb_config()
    config.update(_tmdb_refresh_ids={"movie": frozenset({"9"})}, _provider_shapes={})
    tmdb.begin_tmdb_cache(config)
    good = {"id": 9, "title": "Edition", "overview": "", "genres": []}

    async def run():
        async def query(cfg, body=None, **kw):
            args = [] if body is None else [TMDbResponse(payload=body)]
            return await tmdb.tmdb_api_request(cfg, "movie/9", session=Session(*args), retries=1, **kw)
        await query(config, {"id": 9})
        assert not config["_tmdb_refreshed_queries"]
        await query(config, good)
        assert await query(config.copy()) == good
        await query(config, good, params={"language": "ja"})
        cache.values.clear()
        assert await query(config, {"id": 9}) == {"id": 9}
        assert await query(config, good) == good
        before = config["_performance_tracker"].snapshot()["counters"]
        assert before["tmdb_forced_refreshes"] == 5
        assert before["tmdb_refresh_reused"] == 1
        assert before.get("tmdb_cache_misses", 0) == 0
        tmdb.begin_tmdb_cache(config)
        assert await query(config, good) == good
        assert config["_performance_tracker"].snapshot()["counters"]["tmdb_requests"] == 6
    asyncio.run(run())


def test_uncached_purpose_counts(monkeypatch):
    monkeypatch.setattr(tmdb, "tmdb_response_cache", Cache())
    config = _tmdb_config()
    config["tmdb_cache"]["enabled"] = False
    async def run():
        for route, options in [
            ("movie/changes", {"cache": False}),
            ("movie/2/changes", {"cache": False}),
            ("movie/2", {}),
            ("movie/2/credits", {"cache": False, "section_repair": True}),
            ("movie/2/images", {"cache": False}),
            ("https://image.tmdb.org/test", {"cache": False, "raw": True}),
        ]:
            await tmdb.tmdb_api_request(config, route, session=Session(TMDbResponse()), **options)
    asyncio.run(run())
    counters = config["_performance_tracker"].snapshot()["counters"]
    assert counters["tmdb_requests"] == 6
    assert counters["tmdb_response_artwork_bytes"] == 2
    assert counters["tmdb_uncached_changes"] == 2
    assert all(counters["tmdb_uncached_" + reason] == 1 for reason in ("disabled", "other", "artwork", "section_repair"))


def test_change_refresh_reuses_recent_success_only_until_expiry_or_newer_evidence(tmp_path, monkeypatch):
    from datetime import datetime, timezone

    from helper import tmdb_changes

    cache = Cache()
    monkeypatch.setattr(tmdb, "tmdb_response_cache", cache)
    stamp = datetime(2026, 12, 2, 2, tzinfo=timezone.utc)
    now = stamp.timestamp()
    monkeypatch.setattr(tmdb.time, "time", lambda: now)
    path = tmp_path / "meta_db"
    config = _tmdb_config()
    config["_tmdb_refresh_ids"] = {"movie": frozenset({"9"})}
    good = {"id": 9, "title": "Updated"}
    base = {"checkpoint_candidate": stamp.isoformat(), "status": "baseline_full_scan"}
    tmdb_changes.commit_tmdb_change_checkpoint(base, {}, path=path)
    plan = tmdb_changes.prepare_tmdb_change_plan(config, {"Movies": False}, now=stamp, path=path)
    async def refresh(window, response, **kwargs):
        run = {**config, "_tmdb_refreshed_queries": set(), "_tmdb_refresh_window": window}
        session = Session(TMDbResponse(payload=response)) if response else Session()
        value = await tmdb.tmdb_api_request(run, "movie/9", session=session, retries=1, **kwargs)
        return value, int(response is not None) - len(session.responses)
    assert asyncio.run(refresh(plan["refresh_window"], good)) == (good, 1)
    tmdb_changes.commit_tmdb_change_checkpoint(plan, {}, path=path)
    now += 4 * 3600
    later = datetime.fromtimestamp(now, timezone.utc)
    next_plan = tmdb_changes.prepare_tmdb_change_plan(config, {"Movies": False}, now=later, path=path)
    window = next_plan["refresh_window"]
    assert asyncio.run(refresh(window, None)) == (good, 0)
    assert not window["refreshed"]
    assert config["_performance_tracker"].snapshot()["counters"]["tmdb_refresh_reused_across_runs"] == 1
    assert asyncio.run(refresh(window, good, refresh_cache=True)) == (good, 1)
    window["evidence"]["movie/9"] = now - 1
    assert asyncio.run(refresh(window, good)) == (good, 1)
    window["evidence"].clear()
    now += 2 * 3600
    assert asyncio.run(refresh(window, good)) == (good, 1)
    now -= 2 * 3600
    cache.values.clear()
    assert asyncio.run(refresh(window, good)) == (good, 1)
    rolled = tmdb_changes.prepare_tmdb_change_plan(
        config, {"Movies": False}, now=stamp.replace(day=3), path=path)
    assert not rolled["refresh_window"]["previous"]


def test_detail_variants_share_combined_cache_in_one_direction(monkeypatch):
    monkeypatch.setattr(tmdb, "tmdb_response_cache", Cache())
    config = _tmdb_config()
    config["_provider_shapes"] = {}
    metadata = {"id": 9, "title": "Example", "overview": "", "genres": [], "credits": {"crew": []}}
    combined = {**metadata, "images": {"posters": [], "backdrops": []}}
    simple = {"append_to_response": "credits"}
    artwork = {"append_to_response": "credits,images", "include_image_language": "en,null"}

    async def run():
        async def query(session, params, **options):
            return await tmdb.tmdb_api_request(
                config, "movie/9", params=params, session=session, retries=1, **options
            )

        response = TMDbResponse(payload=metadata)
        response.content.total_bytes = 123
        assert await query(Session(response), simple, cache_superset_params=(artwork,)) == metadata
        assert await query(Session(TMDbResponse(payload=combined)), artwork) == combined
        # A distinct locale has its own entry. A combined cache row seeds the slim
        # query only for the same metadata locale and artwork-language variant.
        jp = {"language": "ja-JP"}
        assert await query(Session(TMDbResponse(payload=combined)), artwork | jp) == combined
        assert await query(Session(), simple | jp, cache_superset_params=(artwork,)) == metadata
        assert await query(Session(), artwork | jp) == combined

    asyncio.run(run())
    counters = config["_performance_tracker"].snapshot()["counters"]
    assert counters["tmdb_requests"] == 3
    assert counters["tmdb_response_json_bytes"] == 123
    assert counters["tmdb_response_bodies_measured"] == 1
    assert counters["tmdb_combined_cache_hits"] == 1


def test_combined_detail_cache_requires_fresh_proof_for_change_recheck(monkeypatch):
    monkeypatch.setattr(tmdb, "tmdb_response_cache", Cache())
    cfg = _tmdb_config()
    cfg["_tmdb_refreshed_queries"] = set()
    cfg["_tmdb_refresh_ids"] = {"movie": {"9", "10"}}
    window = {"previous": {}, "evidence": {}, "refreshed": {}}
    cfg["_tmdb_refresh_window"] = window
    simple = {"append_to_response": "credits"}
    artwork = {"append_to_response": "credits,images", "include_image_language": "en,null"}
    combined = {"id": 9, "images": {"posters": []}}

    async def query(endpoint, session, params, **options):
        return await tmdb.tmdb_api_request(cfg, endpoint, params=params, session=session, retries=1, **options)

    async def run():
        assert await query("movie/9", Session(TMDbResponse(payload=combined)), artwork) == combined
        window["previous"].update(window["refreshed"])
        cfg["_tmdb_refreshed_queries"].clear()
        assert await query("movie/9", Session(), simple, cache_superset_params=(artwork,)) == {"id": 9}
        window["evidence"]["movie/9"] = tmdb.time.time() + 1
        assert await query(
            "movie/9", Session(TMDbResponse(payload={"id": 9, "title": "Changed"})),
            simple, cache_superset_params=(artwork,),
        ) == {"id": 9, "title": "Changed"}
        assert await query(
            "movie/9", Session(TMDbResponse(payload=combined)), artwork
        ) == combined
        assert await query("movie/10", Session(TMDbResponse(status=404)), artwork) is None
        assert await query(
            "movie/10", Session(TMDbResponse(payload={"id": 10})),
            simple, cache_superset_params=(artwork,),
        ) == {"id": 10}

    asyncio.run(run())
    counters = cfg["_performance_tracker"].snapshot()["counters"]
    assert counters["tmdb_combined_cache_hits"] == 1
    assert counters["tmdb_refresh_reused_across_runs"] == 1
    assert counters["tmdb_requests"] == 5


def test_detail_timing_counts_network_attempts_by_resource(monkeypatch, caplog):
    import logging

    from helper.performance import PerformanceTracker, log_performance_summary

    monkeypatch.setattr(tmdb, "tmdb_response_cache", Cache())
    now = [0.0]

    class TimedResponse(TMDbResponse):
        async def __aenter__(self):
            now[0] += 0.5
            return await super().__aenter__()

    cfg = _tmdb_config()
    tracker = PerformanceTracker(clock=lambda: now[0])
    cfg["_performance_tracker"] = tracker

    async def run():
        for route in (
            "movie/1",
            "tv/2",
            "tv/2/season/0",
            "tv/2/season/0/episode/3",
            "tv/2/episode_groups",
            "tv/episode_group/example",
            "movie/changes",
        ):
            request_config = {**cfg, "_episode_gap_only": route.startswith("tv/2/season/")}
            await tmdb.tmdb_api_request(
                request_config, route, session=Session(TimedResponse(payload={"id": 1})), retries=1,
            )
        await tmdb.tmdb_api_request(cfg, "movie/1", session=Session(), retries=1)
        await tmdb.tmdb_api_request(
            cfg, "tv/2/season/3", session=Session(TimedResponse(status=404)), retries=1,
        )

    asyncio.run(run())
    tracker.record_episode_gap_item(True, 1.2)
    tracker.add_duration("library_processing", 2.0)
    with caplog.at_level(logging.DEBUG):
        log_performance_summary(logging.getLogger("test"), tracker)
    assert (
        "Movies: 0.50s across 1 attempts\n    TV shows: 0.50s across 1 attempts\n    "
        "TV seasons: 1.00s across 2 attempts\n    TV episodes and groups: 1.50s across 3 attempts"
    ) in caplog.text
    assert "Shows: 1 | Show processing time: 1.20s | TV season fetches: 1 | TV season fetch time: 0.50s" in caplog.text
    assert "Episode fetches: 1 | Episode fetch time: 0.50s" in caplog.text
    info_messages = [record.getMessage() for record in caplog.records if record.levelno == logging.INFO]
    assert any("Slowest measured stage: Library processing (2.0s)" in message for message in info_messages)
    assert not any("Movies: 0.50s across 1 attempts" in message for message in info_messages)


def test_shrunk_season_variants_reuse_only_compatible_responses(monkeypatch):
    from modules.builder import _tmdb_detail_options

    monkeypatch.setattr(tmdb, "tmdb_response_cache", Cache())
    cfg = _tmdb_config()
    cfg["_provider_shapes"] = {}
    route = "tv/5/season/1"
    old = {"append_to_response": "credits,images", "include_image_language": tmdb.artwork_language_codes(cfg)}
    metadata = {"id": 20, "episodes": [{"episode_number": 1, "crew": [{"name": "Example"}]}]}
    images = {"posters": []}
    combined = {**metadata, "credits": {"crew": []}, "images": images}

    async def run():
        await tmdb.tmdb_api_request(cfg, route, params=old, session=Session(TMDbResponse(payload=combined)))
        for needs_art in (False, True):
            options = _tmdb_detail_options(cfg, "", artwork=needs_art, previous_sections="credits")
            value = await tmdb.tmdb_api_request(cfg, route, session=Session(), **options)
            assert value == (metadata | {"images": images} if needs_art else metadata)
        cfg["_lookup_outcomes"] = {}
        thin = _tmdb_detail_options(cfg, "", artwork=False, previous_sections="credits")
        assert "append_to_response" not in thin["params"]
        for _ in range(2):
            assert await tmdb.tmdb_api_request(
                cfg, route, session=Session(TMDbResponse(payload=metadata)), refresh_cache=True, **thin,
            ) == metadata
        assert f"{route}/credits" not in cfg["_lookup_outcomes"]

    asyncio.run(run())
    counters = cfg["_performance_tracker"].snapshot()["counters"]
    assert counters["tmdb_requests"] == 3
    assert counters["tmdb_combined_cache_hits"] == 2


def test_artwork_response_observation_survives_cache_and_refresh_records_reason(monkeypatch, caplog):
    import logging

    from helper.performance import log_performance_summary

    monkeypatch.setattr(tmdb, "tmdb_response_cache", Cache())
    config = _tmdb_config()
    params = {"append_to_response": "images"}
    body = {"id": 9, "poster_path": "/new.jpg", "images": {"posters": []}}

    async def run():
        initial = await tmdb.tmdb_api_request(config, "movie/9", params=params, include_observation=True,
                                                   session=Session(TMDbResponse(payload=body)), retries=1)
        cached = await tmdb.tmdb_api_request(config, "movie/9", params=params, include_observation=True, session=Session(), retries=1)
        assert initial["_metafusion_observation"] == cached["_metafusion_observation"]
        observed = await tmdb.tmdb_api_request(
            config, "movie/9", params=params, include_observation=True, session=Session(TMDbResponse(payload=body)),
            retries=1, refresh_cache=True, refresh_reason="artwork",
        )
        assert observed["_metafusion_observation"] != cached["_metafusion_observation"]
        assert config["_performance_tracker"].snapshot()["counters"]["tmdb_refresh_reason_artwork"] == 1
        with caplog.at_level(logging.DEBUG):
            log_performance_summary(logging.getLogger(), config["_performance_tracker"])
        assert "TMDb forced refresh triggers" in caplog.text
        assert "Artwork confirmation: 1" in caplog.text

    asyncio.run(run())


def test_refresh_after_utc_rollover_requires_complete_resource_evidence(tmp_path, monkeypatch):
    from datetime import datetime, timedelta, timezone

    from helper import tmdb_changes

    cache = Cache()
    monkeypatch.setattr(tmdb, "tmdb_response_cache", cache)
    before = datetime(2026, 12, 2, 23, tzinfo=timezone.utc)
    now = before.timestamp()
    monkeypatch.setattr(tmdb.time, "time", lambda: now)
    config = _tmdb_config()
    config["_tmdb_refresh_ids"] = {"movie": {"9"}}
    path = tmp_path / "state"
    payload = {"id": 9}
    assert tmdb_changes.commit_tmdb_change_checkpoint(
        {"status": "baseline_full_scan", "checkpoint_candidate": before.isoformat()}, {}, path=path
    )

    async def lookup(window, *responses):
        cfg = {**config, "_tmdb_refresh_window": window, "_tmdb_refreshed_queries": set()}
        return await tmdb.tmdb_api_request(cfg, "movie/9", session=Session(*responses), retries=1)

    first = tmdb_changes.prepare_tmdb_change_plan(config, {"Movies": True}, now=before, path=path)
    assert first["status"] == "ready"
    assert asyncio.run(lookup(first["refresh_window"], TMDbResponse(payload=payload))) == payload
    assert tmdb_changes.commit_tmdb_change_checkpoint(first, {}, path=path)

    later = before + timedelta(hours=4)
    now = later.timestamp()
    second = tmdb_changes.prepare_tmdb_change_plan(config, {"Movies": True}, now=later, path=path)
    window = second["refresh_window"]
    assert list(window["previous"].values()) == [before.timestamp()]
    window["evidence"]["movie/9"] = before.timestamp() - 60
    assert asyncio.run(lookup(window, TMDbResponse(payload=payload))) == payload
    window["verified"].add("movie/9")
    assert asyncio.run(lookup(window)) == payload
    window["evidence"]["movie/9"] = before.timestamp() + 60
    assert asyncio.run(lookup(window, TMDbResponse(payload={"id": 9, "title": "New"})))["title"] == "New"

    counters = config["_performance_tracker"].snapshot()["counters"]
    assert counters["tmdb_http_forced_refresh"] == 3
    assert counters["tmdb_refresh_reused_across_runs"] == 1
    assert counters["tmdb_refresh_reuse_no_prior_refresh"] == 1
    assert counters["tmdb_refresh_reuse_rollover_unverified"] == 1
    assert counters["tmdb_refresh_reuse_newer_provider_change"] == 1
    assert tmdb_changes.prepare_tmdb_change_plan(
        config, {"Movies": True}, now=later, path=path, force_provider_baseline=True
    )["status"] == "baseline_full_scan"


def test_expired_refresh_and_absent_payload_reuse_rejections(monkeypatch):
    monkeypatch.setattr(tmdb, "tmdb_response_cache", Cache())
    now = 100_000
    monkeypatch.setattr(tmdb.time, "time", lambda: now)
    window = {
        "previous": {"key": now - tmdb.CHANGE_REFRESH_REUSE_SECONDS},
        "evidence": {},
    }
    args = ("key", "movie/9", True, set(), window)
    assert tmdb._cached_query(*args)[-1] == "outside_reuse_window"
    window["previous"]["key"] = now - 1
    assert tmdb._cached_query(*args)[-1] == "positive_payload_missing"
