import asyncio
import copy

import pytest

from helper.asset_registry import normalize_destination
from helper.tmdb import tmdb_response_cache
from modules import builder


def build_config(tmp_path):
    return {
        "settings": {"mode": "kometa", "path": str(tmp_path)},
        "tmdb": {"language": "en-US", "region": "US", "fallback": ["fr"]},
        "assets": {
            "run_poster": True,
            "run_season": True,
            "run_background": True,
        },
        "poster_set": {
            "prefer_vote": 7,
            "vote_relaxed": 3,
            "max_width": 1000,
            "max_height": 1500,
            "min_width": 500,
            "min_height": 750,
        },
        "season_set": {
            "prefer_vote": 5,
            "vote_relaxed": 2,
            "max_width": 1000,
            "max_height": 1500,
            "min_width": 500,
            "min_height": 750,
        },
        "background_set": {
            "prefer_vote": 7,
            "vote_relaxed": 3,
            "max_width": 1280,
            "max_height": 720,
            "min_width": 640,
            "min_height": 360,
        },
    }


def feature_flags(**overrides):
    values = {
        "metadata_basic": True,
        "metadata_enhanced": True,
        "poster": True,
        "season": True,
        "background": True,
        "dry_run": False,
    }
    values.update(overrides)
    return values


def test_builder_rejects_destination_claimed_by_another_item(tmp_path):
    destination = tmp_path / "poster.jpg"
    config = {
        "assets": {"update_policy": "managed"},
        "_asset_destination_registry": {str(destination.absolute()): "movie:1"},
    }

    with pytest.raises(builder.AssetDestinationCollisionError):
        builder.protected_asset_destination(
            config,
            "movie:2",
            destination,
            "poster",
            media_type="Movie",
            full_title="Example (2020)",
        )


def test_builder_shares_only_an_identical_canonical_tmdb_asset(tmp_path):
    destination = tmp_path / "poster.jpg"
    config = {"assets": {"update_policy": "managed"}}
    assert builder.protected_asset_destination(
        config,
        "movie:plex:1",
        destination,
        "poster",
        media_type="Movie",
        full_title="Example (2020) [Theatrical]",
        tmdb_id="100",
        source_path="/poster.jpg",
    )[0]
    assert builder.protected_asset_destination(
        config,
        "movie:plex:2",
        destination,
        "poster",
        media_type="Movie",
        full_title="Example (2020) [Director's Cut]",
        tmdb_id="100",
        source_path="/poster.jpg",
    )[0]

    with pytest.raises(builder.AssetDestinationCollisionError):
        builder.protected_asset_destination(
            config,
            "movie:plex:3",
            destination,
            "poster",
            media_type="Movie",
            full_title="Different Mapping (2020)",
            tmdb_id="999",
            source_path="/different.jpg",
        )


def test_secondary_shared_claim_never_rewrites_under_overwrite_policy(tmp_path):
    destination = tmp_path / "poster.jpg"
    destination.write_bytes(b"managed")
    checksum = builder.sha256_file(destination)
    config = {
        "assets": {"update_policy": "overwrite"},
        "_asset_destination_registry": builder.AssetDestinationRegistry(
            [
                {
                    "cache_key": "movie:plex:1",
                    "media_type": "movie",
                    "tmdb_id": "100",
                    "asset_type": "poster",
                    "source_path": "/poster.jpg",
                    "destination": str(destination),
                    "checksum": checksum,
                }
            ]
        ),
    }

    assert builder.protected_asset_destination(
        config,
        "movie:plex:2",
        destination,
        "poster",
        media_type="Movie",
        full_title="Example (2020) [Director's Cut]",
        tmdb_id="100",
        source_path="/poster.jpg",
        shared_managed=True,
    ) == (False, "shared")


def test_automatic_relaxed_candidate_never_replaces_existing_artwork(tmp_path):
    destination = tmp_path / "poster.jpg"
    destination.write_bytes(b"manual-artwork")
    config = {"assets": {"update_policy": "overwrite"}}

    allowed = builder.protected_asset_destination(
        config,
        "movie:plex:1",
        destination,
        "poster",
        media_type="Movie",
        full_title="Example (2024)",
        tmdb_id="100",
        source_path="/relaxed-poster.jpg",
        automatic_relaxed=True,
    )

    assert allowed == (False, "automatic_relaxed_existing_protected")
    assert destination.read_bytes() == b"manual-artwork"


def test_exact_tmdb_asset_adoption_preserves_existing_file(monkeypatch, tmp_path):
    config = build_config(tmp_path)
    config["assets"]["update_policy"] = "managed"
    destination = tmp_path / "existing" / "poster.jpg"
    destination.parent.mkdir()
    destination.write_bytes(b"same-selected-tmdb-image")
    destination.chmod(0o664)
    original = destination.stat()
    cache_calls = []

    async def download(_config, _source, save_path, **_kwargs):
        save_path.write_bytes(destination.read_bytes())
        return True, 200, None

    async def cache_write(*args, **kwargs):
        cache_calls.append((args, kwargs))

    monkeypatch.setattr(builder, "download_poster", download)
    monkeypatch.setattr(builder, "meta_cache_async", cache_write)

    adopted = asyncio.run(
        builder.adopt_exact_tmdb_asset(
            config,
            movie_meta(),
            "movie:plex:m1",
            destination,
            {"file_path": "/poster.jpg", "vote_average": 8},
            object(),
            protection_status="no_ownership_record",
            media_type="movie",
            log_media_type="Movie",
            full_title="Example Movie (2020)",
            tmdb_id="100",
            title="Example Movie",
            year=2020,
            asset_type="poster",
        )
    )

    current = destination.stat()
    assert adopted is True
    assert destination.read_bytes() == b"same-selected-tmdb-image"
    assert current.st_ino == original.st_ino
    assert current.st_mtime_ns == original.st_mtime_ns
    assert current.st_mode == original.st_mode
    assert cache_calls[-1][1]["poster_path"] == str(destination.resolve())
    assert cache_calls[-1][1]["poster_checksum"] == builder.sha256_file(destination)
    assert cache_calls[-1][1]["poster_source_path"] == "/poster.jpg"
    assert not list((tmp_path / "assets" / "movie").glob("temp_*.jpg"))


def test_different_tmdb_asset_is_observed_but_not_adopted(monkeypatch, tmp_path):
    config = build_config(tmp_path)
    config["assets"]["update_policy"] = "managed"
    destination = tmp_path / "existing" / "poster.jpg"
    destination.parent.mkdir()
    destination.write_bytes(b"manual-artwork")
    original = destination.stat()
    cache_calls = []

    async def download(_config, _source, save_path, **_kwargs):
        save_path.write_bytes(b"different-tmdb-artwork")
        return True, 200, None

    async def cache_write(*args, **kwargs):
        cache_calls.append((args, kwargs))

    monkeypatch.setattr(builder, "download_poster", download)
    monkeypatch.setattr(builder, "meta_cache_async", cache_write)

    adopted = asyncio.run(
        builder.adopt_exact_tmdb_asset(
            config,
            movie_meta(),
            "movie:plex:m1",
            destination,
            {"file_path": "/poster.jpg", "vote_average": 8},
            object(),
            protection_status="missing_checksum",
            media_type="movie",
            log_media_type="Movie",
            full_title="Example Movie (2020)",
            tmdb_id="100",
            title="Example Movie",
            year=2020,
            asset_type="poster",
        )
    )

    current = destination.stat()
    assert adopted is False
    assert destination.read_bytes() == b"manual-artwork"
    assert current.st_ino == original.st_ino
    assert current.st_mtime_ns == original.st_mtime_ns
    assert cache_calls[-1][1]["poster_checked"] is True
    assert "poster_path" not in cache_calls[-1][1]
    assert "poster_checksum" not in cache_calls[-1][1]


def test_asset_adoption_reports_disk_pressure_as_deferred(monkeypatch, tmp_path):
    config = build_config(tmp_path)
    config["assets"]["update_policy"] = "managed"
    destination = tmp_path / "existing" / "poster.jpg"
    destination.parent.mkdir()
    destination.write_bytes(b"existing")
    cache_calls = []

    async def cache_write(*args, **kwargs):
        cache_calls.append((args, kwargs))

    monkeypatch.setattr(builder, "_asset_temp_path_or_defer", lambda *_args: None)
    monkeypatch.setattr(builder, "meta_cache_async", cache_write)

    adopted = asyncio.run(
        builder.adopt_exact_tmdb_asset(
            config,
            movie_meta(),
            "movie:plex:m1",
            destination,
            {"file_path": "/poster.jpg", "vote_average": 8},
            object(),
            protection_status="no_ownership_record",
            media_type="movie",
            log_media_type="Movie",
            full_title="Example Movie (2020)",
            tmdb_id="100",
            title="Example Movie",
            year=2020,
            asset_type="poster",
        )
    )

    assert adopted is None
    assert destination.read_bytes() == b"existing"
    assert cache_calls == []


def test_cached_source_skip_requires_verified_managed_status(
    monkeypatch, tmp_path
):
    destination = tmp_path / "poster.jpg"
    destination.write_bytes(b"artwork")
    monkeypatch.setattr(
        builder,
        "load_cache",
        lambda: {"movie": {"poster_source_path": "/poster.jpg"}},
    )

    assert builder.managed_source_matches(
        "managed", "movie", "/poster.jpg", destination, "poster"
    )
    assert not builder.managed_source_matches(
        "managed", "movie", "/different.jpg", destination, "poster"
    )
    assert not builder.managed_source_matches(
        "overwrite", "movie", "/poster.jpg", destination, "poster"
    )
    assert not builder.managed_source_matches(
        "no_ownership_record", "movie", "/poster.jpg", destination, "poster"
    )


def test_cached_source_is_downloaded_again_when_bounded_verification_is_due(
    monkeypatch, tmp_path
):
    destination = tmp_path / "poster.jpg"
    destination.write_bytes(b"artwork")
    config = build_config(tmp_path)
    config["image_upgrades"] = {
        "default_days": 30,
        "movie_days": 30,
    }
    monkeypatch.setattr(
        builder,
        "load_cache",
        lambda: {
            "movie": {
                "poster_source_path": "/poster.jpg",
                "poster_last_upgraded": "2020-01-01T00:00:00+00:00",
            }
        },
    )

    assert not builder.managed_source_matches(
        "managed",
        "movie",
        "/poster.jpg",
        destination,
        "poster",
        config=config,
        media_type="movie",
    )


def movie_meta():
    return {
        "library_type": "movie",
        "title": "Example Movie",
        "year": 2020,
        "ratingKey": "m1",
        "tmdb_id": "100",
        "imdb_id": "tt100",
        "movie_path": "Example Movie (2020)",
        "movie_dir": "/media/Example Movie (2020)",
        "edition_title": None,
    }


def test_movie_editions_share_managed_artwork_without_duplicate_writes(
    monkeypatch, tmp_path
):
    cache = {}
    downloads = []

    async def cache_write(
        cache_key, tmdb_id, title, year, media_type, **kwargs
    ):
        entry = cache.setdefault(cache_key, {})
        entry.update(
            {
                "tmdb_id": tmdb_id,
                "title": title,
                "year": year,
                "media_type": media_type,
            }
        )
        entry.update(
            {
                key: value
                for key, value in kwargs.items()
                if key
                not in {
                    "update_timestamp",
                    "poster_checked",
                    "background_checked",
                    "poster_upgraded",
                    "background_upgraded",
                }
            }
        )

    async def download(_config, image_path, save_path, **_kwargs):
        downloads.append(image_path)
        save_path.write_bytes(image_path.encode())
        return True, 200, None

    def write_allowed(_config, cache_key, asset_path, asset_type, **_kwargs):
        if not asset_path.exists():
            return True, "missing"
        entry = cache.get(cache_key, {})
        expected_path = entry.get(f"{asset_type}_path")
        expected_checksum = entry.get(f"{asset_type}_checksum")
        if (
            expected_path
            and expected_checksum
            and normalize_destination(expected_path)
            == normalize_destination(asset_path)
            and expected_checksum == builder.sha256_file(asset_path)
        ):
            return True, "managed"
        return False, "unmanaged"

    monkeypatch.setattr(builder, "load_cache", lambda: cache)
    monkeypatch.setattr(builder, "meta_cache_async", cache_write)
    monkeypatch.setattr(builder, "download_poster", download)
    monkeypatch.setattr(builder, "asset_write_allowed", write_allowed)
    monkeypatch.setattr(
        builder,
        "smart_asset_upgrade",
        lambda *_args, **_kwargs: (True, "NO_EXISTING_ASSET", {}),
    )
    tmdb_response_cache["movie/100"] = movie_details()

    theatrical = movie_meta()
    theatrical.update(
        {
            "ratingKey": "1",
            "edition_title": "Theatrical",
            "requires_unique_key": True,
        }
    )
    directors_cut = movie_meta()
    directors_cut.update(
        {
            "ratingKey": "2",
            "edition_title": "Director's Cut",
            "requires_unique_key": True,
        }
    )
    config = build_config(tmp_path)

    async def build_editions():
        return await asyncio.gather(
            builder.build_movie(
                config,
                {"metadata": {}},
                feature_flags=feature_flags(season=False),
                meta=theatrical,
                session=object(),
            ),
            builder.build_movie(
                config,
                {"metadata": {}},
                feature_flags=feature_flags(season=False),
                meta=directors_cut,
                session=object(),
            ),
        )

    first, second = asyncio.run(build_editions())

    assert first["poster_action"] == "downloaded"
    assert first["background_action"] == "downloaded"
    assert second["poster_action"] == "skipped"
    assert second["background_action"] == "skipped"
    assert downloads.count("/poster.jpg") == 1
    assert downloads.count("/background.jpg") == 1
    for cache_key in ("movie:plex:1", "movie:plex:2"):
        assert cache[cache_key]["poster_path"].endswith("/poster.jpg")
        assert cache[cache_key]["background_path"].endswith("/fanart.jpg")
        assert len(cache[cache_key]["poster_checksum"]) == 64
        assert len(cache[cache_key]["background_checksum"]) == 64


