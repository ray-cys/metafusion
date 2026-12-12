import asyncio

from modules import cleanup as cleanup_module


def cleanup_config(mode, tmp_path):
    return {
        "settings": {"mode": mode, "path": str(tmp_path)},
        "cleanup": {"confirmation_scans": 1, "grace_hours": 0},
    }


def test_cleanup_preserves_disabled_and_unmanaged_assets(monkeypatch, tmp_path):
    asset_root = tmp_path / "assets"
    disabled_poster = asset_root / "movie" / "Old Movie (2000)" / "poster.jpg"
    manual_background = asset_root / "movie" / "Manual Movie (2001)" / "fanart.jpg"
    managed_background = asset_root / "movie" / "Generated Movie (2002)" / "fanart.jpg"
    for asset in (disabled_poster, manual_background, managed_background):
        asset.parent.mkdir(parents=True, exist_ok=True)
        asset.write_bytes(b"asset")

    cache = {
        "movie:Old Movie:2000": {"poster_path": str(disabled_poster)},
        "movie:Generated Movie:2002": {
            "background_path": str(managed_background),
            "background_checksum": cleanup_module.sha256_file(managed_background),
        },
    }
    monkeypatch.setattr(cleanup_module, "load_cache", lambda: cache)

    result = asyncio.run(
        cleanup_module.cleanup_title_orphans(
            cleanup_config("kometa", tmp_path),
            {
                "dry_run": False,
                "metadata_basic": False,
                "metadata_enhanced": False,
                "poster": False,
                "season": False,
                "background": True,
            },
            asset_path=asset_root,
            preloaded_plex_metadata={},
            safe_library_types={"movie"},
        )
    )

    assert disabled_poster.exists()
    assert manual_background.exists()
    assert not managed_background.exists()
    assert result.assets == 1
    assert result.assets_preserved == 1
    assert result.assets_skipped == 0
    assert result.cache_entries == 2


def test_cleanup_dry_run_does_not_persist_cache(monkeypatch, tmp_path):
    cache = {"movie:Old Movie:2000": {"title": "Old Movie", "year": 2000}}
    monkeypatch.setattr(cleanup_module, "load_cache", lambda: cache)

    result = asyncio.run(
        cleanup_module.cleanup_title_orphans(
            cleanup_config("kometa", tmp_path),
            {
                "dry_run": True,
                "metadata_basic": False,
                "metadata_enhanced": False,
                "poster": False,
                "season": False,
                "background": False,
            },
            preloaded_plex_metadata={},
            safe_library_types={"movie"},
        )
    )

    assert "movie:Old Movie:2000" in cache
    assert result.dry_run is True
    assert result.titles == 1
    assert result.cache_entries == 1


def test_cleanup_requires_an_explicit_complete_inventory(monkeypatch, tmp_path):
    cache = {"movie:Old Movie:2000": {"media_type": "movie"}}
    monkeypatch.setattr(cleanup_module, "load_cache", lambda: cache)

    removed = asyncio.run(
        cleanup_module.cleanup_title_orphans(
            cleanup_config("plex", tmp_path),
            {"dry_run": False},
            preloaded_plex_metadata={},
        )
    )

    assert removed.titles == 0
    assert removed.skipped_reason
    assert "movie:Old Movie:2000" in cache


def test_cleanup_only_removes_cache_for_safe_library_types(monkeypatch, tmp_path):
    cache = {
        "movie:Old Movie:2000": {"media_type": "movie"},
        "tv:Old Show:2001": {"media_type": "tv"},
    }
    monkeypatch.setattr(cleanup_module, "load_cache", lambda: cache)

    result = asyncio.run(
        cleanup_module.cleanup_title_orphans(
            cleanup_config("plex", tmp_path),
            {"dry_run": False},
            preloaded_plex_metadata={},
            safe_library_types={"movie"},
        )
    )

    assert "movie:Old Movie:2000" not in cache
    assert "tv:Old Show:2001" in cache
    assert result.mode == "plex"
    assert result.cache_entries == 1
    assert result.yaml_entries == 0
    assert result.assets == 0


