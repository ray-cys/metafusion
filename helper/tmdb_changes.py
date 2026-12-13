"""Durable TMDb change-feed planning for incremental rechecks."""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta, timezone

from helper.state_db import (
    STATE_DATABASE,
    StateDatabaseError,
    load_application_record,
    save_application_record,
)
from helper.tmdb import CHANGE_REFRESH_REUSE_SECONDS, tmdb_api_request
from helper.tmdb_change_details import classify_change_work

CHANGE_STATE_KEY = "tmdb_change_feed_v1"
CLOSED_FEED_KEY = "tmdb_closed_change_feed_v1"
MAX_CHANGE_PAGES = 1000
CLOSED_DAY_GRACE_HOURS = 2
CLOSED_DAY_RECHECK_HOURS = 8


class TMDbChangeFeedError(RuntimeError):
    """Raised when a complete, trustworthy TMDb change window cannot be read."""


def _utc(value=None):
    if value is None:
        return datetime.now(timezone.utc)
    if isinstance(value, datetime):
        parsed = value
    else:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def prepare_tmdb_change_plan(
    config,
    scan_decisions,
    *,
    targeted=False,
    force_provider_baseline=False,
    now=None,
    path=None,
):
    """Plan a bounded change window or require one authoritative baseline scan."""
    incremental = config.get("incremental", {})
    current = _utc(now)
    plan = {
        "enabled": bool(
            incremental.get("enabled", True) and incremental.get("tmdb_change_rechecks", True)
        ),
        "status": "disabled",
        "force_full_scan": False,
        "checkpoint_candidate": None,
    }
    if not plan["enabled"]:
        return plan
    if targeted:
        plan["status"] = "targeted_run"
        return plan
    if config.get("settings", {}).get("dry_run", False):
        plan["status"] = "dry_run"
        return plan

    plan["checkpoint_candidate"] = current.isoformat()
    if force_provider_baseline:
        plan["status"] = "baseline_full_scan"
        return plan

    try:
        saved = load_application_record(CHANGE_STATE_KEY, path=path or STATE_DATABASE)
    except StateDatabaseError:
        saved = None
    try:
        stamp = saved.get("completed_at") if isinstance(saved, dict) else None
        completed = _utc(stamp) if stamp else None
    except (TypeError, ValueError):
        completed = None
    if completed is None or completed > current:
        if scan_decisions and all(scan_decisions.values()):
            plan["status"] = "baseline_full_scan"
        else:
            plan.update(status="baseline_required", force_full_scan=True)
        return plan

    # TMDb accepts at most a 14-day change window. Date parameters are inclusive,
    # so a 13-day difference is the largest unambiguous 14-calendar-day window.
    if (current.date() - completed.date()).days > 13:
        plan.update(status="checkpoint_stale", force_full_scan=True)
        return plan

    end_date = current.date().isoformat()
    previous_probes = saved.get("unclassified_change_probes")
    if not isinstance(previous_probes, dict) or previous_probes.get("date") != end_date:
        previous_probes = {}
    plan.update(
        status="ready",
        unclassified_probes=dict.fromkeys(previous_probes.get("endpoints", [])),
        empty_detail_probes=previous_probes.get("empty", {}),
        start_date=completed.date().isoformat(),
        end_date=end_date,
        previous_checkpoint=completed.isoformat(),
        refresh_window={
            "end_date": current.date().isoformat(),
            "previous": {
                key: stamp for key, stamp in saved["refresh_queries"].items()
                if isinstance(stamp, (int, float)) and 0 <= current.timestamp() - stamp < CHANGE_REFRESH_REUSE_SECONDS
            } if isinstance(saved.get("refresh_queries"), dict) else {},
            "day_start": current.replace(hour=0, minute=0, second=0, microsecond=0).timestamp(),
            "verified": set(),
            "refreshed": {},
            "evidence": {},
        },
    )
    previous_day = (current.date() - timedelta(days=1)).isoformat()
    grace_passed = current.timestamp() >= plan["refresh_window"]["day_start"] + CLOSED_DAY_GRACE_HOURS * 3600
    finalized = saved.get("finalized_closed_day")
    plan["finalized_closed_day"] = finalized
    day_gap = (current.date() - completed.date()).days
    if day_gap == 1 or (day_gap == 0 and grace_passed and finalized != previous_day):
        plan["start_date"] = previous_day
        try:
            closed = load_application_record(CLOSED_FEED_KEY, path=path or STATE_DATABASE) or {}
        except StateDatabaseError:
            closed = {}
        plan["closed_day"] = {
            "checked_at": current.timestamp(),
            "midnight": plan["refresh_window"]["day_start"],
            "previous": closed,
            "snapshots": {},
            "path": path or STATE_DATABASE,
            "reused": 0,
        }
    return plan