def movie_details():
    return {
        "release_dates": {
            "results": [
                {
                    "iso_3166_1": "US",
                    "release_dates": [{"certification": "PG-13"}],
                }
            ]
        },
        "genres": [{"name": "Drama"}],
        "production_companies": [{"name": "Studio"}],
        "production_countries": [{"iso_3166_1": "US"}],
        "belongs_to_collection": {"id": 5, "name": "Example Collection"},
        "credits": {
            "crew": [
                {"job": "Director", "name": "Director"},
                {"job": "Writer", "name": "Writer"},
                {"job": "Producer", "name": "Producer"},
            ],
            "cast": [{"name": "Actor"}],
        },
        "images": {
            "posters": [
                {
                    "iso_639_1": "en",
                    "vote_average": 8,
                    "width": 1200,
                    "height": 1800,
                    "file_path": "/poster.jpg",
                }
            ],
            "backdrops": [
                {
                    "vote_average": 8,
                    "width": 1920,
                    "height": 1080,
                    "file_path": "/background.jpg",
                }
            ],
        },
        "original_title": "Original Movie",
        "release_date": "2020-01-02",
        "runtime": 121,
        "tagline": "Tagline",
        "overview": "Summary",
    }


def tv_meta():
    return {
        "library_type": "tv",
        "title": "Example Show",
        "year": 2021,
        "ratingKey": "s1",
        "tmdb_id": "200",
        "tvdb_id": "300",
        "imdb_id": "tt200",
        "show_path": "Example Show (2021)",
        "show_dir": "/media/Example Show (2021)",
        "seasons_episodes": {0: [1], 1: [1]},
    }


def tv_details():
    return {
        "content_ratings": {
            "results": [{"iso_3166_1": "US", "rating": "TV-14"}]
        },
        "genres": [{"name": "Drama"}],
        "networks": [{"name": "Network"}],
        "origin_country": ["US"],
        "credits": {"crew": [{"job": "Director", "name": "Show Director"}]},
        "images": {
            "posters": [
                {
                    "iso_639_1": "en",
                    "vote_average": 8,
                    "width": 1200,
                    "height": 1800,
                    "file_path": "/show-poster.jpg",
                }
            ],
            "backdrops": [
                {
                    "vote_average": 8,
                    "width": 1920,
                    "height": 1080,
                    "file_path": "/show-background.jpg",
                }
            ],
        },
        "seasons": [{"season_number": 0}, {"season_number": 1}],
        "original_name": "Original Show",
        "first_air_date": "2021-01-02",
        "tagline": "Show tagline",
        "overview": "Show summary",
    }


def season_details(number):
    return {
        "air_date": f"202{number}-01-01",
        "credits": {"crew": [{"job": "Writer", "name": "Season Writer"}]},
        "images": {
            "posters": [
                {
                    "iso_639_1": "en",
                    "vote_average": 7,
                    "width": 1200,
                    "height": 1800,
                    "file_path": f"/season-{number}.jpg",
                }
            ]
        },
        "episodes": [
            {
                "episode_number": 1,
                "name": f"Episode {number}",
                "air_date": f"202{number}-01-02",
                "overview": "Episode summary",
                "crew": [{"job": "Director", "name": "Episode Director"}],
            },
            {"episode_number": 99, "name": "Not in Plex", "crew": []},
        ],
    }


@pytest.fixture(autouse=True)
def isolated_tmdb_cache(tmp_path, monkeypatch):
    tmdb_response_cache.configure(tmp_path / "tmdb-cache.json")
    tmdb_response_cache.clear()

    async def cached_request(_config, endpoint, **_kwargs):
        return tmdb_response_cache.get(endpoint)

    monkeypatch.setattr(builder, "tmdb_api_request", cached_request)
    yield
    tmdb_response_cache.clear()


def install_successful_asset_mocks(monkeypatch):
    cache_calls = []

    async def cache_write(*args, **kwargs):
        cache_calls.append((args, kwargs))

    async def download(_config, image_path, save_path, **_kwargs):
        save_path.write_bytes(image_path.encode())
        return True, 200, None

    monkeypatch.setattr(builder, "meta_cache_async", cache_write)
    monkeypatch.setattr(builder, "download_poster", download)
    monkeypatch.setattr(
        builder,
        "smart_asset_upgrade",
        lambda *_args, **_kwargs: (True, "NO_EXISTING_ASSET", {}),
    )
    monkeypatch.setattr(
        builder,
        "smart_season_asset_upgrade",
        lambda *_args, **_kwargs: (True, "NO_EXISTING_ASSET_SEASON", {}),
    )
    return cache_calls


def test_movie_builder_writes_enhanced_metadata_and_both_assets(monkeypatch, tmp_path):
    cache_calls = install_successful_asset_mocks(monkeypatch)
    tmdb_response_cache["movie/100"] = movie_details()
    consolidated = {"metadata": {}}
    existing_assets = set()

    result = asyncio.run(
        builder.build_movie(
            build_config(tmp_path),
            consolidated,
            feature_flags=feature_flags(),
            existing_assets=existing_assets,
            meta=movie_meta(),
            session=object(),
        )
    )

    entry = consolidated["metadata"]["Example Movie (2020)"]
    assert entry["content_rating"] == "PG-13"
    assert "cast" not in entry
    assert "cast.sync" not in entry
    assert "runtime" not in entry
    assert entry["director"] == ["Director"]
    assert entry["writer"] == ["Writer"]
    assert entry["producer"] == ["Producer"]
    assert result["metadata_action"] == "downloaded"
    assert result["poster_action"] == "downloaded"
    assert result["background_action"] == "downloaded"
    assert len(existing_assets) == 2
    assert all(tmp_path in path.parents for path in map(type(tmp_path), existing_assets))
    assert cache_calls
    poster_cache = next(
        kwargs for _, kwargs in cache_calls if kwargs.get("poster_path")
    )
    background_cache = next(
        kwargs for _, kwargs in cache_calls if kwargs.get("background_path")
    )
    assert len(poster_cache["poster_checksum"]) == 64
    assert len(background_cache["background_checksum"]) == 64


def test_movie_builder_accepts_tmdb_year_from_terminal_plex_title(
    monkeypatch, tmp_path
):
    cache_calls = install_successful_asset_mocks(monkeypatch)
    details = movie_details()
    details.update(
        {
            "title": "Monster",
            "original_title": "Monster",
            "release_date": "2022-05-01",
        }
    )
    tmdb_response_cache["movie/100"] = details
    meta = movie_meta()
    meta.update(
        {
            "title": "Monster (2022)",
            "year": 2024,
            "movie_path": "Monster (2022)",
        }
    )
    consolidated = {"metadata": {}}

    result = asyncio.run(
        builder.build_movie(
            build_config(tmp_path),
            consolidated,
            feature_flags=feature_flags(
                poster=False, background=False, season=False
            ),
            meta=meta,
            session=object(),
        )
    )

    assert result["metadata_action"] == "downloaded"
    assert next(iter(consolidated["metadata"].values()))["match"]["mapping_id"] == 100
    assert cache_calls


def test_builders_apply_per_type_upgrade_intervals_and_record_checks(
    monkeypatch, tmp_path
):
    cache_calls = install_successful_asset_mocks(monkeypatch)
    asset_decisions = []
    season_decisions = []

    def asset_decision(*_args, **kwargs):
        asset_decisions.append(kwargs)
        return True, "NO_EXISTING_ASSET", {}

    def season_decision(*_args, **kwargs):
        season_decisions.append(kwargs)
        return True, "NO_EXISTING_ASSET_SEASON", {}

    monkeypatch.setattr(builder, "smart_asset_upgrade", asset_decision)
    monkeypatch.setattr(builder, "smart_season_asset_upgrade", season_decision)
    tmdb_response_cache["movie/100"] = movie_details()
    tmdb_response_cache["tv/200"] = tv_details()
    tmdb_response_cache["tv/200/season/0"] = season_details(0)
    tmdb_response_cache["tv/200/season/1"] = season_details(1)
    config = build_config(tmp_path)
    config["image_upgrades"] = {
        "default_days": 30,
        "movie_days": 30,
        "series_days": 15,
        "season_days": 7,
    }

    asyncio.run(
        builder.build_movie(
            config,
            {"metadata": {}},
            feature_flags=feature_flags(),
            meta=movie_meta(),
            session=object(),
        )
    )
    movie_decisions = list(asset_decisions)
    asset_decisions.clear()
    asyncio.run(
        builder.build_tv(
            config,
            {"metadata": {}},
            feature_flags=feature_flags(),
            meta=tv_meta(),
            session=object(),
        )
    )

    assert {call["stale_days"] for call in movie_decisions} == {30}
    assert {call["stale_days"] for call in asset_decisions} == {15}
    assert {call["stale_days"] for call in season_decisions} == {7}
    assert any(call.get("poster_checked") for _, call in cache_calls)
    assert any(call.get("background_checked") for _, call in cache_calls)
    assert any(call.get("season_checked") for _, call in cache_calls)
    assert any(call.get("poster_upgraded") for _, call in cache_calls)
    assert any(call.get("background_upgraded") for _, call in cache_calls)
    assert sum(bool(call.get("season_upgraded")) for _, call in cache_calls) == 1
    assert any(call.get("season_upgraded") == 0 for _, call in cache_calls)
    assert all(
        len(call[checksum_field]) == 64
        for _, call in cache_calls
        for path_field, checksum_field in (
            ("poster_path", "poster_checksum"),
            ("background_path", "background_checksum"),
            ("season_path", "season_checksum"),
        )
        if call.get(path_field)
    )


def test_movie_builder_unchanged_metadata_preserves_cache_identity(
    monkeypatch, tmp_path
):
    from helper.performance import PerformanceTracker

    calls = []

    async def cache_write(*args, **kwargs):
        calls.append(kwargs)

    monkeypatch.setattr(builder, "meta_cache_async", cache_write)
    tmdb_response_cache["movie/100"] = movie_details()
    config = build_config(tmp_path)
    flags = feature_flags(poster=False, season=False, background=False)
    first = {"metadata": {}}
    asyncio.run(builder.build_movie(config, first, feature_flags=flags, meta=movie_meta()))
    calls.clear()

    result = asyncio.run(
        builder.build_movie(
            config,
            {"metadata": {}},
            feature_flags=flags,
            existing_yaml_data=first,
            meta=movie_meta(),
        )
    )

    assert result["metadata_action"] == "skipped"
    assert result["metadata_changes"] == []
    assert calls[-1]["update_timestamp"] is False

    config["_performance_tracker"] = tracker = PerformanceTracker()
    tmdb_response_cache["movie/100"] = {**movie_details(), "overview": ""}
    output = {"metadata": {}}
    asyncio.run(
        builder.build_movie(config, output, feature_flags=flags, existing_yaml_data=first, meta=movie_meta())
    )
    counters = tracker.snapshot()["counters"]
    assert counters["tmdb_movie_provider_missing_fields"] >= 1
    assert counters["tmdb_movie_existing_fields_preserved"] >= 1


