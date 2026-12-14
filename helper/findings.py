"""Versioned findings export. Only fresh observations may change incident state."""

import hashlib
import json
from collections import Counter
from datetime import datetime, timedelta, timezone
from itertools import chain
from pathlib import Path
from uuid import uuid4

from helper.application_followup import upgrade_queue
from helper.build_info import build_info
from helper.config import get_feature_flags
from helper.episode_identity import EPISODE_LAYOUT_RULE_REVISION
from helper.extraction_coverage import collect_coverage, prepare_coverage
from helper.io import atomic_write_json
from helper.metadata_provenance import value_fingerprint
from helper.report_identity import report_identity
from helper.reporting import retain_diagnostic_reports, write_diagnostic_report
from helper.state_db import _connect

RETENTION_DAYS = 30
EMPTY_VALUES = {None, value_fingerprint(""), value_fingerprint([])}


def _event(record, operation, code, *, resolved=False, **evidence):
    return record, operation, code, resolved, evidence


def _events(config, success):
    targeted = config.get("_execution", {}).get("targeted")
    for gap in config.get("_artwork_gaps", []):
        category = gap.get("category") or "unknown"
        asset = gap.get("asset_type") or "metadata"
        if asset.endswith(" season") and gap.get("season_number") is not None:
            asset = f"season {gap['season_number']} poster"
        attempts = [
            {k: a[k] for k in ("provider", "status", "candidates") if k in a}
            for a in gap.get("provider_attempts", [])
        ]
        code = category
        if category == "artwork_missing":
            code = (
                "no_eligible_candidate"
                if any(a.get("candidates") for a in attempts)
                else "no_candidate_returned"
                if attempts
                else "artwork_missing"
            )
        yield _event(
            gap,
            asset,
            code,
            provider_attempts=attempts,
            **({"season_air_date": gap["season_air_date"]} if gap.get("season_air_date") else {}),
            destination=gap.get("destination"),
            conflicting_owner=gap.get("conflicting_owner"),
        )
    for record in config.get("_artwork_evaluations", []):
        if record.get("destination_state") == "present":
            yield _event(
                record,
                record["asset_type"],
                "destination_present",
                resolved=True,
                provider=record.get("provider"),
                action=record.get("action"),
            )
    for record in config.get("_adoption_audit_records", []):
        if record.get("status") == "filesystem_verified":
            season = record.get("season_number")
            asset = f"season {season} poster" if season is not None else record["asset_type"]
            yield _event(
                record, asset, "filesystem_verified", resolved=True, provider=record.get("provider")
            )
    for record in config.get("_metadata_provenance_records", []):
        action = record.get("action")
        if (
            record.get("target") == "plex_api"
            and action == "unchanged"
            and record.get("value_fingerprint") in EMPTY_VALUES
        ):
            action = "source_missing"
        if action in {
            "source_missing",
            "locked_skipped",
            "filled",
            "tags_added",
            "created",
            "updated",
            "unchanged",
        }:
            yield _event(
                record,
                "field/" + record["field_path"],
                action,
                resolved=action not in {"source_missing", "locked_skipped"},
                policy=record.get("policy"),
                target_value_present=record.get("value_fingerprint") not in EMPTY_VALUES,
                provider=record.get("source_provider"),
            )
    for name, result in config.get("_job_library_results", {}).items():
        passed = result.get("status") == "success"
        yield _event(
            {"library": name},
            "targeted_library_processing" if targeted else "library_processing",
            "library_checked" if passed else "library_processing_failed",
            resolved=passed,
        )
    for name, guard in config.get("_findings_guard", {}).items():
        held = guard["status"] in {"held", "unverified"}
        yield _event(
            {"library": name},
            "inventory",
            guard["status"],
            resolved=not held,
            baseline=guard.get("baseline"),
            observed=guard.get("observed"),
            missing=len(guard.get("missing", [])),
        )
    for event in config.get("_native_observations", []):
        if event[1] != "kometa_readback" and not event[1].startswith("application/readback/"):
            yield event
    yield _event(
        {},
        "targeted_job" if targeted else "job",
        "completed" if success else "incomplete_coverage",
        resolved=success,
        **config.get("_findings_job_error", {}),
    )