async def _fetch_change_window(config, media_type, plan, session):
    changed = set()
    page = 1
    total_pages = 1
    while page <= total_pages:
        response = await tmdb_api_request(
            config,
            f"{media_type}/changes",
            params={
                "start_date": plan["start_date"],
                "end_date": plan["end_date"],
                "page": page,
            },
            cache=False,
            include_locale=False,
            session=session,
        )
        if not isinstance(response, dict) or not isinstance(response.get("results"), list):
            raise TMDbChangeFeedError(
                f"TMDb {media_type} change page {page} was unavailable or invalid"
            )
        try:
            advertised_pages = max(1, int(response.get("total_pages") or 1))
        except (TypeError, ValueError) as error:
            raise TMDbChangeFeedError(f"TMDb {media_type} change page count was invalid") from error
        if advertised_pages > MAX_CHANGE_PAGES:
            raise TMDbChangeFeedError(
                f"TMDb {media_type} change window exceeds the {MAX_CHANGE_PAGES}-page safety limit"
            )
        total_pages = max(total_pages, advertised_pages)
        for record in response["results"]:
            if isinstance(record, dict) and record.get("id") is not None:
                changed.add(str(record["id"]))
        page += 1
    return changed, total_pages


async def _changed_ids_for_type(config, media_type, local_ids, plan, session):
    local = {str(value) for value in local_ids or [] if str(value).strip()}
    if not local:
        return set(), 0
    closed = plan.get("closed_day")
    if closed is None:
        ids, pages = await _fetch_change_window(config, media_type, plan, session)
        return local & ids, pages

    day = plan["start_date"]
    now = closed["checked_at"]
    previous = closed["previous"].get(media_type, {})
    if (
        previous.get("date") == day
        and isinstance(previous.get("ids"), list)
        and 0 <= now - previous["checked_at"] < CLOSED_DAY_RECHECK_HOURS * 3600
    ):
        old_ids, old_pages = set(previous["ids"]), 0
        closed["snapshots"][media_type] = previous
        closed["reused"] += previous["pages"]
    else:
        old_ids, old_pages = await _fetch_change_window(
            config, media_type, {**plan, "end_date": day}, session
        )
        if now >= closed["midnight"] + CLOSED_DAY_GRACE_HOURS * 3600:
            closed["snapshots"][media_type] = {
                "date": day, "checked_at": now, "ids": sorted(old_ids), "pages": old_pages,
            }
    active_ids, active_pages = await _fetch_change_window(
        config, media_type, {**plan, "start_date": plan["end_date"]}, session
    )
    return local & (old_ids | active_ids), old_pages + active_pages


