"""Bounded TMDb change detail for locally matched movies and shows."""

import asyncio
import hashlib
import time
from collections import Counter
from datetime import datetime, timezone

from helper.tmdb import tmdb_api_request

DETAIL_BUDGET = 12
EMPTY_DETAIL_BACKOFF_SECONDS = 6 * 3600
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
    "alternative_titles",
    "release_dates",
    "credits",
}


def change_work(response):
    """Unknown or incomplete history keeps the existing broad item recheck."""
    if not isinstance(response, dict) or response.get("total_pages", 1) != 1:
        return set()
    changes = response.get("changes")
    if not isinstance(changes, list) or not changes:
        return set()
    work = set()
    for change in changes:
        if not isinstance(change, dict):
            return set()
        items = change.get("items")
        if not isinstance(items, list) or not items or any(not isinstance(item, dict) or not item for item in items):
            return set()
        key = change.get("key")
        if not isinstance(key, str):
            return set()
        if key in METADATA_KEYS:
            work.add("metadata")
        elif key == "images":
            for item in items:
                value = item.get("value")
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
        else:
            return set()
    return work


def _probe_outcome(response, lanes, season_ids):
    if not isinstance(response, dict) or response.get("total_pages", 1) != 1:
        return "incomplete"
    changes = response.get("changes")
    if changes == []:
        return "empty"
    if not isinstance(changes, list) or not all(isinstance(change, dict) for change in changes):
        return "incomplete"
    if lanes:
        return "classified"
    if season_ids:
        return "season_scoped"
    if any(isinstance(change.get("key"), str) and change["key"] not in METADATA_KEYS | {"images"}
           for change in changes):
        return "unsupported"
    return "incomplete"


def _positive_id(value):
    text = str(value)
    return str(int(text)) if text.isascii() and text.isdecimal() and len(text) <= 12 and int(text) > 0 else None


def episode_gap_changes(endpoint, response):
    """Extract dated season/episode IDs without inferring slots from show-level edits."""
    if not isinstance(response, dict) or not isinstance(response.get("changes"), list):
        return {}
    show = _positive_id(endpoint.removeprefix("tv/"))
    if not show:
        return {}
    changes = {}
    for change in response["changes"]:
        if not isinstance(change, dict) or change.get("key") not in ("season", "episode"):
            continue
        items = change.get("items")
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict) or item.get("action") not in ("added", "updated"):
                continue
            value = item.get("value")
            if not isinstance(value, dict):
                continue
            season = _positive_id(value.get("season_id"))
            episode = _positive_id(value.get("episode_id"))
            if ("episode_id" in value or change["key"] == "episode") and not episode:
                continue
            if not season and not episode:
                continue
            try:
                stamp = datetime.fromisoformat(str(item.get("time")).replace("Z", "+00:00"))
                timestamp = stamp.replace(tzinfo=stamp.tzinfo or timezone.utc).timestamp()
            except (ValueError, OverflowError, OSError):
                continue
            key = (show, season, episode)
            changes[key] = max(timestamp, changes.get(key, 0))
    return changes


def _scoped_season_ids(endpoint, response):
    """Use mixed root/child history only when every group has a known scope."""
    if not endpoint.startswith("tv/") or not isinstance(response, dict) or response.get("total_pages", 1) != 1:
        return {}
    groups = response.get("changes")
    if not isinstance(groups, list) or not groups:
        return {}
    ids = {}
    for group in groups:
        if not isinstance(group, dict):
            return {}
        if group.get("key") not in ("season", "episode"):
            if not change_work({"changes": [group]}):
                return {}
            continue
        items = group.get("items")
        if not isinstance(items, list) or not items:
            return {}
        for item in items:
            value = item.get("value") if isinstance(item, dict) else None
            if not isinstance(value, dict) or item.get("action") not in ("added", "updated"):
                return {}
            season_id = _positive_id(value.get("season_id"))
            if not season_id or (group["key"] == "episode" and not _positive_id(value.get("episode_id"))):
                return {}
            if "season_number" in value:
                number = value["season_number"]
                if type(number) is not int or number < 0:
                    return {}
                if ids.get(season_id) not in (None, number):
                    return {}
                ids[season_id] = number
            else:
                ids.setdefault(season_id, None)
    return ids


def verified_season_numbers(changed_ids, catalogue):
    """Resolve season IDs and optional number hints against the show's catalogue."""
    if not changed_ids or not catalogue:
        return None
    ids = {_positive_id(season.get("id")): number for number, season in catalogue.items()}
    if None in ids or len(ids) != len(catalogue) or not changed_ids.keys() <= ids.keys():
        return None
    if any(hint is not None and ids[identifier] != hint for identifier, hint in changed_ids.items()):
        return None
    return frozenset(ids[identifier] for identifier in changed_ids)


def _show_probe_cost(planning):
    for field in ("seasonCount", "childCount", "leafCount"):
        raw = planning.get(field)
        if isinstance(raw, bool) or not isinstance(raw, (int, str)) or not str(raw).isascii() or not str(raw).isdigit():
            continue
        count = min(int(str(raw)[:6]), 1000)
        if count:
            # Leaf count is only a ranking estimate when Plex omitted season count.
            return (count + 23) // 24 if field == "leafCount" else count
    return 0