def _finding(config, record, operation):
    library = record.get("library") or record.get("library_name")
    scope = config.get("_findings_scopes", {}).get(library, {})
    server = record.get("server_id") or scope.get("server_id")
    library_id = record.get("library_uuid") or scope.get("library_uuid")
    identity = report_identity(record)
    key = identity["plex_rating_key"]
    mode = config.get("settings", {}).get("mode", "kometa")
    component = record.get("component", "core")
    subject = key or (identity["tmdb_id"], identity["edition"], record.get("title"))
    parts = [
        mode,
        component,
        server,
        library_id or library,
        subject,
        operation,
        identity["season_number"],
        record.get("episode_number"),
    ]
    if record.get("readback_root"):
        parts.append(record["readback_root"])
    fingerprint = hashlib.sha256(json.dumps(parts).encode()).hexdigest()
    return {
        "finding_id": fingerprint,
        "library": library,
        "library_uuid": library_id,
        "server_id": server,
        "component": component,
        "episode_number": record.get("episode_number"),
        "mode": mode,
        "operation": operation,
        "title": record.get("title"),
        "media_type": record.get("media_type"),
        **identity,
    }


def _apply(db, opened, item, code, resolved, evidence, stamp, run_id, changes):
    key = item["finding_id"]
    old = opened.get(key)
    if resolved and old is None:
        return
    if resolved:
        # A healthy file can coexist with a policy conflict, failed upgrade or
        # verification error. File presence proves only a previous missing file.
        if code == "filesystem_verified" and old["reason_code"] == "ownership_collision":
            return
        if code == "destination_present" and old["reason_code"] not in {
            "no_eligible_candidate",
            "no_candidate_returned",
            "provider_unavailable",
            "identity_unresolved",
            "artwork_missing",
        }:
            return
        if code == "identity_verified" and old["reason_code"] not in {
            "identity_rejected",
            "tmdb_missing",
            "tmdb_failure",
        }:
            return
        row = dict(
            old,
            status="resolved",
            resolved_at=stamp,
            resolution=code,
            recovery_evidence=evidence,
            last_checked_at=stamp,
        )
        del opened[key]
        changes["resolved"] += 1
    else:
        row = dict(
            item,
            reason_code=code,
            last_changed_at=(
                old.get("last_changed_at", old["first_seen"]) if old and old["reason_code"] == code else stamp
            ),
            status="open",
            next_action=(
                "await_provider_update" if code == "source_missing" else
                "inspect_episode_mapping" if code in {"episode_order_unresolved", "episode_layout_conflict"} else
                "review_ownership"
                if code in {"protected_output", "ownership_collision", "locked_skipped"}
                else "verify_application"
                if item["operation"].startswith("application/")
                else "inspect_retry_queue"
                if code.startswith("retry_")
                else "check_storage_permissions"
                if evidence.get("error_type") == "PermissionError"
                else "review_inventory"
                if item["operation"] == "inventory"
                else "recheck_on_eligible_scan"
            ),
            evidence=evidence,
            first_seen=(old or {}).get("first_seen", stamp),
            last_seen=stamp,
            last_checked_at=stamp,
            last_run_id=run_id,
            observations=(old or {}).get("observations", 0) + 1,
        )
        opened[key] = row
        changes["persistent" if old else "new"] += 1
    db.execute(
        """INSERT INTO native_findings(id,first_seen,resolved_at,payload) VALUES(?,?,?,?)
                  ON CONFLICT(id,first_seen) DO UPDATE SET resolved_at=excluded.resolved_at,payload=excluded.payload""",
        (key, row["first_seen"], row.get("resolved_at"), json.dumps(row)),
    )


