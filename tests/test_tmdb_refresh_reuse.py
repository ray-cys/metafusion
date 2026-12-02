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