def test_tv_partial_tmdb_failure_preserves_existing_season_and_manual_fields(
    monkeypatch, tmp_path
):
    install_successful_asset_mocks(monkeypatch)
    tmdb_response_cache["tv/200"] = tv_details()
    tmdb_response_cache["tv/200/season/0"] = season_details(0)

    async def no_episode_group(*_args, **_kwargs):
        return None

    monkeypatch.setattr(builder, "resolve_episode_group_mapping", no_episode_group)
    existing = {
        "metadata": {
            "Example Show (2021)": {
                "match": {"mapping_id": 300},
                "manual_field": "keep",
                "country.sync": ["United States of America"],
                "seasons": {
                    0: {"episodes": {1: {"summary": "Old special"}}},
                    1: {
                        "title": "Keep failed season",
                        "episodes": {1: {"summary": "Keep failed episode"}},
                    },
                    2: {"title": "No longer in Plex", "episodes": {}},
                },
            }
        }
    }
    consolidated = copy.deepcopy(existing)

    result = asyncio.run(
        builder.build_tv(
            build_config(tmp_path),
            consolidated,
            existing_yaml_data=existing,
            feature_flags=feature_flags(
                poster=False, season=False, background=False
            ),
            meta=tv_meta(),
            session=object(),
        )
    )

    entry = consolidated["metadata"]["Example Show (2021)"]
    assert result["metadata_action"] == "failed"
    assert "Season data unavailable: 1" in result["metadata_failure_reason"]
    assert entry["manual_field"] == "keep"
    assert "country.sync" not in entry
    assert set(entry["seasons"]) == {0, 1}
    assert entry["seasons"][1]["title"] == "Keep failed season"
    assert entry["seasons"][1]["episodes"][1]["summary"] == "Keep failed episode"


def test_tv_builder_maps_provider_split_anthology_seasons(tmp_path):
    meta = tv_meta()
    meta.update(
        {
            "title": "The Haunting",
            "year": 2018,
            "tmdb_id": "72844",
            "tvdb_id": "345246",
            "seasons_episodes": {1: [1], 2: [1]},
        }
    )
    details = tv_details()
    details.update(
        {
            "name": "The Haunting of Hill House",
            "original_name": "The Haunting of Hill House",
            "first_air_date": "2018-10-12",
            "seasons": [{"season_number": 1}],
        }
    )
    tmdb_response_cache["tv/72844"] = details
    tmdb_response_cache["tv/72844/season/1"] = season_details(1)
    bly_manor = season_details(1)
    bly_manor["name"] = "The Haunting of Bly Manor"
    bly_manor["episodes"][0]["name"] = "The Great Good Place"
    tmdb_response_cache["tv/109958/season/1"] = bly_manor

    consolidated = {"metadata": {}}
    result = asyncio.run(
        builder.build_tv(
            build_config(tmp_path),
            consolidated,
            feature_flags=feature_flags(
                poster=False, season=False, background=False
            ),
            meta=meta,
            session=object(),
        )
    )

    seasons = consolidated["metadata"]["The Haunting (2018)"]["seasons"]
    assert result["metadata_action"] == "downloaded"
    assert seasons[1]["episodes"][1]["title"] == "Episode 1"
    assert seasons[2]["title"] == "The Haunting of Bly Manor"
    assert seasons[2]["episodes"][1]["title"] == "The Great Good Place"
    assert "summary" not in consolidated["metadata"]["The Haunting (2018)"]


def test_tv_builder_treats_future_tmdb_episode_as_pending(tmp_path):
    meta = tv_meta()
    meta["seasons_episodes"] = {1: [1, 2]}
    details = tv_details()
    details["seasons"] = [{"season_number": 1}]
    tmdb_response_cache["tv/200"] = details
    pending = season_details(1)
    pending["episodes"] = [pending["episodes"][0]]
    tmdb_response_cache["tv/200/season/1"] = pending

    result = asyncio.run(
        builder.build_tv(
            build_config(tmp_path),
            {"metadata": {}},
            feature_flags=feature_flags(
                poster=False, season=False, background=False
            ),
            meta=meta,
            session=object(),
        )
    )

    assert result["metadata_action"] == "downloaded"
    assert result["is_complete"] is True
    assert result["metadata_pending_count"] == 1


def test_tv_builder_treats_announced_empty_season_as_pending(tmp_path):
    meta = tv_meta()
    meta["seasons_episodes"] = {2: [1]}
    details = tv_details()
    details["seasons"] = [{"season_number": 2}]
    tmdb_response_cache["tv/200"] = details
    announced = season_details(2)
    announced["episodes"] = []
    tmdb_response_cache["tv/200/season/2"] = announced

    result = asyncio.run(
        builder.build_tv(
            build_config(tmp_path),
            {"metadata": {}},
            feature_flags=feature_flags(
                poster=False, season=False, background=False
            ),
            meta=meta,
            session=object(),
        )
    )

    assert result["metadata_action"] == "downloaded"
    assert result["is_complete"] is True
    assert result["metadata_pending_count"] == 1


def test_tv_builder_applies_explicit_episode_number_override(tmp_path):
    meta = tv_meta()
    meta["seasons_episodes"] = {1: [1]}
    details = tv_details()
    details["seasons"] = [{"season_number": 1}]
    tmdb_response_cache["tv/200"] = details
    tmdb_response_cache["tv/200/season/1"] = season_details(1)
    target = season_details(2)
    target["episodes"] = [
        {
            "episode_number": 3,
            "name": "Mapped Episode",
            "air_date": "2022-03-04",
            "overview": "Mapped summary",
            "crew": [],
        }
    ]
    tmdb_response_cache["tv/200/season/2"] = target
    config = build_config(tmp_path)
    config["tmdb"]["episode_overrides"] = {
        "tvdb:300": {"S01E01": "S02E03"}
    }
    consolidated = {"metadata": {}}

    result = asyncio.run(
        builder.build_tv(
            config,
            consolidated,
            feature_flags=feature_flags(
                poster=False, season=False, background=False
            ),
            meta=meta,
            session=object(),
        )
    )

    generated = consolidated["metadata"]["Example Show (2021)"]
    assert generated["seasons"][1]["episodes"][1]["title"] == "Mapped Episode"
    assert result["metadata_pending_count"] == 0


def test_split_series_preserve_policy_reports_missing_top_level_artwork(tmp_path):
    meta = tv_meta()
    meta.update(
        {
            "title": "The Haunting",
            "year": 2018,
            "tmdb_id": "72844",
            "tvdb_id": "345246",
            "seasons_episodes": {1: [1]},
        }
    )
    details = tv_details()
    details.update(
        {
            "name": "The Haunting of Hill House",
            "first_air_date": "2018-10-12",
            "seasons": [{"season_number": 1}],
        }
    )
    tmdb_response_cache["tv/72844"] = details

    config = build_config(tmp_path)
    config["_artwork_gaps"] = []
    result = asyncio.run(
        builder.build_tv(
            config,
            {"metadata": {}},
            feature_flags=feature_flags(
                metadata_basic=False,
                metadata_enhanced=False,
                poster=True,
                season=False,
                background=True,
            ),
            meta=meta,
            session=object(),
        )
    )

    assert result["poster_action"] == "policy_missing"
    assert result["background_action"] == "policy_missing"
    assert {gap["asset_type"] for gap in config["_artwork_gaps"]} == {
        "poster",
        "background",
    }
    assert all(
        gap["category"] == "policy_preserved_missing"
        for gap in config["_artwork_gaps"]
    )


def test_tmdb_details_recovery_replaces_external_id_conflict(monkeypatch):
    async def request(_config, endpoint, **_kwargs):
        if endpoint == "movie/100":
            return {"external_ids": {"imdb_id": "tt-wrong"}}
        if endpoint == "movie/101":
            return {"external_ids": {"imdb_id": "tt-right"}}
        raise AssertionError(endpoint)

    async def resolve(*_args, **kwargs):
        assert kwargs["excluded_ids"] == {"100"}
        return "101"

    monkeypatch.setattr(builder, "tmdb_api_request", request)
    monkeypatch.setattr(builder, "resolve_tmdb_id", resolve)

    resolved, details, recovered = asyncio.run(
        builder.tmdb_details_with_recovery(
            {}, "movie", "100", imdb_id="tt-right", session=object()
        )
    )

    assert resolved == "101"
    assert recovered == "100"
    assert details["external_ids"]["imdb_id"] == "tt-right"


def test_movie_builder_dry_run_and_missing_identifiers_do_not_write_cache(
    monkeypatch, tmp_path
):
    calls = []

    async def cache_write(*_args, **_kwargs):
        calls.append(True)

    monkeypatch.setattr(builder, "meta_cache_async", cache_write)
    tmdb_response_cache["movie/100"] = movie_details()
    flags = feature_flags(dry_run=True)
    result = asyncio.run(
        builder.build_movie(
            build_config(tmp_path),
            {"metadata": {}},
            feature_flags=flags,
            meta=movie_meta(),
        )
    )
    missing = movie_meta()
    missing.update({"tmdb_id": None, "imdb_id": None})

    assert result["poster_action"] == "skipped"
    assert result["background_action"] == "skipped"
    assert calls == []
    missing_result = asyncio.run(
        builder.build_movie(
            build_config(tmp_path),
            {"metadata": {}},
            feature_flags=feature_flags(),
            meta=missing,
        )
    )
    assert missing_result["metadata_action"] == "failed"


def test_movie_builder_handles_invalid_tmdb_and_asset_download_failure(
    monkeypatch, tmp_path
):
    async def no_details(*_args, **_kwargs):
        return None

    monkeypatch.setattr(builder, "tmdb_api_request", no_details)
    invalid_result = asyncio.run(
        builder.build_movie(
            build_config(tmp_path),
            {"metadata": {}},
            feature_flags=feature_flags(),
            meta=movie_meta(),
        )
    )
    assert invalid_result["metadata_action"] == "failed"

    tmdb_response_cache["movie/100"] = movie_details()

    async def cached_details(_config, endpoint, **_kwargs):
        return tmdb_response_cache.get(endpoint)

    monkeypatch.setattr(builder, "tmdb_api_request", cached_details)

    async def no_cache(*_args, **_kwargs):
        return None

    async def failed_download(*_args, **_kwargs):
        return False, 503, "unavailable"

    monkeypatch.setattr(builder, "meta_cache_async", no_cache)
    monkeypatch.setattr(builder, "download_poster", failed_download)
    result = asyncio.run(
        builder.build_movie(
            build_config(tmp_path),
            {"metadata": {}},
            feature_flags=feature_flags(),
            meta=movie_meta(),
            session=object(),
        )
    )
    assert result["poster_action"] == "failed"
    assert result["background_action"] == "failed"


@pytest.mark.parametrize("missing_output_path", [True, False])
def test_movie_builder_preserves_metadata_when_asset_destination_is_unavailable(
    monkeypatch, tmp_path, missing_output_path
):
    async def no_cache(*_args, **_kwargs):
        return None

    monkeypatch.setattr(builder, "meta_cache_async", no_cache)
    tmdb_response_cache["movie/100"] = movie_details()
    meta = movie_meta()
    if missing_output_path:
        meta["movie_path"] = None
    else:
        monkeypatch.setattr(builder, "get_asset_path", lambda *_args, **_kwargs: None)

    result = asyncio.run(
        builder.build_movie(
            build_config(tmp_path),
            {"metadata": {}},
            feature_flags=feature_flags(
                metadata_basic=False,
                metadata_enhanced=False,
                season=False,
            ),
            meta=meta,
            session=object(),
        )
    )

    assert result["metadata_action"] == "not_due"
    assert result["poster_action"] == "failed"
    assert result["background_action"] == "failed"


def test_movie_builder_recovers_stale_tmdb_id_from_imdb(monkeypatch, tmp_path):
    cache_calls = install_successful_asset_mocks(monkeypatch)
    tmdb_response_cache["movie/101"] = movie_details()

    async def resolve(_config, _media_type, tmdb_id=None, **_kwargs):
        return str(tmdb_id) if tmdb_id is not None else "101"

    monkeypatch.setattr(builder, "resolve_tmdb_id", resolve)
    meta = movie_meta()
    consolidated = {"metadata": {}}

    result = asyncio.run(
        builder.build_movie(
            build_config(tmp_path),
            consolidated,
            feature_flags=feature_flags(poster=False, background=False),
            meta=meta,
            session=object(),
        )
    )

    assert result["metadata_action"] == "downloaded"
    assert meta["tmdb_id"] == "101"
    assert meta["plex_tmdb_id"] == "100"
    assert consolidated["metadata"]["Example Movie (2020)"]["match"][
        "mapping_id"
    ] == 101
    assert any(
        kwargs.get("tmdb_recovery_source_id") == "100"
        for _, kwargs in cache_calls
    )