def _audit_events(folder, after, cutoff, stem, report_type, fields, receipts):
    # Read only the existing retained JSON reports; explicit diagnostic commands
    # keep their read-only database contract.
    for path in sorted(folder.glob(f"{stem}-[0-9]*.json")):
        if path.name in receipts:
            continue
        try:
            audit = json.loads(path.read_text(encoding="utf-8"))
            if (
                not isinstance(audit, dict)
                or not isinstance(audit.get("data"), dict)
                or not isinstance(audit.get("generated_at"), str)
            ):
                raise TypeError("invalid audit envelope")
        except (TypeError, ValueError, OSError):
            # An unreadable audit supplies no evidence about its subjects.
            yield path.name, None, []
            continue
        if audit.get("report_type") != report_type:
            continue
        if path.name <= after or audit["generated_at"] < cutoff:
            # Validate historical input without replaying stale decisions over newer observations.
            yield path.name, audit["generated_at"], []
            continue
        events = []
        for field in fields:
            for row in (
                audit["data"].get(field, []) if isinstance(audit["data"].get(field), list) else []
            ):
                status = row.get("status") if isinstance(row, dict) else None
                if (
                    isinstance(status, str)
                    and isinstance(row.get("asset_type") or "", str)
                    and status
                    in {
                        "applied",
                        "partial",
                        "not_applied",
                        "unverifiable",
                        "plex_unavailable",
                        "missing_yaml",
                        "not_selected",
                        "selected",
                        "modified",
                        "local_missing",
                    }
                ):
                    events.append(
                        _event(
                            row,
                            "application/" + (row.get("asset_type") or "metadata"),
                            status,
                            resolved=status in {"applied", "selected"},
                            audited_at=audit["generated_at"],
                        )
                    )
        yield path.name, audit["generated_at"], events


def _database_events(db, started, stamp):
    rows = db.execute(
        """SELECT server_id,library_uuid,library_name,rating_key,media_type,
                          status,failure_class,error_type,attempts,next_retry_at FROM item_retry_queue
                          WHERE last_failed_at BETWEEN ? AND ?""",
        (started, stamp),
    )
    for row in rows:
        yield _event(
            dict(row),
            "item_processing",
            "retry_" + row["status"],
            **{k: row[k] for k in ("failure_class", "error_type", "attempts", "next_retry_at")},
        )

    for row in db.execute(
        "SELECT * FROM provider_health WHERE updated_at BETWEEN ? AND ?",
        (started, stamp),
    ):
        if row["consecutive_failures"] or row["last_success_at"] == row["updated_at"]:
            yield _event(
                {"component": "provider", "title": row["provider"]},
                "connection/" + hashlib.sha256(row["provider_key"].encode()).hexdigest()[:16],
                "provider_unavailable" if row["consecutive_failures"] else "provider_responded",
                resolved=not row["consecutive_failures"],
                failures=row["consecutive_failures"],
                retry_after=row["open_until"],
            )


def _provider_gap_summary(records):
    by_title = {}
    for row in records:
        if row["reason_code"] != "source_missing":
            continue
        key = (row["server_id"], row["library_uuid"], row["plex_rating_key"] or row["title"])
        group = by_title.setdefault(key, {
            "library": row["library"], "title": row["title"], "plex_rating_key": row["plex_rating_key"],
            "fields": 0, "last_checked_at": "",
        })
        group["fields"] += 1
        group["last_checked_at"] = max(group["last_checked_at"], row.get("last_checked_at") or "")
    ranked = sorted(by_title.values(), key=lambda group: (-group["fields"], str(group["title"])))
    return {"titles": len(ranked), "examples": ranked[:12]}


def _scoped_gap_duplicates(opened, inventory, mode):
    """Match older unscoped source gaps to a unique live, scoped equivalent."""
    def key(row):
        return tuple(row.get(name) for name in (
            "mode", "component", "operation", "media_type", "plex_rating_key",
            "tmdb_id", "season_number", "episode_number",
        ))

    scoped = {}
    unscoped = []
    live_counts = Counter(rating for ratings in inventory.values() for rating in ratings)
    for row in opened.values():
        if (row["reason_code"] != "source_missing" or row["mode"] != mode
                or row["component"] != "core" or not row["plex_rating_key"] or not row["tmdb_id"]):
            continue
        server, library = row["server_id"], row["library_uuid"]
        if str(server or "").casefold() in {"", "unknown"}:
            if str(library or "").casefold() in {"", "unknown"}:
                unscoped.append(row)
        elif str(library or "").casefold() not in {"", "unknown"}:
            scoped.setdefault(key(row), []).append(row)
    for old in unscoped:
        candidates = scoped.get(key(old), ())
        if len(candidates) != 1:
            continue
        match = candidates[0]
        scope = match["server_id"], match["library_uuid"]
        rating = match["plex_rating_key"]
        if live_counts[rating] == 1 and rating in inventory.get(scope, ()):
            yield old, match