def test_cleanup_handles_shared_canonical_asset_owners(monkeypatch, tmp_path):
    asset_root = tmp_path / "assets"
    shared_poster = asset_root / "movie" / "Shared Movie (2000)" / "poster.jpg"
    shared_poster.parent.mkdir(parents=True)
    shared_poster.write_bytes(b"shared-managed-artwork")
    checksum = cleanup_module.sha256_file(shared_poster)
    cache = {
        "movie:plex:1": {
            "media_type": "movie",
            "title": "Shared Movie",
            "year": 2000,
            "poster_path": str(shared_poster),
            "poster_checksum": "not-the-current-checksum",
        },
        "movie:plex:2": {
            "media_type": "movie",
            "title": "Shared Movie",
            "year": 2000,
            "poster_path": str(shared_poster),
            "poster_checksum": checksum,
        },
    }
    monkeypatch.setattr(cleanup_module, "load_cache", lambda: cache)

    result = asyncio.run(
        cleanup_module.cleanup_title_orphans(
            cleanup_config("kometa", tmp_path),
            {
                "dry_run": False,
                "metadata_basic": False,
                "metadata_enhanced": False,
                "poster": True,
                "season": False,
                "background": False,
            },
            asset_path=asset_root,
            preloaded_plex_metadata={},
            safe_library_types={"movie"},
        )
    )

    assert not shared_poster.exists()
    assert result.assets == 1
    assert result.titles == 1
    assert not cache


def test_cleanup_scope_protects_unselected_live_titles_and_unknown_children(monkeypatch, tmp_path):
    import yaml

    from helper import state_db

    movie = "movie:plex:10"
    tv = "tv:plex:20"
    cache = {
        movie: {"title": "Movie", "year": 2020, "rating_key": "10", "media_type": "movie"},
        tv: {"title": "Show", "year": 2022, "rating_key": "20", "media_type": "tv",
             "seasons": {"2": {}}},
    }
    metadata = tmp_path / "metadata"
    metadata.mkdir()
    (metadata / "movie_metadata.yml").write_text(yaml.safe_dump({"metadata": {
        "Movie (2020) [Extended]": {"title": "Alternate title"},
    }}))
    (metadata / "tv_metadata.yml").write_text(yaml.safe_dump({"metadata": {
        "Show (2022)": {"seasons": {2: {"episodes": {1: {"title": "Still here"}}}}},
    }}))
    monkeypatch.setattr(cleanup_module, "load_cache", lambda: cache)
    db = tmp_path / "cleanup.sqlite3"
    state_db.observe_cleanup_candidate("false-candidate", {"cache_key": movie, **cache[movie]}, "title", path=db)
    state_db.observe_cleanup_candidate("unknown-child", {"cache_key": tv, **cache[tv]}, "season", season_number=2, path=db)
    monkeypatch.setattr(cleanup_module, "load_cleanup_candidates", lambda: state_db.load_cleanup_candidates(path=db))
    monkeypatch.setattr(cleanup_module, "cancel_live_cleanup_candidates", lambda keys: state_db.cancel_live_cleanup_candidates(keys, path=db))
    result = asyncio.run(cleanup_module.cleanup_title_orphans(
        cleanup_config("kometa", tmp_path), {},
        preloaded_plex_metadata={"selected-show": {
            "library_type": "tv", "ratingKey": "20", "title": "Show", "year": 2022,
            "seasons_episodes": {}, "child_inventory_complete": False,
        }},
        safe_library_types={"movie", "tv"},
        verified_inventory=[
            {"media_type": "movie", "rating_key": "10", "title": "Movie", "year": 2020},
            {"media_type": "tv", "rating_key": "20", "title": "Show", "year": 2022},
        ],
    ))
    assert set(cache) == {movie, tv}
    assert result.live_candidates_cancelled == 1
    assert [r["candidate_key"] for r in state_db.load_cleanup_candidates(path=db)] == ["unknown-child"]
    assert state_db.load_cleanup_history(path=db)[0]["status"] == "cancelled"
    assert result.cache_entries == result.yaml_entries == result.candidates_pending == 0