async def classify_change_work(config, plan, inventories, selected, session):
    candidates = {}
    costs = {}
    retry_state = config.get("_provider_retry_state")
    gap_ids = {
        str(row["source"][0]) for row in retry_state.episodes.rows.values() if row.get("source")
    } if retry_state is not None else set()
    for library, keys in selected.items():
        for row in inventories[library]:
            rating = str(row.get("rating_key"))
            if rating in keys:
                kind = "movie" if row["media_type"] == "movie" else "tv"
                endpoint = f"{kind}/{row['tmdb_id']}"
                candidates.setdefault(endpoint, []).append((library, rating))
                cost = _show_probe_cost(row.get("planning") or {}) if kind == "tv" else 0
                if kind == "tv" and str(row["tmdb_id"]) in gap_ids:
                    cost += DETAIL_BUDGET
                costs[endpoint] = max(costs.get(endpoint, 0), cost)

    unclassified = plan.setdefault("unclassified_probes", {})
    now = time.time()
    empty_history = plan.get("empty_detail_probes")
    empty_history = empty_history if isinstance(empty_history, dict) else {}
    deferred = {
        endpoint: entry for endpoint, entry in empty_history.items()
        if isinstance(entry, dict)
        and entry.get("start_date") == plan["start_date"]
        and isinstance(entry.get("until"), (int, float)) and entry["until"] > now
    }
    plan["empty_detail_probes"] = deferred
    probed_order = {endpoint: index for index, endpoint in enumerate(unclassified)}
    # TV commonly has multiple season requests to avoid. Leave some capacity
    # for movies when both libraries have eligible changes.
    ranked = sorted(candidates.keys() - deferred.keys(), key=lambda key: (
        probed_order.get(key, -1), -costs[key], -len(candidates[key]),
        hashlib.sha256((plan["end_date"] + key).encode()).digest(),
    ))
    shows = [endpoint for endpoint in ranked if endpoint.startswith("tv/")]
    movies = [endpoint for endpoint in ranked if endpoint.startswith("movie/")]
    movie_slots = min(4, len(movies))
    endpoints = shows[:DETAIL_BUDGET - movie_slots]
    endpoints.extend(movies[:DETAIL_BUDGET - len(endpoints)])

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
        lanes = change_work(response)
        season_ids = _scoped_season_ids(endpoint, response)
        if window and isinstance(response, dict) and isinstance(response.get("changes"), list):
            stamps = []
            complete = bool(lanes or season_ids)
            for change in response["changes"]:
                items = change.get("items") if isinstance(change, dict) else None
                if not isinstance(items, list) or not items:
                    complete = False
                    continue
                for item in items:
                    try:
                        timestamp = datetime.fromisoformat(item["time"].replace("Z", "+00:00"))
                        valid_date = timestamp.astimezone(timezone.utc).date().isoformat() if timestamp.tzinfo else ""
                        if not plan["start_date"] <= valid_date <= plan["end_date"]:
                            complete = False
                        stamps.append(timestamp.replace(tzinfo=timestamp.tzinfo or timezone.utc).timestamp())
                    except (KeyError, AttributeError, TypeError, ValueError, OverflowError, OSError):
                        complete = False
            if stamps:
                window["evidence"][endpoint] = max(stamps)
                if complete:
                    if season_ids:
                        window.setdefault("season_ids", {})[endpoint.split("/", 1)[1]] = season_ids
                    window.setdefault("verified", set()).add(endpoint)
        if endpoint.startswith("tv/"):
            plan.setdefault("episode_gap_changes", {}).update(episode_gap_changes(endpoint, response))
        return lanes, _probe_outcome(response, lanes, season_ids)

    results = await asyncio.gather(*(lookup(e) for e in endpoints), return_exceptions=True)
    window = plan.get("refresh_window") or {}
    # The first run across midnight can recover much more work from large
    # shows, but only expand a successful proof pass. Do not spend the extra
    # budget when the provider returns empty or incomplete evidence.
    if (plan.get("previous_checkpoint", "").startswith(plan["start_date"])
            and plan["start_date"] != plan["end_date"] and window.get("previous")
            and window.get("verified")):
        already_probed = set(endpoints)
        extra = [endpoint for endpoint in shows if endpoint not in already_probed and costs[endpoint] >= 2][:DETAIL_BUDGET]
        endpoints.extend(extra)
        results.extend(await asyncio.gather(*(lookup(endpoint) for endpoint in extra), return_exceptions=True))
    work = {}
    outcomes = Counter()
    if skipped := len(candidates.keys() & deferred.keys()):
        outcomes["deferred_empty"] = skipped
    for endpoint, result in zip(endpoints, results, strict=True):
        if isinstance(result, BaseException):
            outcomes["timeout" if isinstance(result, TimeoutError) else "request_error"] += 1
            lanes = set()
        else:
            lanes, reason = result
            outcomes[reason] += 1
            if reason == "empty":
                deferred[endpoint] = {"start_date": plan["start_date"], "until": now + EMPTY_DETAIL_BACKOFF_SECONDS}
        unclassified.pop(endpoint, None)
        if lanes:
            for library, rating in candidates[endpoint]:
                work.setdefault(library, {})[rating] = sorted(lanes)
        elif endpoint not in plan.get("refresh_window", {}).get("verified", ()):
            unclassified[endpoint] = None
    plan["probe_outcomes"] = dict(outcomes)
    return work, len(endpoints)
