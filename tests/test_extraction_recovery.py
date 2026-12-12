import asyncio
from unittest.mock import AsyncMock

import pytest
from test_phase26_builder_matrix import _config, _flags, _movie_meta, _patch_identity, _show_meta
from test_phase27_coverage_closure_providers import Cache, Session, TMDbResponse

from helper import extraction, extraction_coverage, state_db, tmdb
from modules import builder


def test_section_repair_keeps_identity_and_locale():
    config = {}
    params = {
        "append_to_response": "credits,external_ids,images,release_dates,other",
        "language": "en-US",
    }
    previous = {"id": 4, "images": {"posters": [], "backdrops": []}}
    request = AsyncMock(side_effect=[{"imdb_id": None}, None, None])
    data, complete = asyncio.run(
        extraction.repair_sections(
            config,
            "movie/4",
            {"id": 4, "credits": {"crew": []}},
            previous,
            params,
            object(),
            request,
        )
    )
    assert not complete and data["images"] == previous["images"] and "release_dates" not in data
    assert data["external_ids"] == {"imdb_id": None}
    assert request.await_count == 3
    assert all(
        c.kwargs["params"] == {"language": "en-US"} and c.kwargs["retries"] == 1
        for c in request.await_args_list
    )
    assert not extraction.valid_section("credits", {"crew": ["bad row"]}, "movie/4")
    assert extraction.valid_section("images", {"posters": []}, "tv/4/season/0")
    assert asyncio.run(extraction.repair_sections({}, "movie/4", None, {}, {}, None, request)) == (
        None,
        True,
    )
    data, complete = asyncio.run(
        extraction.repair_sections(
            {},
            "movie/8",
            {"id": 8},
            previous,
            {"append_to_response": "images"},
            None,
            AsyncMock(return_value={}),
        )
    )
    assert not complete and "images" not in data


def test_cached_partial_payload_repaired_and_saved(monkeypatch):
    cache = Cache()
    monkeypatch.setattr(tmdb, "tmdb_response_cache", cache)
    config = {"tmdb": {"api_key": "test"}}
    params = {"append_to_response": "images"}

    async def request():
        await tmdb.tmdb_api_request(
            config, "tv/1", params=params, session=Session(TMDbResponse(payload={"id": 1}))
        )
        config["_provider_shapes"] = {}
        repaired = await tmdb.tmdb_api_request(
            config,
            "tv/1",
            params=params,
            session=Session(TMDbResponse(payload={"posters": [], "backdrops": []})),
        )
        assert repaired["images"]["posters"] == []
        assert (
            await tmdb.tmdb_api_request(config, "tv/1", params=params, session=Session())
            == repaired
        )

    asyncio.run(request())


@pytest.mark.parametrize(
    ("kind", "section", "expected"),
    [("movie", "credits", "deferred"), ("tv", "content_ratings", "deferred"), ("tv", "credits", "downloaded")],
)
def test_incomplete_sections_defer_metadata_even_with_artwork_enabled(monkeypatch, tmp_path, kind, section, expected):
    _patch_identity(monkeypatch)
    config = _config(tmp_path)
    config.update(
        _artwork_gaps=[],
        _lookup_outcomes={
            f"{kind}/{100 if kind == 'movie' else 200}/{section}": "provider_unavailable"
        },
    )

    async def interrupted(*args, attempts_out=None, **kwargs):
        attempts_out.append({"provider": "TMDb", "status": "provider_unavailable"})

    monkeypatch.setattr(builder, "_select_artwork_with_fallback", interrupted)
    fn, meta = (
        (builder._build_movie, _movie_meta())
        if kind == "movie"
        else (builder._build_tv, _show_meta())
    )
    doc = {"metadata": {}}
    stats = asyncio.run(
        fn(
            config,
            doc,
            feature_flags=_flags(metadata_basic=True),
            existing_assets=set(),
            meta=meta,
            session=object(),
        )
    )
    assert stats["metadata_action"] == expected
    assert stats["poster_action"] == "deferred"
    assert bool(doc["metadata"]) == (expected == "downloaded")
    assert all(g["category"] == "provider_unavailable" for g in config["_artwork_gaps"])


def test_candidate_specific_failure_uses_one_same_provider_alternate(monkeypatch, tmp_path):
    first = {"file_path": "/gone.jpg", "provider": "tmdb", "width": 1000, "height": 1500}
    other = {**first, "file_path": "/other.jpg"}
    first["candidate_pool"] = [other]
    download = AsyncMock(side_effect=[(False, 404, "gone"), (True, 200, None)])
    monkeypatch.setattr(builder, "download_poster", download)
    selected, ok, *_ = asyncio.run(
        builder._download_with_missing_failover(
            _config(tmp_path),
            {},
            first,
            tmp_path / "incoming",
            tmp_path / "poster",
            [],
            asset_type="poster",
            media_type="movie",
            tmdb_id="100",
        )
    )
    assert ok and selected["file_path"] == "/other.jpg"
    assert [call.args[1] for call in download.await_args_list] == ["/gone.jpg", "/other.jpg"]