def episode_layout_recheck_keys(mode, server_id, library_uuid, live_keys, *, limit, path=None):
    """Select a few shows with findings established under earlier mapping rules."""
    db = _connect(path, writable=False)
    if db is None:
        return set()
    try:
        pending = db.execute(
            """
            SELECT json_extract(payload, '$.plex_rating_key') AS rating
            FROM native_findings
            WHERE resolved_at IS NULL
              AND json_extract(payload, '$.operation') = 'episode_mapping'
              AND json_extract(payload, '$.reason_code') = 'episode_layout_conflict'
              AND json_extract(payload, '$.component') = 'core'
              AND json_extract(payload, '$.mode') = ?
              AND json_extract(payload, '$.server_id') = ?
              AND json_extract(payload, '$.library_uuid') = ?
              AND coalesce(json_extract(payload, '$.evidence.layout_rule_revision'), 0) < ?
            GROUP BY rating
            ORDER BY min(json_extract(payload, '$.last_checked_at')), rating
            """,
            (mode, str(server_id), str(library_uuid), EPISODE_LAYOUT_RULE_REVISION),
        )
        selected = set()
        for (rating,) in pending:
            if rating in live_keys:
                selected.add(rating)
                if len(selected) == limit:
                    break
        return selected
    finally:
        db.close()


