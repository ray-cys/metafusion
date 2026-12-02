"""Optional TMDb change detail for locally bound titles with unresolved provider gaps."""

import asyncio
import hashlib
import json
import sqlite3
from datetime import datetime, timezone

from helper.state_db import StateDatabaseError, _connect
from helper.tmdb import tmdb_api_request

DETAIL_BUDGET = 4
METADATA_KEYS = {
    "overview",
    "tagline",
    "runtime",
    "genres",
    "title",
    "original_title",
    "name",
    "original_name",
    "translations",
    "release_dates",
    "credits",
}


def change_work(response):
    """Unknown or incomplete history keeps the existing broad item recheck."""
    if not isinstance(response, dict) or response.get("total_pages", 1) != 1:
        return set()
    work = set()
    for change in response.get("changes") or []:
        if not isinstance(change, dict):
            return set()
        key = change.get("key")
        if key in METADATA_KEYS:
            work.add("metadata")
        elif key == "images":
            for item in change.get("items") or []:
                value = item.get("value") if isinstance(item, dict) else None
                if (
                    not isinstance(value, dict)
                    or not value
                    or value.keys() - {"poster", "backdrop"}
                ):
                    return set()
                if "poster" in value:
                    work.add("poster")
                if "backdrop" in value:
                    work.add("background")
            if not change.get("items"):
                return set()
        else:
            return set()
    return work


def open_gap_items(config):
    db = _connect(writable=False)
    if db is None:
        return set()
    try:
        rows = db.execute("SELECT payload FROM native_findings WHERE resolved_at IS NULL")
        findings = (json.loads(row[0]) for row in rows)
        return {
            (f["server_id"], f["library_uuid"], f["plex_rating_key"], f["tmdb_id"])
            for f in findings
            if f["mode"] == config.get("settings", {}).get("mode", "kometa")
            and f["reason_code"]
            in {
                "source_missing",
                "artwork_missing",
                "no_candidate_returned",
                "no_eligible_candidate",
            }
        }
    finally:
        db.close()


async def refine_gap_work(config, plan, inventories, selected, session):
    if not selected or not config.get("_findings_scopes"):
        return {}
    try:
        gaps = open_gap_items(config)
    except (StateDatabaseError, sqlite3.Error, ValueError, KeyError, TypeError):
        return {}
    candidates = {}
    for library, keys in selected.items():
        scope = config["_findings_scopes"].get(library, {})
        for row in inventories[library]:
            rating, tmdb = str(row.get("rating_key")), str(row.get("tmdb_id"))
            if (
                rating in keys
                and (scope.get("server_id"), scope.get("library_uuid"), rating, tmdb) in gaps
            ):
                kind = "movie" if row["media_type"] == "movie" else "tv"
                candidates.setdefault(f"{kind}/{tmdb}", []).append((library, rating))
    # Rotate priority across UTC dates when the number of eligible titles exceeds the budget.
    endpoints = sorted(
        candidates, key=lambda k: hashlib.sha256((plan["end_date"] + k).encode()).digest()
    )[:DETAIL_BUDGET]

    async def lookup(endpoint):
        response = await asyncio.wait_for(
            tmdb_api_request(
                config,
                endpoint + "/changes",
                params={k: plan[k] for k in ("start_date", "end_date")},
                retries=1,
                cache=False,
                include_locale=False,
                session=session,
            ),
            timeout=4,
        )
        window = plan.get("refresh_window")
        if window and isinstance(response, dict):
            stamps = []
            for change in response.get("changes") or []:
                for item in change.get("items") or [] if isinstance(change, dict) else []:
                    try:
                        timestamp = datetime.fromisoformat(item["time"].replace("Z", "+00:00"))
                        stamps.append(timestamp.replace(tzinfo=timestamp.tzinfo or timezone.utc).timestamp())
                    except (KeyError, AttributeError, TypeError, ValueError, OverflowError):
                        continue
            if stamps:
                window["evidence"][endpoint] = max(stamps)
        return change_work(response)

    results = await asyncio.gather(*(lookup(e) for e in endpoints), return_exceptions=True)
    work = {}
    for endpoint, lanes in zip(endpoints, results, strict=True):
        if isinstance(lanes, set) and lanes:
            for library, rating in candidates[endpoint]:
                work.setdefault(library, {})[rating] = sorted(lanes)
    return work
