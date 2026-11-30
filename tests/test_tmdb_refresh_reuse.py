import asyncio

from test_phase27_coverage_closure_providers import Cache, Session, TMDbResponse, _tmdb_config

from helper import tmdb


def test_changed_queries_refresh_once_across_editions_and_reset_next_run(monkeypatch):
    cache = Cache()
    monkeypatch.setattr(tmdb, "tmdb_response_cache", cache)
    monkeypatch.setattr(cache, "configure", lambda *a, **kw: None, raising=False)
    config = _tmdb_config()
    config.update(_tmdb_refresh_ids={"movie": ["9"]}, _provider_shapes={})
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