def publish_findings(config, success, *, path, base_dir, now=None):
    current = now or datetime.now(timezone.utc)
    stamp = current.isoformat()
    cutoff = (current - timedelta(days=RETENTION_DAYS)).isoformat()
    run_id = uuid4().hex
    folder = Path(base_dir) / "reports"
    db = _connect(path, writable=True)
    try:
        plans = prepare_coverage(db, config)
        build = build_info()
        collision_paths = {}
        for row in db.execute("SELECT payload FROM native_findings WHERE resolved_at IS NULL"):
            finding = json.loads(row[0])
            if finding["reason_code"] == "ownership_collision" and (destination := finding["evidence"].get("destination")):
                collision_paths[destination] = str(Path(destination).resolve())

        audits = []
        previous = db.execute(
            "SELECT state_value FROM application_state WHERE state_key='findings_audit_receipts'"
        ).fetchone()
        receipts = json.loads(previous[0]) if previous else {}
        initial_count = len(receipts)
        for mode, stem, report_type, fields in (
            (
                "kometa",
                "kometa-application-audit",
                "kometa_application_audit",
                ("metadata_items", "artwork_items"),
            ),
            ("plex", "plex-artwork-verification", "plex_artwork_verification", ("entries",)),
        ):
            cursor_key = "findings_audit_cursor:" + mode
            cursor = db.execute(
                "SELECT state_value FROM application_state WHERE state_key=?", (cursor_key,)
            ).fetchone()
            for name, checked, events in _audit_events(
                folder, cursor[0] if cursor else "", cutoff, stem, report_type, fields, receipts
            ):
                audits.append((cursor_key, name, mode, checked, events, cursor))
        with db:
            db.execute("DELETE FROM native_findings WHERE resolved_at < ?", (cutoff,))
            db.execute("DELETE FROM findings_runs WHERE finished_at < ?", (cutoff,))
            opened = {
                r["id"]: json.loads(r["payload"])
                for r in db.execute(
                    "SELECT id,payload FROM native_findings WHERE resolved_at IS NULL"
                )
            }
            changes = {"new": 0, "persistent": 0, "resolved": 0}
            audit_errors = []
            for cursor_key, name, mode, checked, events, cursor in audits:
                if checked is None:
                    audit_errors.append(name)
                    continue
                receipts[name] = True
                for record, operation, code, resolved, evidence in events:
                    item = _finding({"settings": {"mode": mode}}, record, operation)
                    _apply(db, opened, item, code, resolved, evidence, checked, run_id, changes)
                db.execute(
                    "INSERT OR REPLACE INTO application_state(state_key,state_value,updated_at) VALUES(?,?,?)",
                    (cursor_key, max(name, cursor[0]) if cursor else name, stamp),
                )
            if len(receipts) != initial_count:
                db.execute(
                    "INSERT OR REPLACE INTO application_state VALUES(?,?,?)",
                    ("findings_audit_receipts", json.dumps(receipts), stamp),
                )
            coverage = collect_coverage(db, config, plans)
            config["_coverage_summary"] = coverage
            readbacks = []
            # Consume in order with the incident updates in the same SQLite transaction.
            for sequence, payload in db.execute("SELECT sequence,event FROM readback_outbox ORDER BY sequence"):
                record, operation, code, resolved, evidence = json.loads(payload)
                item = _finding({"settings": {"mode": "kometa"}}, record, operation)
                _apply(db, opened, item, code, resolved, evidence, evidence.get("checked_at", stamp), run_id, changes)
                if "observed" in evidence:
                    readbacks.append({**report_identity(record), "library": record.get("library"),
                                      "server_id": record.get("server_id"), "library_uuid": record.get("library_uuid"),
                                      "title": record.get("title"), "sequence": sequence, **evidence})
            db.execute("DELETE FROM readback_outbox")
            observed = set()
            recoveries = {}

            for record, operation, code, resolved, evidence in chain(
                _events(config, success),
                _database_events(db, config.get("_findings_started", stamp), stamp),
            ):
                if resolved and not opened:
                    continue
                item = _finding(config, record, operation)
                key = item["finding_id"]
                if key in observed:
                    continue
                if resolved:
                    if key in opened and (key not in recoveries or code == "filesystem_verified"):
                        recoveries[key] = (item, code, evidence)
                else:
                    _apply(db, opened, item, code, False, evidence, stamp, run_id, changes)
                    observed.add(key)
            for key in recoveries.keys() - observed:
                item, code, evidence = recoveries[key]
                _apply(db, opened, item, code, True, evidence, stamp, run_id, changes)
            inventory_by_scope = config.get("_findings_inventory", {})
            if success and inventory_by_scope:
                for old, match in _scoped_gap_duplicates(
                    opened, inventory_by_scope, config.get("settings", {}).get("mode", "kometa"),
                ):
                    _apply(db, opened, old, "reconciled_to_scoped_finding", True,
                           {"scoped_finding_id": match["finding_id"]}, stamp, run_id, changes)
            removed_seasons = {
                tuple(row)
                for row in db.execute(
                    """SELECT server_id, library_uuid, rating_key, season_number FROM cleanup_history
                   WHERE source='automated' AND action='remove' AND status='completed'
                   AND output_type='season_state' AND occurred_at BETWEEN ? AND ?""",
                    (config.get("_findings_started", stamp), stamp),
                )
            }
            for key, old in list(opened.items()):
                scope_key = (old["server_id"], old["library_uuid"])
                if old["reason_code"] == "ownership_collision" and old["library_uuid"] in {None, "", "Unknown"}:
                    scope = config.get("_findings_scopes", {}).get(old["library"], {})
                    if scope.get("server_id") == old["server_id"]:
                        scope_key = (old["server_id"], scope.get("library_uuid"))
                inventory = config.get("_findings_inventory", {}).get(scope_key)
                if (
                    success
                    and old["mode"] == config.get("settings", {}).get("mode", "kometa")
                    and inventory is not None
                    and old["component"] == "core"
                    and not old["operation"].startswith("cleanup/")
                    and old["plex_rating_key"]
                    and key not in observed
                ):
                    if old["plex_rating_key"] not in inventory:
                        _apply(db, opened, old, "item_removed", True, {}, stamp, run_id, changes)
                    elif old["reason_code"] == "ownership_collision":
                        evidence = old["evidence"]
                        destination = evidence.get("destination")
                        owner = evidence.get("conflicting_owner")
                        candidates = config.get("_verified_movie_destinations", {}).get(scope_key, {}).get(str(destination), [])
                        live = config.get("_verified_movie_live", {}).get(scope_key, inventory)
                        if (destination in collision_paths and owner and owner.startswith("movie:plex:")
                                and owner.removeprefix("movie:plex:") not in live and len(candidates) == 1
                                and candidates[0]["rating_key"] == old["plex_rating_key"]
                                and old["tmdb_id"] and str(candidates[0].get("tmdb_id")) == old["tmdb_id"]
                                and not db.execute(
                            "SELECT 1 FROM asset_ownership WHERE destination=? AND cache_key!=?",
                            (collision_paths[destination], f"movie:plex:{old['plex_rating_key']}"),
                        ).fetchone() and old["operation"] in {"poster", "background"} and old["media_type"] in {"movie", "Movie"}):
                            _apply(db, opened, old, "ownership_conflict_cleared", True,
                                   {"destination": destination, "previous_owner": owner}, stamp, run_id, changes)
                    elif (
                        old["server_id"],
                        old["library_uuid"],
                        old["plex_rating_key"],
                        old["season_number"],
                    ) in removed_seasons:
                        _apply(db, opened, old, "season_removed", True, {}, stamp, run_id, changes)
            cleanup = config.get("_cleanup_result")
            results = config.get("_job_library_results", {})
            run = {
                "run_id": run_id,
                "started_at": config.get("_findings_started"),
                "artwork_present_by_action": dict(
                    Counter(
                        r.get("action", "unknown")
                        for r in config.get("_artwork_evaluations", [])
                        if r.get("destination_state") == "present"
                    )
                ),
                "fields_by_action": dict(
                    Counter(
                        r.get("action", "unknown")
                        for r in config.get("_metadata_provenance_records", [])
                    )
                ),
                "plex_readback": readbacks,
                "extraction_coverage": coverage,
                "finished_at": stamp,
                "build": build,
                "cleanup": {
                    k: getattr(cleanup, k, 0)
                    for k in (
                        "titles",
                        "seasons",
                        "episodes",
                        "assets",
                        "ownership_deferred",
                        "assets_preserved",
                        "candidates_pending",
                        "failures",
                    )
                },
                "status": "completed" if success else "incomplete",
                "mode": config.get("settings", {}).get("mode", "kometa"),
                "unreadable_audits": audit_errors,
                "targeted": bool(config.get("_execution", {}).get("targeted")),
                "enabled_operations": get_feature_flags(config),
                "libraries": results,
                "full_scan_libraries": config.get("_successful_full_scan_libraries", []),
                "changes": {
                    **changes,
                    "not_rechecked": sum(r["last_run_id"] != run_id for r in opened.values()),
                },
            }
            db.execute("INSERT INTO findings_runs VALUES(?,?,?)", (run_id, stamp, json.dumps(run)))
        groups = {}
        for row in opened.values():
            group_code = row["evidence"].get("error_type") or row["reason_code"]
            group = groups.setdefault(group_code, {"count": 0, "examples": []})
            group["count"] += 1
            if len(group["examples"]) < 3:
                group["examples"].append(row["finding_id"])
        actionable = [row for row in opened.values() if row["reason_code"] not in PASSIVE_FINDINGS]
        actionable.sort(key=_finding_recent_key, reverse=True)
        payload = {
            "schema_version": 2,
            "kind": "summary",
            "generated_at": stamp,
            "resolved_retention_days": RETENTION_DAYS,
            "run": run,
            "open_count": len(opened),
            "issue_groups": groups,
            "provider_field_gaps": sum(row["reason_code"] == "source_missing" for row in opened.values()),
            "provider_gaps_by_title": _provider_gap_summary(opened.values()),
            "actionable_count": len(actionable),
            "new_actionable_count": sum(row["first_seen"] == stamp for row in actionable),
            "actionable_examples": _actionable_titles(actionable, datetime.fromisoformat(stamp), run_id)[:12],
            "open_by_reason": dict(Counter(r["reason_code"] for r in opened.values())),
        }
        atomic_write_json(folder / "findings-latest.json", payload)
        return run["changes"]
    finally:
        db.close()


