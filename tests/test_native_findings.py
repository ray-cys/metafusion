import json
import logging
from datetime import datetime, timedelta, timezone

import pytest

from helper import findings
from helper.dashboard import collect_dashboard_snapshot, render_dashboard
from helper.state_db import record_item_failure, save_provider_health

START = datetime(2026, 10, 1, tzinfo=timezone.utc)
ITEM = {
    "library": "Shows",
    "library_uuid": "tv",
    "server_id": "plex",
    "rating_key": "12",
    "title": "9-1-1",
    "tmdb_id": "75219",
    "season_number": 10,
}
ASSET = {**ITEM, "asset_type": "season 10 poster"}
GAP = {
    **ASSET,
    "category": "artwork_missing",
    "provider_attempts": [
        {"provider": "TMDb", "candidates": 0, "status": "no_candidates", "url": "private-token"}
    ],
}


def publish(tmp, day, cfg, ok=True):
    findings.publish_findings(
        cfg, ok, path=tmp / "state", base_dir=tmp, now=START + timedelta(days=day)
    )
    report = findings.export_findings("findings", tmp / "explicit", path=tmp / "state")
    return json.loads(report.with_suffix(".json").read_text())["data"]


def test_finding_lifecycle_retention_and_atomicity(tmp_path, monkeypatch):
    cfg = {"_artwork_gaps": [GAP, GAP]}
    p = publish(tmp_path, 0, cfg)
    (item,) = p["open"]
    assert item["observations"] == 1 and item["reason_code"] == "no_candidate_returned"
    assert "private-token" not in json.dumps(p)
    assert publish(tmp_path, 1, cfg)["run"]["changes"]["persistent"] == 1
    held = publish(tmp_path, 10, {"_execution": {"targeted": True}})
    assert held["open"][0]["last_checked_at"] == (START + timedelta(days=1)).isoformat()
    assert held["run"]["changes"]["not_rechecked"] == 1
    assert item["title"] in render_dashboard(collect_dashboard_snapshot(path=tmp_path / "state"))
    cfg = {
        "_artwork_evaluations": [{**ASSET, "destination_state": "present", "provider": "Plex"}],
        "_adoption_audit_records": [{**ASSET, "status": "filesystem_verified", "provider": "Plex"}],
    }
    closed = publish(tmp_path, 11, cfg)
    assert closed["open"] == []
    (resolved,) = closed["recently_resolved"]
    assert (
        resolved["resolution"] == "filesystem_verified"
        and resolved["recovery_evidence"]["provider"] == "Plex"
    )
    cfg = {"_artwork_gaps": [GAP]}
    assert publish(tmp_path, 12, cfg)["open"][0]["finding_id"] == item["finding_id"]
    folder = tmp_path / "reports"
    (folder / "other.json").write_text("keep")
    saved = (folder / "findings-latest.json").read_bytes()
    with monkeypatch.context() as m:

        def fail(*args):
            raise OSError("disk unavailable")

        m.setattr(findings, "atomic_write_json", fail)
        with pytest.raises(OSError):
            publish(tmp_path, 16, {})
    assert (folder / "findings-latest.json").read_bytes() == saved
    pruned = publish(tmp_path, 43, {})
    assert len(pruned["open"]) == 1 and pruned["recently_resolved"] == []
    assert len(pruned["run_history"]) == 2
    assert sorted(p.name for p in folder.glob("*.json")) == ["findings-latest.json", "other.json"]


def test_scoped_recovery_and_metadata(tmp_path):
    p = publish(
        tmp_path,
        0,
        {
            "_artwork_gaps": [
                {**ASSET, "category": "ownership_collision"},
                {
                    **GAP,
                    "season_number": 5,
                    "asset_type": "season 5 poster",
                    "provider_attempts": [{"candidates": 1}],
                },
            ],
            "_metadata_provenance_records": [
                {**ITEM, "action": "source_missing", "field_path": "summary"}
            ],
            "_job_library_results": {"Shows": {"status": "failed"}},
            "_findings_guard": {"Shows": {"status": "held", "missing": [{}]}},
        },
        False,
    )
    assert len(p["open"]) == 6
    p = publish(
        tmp_path,
        1,
        {
            "_artwork_evaluations": [{**ASSET, "destination_state": "present"}],
            "_metadata_provenance_records": [{**ITEM, "action": "filled", "field_path": "summary"}],
            "_job_library_results": {"Shows": {"status": "success"}},
            "_findings_guard": {"Shows": {"status": "trusted"}},
        },
    )
    assert len(p["open"]) == 2
    assert len(publish(tmp_path, 2, {"_findings_inventory": {("other", "tv"): set()}})["open"]) == 2
    assert len(publish(tmp_path, 3, {"_findings_inventory": {("plex", "tv"): set()}})["open"]) == 0