@pytest.mark.parametrize(
    ("status", "category"),
    [("policy_rejected", "no_eligible_candidate"), ("identity_unresolved", "identity_unresolved")],
)
def test_report_distinguishes_policy_and_identity(status, category):
    config = {"_artwork_gaps": []}
    builder._record_artwork_gap(
        config, "artwork_missing", "Movie", "Test", attempts=[{"status": status}]
    )
    assert config["_artwork_gaps"][0]["category"] == category


def test_provider_attempts_distinguish_outage_and_policy(monkeypatch, tmp_path):
    config = _config(tmp_path)
    config["tmdb"]["artwork_allow_any_language"] = False
    config["_lookup_outcomes"] = {
        "movie/100/images": "provider_unavailable",
        "fanart/movies/100": "source_empty",
    }
    monkeypatch.setattr(builder, "get_asset_path", lambda *a, **kw: None)
    monkeypatch.setattr(
        builder,
        "fanart_artwork_candidates",
        AsyncMock(return_value=[{"file_path": "/bad", "iso_639_1": "fr"}]),
    )
    attempts = []
    asyncio.run(
        builder._select_artwork_with_fallback(
            config,
            {},
            [],
            asset_type="poster",
            media_type="movie",
            tmdb_id="100",
            attempts_out=attempts,
        )
    )
    assert (
        attempts[0]["status"] == "provider_unavailable"
        and attempts[1]["status"] == "policy_rejected"
    )


def test_scope_counts_and_managed_sampling(tmp_path, monkeypatch):
    db = state_db._connect(tmp_path / "state")
    library = "Shows"
    scope = {"server_id": "server", "library_uuid": "library"}
    inventory = [
        {"rating_key": str(i), "media_type": "movie" if i == 0 else "tv"} for i in range(12)
    ]
    config = {
        "_coverage_inventory": {library: inventory},
        "_coverage_items": {},
        "_findings_scopes": {library: scope},
        "_findings_inventory": {("server", "library"): set()},
        "_metadata_provenance_records": [],
    }
    for record in inventory[:10]:
        key = record["rating_key"]
        path = tmp_path / key
        if key != "0":
            path.write_bytes(b"existing")
        db.execute(
            "INSERT INTO media_state(cache_key,server_id,library_uuid,rating_key,payload) VALUES(?,?,?,?,?)",
            (key, "server", "library", key, "{}"),
        )
        db.execute(
            "INSERT INTO asset_ownership(cache_key,media_type,asset_type,destination) VALUES(?,?,?,?)",
            (key, record["media_type"], "poster", str(path)),
        )
        config["_coverage_items"][library, key] = {
            "children": {"0": [1]},
            "posters": {"poster": ["verified", str(path)]},
            "metadata_deferred": key == "2",
            "excluded_seasons": [0],
        }
    config["_coverage_items"][library, "11"] = {"exceptions": ["metadata", "poster"]}
    config["_metadata_provenance_records"].append(
        {
            "library_name": library,
            "rating_key": "1",
            "child_key": "item",
            "field_name": "summary",
            "target": "kometa_yaml",
            "action": "updated",
            "value_fingerprint": "value",
        }
    )
    config["_artwork_gaps"] = [
        {
            "library": library,
            "plex_rating_key": "9",
            "asset_type": "season 0 poster",
            "category": "no_eligible_candidate",
        }
    ]
    first = extraction_coverage.collect_coverage(db, config, extraction_coverage.prepare_coverage(db, config))[library]
    assert first["unknown_child_inventories"] == 2 and first["managed_files_sampled"] == 8
    assert first["posters"]["local_missing"] == 1 and first["fields"]["verified"] == 1
    assert first["fields"]["policy_protected"] and first["fields"]["deferred"]
    config["_coverage_items"].clear()
    config["_metadata_provenance_records"].clear()
    old = type(tmp_path).lstat

    def check(path):
        if path == tmp_path / "9":
            raise PermissionError
        return old(path)

    monkeypatch.setattr(type(tmp_path), "lstat", check)
    second = extraction_coverage.collect_coverage(db, config, extraction_coverage.prepare_coverage(db, config))[library]
    assert second["posters"]["deferred"] == 1 and second["posters"]["previously_verified"]
    assert second["fields"]["previously_verified"] == 1
    inventory.pop()
    extraction_coverage.collect_coverage(db, config, extraction_coverage.prepare_coverage(db, config))
    assert db.execute("SELECT count(*) FROM extraction_inventory").fetchone()[0] == 11
    db.close()