def test_tv_builder_writes_specials_episodes_and_all_assets(monkeypatch, tmp_path):
    install_successful_asset_mocks(monkeypatch)
    tmdb_response_cache["tv/200"] = tv_details()
    tmdb_response_cache["tv/200/season/0"] = season_details(0)
    tmdb_response_cache["tv/200/season/1"] = season_details(1)
    consolidated = {"metadata": {}}
    existing_assets = set()

    result = asyncio.run(
        builder.build_tv(
            build_config(tmp_path),
            consolidated,
            feature_flags=feature_flags(),
            existing_assets=existing_assets,
            meta=tv_meta(),
            session=object(),
        )
    )

    entry = consolidated["metadata"]["Example Show (2021)"]
    assert set(entry["seasons"]) == {0, 1}
    assert entry["seasons"][0]["episodes"][1]["title"] == "Episode 0"
    assert 99 not in entry["seasons"][0]["episodes"]
    assert result["poster_action"] == "downloaded"
    assert result["background_action"] == "downloaded"
    assert result["season_poster_actions"] == {0: "downloaded", 1: "downloaded"}
    assert len(existing_assets) == 4


def test_tv_builder_limits_season_artwork_to_authoritative_plex_inventory(
    monkeypatch, tmp_path
):
    install_successful_asset_mocks(monkeypatch)
    details = tv_details()
    details["seasons"] = [
        {"season_number": 0},
        {"season_number": 1},
        {"season_number": 2},
    ]
    tmdb_response_cache["tv/200"] = details
    tmdb_response_cache["tv/200/season/1"] = season_details(1)
    meta = tv_meta()
    meta["plex_seasons"] = [1]
    meta["seasons_episodes"] = {1: [1]}

    result = asyncio.run(
        builder.build_tv(
            build_config(tmp_path),
            {"metadata": {}},
            feature_flags=feature_flags(
                metadata_basic=False,
                metadata_enhanced=False,
                poster=False,
                background=False,
                season=True,
            ),
            existing_assets=set(),
            meta=meta,
            session=object(),
        )
    )

    assert result["season_poster_actions"] == {1: "downloaded"}
    assert set(result["season_posters"]) == {1}


def test_tv_builder_uses_plex_season_artwork_when_tmdb_season_is_unavailable(
    monkeypatch, tmp_path
):
    install_successful_asset_mocks(monkeypatch)
    tmdb_response_cache["tv/200"] = tv_details()

    async def no_fanart(*_args, **_kwargs):
        return []

    monkeypatch.setattr(builder, "fanart_artwork_candidates", no_fanart)
    meta = tv_meta()
    meta["plex_seasons"] = [0]
    meta["seasons_episodes"] = {0: [1]}
    meta["plex_artwork"] = {
        "seasons": {0: "/library/metadata/season-0/thumb"}
    }

    result = asyncio.run(
        builder.build_tv(
            build_config(tmp_path),
            {"metadata": {}},
            feature_flags=feature_flags(
                metadata_basic=False,
                metadata_enhanced=False,
                poster=False,
                background=False,
                season=True,
            ),
            existing_assets=set(),
            meta=meta,
            session=object(),
        )
    )

    assert result["season_poster_actions"] == {0: "downloaded"}
    assert result["season_artwork_providers"] == {0: "plex"}


def test_episode_crew_uses_only_episode_credits_and_preserves_missing_values(
    monkeypatch, tmp_path
):
    async def no_cache(*_args, **_kwargs):
        return None

    monkeypatch.setattr(builder, "meta_cache_async", no_cache)
    tmdb_response_cache["tv/200"] = tv_details()
    special = season_details(0)
    special["credits"] = {
        "crew": [
            {"job": "Director", "name": "Season Director"},
            {"job": "Writer", "name": "Season Writer"},
        ]
    }
    special["episodes"][0]["crew"] = []
    tmdb_response_cache["tv/200/season/0"] = special
    tmdb_response_cache["tv/200/season/1"] = season_details(1)
    existing = {
        "metadata": {
            "Example Show (2021)": {
                "seasons": {
                    0: {
                        "episodes": {
                            1: {
                                "director": ["Existing Director"],
                                "writer": ["Existing Writer"],
                            }
                        }
                    }
                }
            }
        }
    }
    consolidated = {"metadata": {}}

    asyncio.run(
        builder.build_tv(
            build_config(tmp_path),
            consolidated,
            feature_flags=feature_flags(
                poster=False, background=False, season=False
            ),
            existing_yaml_data=existing,
            meta=tv_meta(),
            session=object(),
        )
    )

    episode = consolidated["metadata"]["Example Show (2021)"]["seasons"][0][
        "episodes"
    ][1]
    assert episode["director"] == ["Existing Director"]
    assert episode["writer"] == ["Existing Writer"]
    assert "Season Director" not in repr(episode)
    assert "Season Writer" not in repr(episode)


def test_crew_names_excludes_assistants_and_deduplicates_in_order():
    crew = [
        {"job": "Director", "name": "Jane Doe"},
        {"job": "Assistant Director", "name": "Assistant"},
        {"job": "Co-Director", "name": "John Doe"},
        {"job": "Director", "name": "jane doe"},
    ]

    assert builder._crew_names(crew, {"Director", "Co-Director"}) == [
        "Jane Doe",
        "John Doe",
    ]


def test_tv_builder_uses_production_company_when_network_is_missing(
    monkeypatch, tmp_path
):
    install_successful_asset_mocks(monkeypatch)
    details = tv_details()
    details["networks"] = []
    details["production_companies"] = [{"name": "Fallback Studio"}]
    tmdb_response_cache["tv/200"] = details
    tmdb_response_cache["tv/200/season/0"] = season_details(0)
    tmdb_response_cache["tv/200/season/1"] = season_details(1)
    consolidated = {"metadata": {}}

    asyncio.run(
        builder.build_tv(
            build_config(tmp_path),
            consolidated,
            feature_flags=feature_flags(
                poster=False, background=False, season=False
            ),
            meta=tv_meta(),
            session=object(),
        )
    )

    assert consolidated["metadata"]["Example Show (2021)"]["studio"] == (
        "Fallback Studio"
    )


def test_tv_effective_metadata_only_flags_disable_every_asset(monkeypatch, tmp_path):
    calls = []

    async def no_cache(*_args, **_kwargs):
        return None

    async def unexpected_download(*_args, **_kwargs):
        calls.append(True)
        return False, 500, "must not run"

    monkeypatch.setattr(builder, "meta_cache_async", no_cache)
    monkeypatch.setattr(builder, "download_poster", unexpected_download)
    tmdb_response_cache["tv/200"] = tv_details()
    tmdb_response_cache["tv/200/season/0"] = season_details(0)
    tmdb_response_cache["tv/200/season/1"] = season_details(1)

    result = asyncio.run(
        builder.build_tv(
            build_config(tmp_path),
            {"metadata": {}},
            feature_flags=feature_flags(
                poster=False,
                season=False,
                background=False,
            ),
            meta=tv_meta(),
        )
    )

    assert calls == []
    assert result["poster_action"] == "not_due"
    assert result["background_action"] == "not_due"
    assert result["season_poster_actions"] == {}


@pytest.mark.parametrize(
    ("plex_ids", "external_ids", "appended", "expected"),
    [
        ({"tvdb_id": "300", "imdb_id": "tt456"}, {}, False, 300),
        ({"imdb_id": "tt456"}, {}, False, "tt456"),
        ({}, {"tvdb_id": 456, "imdb_id": "tt456"}, True, 456),
        ({}, {"tvdb_id": 456, "imdb_id": "tt456"}, False, 456),
        ({}, {"imdb_id": "tt456"}, True, "tt456"),
    ],
)
def test_tv_builder_uses_kometa_match_ids_and_skips_missing_season_data(
    monkeypatch, tmp_path, plex_ids, external_ids, appended, expected,
):
    requests = []
    details = {**tv_details(), "external_ids": external_ids if appended else {}}

    async def request(_config, endpoint, **_kwargs):
        requests.append(endpoint)
        if endpoint == "tv/200/external_ids":
            return external_ids
        if endpoint == "tv/200":
            return details
        return None

    async def no_cache(*_args, **_kwargs):
        return None

    monkeypatch.setattr(builder, "tmdb_api_request", request)
    monkeypatch.setattr(builder, "meta_cache_async", no_cache)
    meta = tv_meta()
    meta.update({"tvdb_id": None, "imdb_id": None, **plex_ids})
    result_doc = {"metadata": {}}

    result = asyncio.run(
        builder.build_tv(
            build_config(tmp_path),
            result_doc,
            feature_flags=feature_flags(poster=False, season=False, background=False),
            meta=meta,
        )
    )

    assert result_doc["metadata"]["Example Show (2021)"]["match"]["mapping_id"] == expected
    assert result["seasons"] == {}
    assert ("tv/200/external_ids" in requests) == (not appended and not plex_ids)
    assert "tv/200/season/0" in requests


def test_tv_builder_requires_a_mapping_identifier(monkeypatch, tmp_path):
    async def no_ids(*_args, **_kwargs):
        return {}

    monkeypatch.setattr(builder, "tmdb_api_request", no_ids)
    meta = tv_meta()
    meta.update({"tvdb_id": None, "imdb_id": None})

    result = asyncio.run(
        builder.build_tv(
            build_config(tmp_path),
            {"metadata": {}},
            feature_flags=feature_flags(),
            meta=meta,
        )
    )
    assert result["metadata_action"] == "failed"


def test_season_only_work_does_not_generate_metadata_or_other_artwork(
    monkeypatch, tmp_path
):
    downloads = []
    requests = {}

    async def request(_config, endpoint, params=None, **_kwargs):
        requests[endpoint] = params
        return tmdb_response_cache.get(endpoint)

    async def cache_write(*_args, **_kwargs):
        return None

    async def download(_config, image_path, save_path, **_kwargs):
        downloads.append(image_path)
        save_path.write_bytes(image_path.encode())
        return True, 200, None

    monkeypatch.setattr(builder, "meta_cache_async", cache_write)
    monkeypatch.setattr(builder, "download_poster", download)
    monkeypatch.setattr(builder, "tmdb_api_request", request)
    monkeypatch.setattr(
        builder,
        "smart_season_asset_upgrade",
        lambda *_args, **_kwargs: (True, "NO_EXISTING_ASSET_SEASON", {}),
    )
    tmdb_response_cache["tv/200"] = tv_details()
    tmdb_response_cache["tv/200/season/0"] = season_details(0)
    tmdb_response_cache["tv/200/season/1"] = season_details(1)
    consolidated = {"metadata": {}}

    result = asyncio.run(
        builder.build_tv(
            build_config(tmp_path),
            consolidated,
            feature_flags=feature_flags(
                metadata_basic=False,
                metadata_enhanced=False,
                poster=False,
                background=False,
                season=True,
            ),
            meta=tv_meta(),
            session=object(),
        )
    )

    assert consolidated == {"metadata": {}}
    assert result["metadata_action"] == "not_due"
    assert result["poster_action"] == "not_due"
    assert result["background_action"] == "not_due"
    assert set(result["season_poster_actions"]) == {0, 1}
    assert set(downloads) == {"/season-0.jpg", "/season-1.jpg"}

    assert requests["tv/200"]["append_to_response"] == "content_ratings,external_ids"
    for season in (0, 1):
        assert requests[f"tv/200/season/{season}"]["append_to_response"] == "images"


def test_metadata_certifications_follow_configured_region_with_us_fallback():
    movie_ratings = [
        {"iso_3166_1": "US", "release_dates": [{"certification": "PG-13"}]},
        {"iso_3166_1": "SG", "release_dates": [{"certification": "PG"}]},
    ]
    tv_ratings = [
        {"iso_3166_1": "US", "rating": "TV-14"},
        {"iso_3166_1": "SG", "rating": "PG13"},
    ]

    assert builder.regional_movie_certification(movie_ratings, "SG") == "PG"
    assert builder.regional_movie_certification(movie_ratings, "AU") == "PG-13"
    assert builder.regional_tv_certification(tv_ratings, "SG") == "PG13"
    assert builder.regional_tv_certification(tv_ratings, "AU") == "TV-14"


def test_movie_certification_prefers_theatrical_release_over_premiere():
    release_dates = [
        {
            "iso_3166_1": "US",
            "release_dates": [
                {"type": 1, "certification": "R"},
                {"type": 3, "certification": "PG-13"},
            ],
        }
    ]

    assert builder.regional_movie_certification(release_dates, "US") == "PG-13"


