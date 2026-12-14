"""Preview and quarantine explicitly scoped MetaFusion output."""

import hashlib
import json
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from helper.config import BASE_CONFIG_DIR
from helper.io import sha256_file
from helper.output_management import OutputManagementError, _safe_asset_decision
from helper.quarantine import (
    QuarantineError,
    kometa_metadata_paths,
    quarantine_managed_asset,
    quarantine_root,
)
from helper.reporting import retain_diagnostic_reports, write_diagnostic_report
from helper.state_db import StateDatabaseError, find_media_state, load_asset_ownership

ARTWORK_NAMES = {
    "background": re.compile(r"fanart\.jpg", re.I),
    "poster": re.compile(r"poster\.jpg", re.I),
    "season": re.compile(r"(?:season\d+|season-specials-poster)\.jpg", re.I),
}


def validate_bulk_options(args, libraries):
    if not args.bulk:
        return "--all-libraries and --output-plan require --bulk" if args.all_libraries or args.output_plan else None
    if args.output_action not in {"preview", "remove"} or args.output_type == "all":
        return "--bulk requires preview or remove and exactly one explicit --output-type"
    if bool(libraries) == args.all_libraries or args.rating_key or args.tmdb_id:
        return "--bulk requires either --library or --all-libraries and does not accept item IDs"
    if bool(args.output_plan) != (args.output_action == "remove"):
        return "bulk removal requires --output-plan from a preview; preview takes no token"
    if args.season_number is not None and (args.output_type != "season" or args.season_number < 0):
        return "--season-number is only valid for bulk season artwork and must be nonnegative"
    if args.output_type == "metadata":
        if not args.all_libraries or not args.media_type:
            return "bulk metadata requires --all-libraries and --media-type movie or show"
    elif args.media_type:
        return "bulk artwork uses library scope; --media-type is reserved for whole metadata files"
    return None


def _metadata_entries(config, media_types):
    paths = kometa_metadata_paths(config)
    if not paths:
        raise OutputManagementError("Whole-file removal requires a regular Kometa metadata directory in Kometa mode.")
    entries = []
    for kind in media_types:
        path = paths[kind]
        entry = {"output_type": "metadata_file", "destination": str(path), "owner": {"media_type": kind}}
        if path.is_symlink() or (path.exists() and not path.is_file()):
            entry.update(status="protected", reason="metadata destination is not a regular file")
        elif not path.exists():
            entry.update(status="already_absent", reason="metadata file is absent")
        else:
            # Hash the whole file, including any manual fields or comments.
            entry.update(status="eligible", reason="entire Kometa file, including manual fields",
                         checksum=sha256_file(path), bytes=path.stat().st_size)
        entries.append(entry)
    return entries


def _artwork_entries(config, output_type, libraries, season_number):
    records = find_media_state(libraries=libraries, limit=1_000_000)
    if len(records) >= 1_000_000:
        raise OutputManagementError("The bulk scope is too large. Select a smaller library scope.")
    scope = {row["cache_key"]: row for row in records}
    groups = {}
    for claim in load_asset_ownership():
        destination = Path(claim["destination"])
        groups.setdefault(destination.resolve(strict=False), []).append(claim)

    entries = []
    for path, claims in sorted(groups.items()):
        selected = [
            claim for claim in claims
            if claim["cache_key"] in scope and claim["asset_type"] == output_type
            and (season_number is None or str(season_number) == str(claim["season_number"]))
        ]
        if not selected:
            continue
        first = selected[0]
        owner = scope[first["cache_key"]]
        decision = _safe_asset_decision(config, owner, first, "preview")
        if not ARTWORK_NAMES[output_type].fullmatch(path.name):
            decision.update(status="protected", reason="destination is not a recognized artwork filename")
        elif len(claims) != len(selected) or any(
            claim["checksum"] != first["checksum"] or claim["destination"] != first["destination"]
            for claim in selected
        ):
            decision.update(status="protected", reason="destination has a competing or out-of-scope claim")
        decision["owner"] = {
            key: owner.get(key) for key in (
                "cache_key", "server_id", "library_uuid", "library_name", "rating_key",
                "media_type", "title", "year", "tmdb_id", "imdb_id", "tvdb_id", "edition",
            )
        }
        decision["claims"] = [claim["cache_key"] for claim in selected]
        if decision["status"] == "eligible":
            decision["bytes"] = path.stat().st_size
        entries.append(decision)
    return entries


def plan_bulk_output(config, output_type, libraries, media_types, season_number):
    entries = (_metadata_entries(config, media_types) if output_type == "metadata"
               else _artwork_entries(config, output_type, libraries, season_number))
    plan = {"mode": config.get("settings", {}).get("mode", "kometa"), "output_type": output_type,
            "libraries": libraries, "media_types": media_types, "season_number": season_number,
            "entries": entries}
    token = hashlib.sha256(json.dumps(plan, sort_keys=True).encode()).hexdigest()
    return plan, token


def apply_bulk_output(config, plan, token, expected, *, acknowledge_metadata_loss):
    if token != expected:
        raise OutputManagementError("The bulk preview no longer matches. Create a fresh preview.")
    if config.get("settings", {}).get("dry_run"):
        raise OutputManagementError("Bulk removal requires dry-run mode to be disabled.")
    if plan["output_type"] == "metadata" and not acknowledge_metadata_loss:
        raise OutputManagementError("Whole-file removal requires --acknowledge-metadata-loss.")
    for entry in plan["entries"]:
        if entry["status"] != "eligible":
            continue
        try:
            history_id = quarantine_managed_asset(
                config, entry["destination"], entry["owner"],
                output_type=entry["output_type"], season_number=entry.get("season_number"),
                checksum=entry["checksum"], history_source="manual",
            )
        except (OSError, QuarantineError, StateDatabaseError, sqlite3.Error) as error:
            entry.update(status="failed", reason=str(error))
        else:
            entry.update(status="quarantined", history_id=history_id)


def write_bulk_output_report(plan, token, *, retention):
    now = datetime.now(timezone.utc)
    folder = BASE_CONFIG_DIR / "reports"
    path = folder / f"bulk-output-management-{now.strftime('%Y%m%d-%H%M%S%f')}.txt"
    lines = [
        "MetaFusion bulk output management", f"Output type: {plan['output_type']}",
        f"Libraries: {', '.join(plan['libraries']) or 'All recorded libraries'}",
        f"Preview token: {token}", f"Recovery folder: {quarantine_root()}",
        f"Eligible or quarantined bytes: {sum(entry.get('bytes', 0) for entry in plan['entries']):,}", "",
    ]
    lines.extend(
        f"- [{entry['status']}] {entry['destination']} | {entry['reason']}"
        + (f" | Restore history ID: {entry['history_id']}" if "history_id" in entry else "")
        for entry in plan["entries"]
    )
    report = write_diagnostic_report(path, "\n".join(lines) + "\n", report_type="bulk_output_management",
                                     data={**plan, "preview_token": token}, generated_at=now)
    retain_diagnostic_reports(folder, "bulk-output-management", retention)
    return report