def test_field_expectations_follow_enabled_outputs():
    flags = {"metadata_basic": False, "metadata_enhanced": True}
    assert not list(extraction_coverage.expected_fields("plex", "movie", {}, flags, set()))
    flags["metadata_basic"] = True
    assert set(
        extraction_coverage.expected_fields("plex", "tv", {"1": [1]}, flags, {"summary"})
    ) == {"item/summary", "season:1/summary", "episode:1:1/summary"}
    for action, status in [
        ("locked_skipped", "policy_protected"),
        ("failed", "deferred"),
        ("source_missing", "source_missing"),
    ]:
        assert extraction_coverage.field_state({"action": action}) == status


def test_unscoped_field_evidence_recovers_only_current_matching_items(tmp_path):
    from helper.cache import reset_cache_scope, set_cache_scope
    from helper.metadata_provenance import provenance_record

    path = tmp_path / "state"
    db = state_db._connect(path)
    def field(rating, tmdb_id):
        return provenance_record(
            {"ratingKey": rating, "tmdb_id": tmdb_id, "title": "Example", "library_type": "tv"},
            target="kometa_yaml", child_key="item", field_name="summary",
            source_provider="TMDb", action="unchanged", policy="kometa_merge",
            reason="Same value", value="Existing summary",
        )

    db.executemany(
        "INSERT INTO media_state(cache_key,server_id,library_uuid,rating_key,media_type,tmdb_id,payload) "
        "VALUES(?, 'server', 'library', ?, 'tv', ?, '{}')",
        [(f"tv:plex:{rating}", str(rating), str(tmdb_id)) for rating, tmdb_id in ((1, 101), (2, 102), (3, 103), (4, 104))],
    )
    db.commit()
    state_db.save_metadata_provenance(
        [field(1, 101), field(2, 102), field(3, 999), field(4, 104)], path=path,
    )
    token = set_cache_scope("server", "library", "Shows")
    try:
        current = field(1, 101)
        assert (current["server_id"], current["library_uuid"], current["library_name"]) == ("server", "library", "Shows")
    finally:
        reset_cache_scope(token)

    config = {
        "_coverage_inventory": {"Shows": [
            {"rating_key": str(rating), "tmdb_id": str(tmdb_id), "media_type": "tv"}
            for rating, tmdb_id in ((1, 101), (2, 555), (3, 103))
        ]},
        "_findings_scopes": {"Shows": {"server_id": "server", "library_uuid": "library"}},
    }
    assert extraction_coverage._recover_provenance(
        db, ("unknown", "library"), "kometa_yaml", config["_coverage_inventory"]["Shows"],
    ) == ({}, set())
    plans = extraction_coverage.prepare_coverage(db, config)
    assert plans["Shows"].recovered_provenance == {("tv:plex:1", "kometa_yaml", "1", "101")}
    with db:
        result = extraction_coverage.collect_coverage(db, config, plans)
    assert result["Shows"]["fields"]["previously_verified"] == 1
    assert dict(db.execute("SELECT rating_key, library_name FROM metadata_field_provenance")) == {
        "1": "Shows", "2": "Unknown library", "3": "Unknown library", "4": "Unknown library",
    }
    assert not extraction_coverage.prepare_coverage(db, config)["Shows"].recovered_provenance
    db.close()


def test_cooldown_skips_gone_url_and_keeps_an_existing_managed_image(monkeypatch, tmp_path):
    from helper.performance import PerformanceTracker
    from helper.provider_retry import ProviderRetryState

    config = _config(tmp_path)
    retry = config["_provider_retry_state"] = ProviderRetryState({}, now=1000)
    tracker = config["_performance_tracker"] = PerformanceTracker()
    first = {"file_path": "/gone.jpg", "provider": "tmdb", "width": 1000, "height": 1500}
    other = {**first, "file_path": "/other.jpg"}
    first["candidate_pool"] = [other]
    download = AsyncMock(side_effect=[(False, 404, "gone"), (True, 200, None), (True, 200, None)])
    monkeypatch.setattr(builder, "download_poster", download)
    options = {"asset_type": "poster", "media_type": "movie", "tmdb_id": "100"}
    destination = tmp_path / "poster"

    async def run():
        for _ in range(2):
            selected, ok, *_ = await builder._download_with_missing_failover(
                config, {}, first, tmp_path / "incoming", destination, [], **options,
            )
            assert ok and selected["file_path"] == "/other.jpg"
        destination.write_bytes(b"Existing")
        result = await builder._download_and_compare(
            config, {}, first, tmp_path / "incoming", destination, [],
            cache_key="movie:plex:1", protection_status="managed", **options,
        )
        assert result[-1] == (False, "ARTWORK_SOURCE_COOLDOWN", {"source_not_fetched": True})
        assert destination.read_bytes() == b"Existing"

    asyncio.run(run())
    assert retry.artwork.status("tmdb", "/gone.jpg") == 404
    assert [call.args[1] for call in download.await_args_list] == ["/gone.jpg", "/other.jpg", "/other.jpg"]
    assert tracker.snapshot()["counters"]["artwork_missing_url_cooldown_hits"] == 2