def test_artwork_fallback_languages_do_not_replace_metadata_language():
    config = {
        "tmdb": {
            "language": "en-US",
            "fallback": ["zh-CN", "ja", "en"],
        }
    }

    assert builder.artwork_language_codes(config) == "en,zh,ja,null"
    assert config["tmdb"]["language"] == "en-US"


def test_movie_metadata_request_keeps_locale_without_requesting_images(
    monkeypatch, tmp_path
):
    requests = []

    async def request(_config, endpoint, params=None, cache_superset_params=None, **_kwargs):
        requests.append((endpoint, params, cache_superset_params))
        return movie_details()

    async def no_cache_write(*_args, **_kwargs):
        return None

    config = build_config(tmp_path)
    config["tmdb"]["fallback"] = ["zh-CN", "ja"]
    monkeypatch.setattr(builder, "tmdb_api_request", request)
    monkeypatch.setattr(builder, "meta_cache_async", no_cache_write)

    asyncio.run(
        builder.build_movie(
            config,
            {"metadata": {}},
            feature_flags=feature_flags(
                poster=False,
                season=False,
                background=False,
            ),
            meta=movie_meta(),
            session=object(),
        )
    )

    endpoint, params, combined = requests[0]
    assert endpoint == "movie/100"
    assert params["language"] == "en-US"
    assert params["region"] == "US"
    assert params["append_to_response"] == "credits,release_dates,external_ids"
    assert "include_image_language" not in params
    assert combined == ({
        "append_to_response": "credits,release_dates,external_ids,images",
        "include_image_language": "en,zh,ja,null",
    },)


def test_movie_builder_rejects_a_resolved_but_inconsistent_tmdb_identity(
    monkeypatch, tmp_path
):
    tmdb_response_cache["movie/100"] = movie_details()
    gaps = []
    config = build_config(tmp_path)
    config["_artwork_gaps"] = gaps
    monkeypatch.setattr(
        builder,
        "tmdb_identity_consistent",
        lambda *_args, **_kwargs: (False, "forced title and year mismatch"),
    )

    result = asyncio.run(
        builder.build_movie(
            config,
            {"metadata": {}},
            feature_flags=feature_flags(
                poster=False,
                season=False,
                background=False,
            ),
            meta=movie_meta(),
            session=object(),
        )
    )

    assert result["is_complete"] is False
    assert result["metadata_action"] == "failed"
    assert gaps == [
            {
                "library": None,
                "server_id": None,
                "library_uuid": None,
                "category": "identity_rejected",
                "media_type": "Movie",
                "title": "Example Movie (2020)",
                "year": 2020,
                "asset_type": "metadata",
                "detail": "forced title and year mismatch",
                "plex_rating_key": "m1",
                "tmdb_id": "100",
                "imdb_id": "tt100",
                "tvdb_id": None,
                "edition": None,
                "season_number": None,
                "identity_source": "tmdb_id",
            }
        ]


def test_movie_builder_persists_a_recovered_tmdb_identity(monkeypatch, tmp_path):
    async def recovered_details(*_args, **_kwargs):
        return "101", movie_details(), "100"

    async def cache_write(*_args, **_kwargs):
        return None

    monkeypatch.setattr(builder, "tmdb_details_with_recovery", recovered_details)
    monkeypatch.setattr(builder, "meta_cache_async", cache_write)
    monkeypatch.setattr(
        builder,
        "tmdb_external_id_consensus",
        lambda *_args, **_kwargs: (True, False, "not available"),
    )
    monkeypatch.setattr(
        builder,
        "tmdb_identity_consistent",
        lambda *_args, **_kwargs: (True, "matched"),
    )
    meta = movie_meta()

    result = asyncio.run(
        builder.build_movie(
            build_config(tmp_path),
            {"metadata": {}},
            feature_flags=feature_flags(
                poster=False,
                season=False,
                background=False,
            ),
            meta=meta,
            session=object(),
        )
    )

    assert result["metadata_action"] == "downloaded"
    assert meta["plex_tmdb_id"] == "100"
    assert meta["tmdb_id"] == "101"


def test_movie_builder_handles_a_zero_tmdb_id_with_and_without_imdb_fallback(
    monkeypatch, tmp_path
):
    async def zero_identity(*_args, **_kwargs):
        return "0"

    async def recovered_details(*_args, **_kwargs):
        return "100", movie_details(), "0"

    async def cache_write(*_args, **_kwargs):
        return None

    monkeypatch.setattr(builder, "resolve_tmdb_id", zero_identity)
    monkeypatch.setattr(builder, "tmdb_details_with_recovery", recovered_details)
    monkeypatch.setattr(builder, "meta_cache_async", cache_write)
    monkeypatch.setattr(
        builder,
        "tmdb_external_id_consensus",
        lambda *_args, **_kwargs: (True, False, "not available"),
    )
    monkeypatch.setattr(
        builder,
        "tmdb_identity_consistent",
        lambda *_args, **_kwargs: (True, "matched"),
    )
    flags = feature_flags(poster=False, season=False, background=False)

    without_imdb = movie_meta()
    without_imdb["imdb_id"] = None
    failed = asyncio.run(
        builder.build_movie(
            build_config(tmp_path),
            {"metadata": {}},
            feature_flags=flags,
            meta=without_imdb,
            session=object(),
        )
    )
    recovered = asyncio.run(
        builder.build_movie(
            build_config(tmp_path),
            {"metadata": {}},
            feature_flags=flags,
            meta=movie_meta(),
            session=object(),
        )
    )

    assert failed["metadata_action"] == "failed"
    assert recovered["metadata_action"] == "downloaded"


def test_cached_tmdb_source_can_skip_artwork_download(monkeypatch, tmp_path):
    asset = tmp_path / "poster.jpg"
    asset.write_bytes(b"managed")
    monkeypatch.setattr(
        builder,
        "load_cache",
        lambda: {"movie:plex:1": {"poster_source_path": "/poster.jpg"}},
    )

    assert builder.cached_source_matches(
        "movie:plex:1", "/poster.jpg", asset, "poster"
    ) is True
    assert builder.cached_source_matches(
        "movie:plex:1", "/different.jpg", asset, "poster"
    ) is False


def test_episode_detail_repairs_only_verified_gaps_within_budgets(monkeypatch, tmp_path):
    calls = []

    async def request(_config, endpoint, **options):
        if endpoint == "tv/200":
            return {**tv_details(), "seasons": [{"season_number": 1}]}
        if endpoint == "tv/200/season/1":
            return {"episodes": [
                {"id": 400 + number, "episode_number": number, "name": f"Episode {number}",
                 "overview": "Season summary" if number == 1 else "", "air_date": ""}
                for number in range(1, 5)
            ]}
        number = int(endpoint.rsplit("/", 1)[1])
        calls.append(number)
        assert options["retries"] == 1 and options["timeout"] == 3
        return {
            "id": 401 if number == 1 else 999, "season_number": 1, "episode_number": number,
            "overview": "Direct summary", "air_date": "2021-02-01",
        }


    monkeypatch.setattr(builder, "tmdb_api_request", request)
    meta = {
        **tv_meta(),
        "seasons_episodes": {1: [1, 2, 3, 4]},
        "episode_evidence": {(1, n): {"tmdb_id": str(400 + n)} for n in range(1, 4)},
    }
    from helper.performance import PerformanceTracker

    config = build_config(tmp_path)
    tracker = config["_performance_tracker"] = PerformanceTracker()
    config["_tmdb_episode_detail_budget"] = [3]
    doc = {"metadata": {}}
    asyncio.run(builder.build_tv(
        config, doc, meta=meta, session=object(),
        feature_flags=feature_flags(poster=False, background=False, season=False, dry_run=True),
    ))
    assert calls == [1, 2]
    assert config["_tmdb_episode_detail_budget"] == [1]
    episodes = doc["metadata"]["Example Show (2021)"]["seasons"][1]["episodes"]
    assert episodes[1]["summary"] == "Season summary"
    assert episodes[1]["originally_available"] == "2021-02-01"
    assert not episodes[2].get("summary")
    counts = tracker.snapshot()["counters"]
    assert counts["tmdb_episode_gap_lookups"] == 2
    assert counts["tmdb_episode_fields_recovered"] == 1
    config["_tmdb_episode_detail_budget"] = [0]
    asyncio.run(builder.build_tv(
        config, {"metadata": {}}, meta=meta, session=object(),
        feature_flags=feature_flags(poster=False, background=False, season=False, dry_run=True),
    ))
    assert calls == [1, 2]


@pytest.mark.parametrize("asset_type", ["poster", "season"])
def test_repeat_quality_rejections_reuse_only_the_same_managed_comparison(monkeypatch, tmp_path, asset_type):
    from helper.performance import PerformanceTracker

    config = build_config(tmp_path)
    tracker = config["_performance_tracker"] = PerformanceTracker()
    stored = {}
    state = {"seasons": {"0": stored}} if asset_type == "season" else stored
    key = "tv:plex:1"
    monkeypatch.setattr(builder, "load_cache", lambda: {key: state})
    dest = tmp_path / "installed.jpg"
    dest.write_bytes(b"installed")
    source = {"file_path": "/candidate.jpg", "provider": "tmdb", "vote_average": 7}
    downloads = []
    comparison = False, "QUALITY_GUARD_REJECTED", {"quality_delta": -1}
    def compare(*args, **kwargs):
        return comparison
    async def downloaded(_cfg, _meta, candidate, temp_path, *_args, **_kwargs):
        downloads.append(candidate["vote_average"])
        if candidate["vote_average"] == 6:
            return candidate, False, 503, "Provider unavailable"
        temp_path.write_bytes(b"new")
        return candidate, True, 200, None
    async def persist(*args, **kwargs):
        stored.update(kwargs)
    monkeypatch.setattr(builder, "_download_with_missing_failover", downloaded)
    monkeypatch.setattr(builder, "smart_asset_upgrade", compare)
    monkeypatch.setattr(builder, "smart_season_asset_upgrade", compare)
    monkeypatch.setattr(builder, "meta_cache_async", persist)

    async def evaluate(candidate, protection_status="managed"):
        temp = tmp_path / "temp.jpg"
        result = await builder._download_and_compare(
            config, tv_meta(), candidate, temp, dest, [candidate],
            cache_key=key, protection_status=protection_status,
            asset_type=asset_type, media_type="tv", tmdb_id="200",
            plex_season_number=0 if asset_type == "season" else None,
        )
        temp.unlink(missing_ok=True)
        return result[-1]

    async def run():
        assert await evaluate(source) == comparison
        assert (await evaluate(source))[-1]["cached_quality_rejection"]
        source["vote_average"] = 8
        assert await evaluate(source) == comparison
        dest.write_bytes(b"replaced file")
        assert await evaluate(source) == comparison
        stored[f"{asset_type}_quality_rejection"]["checked"] = 0
        assert await evaluate(source) == comparison
        assert await evaluate(source, "unmanaged") == comparison
        stored.update({f"{asset_type}_canonical_pending_path": source["file_path"],
                       f"{asset_type}_canonical_pending_observation": "saved"})
        assert await evaluate({**source, "tmdb_canonical": True, "tmdb_observation": "new"}) == comparison
        config[f"{asset_type}_set"]["vote_threshold"] = 9
        assert await evaluate(source) == comparison
        unavailable = {**source, "vote_average": 6}
        assert await evaluate(unavailable) is None
        assert await evaluate(unavailable) is None
        dest.unlink()
        assert await evaluate(source) == comparison

    asyncio.run(run())
    assert downloads == [7, 8, 8, 8, 8, 8, 8, 6, 6, 8]
    counts = tracker.snapshot()["counters"]
    assert counts["artwork_quality_rejections"] == 8
    assert counts["artwork_quality_rejections_reused"] == 1


def test_episode_detail_repair_rejects_mismatched_slots_and_invalid_dates():
    from helper.episode_identity import episode_detail_gaps, fill_episode_detail_gaps

    original = {"id": 401, "overview": "", "air_date": ""}
    assert not episode_detail_gaps(original, "number")
    gaps = episode_detail_gaps(original, "id")
    details = {"id": 401, "overview": "Verified", "air_date": "invalid", "season_number": 0, "episode_number": 2}
    assert fill_episode_detail_gaps(original, None, 0, 2, gaps) == original
    assert fill_episode_detail_gaps(original, details, 1, 2, gaps) == original
    assert fill_episode_detail_gaps(original, details, 0, 2, gaps) == {**original, "overview": "Verified"}


