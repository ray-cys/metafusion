import json
import sqlite3

from helper import extraction_coverage as coverage
from helper.config import config_for_library
from helper.findings import publish_findings
from helper.managed_poster_repair import due_repairs
from helper.state_db import _connect


def test_sweep_quota_cursor_and_slow_mount(monkeypatch):
    paths = [(f"{n:05}", "poster", str(n)) for n in range(2000)]
    settings = {"run_times": ["03:00", "07:00", "11:00", "15:00", "19:00", "23:00"]}
    calls = []
    monkeypatch.setattr(coverage, "file_state", lambda path: calls.append(path) or "verified")
    batch, probes, counts = coverage.probe_posters(paths, None, [paths[0]], settings)
    assert len(batch) == len(probes) == len(calls) == 24
    assert counts == {
        "estimated_sweep_runs": 84,
        "estimated_sweep_days": 14,
        "eligible_posters": 2000,
    }
    assert len(coverage.probe_posters(paths, None, [], {"schedule": False})[0]) == 64
    clock = iter([0, 0.26])
    monkeypatch.setattr(coverage.time, "monotonic", lambda: next(clock))
    batch, _, counts = coverage.probe_posters(paths, (json.dumps(paths[-2]),), [], {})
    assert (
        batch == [paths[-1]]
        and counts["estimated_sweep_runs"] == 2000
        and counts["estimated_sweep_days"] is None
    )


def test_probe_allows_second_writer_and_changed_owner_is_discarded(tmp_path, monkeypatch):
    dbpath = tmp_path / "db"
    db = _connect(dbpath)
    path = str(tmp_path / "poster.jpg")
    db.execute(
        "INSERT INTO media_state(cache_key,server_id,library_uuid,rating_key,payload) VALUES('key','s','l','9','{}')"
    )
    db.execute(
        "INSERT INTO asset_ownership(cache_key,media_type,asset_type,destination) VALUES('key','movie','poster',?)",
        (path,),
    )
    db.commit()
    db.close()

    def probe(destination):
        assert destination == path
        other = sqlite3.connect(dbpath, timeout=0)
        with other:
            other.execute("UPDATE asset_ownership SET destination='moved' WHERE cache_key='key'")
        other.close()
        return "missing"

    monkeypatch.setattr(coverage, "file_state", probe)
    cfg = {
        "_findings_scopes": {"Movies": {"server_id": "s", "library_uuid": "l"}},
        "_coverage_inventory": {"Movies": [{"rating_key": "9", "media_type": "movie"}]},
        "_coverage_items": {
            ("Movies", "9"): {"posters": {"poster": ["previously_verified", path]}}
        },
    }
    publish_findings(cfg, True, path=dbpath, base_dir=tmp_path)
    assert cfg["_coverage_summary"]["Movies"]["managed_files_sampled"] == 1
    assert not due_repairs(("kometa", "s", "l"), path=dbpath)
    assert not cfg.get("_native_observations")


def test_library_configuration_shares_evidence_and_isolates_nested_overrides():
    cfg = {
        "plex": {"path_maps": [{"from": "/original"}]},
        "_coverage_items": {("Movies", "1"): {}},
        "library_overrides": {"TV": {"plex_metadata": {"fields": ["summary"]}}},
    }
    movies = config_for_library(cfg, "Movies")
    tv = config_for_library(cfg, "TV")
    assert tv["_coverage_items"] is movies["_coverage_items"] is cfg["_coverage_items"]
    tv["plex"]["path_maps"][0]["from"] = "/new"
    tv["plex_metadata"]["fields"].append("title")
    assert movies["plex"]["path_maps"] == [{"from": "/original"}]
    assert cfg["library_overrides"]["TV"]["plex_metadata"]["fields"] == ["summary"]