def test_provider_retry_audit_sources(tmp_path):
    start = START.isoformat()
    cfg = {"_findings_started": start}
    path = tmp_path / "state"
    record_item_failure(
        "plex",
        "tv",
        "12",
        PermissionError("secret text"),
        library_name="Shows",
        now=START,
        path=path,
    )
    save_provider_health("key", "TMDb", consecutive_failures=2, now=START, path=path)
    folder = tmp_path / "reports"
    folder.mkdir()

    def audit(index, status, **updates):
        payload = {
            "report_type": "kometa_application_audit",
            "generated_at": (START + timedelta(hours=index)).isoformat(),
            "data": {"metadata_items": [{"status": status, **ITEM}]},
            **updates,
        }
        (folder / f"kometa-application-audit-{index}.json").write_text(json.dumps(payload))

    audit(1, "partial")
    audit(2, "selected", report_type="other")
    audit(3, "selected", data=None)
    p = publish(tmp_path, 1, cfg)
    assert set(p["open_by_reason"]) == {"partial", "provider_unavailable", "retry_pending"}
    assert "secret text" not in json.dumps(p)
    assert p["run"]["unreadable_audits"]
    audit(4, "applied")
    audit(5, "applied")
    save_provider_health("key", "TMDb", successful=True, now=START + timedelta(days=2), path=path)
    cfg = {
        "_findings_started": (START + timedelta(days=1)).isoformat(),
        "_native_observations": [
            (ITEM | {"season_number": None}, "item_processing", "retry_succeeded", True, {})
        ],
    }
    assert publish(tmp_path, 2, cfg)["open"] == []
    assert publish(tmp_path, 3, {})["run"]["changes"]["resolved"] == 0


def test_job_findings_export_failure_is_visible(tmp_path, monkeypatch, caplog):
    from test_phase26_orchestration_matrix import _patch_job_services

    import metafusion

    _patch_job_services(monkeypatch, tmp_path)

    def fail(*args, **kwargs):
        raise OSError("read-only volume")

    monkeypatch.setattr(metafusion, "publish_findings", fail)
    assert metafusion.run_metafusion_job(
        {"settings": {"mode": "kometa"}}, logging.getLogger("findings")
    )
    assert "Export unavailable" in caplog.text


def test_empty_field_and_probe_are_not_recovery(tmp_path):
    p = publish(
        tmp_path,
        0,
        {
            "_artwork_gaps": [
                {
                    **ASSET,
                    "asset_type": "season 10 season",
                    "category": "post_write_checksum_mismatch",
                },
                {**ITEM, "asset_type": "metadata", "category": "policy_preserved_missing"},
            ],
            "_metadata_provenance_records": [
                {
                    **ITEM,
                    "target": "plex_api",
                    "field_path": "summary",
                    "action": "unchanged",
                    "value_fingerprint": None,
                }
            ],
        },
    )
    assert set(p["open_by_reason"]) == {
        "source_missing",
        "post_write_checksum_mismatch",
        "policy_preserved_missing",
    }
    p = publish(
        tmp_path, 1, {"_native_observations": [(ITEM, "metadata", "identity_verified", True, {})]}
    )
    assert len(p["open"]) == 3


def test_confirmed_season_removal_requires_matching_scope_and_season(tmp_path):
    from helper.state_db import record_cleanup_history

    cfg = {"_artwork_gaps": [GAP, {**GAP, "asset_type": "season 11 poster", "season_number": 11}]}
    publish(tmp_path, 0, cfg)
    t = START + timedelta(days=1)
    record_cleanup_history(
        "automated",
        "remove",
        "completed",
        ITEM,
        output_type="season_state",
        season_number=10,
        now=t,
        path=tmp_path / "state",
    )
    p = publish(
        tmp_path,
        1,
        {"_findings_started": t.isoformat(), "_findings_inventory": {("plex", "tv"): {"12"}}},
    )
    assert [r["season_number"] for r in p["open"]] == [11]
    assert p["recently_resolved"][0]["resolution"] == "season_removed"