@pytest.mark.parametrize("natural", [False, True])
def test_episode_gap_retry_uses_fresh_source_after_backoff_and_releases_match(monkeypatch, tmp_path, natural):
    from helper.provider_retry import ProviderRetryState

    calls = []
    provider_has_summary = False

    async def request(_config, endpoint, **options):
        if endpoint == "tv/200":
            return {**tv_details(), "seasons": [{"season_number": 1}]}
        if endpoint == "tv/200/season/1":
            return {"episodes": [{"id": 401, "episode_number": 1, "name": "Episode",
                                  "overview": "Recovered" if provider_has_summary else "",
                                  "air_date": "2021-02-01"}]}
        calls.append(options.get("refresh_cache"))
        return {"id": 401, "season_number": 1, "episode_number": 1,
                "overview": "Recovered" if len(calls) == 2 else ""}

    monkeypatch.setattr(builder, "tmdb_api_request", request)
    config = build_config(tmp_path)
    config["_provider_retry_scope"] = ("server", "library")
    meta = {**tv_meta(), "seasons_episodes": {1: [1]},
            "episode_evidence": {(1, 1): {"tmdb_id": "401"}}}
    flags = feature_flags(poster=False, background=False, season=False, dry_run=True)

    async def build_at(saved, now):
        retry = config["_provider_retry_state"] = ProviderRetryState(saved, now=1_614_556_800 + now)
        retry.episodes.reserve([("server", "library", "s1")])
        config["_tmdb_episode_detail_budget"] = [24]
        document = {"metadata": {}}
        result = await builder.build_tv(config, document, meta=meta, session=object(), feature_flags=flags)
        retry.episodes.acknowledge(receipt for receipt, _ in result["_episode_recoveries"].values())
        return {"episodes": retry.episodes.snapshot()}, document

    async def run():
        nonlocal provider_has_summary
        saved, _ = await build_at({}, 1000)
        assert calls == [None] and saved["episodes"]
        later, _ = await build_at(saved, 1100)
        assert calls == [None] and later == saved
        provider_has_summary = natural
        final, document = await build_at(later, 22_601)
        assert calls == ([None] if natural else [None, True])
        assert not final["episodes"]
        episode = document["metadata"]["Example Show (2021)"]["seasons"][1]["episodes"][1]
        assert episode["summary"] == "Recovered"

    asyncio.run(run())


def test_malformed_primary_episode_values_preserve_yaml_and_recover_verified_text(monkeypatch, tmp_path):
    calls = []

    async def request(_config, endpoint, **_options):
        if endpoint == "tv/200":
            return {**tv_details(), "seasons": [{"season_number": 1}]}
        if endpoint == "tv/200/season/1":
            return {"episodes": [
                None,
                {"episode_number": "invalid"},
                {"id": 401, "episode_number": 1, "name": "Episode", "overview": {},
                 "air_date": "2021-25-99", "crew": [None, {"job": ["Director"]}]},
            ]}
        calls.append(endpoint)
        return {"id": 401, "season_number": 1, "episode_number": 1,
                "overview": "Provider summary", "air_date": "also invalid"}

    monkeypatch.setattr(builder, "tmdb_api_request", request)
    config = build_config(tmp_path)
    meta = {**tv_meta(), "seasons_episodes": {1: [1]},
            "episode_evidence": {(1, 1): {"tmdb_id": "401"}}}
    old = {"metadata": {"Example Show (2021)": {"seasons": {1: {"episodes": {1: {
        "originally_available": "2021-02-01", "director": ["Existing director"],
    }}}}}}}
    doc = {"metadata": {}}
    asyncio.run(builder.build_tv(
        config, doc, meta=meta, session=object(), existing_yaml_data=old,
        feature_flags=feature_flags(poster=False, background=False, season=False, dry_run=True),
    ))
    assert calls == ["tv/200/season/1/episode/1"]
    episode = doc["metadata"]["Example Show (2021)"]["seasons"][1]["episodes"][1]
    assert episode["summary"] == "Provider summary"
    assert episode["originally_available"] == "2021-02-01"
    assert episode["director"] == ["Existing director"]


@pytest.mark.parametrize("mode", ["kometa", "plex"])
def test_conflicting_tmdb_slots_preserve_metadata_and_other_episodes_update(monkeypatch, tmp_path, caplog, mode):
    caplog.set_level("DEBUG")
    unique = {"id": 402, "episode_number": 2, "name": "Verified episode",
              "air_date": "2021-02-01", "overview": "Verified summary"}

    async def request(_config, endpoint, **_options):
        if endpoint == "tv/200":
            return {**tv_details(), "seasons": [{"season_number": 1}]}
        assert endpoint == "tv/200/season/1"
        return {"episodes": [
            {"episode_number": 1, "id": 401, "name": "Plex ID alone is insufficient"},
            {"episode_number": 1, "id": 405, "name": "Conflicting episode"},
            unique, dict(unique),
            {"episode_number": 4, "id": 404, "name": "Future conflict A"},
            {"episode_number": 4, "id": 405, "name": "Future conflict B"},
        ]}

    async def group(*_args, **_kwargs):
        return {"group_id": "group", "seasons": {}, "episodes": {
            (1, 1): {"id": 401, "name": "Must never replace the contested slot"},
            (1, 3): {"id": 403, "name": "Mapped independently"},
        }}

    monkeypatch.setattr(builder, "tmdb_api_request", request)
    monkeypatch.setattr(builder, "resolve_episode_group_mapping", group)
    config = build_config(tmp_path)
    config["settings"]["mode"] = mode
    config["_library_name"] = "TV Shows"
    meta = {**tv_meta(), "seasons_episodes": {1: [1, 2, 3]},
            "episode_evidence": {(1, 1): {"tmdb_id": "401"}}}
    previous = {"summary": "Keep this", "title": "Existing title"}
    old = {"metadata": {"Example Show (2021)": {"seasons": {1: {"episodes": {1: previous}}}}}}
    doc = {"metadata": {}}
    result = asyncio.run(builder.build_tv(
        config, doc, meta=meta, session=object(), existing_yaml_data=old,
        feature_flags=feature_flags(poster=False, background=False, season=False, dry_run=True, plex_metadata=mode == "plex"),
    ))
    episodes = doc["metadata"]["Example Show (2021)"]["seasons"][1]["episodes"]
    assert episodes[1] == previous
    assert episodes[2]["summary"] == "Verified summary"
    assert episodes[3]["title"] == "Mapped independently"
    assert result["metadata_pending_count"] == 0
    assert result["metadata_failure_reason"] == "Conflicting TMDb episode records: S01E01"
    [mapping] = [record for record in caplog.records if "TMDb episode IDs: 401, 405" in record.message]
    assert mapping.levelname == "DEBUG"
    conflicts = [event for event in config["_native_observations"] if event[2] == "tmdb_slot_conflict"]
    assert len(conflicts) == 1
    subject, _, _, resolved, details = conflicts[0]
    assert subject["episode_number"] == 1 and not resolved
    assert details == {"source_tmdb_id": "200", "source_season_number": 1,
                       "source_episode_number": 1, "tmdb_episode_ids": ["401", "405"]}
    plex_episodes = result["plex_candidate"]["seasons"][1]["episodes"]
    assert set(plex_episodes) == {2, 3}


@pytest.mark.parametrize("kind", ["fields", "conflict"])
@pytest.mark.parametrize("mode", ["kometa", "plex"])
def test_queue_only_retry_fetches_just_its_source(monkeypatch, tmp_path, kind, mode):
    from helper.performance import PerformanceTracker
    from helper.provider_retry import ProviderRetryState

    checked = []
    calls = []

    async def request(_config, endpoint, **options):
        calls.append(endpoint)
        if endpoint == "tv/200":
            return {**tv_details(), "seasons": [{"season_number": 1}]}
        if endpoint == "tv/200/season/1":
            episode = {"id": 401, "episode_number": 1, "name": "Verified",
                       "air_date": "2021-02-01", "overview": "Recovered" if checked and checked[-1] == "fixed" else ""}
            if not checked and kind == "conflict":
                return {"id": 10, "episodes": [episode, {**episode, "id": 499}]}
            if checked:
                assert options["refresh_reason"] == "episode_conflict"
                if checked[-1] == "wrong":
                    return {"id": 10, "episodes": [{**episode, "id": 999}]}
            return {"id": 10, "episodes": [episode]}
        if checked:
            assert options["refresh_reason"] == "episode_retry"
        return {"id": 401, "season_number": 1, "episode_number": 1,
                "overview": "Recovered" if checked and checked[-1] == "fixed" else ""}

    monkeypatch.setattr(builder, "tmdb_api_request", request)
    config = build_config(tmp_path)
    config["settings"]["mode"] = mode
    config["_provider_retry_scope"] = item = ("server", "library")
    config["_performance_tracker"] = PerformanceTracker()
    meta = {**tv_meta(), "seasons_episodes": {1: [1]}, "child_inventory_complete": True,
            "episode_evidence": {(1, 1): {"tmdb_id": "401"}}}
    flags = feature_flags(poster=False, background=False, season=False, dry_run=True,
                          plex_metadata=mode == "plex")
    old = {"metadata": {"Example Show (2021)": {
        "match": {"title": "Example Show"},
        "seasons": {1: {"episodes": {1: {"title": "Original"}, 2: {"title": "Untouched"}}}},
    }}}

    async def run():
        state = {}
        for stamp, step in [(1000, "initial"), (23000, "wrong"), (70000, "fixed")]:
            if step != "initial":
                checked.append(step)
            retry = config["_provider_retry_state"] = ProviderRetryState(state, now=1_614_556_800 + stamp)
            retry.episodes.reserve([(*item, "s1")])
            config["_tmdb_episode_detail_budget"] = [24]
            config["_episode_gap_only"] = step != "initial"
            doc = {"metadata": {}}
            calls.clear()
            stats = await builder.build_tv(config, doc, meta=meta, session=object(),
                                           feature_flags=flags, existing_yaml_data=old)
            state = {"episodes": retry.episodes.snapshot()}
            if step == "initial":
                assert state["episodes"]
                if kind == "conflict":
                    assert stats["metadata_action"] == "partial"
            else:
                assert stats["metadata_recovery_only"]
                assert calls == [("tv/200/season/1" if kind == "conflict" else "tv/200/season/1/episode/1")]
                if step == "wrong":
                    assert state["episodes"]
                    assert stats["metadata_episodes_held"] == int(kind == "conflict")
                    assert not doc["metadata"]
                    continue
                assert state["episodes"]
                retry.episodes.acknowledge(receipt for receipt, _ in stats["_episode_recoveries"].values())
                assert not retry.episodes.rows
                if mode == "kometa":
                    entry = doc["metadata"]["Example Show (2021)"]
                    assert entry["seasons"][1]["episodes"][1]["summary"] == "Recovered"
                    assert entry["seasons"][1]["episodes"][2]["title"] == "Untouched"
                    assert entry["match"] == old["metadata"]["Example Show (2021)"]["match"]
                else:
                    assert stats["plex_candidate"]["_episode_scope_only"]
                    assert stats["plex_candidate"]["seasons"][1]["episodes"][1]["fields"]["summary"] == "Recovered"
                break

    asyncio.run(run())