PASSIVE_FINDINGS = {"source_missing", "awaiting_provider_episode"}


def _finding_freshness(row, current, latest_run_id):
    try:
        checked = datetime.fromisoformat(row.get("last_checked_at") or "")
        age_hours = round(max(0, (current - checked).total_seconds()) / 3600, 1)
    except (TypeError, ValueError):
        age_hours = None
    return {
        "last_checked_age_hours": age_hours,
        "checked_in_latest_run": latest_run_id is not None and row.get("last_run_id") == latest_run_id,
    }


def _finding_recent_key(row):
    return (row.get("last_changed_at") or row.get("first_seen") or "", row.get("last_checked_at") or "")


def _actionable_titles(rows, current, run_id):
    """Preserve raw findings and present one prioritized group per Plex title."""
    groups = {}
    for row in rows:
        title_key = (
            row.get("server_id"), row.get("library_uuid") or row["library"],
            row.get("plex_rating_key") or row.get("title") or row["finding_id"],
        )
        group = groups.get(title_key)
        if group is None:
            group = {
                **{key: row[key] for key in ("finding_id", "reason_code", "title", "library", "last_checked_at")},
                **_finding_freshness(row, current, run_id),
                "plex_rating_key": row.get("plex_rating_key"),
                "finding_count": 0,
                "episode_slots": [],
            }
            groups[title_key] = group
        group["finding_count"] += 1
        if row.get("last_checked_at", "") > group.get("last_checked_at", ""):
            group["last_checked_at"] = row["last_checked_at"]
            group.update(_finding_freshness(row, current, run_id))
        season, episode = row.get("season_number"), row.get("episode_number")
        if isinstance(season, int) and isinstance(episode, int):
            slot = f"S{season:02d}E{episode:02d}"
            if slot not in group["episode_slots"]:
                group["episode_slots"].append(slot)
    return list(groups.values())