def test_job_logs_scoped_coverage(tmp_path, monkeypatch, caplog):
    from test_phase26_orchestration_matrix import _patch_job_services

    import metafusion

    _patch_job_services(monkeypatch, tmp_path)
    def publish(config, *_args, **_kwargs):
        config["_coverage_summary"] = {"Movies": {"fields": {"previously_verified": 1}, "posters": {"never_checked": 1, "policy_protected": 2},
                                                  "unknown_child_inventories": 0, "managed_files_sampled": 0, "eligible_posters": 0, "estimated_sweep_runs": 0, "estimated_sweep_days": None}}
        return dict.fromkeys(("new", "persistent", "resolved", "not_rechecked"), 0)
    monkeypatch.setattr(metafusion, "publish_findings", publish)
    with caplog.at_level(logging.INFO):
        assert metafusion.run_metafusion_job({"settings": {"mode": "kometa"}}, logging.getLogger("findings"))
    assert "[Coverage] Movies" in caplog.text
    assert "Verified on an earlier run: 1" in caplog.text
    assert "Never checked: 1" in caplog.text and "Protected by policy: 2" in caplog.text
    assert "never_checked" not in caplog.text and "catalogue_sha256" not in caplog.text


def test_compact_findings_and_cli_action_report(tmp_path, monkeypatch, capsys):
    import metafusion
    from helper.state_db import _connect, save_application_record

    db = tmp_path / "state"
    assert findings.export_findings("action-needed", tmp_path, path=db) is None
    _connect(db).close()
    assert findings.export_findings("action-needed", tmp_path, path=db) is None
    publish(tmp_path, 0, {
        "_artwork_gaps": [{**ASSET, "category": "ownership_collision"}],
        "_metadata_provenance_records": [{**ITEM, "action": "source_missing", "field_path": "summary"}],
        "_native_observations": [
            ({"title": "Formula 1"}, "application/championship", "partial", False, {"next_eligible_at": "invalid"})
        ],
    })
    folder = tmp_path / "reports"
    compact = json.loads((folder / "findings-latest.json").read_text())
    assert compact["schema_version"] == 2 and compact["open_count"] == 3
    assert not {"open", "run_history", "recently_resolved"} & compact.keys()
    key = 'kometa_readback:["server","library","/kometa"]'
    save_application_record(key, {"12": {"poster": {"due": 1}}}, path=db)
    monkeypatch.setattr(metafusion, "STATE_DATABASE", db)
    monkeypatch.setattr(metafusion, "BASE_CONFIG_DIR", tmp_path)
    assert metafusion._handle_sqlite_only_command(metafusion.parse_cli_args(["--export-report", "action-needed"])) == 0
    exported = next(folder.glob("action-needed-*.json"))
    payload = json.loads(exported.read_text())["data"]
    assert payload["waiting_on_provider"] == {"source_missing": 1}
    by_reason = {row["reason_code"]: row for row in payload["actionable"]}
    assert by_reason["ownership_collision"]["operator_command"] == "--explain-item --rating-key 12"
    assert by_reason["partial"]["operator_command"] is None and not by_reason["partial"]["overdue"]
    assert payload["overdue_readback"][0]["plex_rating_key"] == "12"
    assert str(exported.with_suffix(".txt")) in capsys.readouterr().out


def test_legacy_movie_collision_recovers_only_after_sole_claim_is_proven(tmp_path):
    destination = str(tmp_path / "poster.jpg")
    gap = {
        "library": "Movies", "library_uuid": "Unknown", "server_id": "plex",
        "rating_key": "14", "title": "Example IMAX", "tmdb_id": "100",
        "media_type": "movie", "asset_type": "poster", "category": "ownership_collision",
        "destination": destination, "conflicting_owner": "movie:plex:12",
    }
    assert len(publish(tmp_path, 0, {"_artwork_gaps": [gap]})["open"]) == 1
    scope = ("plex", "movies")
    verified = {
        "_findings_scopes": {"Movies": {"library_uuid": "movies", "server_id": "plex"}},
        "_findings_inventory": {scope: {"14"}},
        "_verified_movie_destinations": {scope: {destination: [{"rating_key": "14", "tmdb_id": "100"}]}},
        "_verified_movie_live": {scope: {"12", "14"}},
    }
    assert len(publish(tmp_path, 1, verified)["open"]) == 1
    verified["_verified_movie_live"][scope].remove("12")
    assert len(publish(tmp_path, 2, verified, ok=False)["open"]) >= 1
    result = publish(tmp_path, 3, verified)
    assert not result["open"]
    assert any(row["resolution"] == "ownership_conflict_cleared" for row in result["recently_resolved"])