@pytest.mark.parametrize("scoped", [False, True])
def test_duplicate_episode_id_across_seasons_requires_both_sources(monkeypatch, tmp_path, scoped):
    from helper.provider_retry import ProviderRetryState

    calls = []
    active = {"step": "initial"}
    async def request(_config, route, **options):
        calls.append(route)
        if route == "tv/200":
            return {**tv_details(), "seasons": [{"season_number": 1}, {"season_number": 2}]}
        assert "/episode/" not in route
        season = int(route.rsplit("/", 1)[1])
        if active["step"] != "initial":
            assert options["refresh_reason"] == "episode_conflict"
        episode_id = {"fixed": 402, "wrong identity": 499}.get(active["step"], 401) if season == 2 else 401
        return {"id": 50 + season, "episodes": [
            {"id": episode_id, "episode_number": 1, "name": f"Season {season}",
             "overview": "Verified summary", "air_date": "2021-02-01"},
        ]}

    monkeypatch.setattr(builder, "tmdb_api_request", request)
    config = build_config(tmp_path)
    config["_provider_retry_scope"] = item = ("server", "library")
    meta = {**tv_meta(), "child_inventory_complete": True, "seasons_episodes": {1: [1], 2: [1]},
            "episode_evidence": {(1, 1): {"tmdb_id": "401"}, (2, 1): {"tmdb_id": "402"}}}
    flags = feature_flags(poster=False, background=False, season=False, dry_run=True)
    existing = {"metadata": {"Example Show (2021)": {"seasons": {
        1: {"episodes": {1: {"title": "Keep one"}}}, 2: {"episodes": {1: {"title": "Keep two"}}},
    }}}}

    async def run():
        queue_state = config["_provider_retry_state"] = ProviderRetryState({}, now=1000)
        doc = {"metadata": {}}
        initial = await builder.build_tv(config, doc, meta=meta, session=object(),
                                         feature_flags=flags, existing_yaml_data=existing)
        assert initial["metadata_episodes_held"] == 2
        assert initial["metadata_episodes_updated"] == 0
        assert doc["metadata"]["Example Show (2021)"]["seasons"][1]["episodes"][1]["title"] == "Keep one"
        assert doc["metadata"]["Example Show (2021)"]["seasons"][2]["episodes"][1]["title"] == "Keep two"
        saved = queue_state.episodes.snapshot()
        assert len(saved) == 2
        assert all(row["related_slots"] for row in saved.values())

        config["_episode_gap_only"] = scoped
        active["step"] = "still conflicting"
        queue_state = config["_provider_retry_state"] = ProviderRetryState({"episodes": saved}, now=23000)
        queue_state.episodes.reserve([(*item, "s1")])
        stats = await builder.build_tv(config, {"metadata": {}}, meta=meta, session=object(),
                                       feature_flags=flags, existing_yaml_data=existing)
        assert stats["metadata_episodes_held"] == 2
        saved = queue_state.episodes.snapshot()
        if not scoped:
            active["step"] = "wrong identity"
            queue_state = config["_provider_retry_state"] = ProviderRetryState({"episodes": saved}, now=67000)
            queue_state.episodes.reserve([(*item, "s1")])
            stats = await builder.build_tv(config, {"metadata": {}}, meta=meta, session=object(),
                                           feature_flags=flags, existing_yaml_data=existing)
            assert stats["metadata_episodes_held"] == 1
            saved = queue_state.episodes.snapshot()
        active["step"] = "fixed"
        queue_state = config["_provider_retry_state"] = ProviderRetryState({"episodes": saved}, now=180000)
        queue_state.episodes.reserve([(*item, "s1")])
        calls.clear()
        doc = {"metadata": {}}
        result = await builder.build_tv(config, doc, meta=meta, session=object(),
                                        feature_flags=flags, existing_yaml_data=existing)
        assert queue_state.episodes.rows
        queue_state.episodes.acknowledge(receipt for receipt, _ in result["_episode_recoveries"].values())
        assert not queue_state.episodes.rows
        assert result["metadata_action"] == "upgraded"
        assert sorted(calls) == (["tv/200/season/1", "tv/200/season/2"] if scoped else
                                 ["tv/200", "tv/200/season/1", "tv/200/season/2"])
        episodes = doc["metadata"]["Example Show (2021)"]["seasons"]
        assert [episodes[num]["episodes"][1]["title"] for num in (1, 2)] == ["Season 1", "Season 2"]

    asyncio.run(run())


def test_scoped_retries_fall_back_without_complete_matching_baseline(monkeypatch, tmp_path):
    from helper.provider_retry import ProviderRetryState

    state = ProviderRetryState({}, now=100)
    item = ("server", "library", "s1")
    scope = item[:2]
    config = {**build_config(tmp_path), "_provider_retry_state": state, "_provider_retry_scope": scope}
    meta = {**tv_meta(), "child_inventory_complete": True,
            "episode_evidence": {(1, 1): {"tmdb_id": "401"}}}
    existing = {"metadata": {"Example Show (2021)": {"seasons": {"1": {"episodes": {"1": {}}}}}}}
    async def run():
        retry = builder._retry_tv_episode_slots
        async def verify(**changes):
            return await retry({**config, **changes}, {"metadata": {}}, existing, meta, {}, None)

        assert await verify(_provider_retry_scope=None) is None
        assert await verify() is None
        key = state.episodes.observe(item, (1, 1), "signature", ("overview",),
                                     source=("200", "99", "401"), target=(1, 1), direct=True, language="en-US")
        state.episodes.reserve([item])
        assert await retry(config, {"metadata": {}}, existing, {**meta, "plex_tmdb_ids": ["1", "2"]}, {}, None) is None
        assert await verify(tmdb={"language": "ja"}) is None
        assert await verify(_excluded_seasons=(1,)) is None
        assert await retry(config, {"metadata": {}}, existing, {**meta, "episode_evidence": {}}, {}, None) is None
        assert await retry(config, {"metadata": {}}, {}, meta, {}, None) is None
        assert await verify(_tmdb_episode_detail_budget=[0]) is None
        assert key in state.episodes.reserved

    asyncio.run(run())


def test_conflict_backoff_does_not_trust_a_cached_change_or_unverified_unique_slot(monkeypatch, tmp_path):
    from helper.provider_retry import ProviderRetryState

    seen = []
    async def request(_config, route, **options):
        if route == "tv/200":
            return {**tv_details(), "seasons": [{"season_number": 1}]}
        assert route == "tv/200/season/1"
        episode = {"id": 401, "episode_number": 1, "name": "Recovered",
                   "overview": "Verified summary", "air_date": "2021-02-01"}
        if not seen:
            return {"id": 50, "episodes": [episode, {**episode, "id": 402}]}
        assert options.get("refresh_reason") == ("episode_conflict" if seen[-1] == "due" else None)
        return {"id": 50, "episodes": [episode]}

    monkeypatch.setattr(builder, "tmdb_api_request", request)
    config = build_config(tmp_path)
    config["_provider_retry_scope"] = item = ("server", "library")
    meta = {**tv_meta(), "seasons_episodes": {1: [1]}, "episode_evidence": {(1, 1): {"tmdb_id": "401"}}}
    flags = feature_flags(poster=False, background=False, season=False, dry_run=True)

    async def run():
        saved = {}
        for stamp, expected in [(1000, "partial"), (1100, "partial"), (23000, "downloaded")]:
            retry = config["_provider_retry_state"] = ProviderRetryState(saved, now=stamp)
            retry.episodes.reserve([(*item, "s1")])
            doc = {"metadata": {}}
            result = await builder.build_tv(config, doc, meta=meta, session=object(), feature_flags=flags)
            assert result["metadata_action"] == expected
            retry.episodes.acknowledge(receipt for receipt, _ in result["_episode_recoveries"].values())
            saved = {"episodes": retry.episodes.snapshot()}
            seen.append("due" if stamp == 1100 else "cached")
        assert not saved["episodes"]

    asyncio.run(run())


def test_pending_season_canonical_confirmation_fetches_fresh_provider_data(tmp_path, monkeypatch):
    install_successful_asset_mocks(monkeypatch)
    seen = []
    pending = {"season_canonical_pending_path": "/new.jpg", "season_canonical_pending_at": "2020-01-01T00:00:00Z"}
    monkeypatch.setattr(builder, "load_cache", lambda: {"tv:plex:s1": {"seasons": {"1": pending}}})

    async def request(_config, route, **options):
        if route == "tv/200":
            return {**tv_details(), "seasons": [{"season_number": 1}]}
        seen.append((route, options.get("refresh_reason")))
        return season_details(1)

    monkeypatch.setattr(builder, "tmdb_api_request", request)
    meta = {**tv_meta(), "seasons_episodes": {1: [1]}, "plex_seasons": [1]}
    asyncio.run(builder.build_tv(
        build_config(tmp_path), {"metadata": {}}, meta=meta, session=object(),
        feature_flags=feature_flags(poster=False, season=True, background=False, dry_run=True),
    ))
    assert seen == [("tv/200/season/1", "artwork")]


@pytest.mark.parametrize("asset_type", ["poster", "background", "season"])
def test_first_canonical_observation_skips_image_bytes(tmp_path, monkeypatch, asset_type):
    from helper.performance import PerformanceTracker

    path = tmp_path / "managed.jpg"
    path.write_bytes(b"verified")
    new_path = tmp_path / "candidate.jpg"
    proof = {"tmdb_canonical": True, "tmdb_observation": "second", "file_path": "/new.jpg", "provider": "tmdb"}
    season = 1 if asset_type == "season" else None
    installed = {f"{asset_type}_source_path": "/old.jpg"}
    cache = {"seasons": {"1": installed}} if season else installed
    monkeypatch.setattr(builder, "load_cache", lambda: {"item": cache})
    calls = []

    async def download(*args, **_kwargs):
        calls.append(args[2])
        return args[2], False, 500, "download failed in test"

    monkeypatch.setattr(builder, "_download_with_missing_failover", download)
    config = build_config(tmp_path)
    tracker = config["_performance_tracker"] = PerformanceTracker()

    async def run():
        async def decide():
            return await builder._download_and_compare(
                config, movie_meta(), proof, new_path, path, [], cache_key="item",
                protection_status="managed", asset_type=asset_type, media_type="tv" if season else "movie",
                tmdb_id="100", plex_season_number=season,
            )

        result = await decide()
        assert result[1] is True and result[4][0] is False and result[4][2]["source_not_fetched"]
        assert not calls
        installed.update({f"{asset_type}_canonical_pending_path": "/new.jpg",
                          f"{asset_type}_canonical_pending_observation": "first"})
        assert (await decide())[1] is False
        assert calls == [proof]
        assert tracker.snapshot()["counters"]["artwork_canonical_downloads_avoided"] == 1
        path.unlink()
        assert not (await decide())[1]
        assert len(calls) == 2
    asyncio.run(run())


@pytest.mark.parametrize("scoped", [True, False])
def test_policy_held_plex_episode_replays_verified_output_without_individual_tmdb_fetch(monkeypatch, tmp_path, scoped):
    from helper.provider_retry import ProviderRetryState

    config = build_config(tmp_path)
    config["settings"]["mode"] = "plex"
    config["_episode_gap_only"] = scoped
    config["_provider_retry_scope"] = ("server", "library")
    state = config["_provider_retry_state"] = ProviderRetryState({}, now=1000)
    item = (*config["_provider_retry_scope"], "s1")
    identity = {"rating_key": "1001", "tmdb_id": "401"}
    key = state.episodes.observe(item, (1, 1), "verified", ("overview",), source=("200", "50", "401"),
                                target=(1, 1), language="en-US", direct=True, evidence=identity)
    proof = {"summary": "Verified summary"}
    state.episodes.hold_output(state.episodes.receipt(key), proof, {"summary": "locked_skipped"}, "old", identity)
    state.episodes.wake_plex_holds({item[:2]: "new"}, {})
    state.episodes.reserve([item])
    paths = []

    async def request(_config, endpoint, **_options):
        paths.append(endpoint)
        if endpoint == "tv/200":
            return {**tv_details(), "seasons": [{"season_number": 1}]}
        assert endpoint == "tv/200/season/1"
        return {"id": 50, "episodes": [{"id": 401, "episode_number": 1, "name": "Verified", "air_date": "2021-02-01"}]}

    monkeypatch.setattr(builder, "tmdb_api_request", request)
    meta = {**tv_meta(), "child_inventory_complete": True, "seasons_episodes": {1: [1]},
            "episode_evidence": {(1, 1): identity}}
    result = asyncio.run(builder.build_tv(
        config, {"metadata": {}}, meta=meta, session=object(),
        feature_flags=feature_flags(poster=False, background=False, season=False, plex_metadata=True, dry_run=True),
    ))
    assert paths == ([] if scoped else ["tv/200", "tv/200/season/1"])
    assert result["_episode_recoveries"][(1, 1)][1]["summary"] == "Verified summary"
    assert result["plex_candidate"]["seasons"][1]["episodes"][1]["fields"]["summary"] == "Verified summary"