def _actionable_title_line(group):
    prefix = f"{group['library'] or 'Global'} | {group['title'] or 'Unknown'} | Findings: {group['finding_count']}"
    slots = group["episode_slots"]
    if slots:
        prefix += f" | Episodes: {', '.join(sorted(slots))}"
    return f"{prefix} | Last checked: {group['last_checked_at']}" + (
        "" if group["checked_in_latest_run"] else " | Awaiting recheck"
    )


def export_findings(kind, base_dir, *, path, retention=10, now=None):
    """Export detailed findings or the actionable queue using only SQLite."""
    current = now or datetime.now(timezone.utc)
    db = _connect(path, writable=False)
    if db is None:
        return None
    try:
        db.execute("BEGIN")
        history_sql = "SELECT payload FROM findings_runs ORDER BY finished_at DESC"
        if kind == "action-needed":
            history_sql += " LIMIT 1"
        history = [json.loads(row[0]) for row in db.execute(history_sql)]
        if not history:
            return None
        records = [
            json.loads(row[0]) for row in db.execute(
                "SELECT payload FROM native_findings WHERE resolved_at IS NULL ORDER BY id"
            )
        ]
        latest_run_id = history[0].get("run_id")
        for row in records:
            row.update(_finding_freshness(row, current, latest_run_id))
        counts = dict(Counter(row["reason_code"] for row in records))
        if kind == "findings":
            resolved = [json.loads(row[0]) for row in db.execute(
                "SELECT payload FROM native_findings WHERE resolved_at IS NOT NULL ORDER BY resolved_at DESC"
            )]
            data = {
                "schema_version": 1,
                "open": records, "open_by_reason": counts, "run": history[0],
                "run_history": history, "recently_resolved": resolved,
                "provider_field_gaps": counts.get("source_missing", 0),
                "provider_gaps_by_title": _provider_gap_summary(records),
                "generated_at": current.isoformat(), "resolved_retention_days": RETENTION_DAYS,
            }
            lines = [f"MetaFusion findings | Open {len(records)} | Recently resolved {len(resolved)}"]
            lines.extend(["", "Actionable findings"])
            actionable = sorted(
                (row for row in records if row["reason_code"] not in PASSIVE_FINDINGS),
                key=_finding_recent_key, reverse=True,
            )
            data["actionable_by_title"] = _actionable_titles(actionable, current, latest_run_id)
            lines.extend(_actionable_title_line(group) for group in data["actionable_by_title"])
            lines.extend(["", "Individual actionable findings", *(_finding_report_line(row) for row in actionable)])
            gaps = data["provider_gaps_by_title"]
            lines.append(f"\nProvider field gaps | Fields {data['provider_field_gaps']} | Titles {gaps['titles']}")
            lines.extend(
                f"{group['library'] or 'Global'} | {group['title'] or 'Unknown'} | "
                f"Missing fields {group['fields']} | Latest check {group['last_checked_at'] or 'Unknown'}"
                for group in gaps["examples"]
            )
            lines.extend(["", "Waiting for provider episodes"])
            lines.extend(_finding_report_line(row) for row in records if row["reason_code"] == "awaiting_provider_episode")
            lines.extend(["", "Recently resolved", *(_finding_report_line(row) for row in resolved)])
        else:
            active = []
            for row in records:
                if row["reason_code"] in PASSIVE_FINDINGS:
                    continue
                deadline = _finding_deadline(row)
                try:
                    overdue_finding = bool(deadline and datetime.fromisoformat(deadline) < current)
                except (TypeError, ValueError):
                    overdue_finding = False
                active.append({**row, "next_eligible_at": deadline, "overdue": overdue_finding,
                               "operator_command": _finding_command(row)})
            active.sort(key=lambda row: (row["overdue"], *_finding_recent_key(row)), reverse=True)
            passive = {code: count for code, count in counts.items() if code in PASSIVE_FINDINGS}
            overdue = []
            now_ns = int(current.timestamp() * 1e9)
            for key, value in db.execute(
                "SELECT state_key, state_value FROM application_state WHERE state_key LIKE 'kometa_readback:%'"
            ):
                server_id, library_uuid, _root = json.loads(key.split(":", 1)[1])
                pending = json.loads(value)
                upgrade_queue(pending)
                for rating, outputs in pending.items():
                    for output, schedule in outputs.items():
                        if isinstance(schedule, dict) and isinstance(schedule.get("due"), int) and schedule["due"] < now_ns:
                            overdue.append({
                                "server_id": server_id, "library_uuid": library_uuid, "plex_rating_key": rating,
                                "output": output, "due_at": datetime.fromtimestamp(schedule["due"] / 1e9, timezone.utc).isoformat(),
                                "last_outcome": schedule.get("last_outcome"), "next_action": "verify_application",
                            })
            overdue.sort(key=lambda row: row["due_at"])
            data = {"run": history[0], "actionable": active, "waiting_on_provider": passive, "overdue_readback": overdue}
            data["actionable_by_title"] = _actionable_titles(active, current, latest_run_id)
            lines = [f"MetaFusion action needed | Findings {len(active)} | Overdue Plex readbacks {len(overdue)}",
                     f"Waiting on provider | {sum(passive.values())}", "",
                     *(_actionable_title_line(group) for group in data["actionable_by_title"]),
                     "", "Individual actionable findings", *(_finding_report_line(row) for row in active)]
            for row in overdue:
                lines.append(f"Plex rating key {row['plex_rating_key']} | {row['output']} | Due {row['due_at']} | Use --kometa-application-audit --rating-key {row['plex_rating_key']}")
    finally:
        db.close()
    destination = Path(base_dir) / "reports" / f"{kind}-{current:%Y%m%d-%H%M%S%f}.txt"
    report = write_diagnostic_report(destination, "\n".join(lines) + "\n",
                                     report_type=kind.replace("-", "_"), data=data, generated_at=current)
    retain_diagnostic_reports(report.parent, kind, retention)
    return report