async def collect_tmdb_change_rechecks(config, plan, inventory_by_library, session):
    """Return changed Plex rating keys only after both feeds complete."""
    if plan.get("status") != "ready":
        return {
            "rating_keys": {},
            "changed_ids": {"movie": [], "tv": []},
            "pages": {"movie": 0, "tv": 0},
            "selected_items": {"movie": 0, "tv": 0},
        }
    local_ids = {"movie": set(), "tv": set()}
    for records in inventory_by_library.values():
        for record in records or []:
            media_type = str(record.get("media_type") or "").lower()
            if media_type in {"show", "shows"}:
                media_type = "tv"
            if media_type in local_ids and record.get("tmdb_id") is not None:
                local_ids[media_type].add(str(record["tmdb_id"]))

    movie_result, tv_result = await asyncio.gather(
        _changed_ids_for_type(config, "movie", local_ids["movie"], plan, session),
        _changed_ids_for_type(config, "tv", local_ids["tv"], plan, session),
    )
    closed = plan.get("closed_day")
    if closed and closed["snapshots"] and closed["snapshots"] != closed["previous"]:
        try:
            save_application_record(CLOSED_FEED_KEY, closed["snapshots"], path=closed["path"])
        except StateDatabaseError:
            # The complete in-memory result is still usable for this job.
            pass
    changed_ids = {"movie": movie_result[0], "tv": tv_result[0]}
    rating_keys = {}
    selected_items = {"movie": set(), "tv": set()}
    for library, records in inventory_by_library.items():
        selected = set()
        for record in records or []:
            media_type = str(record.get("media_type") or "").lower()
            if media_type in {"show", "shows"}:
                media_type = "tv"
            tmdb_id = record.get("tmdb_id")
            rating_key = record.get("rating_key")
            if (
                media_type in changed_ids
                and tmdb_id is not None
                and str(tmdb_id) in changed_ids[media_type]
                and rating_key is not None
            ):
                selected.add(str(rating_key))
                selected_items[media_type].add((str(library), str(rating_key)))
        if selected:
            rating_keys[str(library)] = selected
    change_work, detail_probes = await classify_change_work(config, plan, inventory_by_library, rating_keys, session)
    return {
        "rating_keys": rating_keys,
        "change_work": change_work,
        "detail_probes": detail_probes,
        "closed_pages_reused": closed["reused"] if closed else 0,
        "finalized_closed_day": (
            plan["start_date"] if closed and closed["snapshots"] else plan.get("finalized_closed_day")
        ),
        "probe_outcomes": plan.get("probe_outcomes", {}),
        "changed_ids": {media_type: sorted(values) for media_type, values in changed_ids.items()},
        "pages": {"movie": movie_result[1], "tv": tv_result[1]},
        "selected_items": {
            media_type: len(values) for media_type, values in selected_items.items()
        },
    }


def commit_tmdb_change_checkpoint(plan, summary, *, path=None):
    """Advance the feed only after its associated MetaFusion job succeeded."""
    completed_at = plan.get("checkpoint_candidate")
    if not completed_at or plan.get("status") not in {
        "ready",
        "baseline_full_scan",
        "baseline_required",
        "checkpoint_stale",
    }:
        return False
    record = {
        "completed_at": str(completed_at),
        "mode": str(plan.get("status")),
        "movie_pages": int((summary or {}).get("pages", {}).get("movie", 0)),
        "tv_pages": int((summary or {}).get("pages", {}).get("tv", 0)),
        "movie_matches": len((summary or {}).get("changed_ids", {}).get("movie", [])),
        "tv_matches": len((summary or {}).get("changed_ids", {}).get("tv", [])),
    }
    window = plan.get("refresh_window")
    if plan["status"] == "ready" and window:
        record["finalized_closed_day"] = (summary or {}).get("finalized_closed_day") or plan.get("finalized_closed_day")
        record["unclassified_change_probes"] = {
            "date": plan["end_date"],
            "endpoints": list(plan.get("unclassified_probes", {}))[-72:],
            "empty": dict(list(plan.get("empty_detail_probes", {}).items())[-72:]),
        }
        cutoff = time.time() - CHANGE_REFRESH_REUSE_SECONDS
        fresh_queries = {
            key: stamp for key, stamp in {**window["previous"], **window["refreshed"]}.items()
            if isinstance(stamp, (int, float)) and stamp >= cutoff
        }
        record["refresh_queries"] = dict(sorted(fresh_queries.items(), key=lambda pair: pair[1], reverse=True)[:4096])
    return save_application_record(CHANGE_STATE_KEY, record, path=path or STATE_DATABASE)