def test_native_findings_group_provider_fields_by_title(tmp_path):
    config = {"_metadata_provenance_records": [
        {**ITEM, "action": "source_missing", "field_path": "summary"},
        {**ITEM, "action": "source_missing", "field_path": "tagline"},
    ]}
    publish(tmp_path, 0, config)
    report = publish(tmp_path, 1, {})
    assert report["provider_field_gaps"] == 2
    assert report["provider_gaps_by_title"] == {"titles": 1, "examples": [{
        "library": "Shows", "title": "9-1-1", "plex_rating_key": "12",
        "fields": 2, "last_checked_at": START.isoformat(),
    }]}
    latest = json.loads((tmp_path / "reports" / "findings-latest.json").read_text())
    assert latest["actionable_count"] == 0 and latest["run"]["changes"]["not_rechecked"] == 2


def test_actionable_freshness_ranks_changed_findings_and_retains_unchecked(tmp_path):
    old = {**ITEM, "rating_key": "10"}
    active = {**ITEM, "rating_key": "11"}
    publish(tmp_path, 0, {"_native_observations": [
        (old, "episode_mapping", "episode_order_unresolved", False, {}),
        (active, "episode_mapping", "episode_order_unresolved", False, {}),
    ]})
    publish(tmp_path, 2, {"_native_observations": [
        (active, "episode_mapping", "episode_layout_conflict", False, {}),
    ]})
    report = findings.export_findings("action-needed", tmp_path, path=tmp_path / "state",
                                     now=START + timedelta(days=2, hours=2))
    current, stale = json.loads(report.with_suffix(".json").read_text())["data"]["actionable"]
    assert current["reason_code"] == "episode_layout_conflict"
    assert current["checked_in_latest_run"] and current["last_checked_age_hours"] == 2
    assert not stale["checked_in_latest_run"] and stale["last_checked_age_hours"] == 50
    assert "Awaiting recheck" in report.read_text()
    assert findings._finding_freshness({}, START, None) == {
        "last_checked_age_hours": None, "checked_in_latest_run": False,
    }


def test_actionable_findings_group_episode_slots_and_preserve_raw_records(tmp_path):
    observations = [
        ({**ITEM, "rating_key": "10", "season_number": 1, "episode_number": number},
         "episode_mapping", "episode_layout_conflict", False, {})
        for number in (2, 3)
    ]
    observations.append(({**ITEM, "rating_key": "11", "title": "Other show"},
                         "episode_mapping", "episode_order_unresolved", False, {}))
    publish(tmp_path, 0, {"_native_observations": observations})
    # A newer check changes the grouped last-checked timestamp independently of rank.
    publish(tmp_path, 1, {"_native_observations": [observations[1]]})
    report = findings.export_findings("action-needed", tmp_path, path=tmp_path / "state",
                                     now=START + timedelta(days=2))
    data = json.loads(report.with_suffix(".json").read_text())["data"]
    assert len(data["actionable"]) == 3
    assert len(data["actionable_by_title"]) == 2
    group = next(group for group in data["actionable_by_title"] if group["plex_rating_key"] == "10")
    assert group["finding_count"] == 2 and set(group["episode_slots"]) == {"S01E02", "S01E03"}
    assert group["checked_in_latest_run"]
    assert "Episodes: S01E02, S01E03" in report.read_text()
    oldest_first = sorted(data["actionable"], key=lambda row: row["last_checked_at"])
    updated = findings._actionable_titles(oldest_first, START + timedelta(days=2), data["run"]["run_id"])
    assert next(group for group in updated if group["plex_rating_key"] == "10")["checked_in_latest_run"]