def test_manual_artwork_memos_avoid_repeat_download_and_checksum(monkeypatch, tmp_path):
    from unittest.mock import AsyncMock, Mock

    from helper.performance import PerformanceTracker

    config = build_config(tmp_path)
    config["assets"]["update_policy"] = "managed"
    config["_performance_tracker"] = tracker = PerformanceTracker()
    destination = tmp_path / "poster.jpg"
    destination.write_bytes(b"manual artwork")
    cache = {"entry": {}}
    monkeypatch.setattr(builder, "load_cache", lambda: cache)

    async def cache_write(key, *args, **kw):
        cache[key].update({k: v for k, v in kw.items() if k.endswith(("_mismatch", "_destination"))})
    monkeypatch.setattr(builder, "meta_cache_async", cache_write)

    async def download(cfg, source, target, **kw):
        target.write_bytes(b"candidate artwork")
        return True, 200, None

    remote = AsyncMock(side_effect=download)
    monkeypatch.setattr(builder, "download_poster", remote)
    owner_check = Mock(wraps=builder.asset_write_allowed)
    monkeypatch.setattr(builder, "asset_write_allowed", owner_check)

    async def adopt(source):
        return await builder.adopt_exact_tmdb_asset(
            config, movie_meta(), "entry", destination, {"file_path": source}, None,
            protection_status="no_ownership_record", media_type="movie", log_media_type="Movie",
            full_title="Example Movie (2020)", tmdb_id="100", title="Example Movie", year=2020, asset_type="poster",
        )

    async def permission():
        config.pop("_asset_destination_registry", None)
        return await builder.protected_asset_destination_async(
            config, "entry", destination, "poster", media_type="movie", source_path="/new.jpg",
            full_title="Example Movie (2020)", tmdb_id="100",
        )

    async def check():
        assert await adopt("/poster.jpg") is False
        assert await adopt("/poster.jpg") is False
        assert remote.await_count == 1
        assert await adopt("/new.jpg") is False
        assert remote.await_count == 2

        cache["entry"]["poster_checksum"] = "old-checksum"
        assert await permission() == (False, "modified")
        assert await permission() == (False, "modified")
        assert owner_check.call_count == 1
        destination.write_bytes(b"updated manual artwork")
        assert await permission() == (False, "modified")
        assert owner_check.call_count == 2
        destination.unlink()
        assert await permission() == (True, "missing")

    asyncio.run(check())
    assert tracker.snapshot()["counters"]["artwork_adoption_comparisons_avoided"] == 1
    assert tracker.snapshot()["counters"]["artwork_ownership_comparisons_avoided"] == 1


@pytest.mark.parametrize("airdate_evidence", ["plex", "ended", "old_season"])
def test_old_episode_outside_catalogue_queues_verified_season_review(monkeypatch, tmp_path, airdate_evidence):
    from helper.provider_retry import ProviderRetryState

    config = build_config(tmp_path)
    scope = config["_provider_retry_scope"] = ("server", "library")
    retry = config["_provider_retry_state"] = ProviderRetryState({}, now=1_800_000_000)
    meta = {
        **tv_meta(), "seasons_episodes": {1: [1, 2, 3]}, "child_inventory_complete": True,
        "episode_ordering": "tmdb",
        "episode_evidence": {
            (1, 2): {"date": "2021-01-02", "title": "Old episode", "tmdb_id": "402"},
            (1, 3): {"date": "2099-01-02", "title": "Upcoming", "tmdb_id": "403"},
        },
    }
    calls = []
    original = season_details(1)["episodes"][0]
    show_details = {**tv_details(), "seasons": [{"season_number": 1}]}
    if airdate_evidence != "plex":
        meta["episode_evidence"][(1, 2)].pop("date")
    if airdate_evidence == "ended":
        show_details["status"] = "Ended"
    if airdate_evidence == "old_season":
        show_details["seasons"].append({"season_number": 2})
    season_rows = [original]

    async def fetch(_config, route, **options):
        calls.append(route)
        return show_details if route == "tv/200" else {"id": 10, "episodes": season_rows}

    monkeypatch.setattr(builder, "tmdb_api_request", fetch)
    flags = feature_flags(poster=False, background=False, season=False, dry_run=True)

    async def test():
        document = {"metadata": {}}
        output = await builder.build_tv(config, document, meta=meta, session=object(), feature_flags=flags)
        assert output["metadata_action"] == "partial" and output["metadata_pending_count"] == 1
        assert "S01E02" in output["metadata_failure_reason"]
        assert "S01E03" not in output["metadata_failure_reason"]
        assert next(iter(retry.episodes.rows.values()))["kind"] == "mapping"

        config["_episode_gap_only"] = True
        config["_provider_retry_state"] = next_retry = ProviderRetryState(
            {"episodes": retry.episodes.snapshot()}, now=retry.episodes.now + 21601,
        )
        next_retry.episodes.reserve([(*scope, "s1")])
        calls.clear()
        assert await builder._retry_tv_episode_slots(
            config, {}, document, {**meta, "episode_ordering": "tvdb"}, flags, object()
        ) is None
        assert not calls
        held = await builder.build_tv(
            config, {"metadata": {}}, meta=meta, session=object(), feature_flags=flags, existing_yaml_data=document
        )
        assert calls == ["tv/200/season/1"] and held["metadata_action"] == "partial"

        config["_provider_retry_state"] = final_retry = ProviderRetryState(
            {"episodes": next_retry.episodes.snapshot()}, now=next_retry.episodes.now + 43201,
        )
        final_retry.episodes.reserve([(*scope, "s1")])
        provider_number = 4 if airdate_evidence == "plex" else 2
        season_rows.append({"id": 402, "episode_number": provider_number, "name": "Old episode",
                            "overview": "Confirmed summary", "air_date": "2021-01-02"})
        calls.clear()
        revised = {"metadata": {}}
        recovered = await builder.build_tv(
            config, revised, meta=meta, session=object(), feature_flags=flags, existing_yaml_data=document
        )
        assert calls == ["tv/200/season/1"] and recovered["metadata_action"] == "upgraded"
        assert revised["metadata"]["Example Show (2021)"]["seasons"][1]["episodes"][2]["summary"] == "Confirmed summary"

    asyncio.run(test())


@pytest.mark.parametrize("layout", ["combined", "shared", "ordinary"])
def test_explicit_local_bonus_beyond_complete_season_preserves_existing_output(monkeypatch, tmp_path, layout):
    from helper.provider_retry import ProviderRetryState

    config = build_config(tmp_path)
    config["_provider_retry_scope"] = scope = ("server", "library")
    config["_provider_retry_state"] = retry = ProviderRetryState({}, now=1_800_000_000)
    extra = layout != "ordinary"
    original = {**season_details(1)["episodes"][0], "id": 401, "name": "Finale", "runtime": 84}
    evidence = {"title": "Example Show: On Location - Production" if extra else "Unmatched finale",
                "tmdb_id": "402", "file_episode_title": "finale 2" if extra else "another programme",
                "media_key": "shared" if layout == "shared" else "extra", "duration_ms": 2520000}
    anchor = {"tmdb_id": str(original["id"]), "file_episode_title": "finale 1",
              "media_key": "shared", "duration_ms": 2520000}
    meta = {
        **tv_meta(), "seasons_episodes": {1: [1, 2]}, "child_inventory_complete": True,
        "episode_ordering": "tmdb", "episode_evidence": {(1, 1): anchor, (1, 2): evidence},
    }
    item = (*scope, "s1")
    key = retry.episodes.observe(
        item, (1, 2), "prior", (), source=("200", "10", "402"), target=(1, 2),
        direct=True, kind="mapping", language="en-US", evidence=evidence,
    )

    async def fetch(_config, route, **_options):
        return (
            {**tv_details(), "status": "Ended", "seasons": [{"season_number": 1, "episode_count": 1}]}
            if route == "tv/200" else {"id": 10, "episodes": [original]}
        )

    monkeypatch.setattr(builder, "tmdb_api_request", fetch)
    async def no_group(*_args, **_kwargs):
        return None

    monkeypatch.setattr(builder, "resolve_episode_group_mapping", no_group)
    flags = feature_flags(poster=False, background=False, season=False, dry_run=True)
    document = {"metadata": {"Example Show (2021)": {
        "seasons": {1: {"episodes": {2: {"summary": "Existing local text"}}}},
    }}}
    output = {"metadata": {}}
    if extra:
        config["_episode_gap_only"] = True
        retry.episodes.reserve([item])
    asyncio.run(builder.build_tv(
        config, output, meta=meta, session=object(), feature_flags=flags,
        existing_yaml_data=document,
    ))
    assert output["metadata"]["Example Show (2021)"]["seasons"][1]["episodes"][2]["summary"] == "Existing local text"
    observations = {event[2]: event[3] for event in config["_native_observations"]}
    if extra:
        assert observations["local_bonus_material"] is True
        assert "episode_layout_conflict" not in observations
        assert output["metadata"]["Example Show (2021)"]["seasons"][1]["episodes"][1]["title"] == "Finale"
        assert key not in retry.episodes.rows
    else:
        assert observations["episode_order_unresolved"] is False
        assert key in retry.episodes.rows


def test_tv_uses_verified_season_scope_and_recovers_guid_across_provider_seasons(monkeypatch, tmp_path):
    from unittest.mock import AsyncMock

    from helper.performance import PerformanceTracker
    from helper.provider_retry import ProviderRetryState
    from helper.tmdb import _change_refresh_requested

    config = build_config(tmp_path)
    config["_tmdb_refresh_window"] = {"season_ids": {"200": {"52": 2}}}
    config["_tmdb_refresh_ids"] = {"tv": {"200"}}
    config["_performance_tracker"] = tracker = PerformanceTracker()
    config["_provider_retry_scope"] = ("server", "library")
    retry = config["_provider_retry_state"] = ProviderRetryState({}, now=1_800_000_000)
    local = ("server", "library", "s1")
    key = retry.episodes.observe(
        local, (1, 2), "gap", (), source=("200", "51", "402"), target=(1, 2), kind="mapping", direct=True
    )
    comparison = []
    archived = {"id": 402, "episode_number": 3, "name": "Displaced", "overview": "Verified GUID",
                "air_date": "2021-01-02"}
    meta = {
        **tv_meta(), "seasons_episodes": {1: [1, 2], 2: [1]},
        "child_inventory_complete": True, "episode_ordering": "tmdb",
        "episode_evidence": {(1, 2): {"tmdb_id": "402"}},
    }

    async def get(config, route, **kw):
        comparison.append((route, _change_refresh_requested(config, route)))
        if route == "tv/200":
            return {**tv_details(), "seasons": [{"season_number": 1, "id": 51}, {"season_number": 2, "id": 52}]}
        if route.endswith("/1"):
            return {"id": 51, "episodes": [{"id": 401, "episode_number": 1, "name": "First"}]}
        return {"id": 52, "episodes": [{"id": 411, "episode_number": 1, "name": "Second"}, archived]}

    monkeypatch.setattr(builder, "tmdb_api_request", get)
    group_lookup = AsyncMock(return_value=None)
    monkeypatch.setattr(builder, "resolve_episode_group_mapping", group_lookup)
    output = {"metadata": {}}
    stats = asyncio.run(builder.build_tv(
        config, output, meta=meta, session=object(),
        feature_flags=feature_flags(poster=False, background=False, season=False, dry_run=True),
    ))
    assert comparison == [("tv/200", True), ("tv/200/season/1", False), ("tv/200/season/2", True)]
    assert tracker.snapshot()["counters"]["tmdb_shows_with_scoped_season_refresh"] == 1
    show = output["metadata"]["Example Show (2021)"]
    assert show["seasons"][1]["episodes"][2]["summary"] == "Verified GUID"
    assert set(show["seasons"][2]["episodes"]) == {1}
    assert stats["_episode_recoveries"][(1, 2)][0][0] == key
    assert any(event[4].get("binding") == "unique_plex_tmdb_guid" for event in config["_native_observations"])
    group_lookup.assert_not_awaited()


@pytest.mark.parametrize("source_id,expected", [(52, True), (999, False)])
def test_tv_checks_only_adjacent_uninspected_seasons_for_a_moved_guid(monkeypatch, tmp_path, source_id, expected):
    from unittest.mock import AsyncMock

    config = build_config(tmp_path)
    meta = {
        **tv_meta(), "seasons_episodes": {1: [1, 2]},
        "child_inventory_complete": True, "episode_ordering": "tmdb",
        "episode_evidence": {(1, 2): {"tmdb_id": "402"}},
    }
    request = AsyncMock(side_effect=[
        {**tv_details(), "seasons": [{"season_number": 1, "id": 51}, {"season_number": 2, "id": 52},
                                    {"season_number": 4, "id": 54}]},
        {"id": 51, "episodes": [{"id": 401, "episode_number": 1, "name": "First"}]},
        {"id": source_id, "season_number": 2, "episodes": [
            {"id": 402, "episode_number": 3, "name": "Moved", "overview": "Exact GUID", "air_date": "2021-01-02"},
        ]},
    ])
    monkeypatch.setattr(builder, "tmdb_api_request", request)
    monkeypatch.setattr(builder, "resolve_episode_group_mapping", AsyncMock(return_value=None))
    output = {"metadata": {}}
    asyncio.run(builder.build_tv(
        config, output, meta=meta, session=object(),
        feature_flags=feature_flags(poster=False, background=False, season=False, dry_run=True),
    ))
    assert [call.args[1] for call in request.await_args_list] == ["tv/200", "tv/200/season/1", "tv/200/season/2"]
    episodes = output["metadata"]["Example Show (2021)"]["seasons"][1]["episodes"]
    assert (2 in episodes) is expected