def _finding_deadline(row):
    evidence = row.get("evidence", {})
    return evidence.get("next_eligible_at") or evidence.get("next_retry_at") or evidence.get("retry_after")


def _finding_command(row):
    rating = row.get("plex_rating_key")
    action = row.get("next_action")
    if row.get("operation") == "application/championship":
        return None
    command = {
        "verify_application": "--kometa-application-audit",
        "inspect_retry_queue": "--state-report --state-section problems",
    }.get(action, "--explain-item" if rating else None)
    return f"{command} --rating-key {rating}" if command and rating else command


def _finding_report_line(row):
    action = row.get("next_action") or row.get("resolution")
    command = _finding_command(row)
    next_check = _finding_deadline(row)
    age = row.get("last_checked_age_hours")
    freshness = f" | Age {age:g}h" if age is not None else ""
    if row.get("checked_in_latest_run") is False:
        freshness += " | Awaiting recheck"
    return (f"{row.get('library') or 'Global'} | {row.get('title') or row.get('component')} | "
            f"{row['operation']} | {row['reason_code']} | Last checked {row.get('last_checked_at')}{freshness} | "
            f"{action}" + (f" | Next eligible {next_check}" if next_check else "")
            + (" | Overdue" if row.get("overdue") else "")
            + (f" | Use {command}" if command else ""))