def test_unscoped_source_gaps_reconcile_only_against_trusted_unique_matches(tmp_path):
    old = {**ITEM, "library": "Unknown", "server_id": "unknown", "library_uuid": "Unknown",
           "field_path": "summary", "action": "source_missing"}
    scoped = {**old, **ITEM}
    ambiguous = {**scoped, "library": "Other", "library_uuid": "other"}
    duplicate = {**old, "field_path": "content_rating"}
    cfg = {"_metadata_provenance_records": [
        old, scoped, ambiguous, duplicate, {**duplicate, **ITEM},
    ]}
    assert publish(tmp_path, 0, cfg)["provider_field_gaps"] == 5
    cfg["_findings_inventory"] = {("plex", "tv"): {"12"}}
    cfg["_metadata_provenance_records"] = []
    assert publish(tmp_path, 1, cfg, ok=False)["provider_field_gaps"] == 5
    report = publish(tmp_path, 2, cfg)
    assert report["provider_field_gaps"] == 4
    assert {r["operation"] for r in report["open"] if r["library"] == "Unknown"} == {"field/summary"}
    import sqlite3
    from contextlib import closing

    with closing(sqlite3.connect(tmp_path / "state")) as db:
        rows = [json.loads(row[0]) for row in db.execute("SELECT payload FROM native_findings WHERE resolved_at IS NOT NULL")]
    (resolved,) = [r for r in rows if r.get("resolution") == "reconciled_to_scoped_finding"]
    assert resolved["operation"] == "field/content_rating"


def test_episode_layout_rechecks_are_scoped_bounded_and_revision_aware(tmp_path, monkeypatch):
    import sqlite3
    from types import SimpleNamespace

    from helper.episode_identity import EPISODE_LAYOUT_RULE_REVISION
    from modules.processing import _plan_episode_layout_rechecks

    path = tmp_path / "state"
    cfg = {"settings": {"mode": "kometa"}, "_episode_layout_recheck_budget": [2]}
    settings = {"metadata_basic": True}
    section = SimpleNamespace(type="show")
    live = [SimpleNamespace(ratingKey=str(i)) for i in range(1, 6)]
    assert not findings.episode_layout_recheck_keys("kometa", "plex", "tv", {"1"}, limit=2, path=path)
    events = []
    for rating, evidence in (
        ("0", {}), ("1", {}), ("2", {}), ("3", {}),
        ("4", {"layout_rule_revision": EPISODE_LAYOUT_RULE_REVISION}),
    ):
        events.append(({**ITEM, "rating_key": rating, "episode_number": 2}, "episode_mapping",
                       "episode_layout_conflict", False, evidence))
    events.append(({**ITEM, "rating_key": "5", "library_uuid": "other"}, "episode_mapping",
                   "episode_layout_conflict", False, {}))
    publish(tmp_path, 0, {"_native_observations": events})
    assert findings.episode_layout_recheck_keys(
        "kometa", "plex", "tv", {item.ratingKey for item in live}, limit=2, path=path,
    ) == {"1", "2"}

    def select(mode, server, library, keys, *, limit):
        return findings.episode_layout_recheck_keys(mode, server, library, keys, limit=limit, path=path)

    from unittest.mock import patch
    with patch("modules.processing.episode_layout_recheck_keys", side_effect=select):
        _plan_episode_layout_rechecks(cfg, section, "plex", "tv", live, settings, True, True)
        assert "_episode_layout_recheck_keys" not in cfg
        cfg["_tmdb_selective_planning"] = True
        cfg["_execution"] = {"targeted": True}
        _plan_episode_layout_rechecks(cfg, section, "plex", "tv", live, settings, True, True)
        assert "_episode_layout_recheck_keys" not in cfg
        cfg.pop("_execution")
        _plan_episode_layout_rechecks(cfg, section, "plex", "tv", live, settings, True, True)
        assert cfg["_episode_layout_recheck_keys"] == {"1", "2"}
        assert cfg["_episode_layout_recheck_budget"] == [0]
    with patch("modules.processing.episode_layout_recheck_keys", side_effect=sqlite3.OperationalError("busy")):
        cfg["_episode_layout_recheck_budget"] = [1]
        _plan_episode_layout_rechecks(cfg, section, "plex", "tv", live, settings, True, True)
        assert cfg["_episode_layout_recheck_budget"] == [1]

    publish(tmp_path, 1, {"_native_observations": [
        ({**ITEM, "rating_key": "1", "episode_number": 2}, "episode_mapping", "local_bonus_material", True, {}),
        ({**ITEM, "rating_key": "2", "episode_number": 2}, "episode_mapping", "episode_layout_conflict", False,
         {"layout_rule_revision": EPISODE_LAYOUT_RULE_REVISION}),
    ]})
    assert select("kometa", "plex", "tv", {item.ratingKey for item in live}, limit=2) == {"3"}
