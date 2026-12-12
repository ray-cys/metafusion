"""Bounded, read-only Plex verification for outputs produced in Kometa mode."""

import asyncio
import hashlib
import heapq
import json
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from xml.etree import ElementTree

from helper.identity import metadata_key_for_meta
from helper.kometa_application_verification import (
    GENERATED_TAG_FIELDS,
    SCALAR_ATTRIBUTES,
    _field_expectations,
    _tags,
    scalar_matches,
)
from helper.plex_artwork_verification import (
    _hash_distance,
    has_kometa_overlay,
    overlay_preserves_poster,
)
from helper.state_db import (
    find_media_state,
    load_application_record,
    load_asset_ownership,
    save_application_record,
)
from helper.tmdb import _read_limited
from modules.utils import analyze_image_content

HOUR = 3600 * 10**9
MAX_PROBES = 4
MAX_METADATA_PROBES = 16
BUDGET_SECONDS = 5
BACKLOG_METADATA_PROBES = 28
BACKLOG_EXTRA_SECONDS = 3
HISTORY_LIMIT = 2048


def readback_scope(server, library, root):
    return [str(server), str(library), str((Path(root) / ".metafusion").resolve())]


def queue_key(scope):
    return "kometa_readback:" + json.dumps(scope)


def changes_by_library(config):
    changed = defaultdict(lambda: defaultdict(set))
    for row in config.get("_metadata_provenance_records", ()):
        if row["action"] in {"created", "updated"}:
            field = row["field_name"].removesuffix(".sync")
            child = row["child_key"]
            kind = (
                child.split(":")[0]
                if child != "item"
                else ("movie" if row.get("media_type") == "movie" else "show")
            )
            if field in SCALAR_ATTRIBUTES or field in GENERATED_TAG_FIELDS[kind]:
                changed[row["library_name"]][str(row["rating_key"])].add(
                    f"metadata:{child}/{field}"
                )
    for row in config.get("_artwork_evaluations", ()):
        if row["action"] in {"downloaded", "upgraded"} and row.get("plex_rating_key"):
            changed[row["library"]][str(row["plex_rating_key"])].add(row["destination"])
    return changed


async def plex_bytes(config, session, path, maximum):
    if not path.startswith("/library/") or path.startswith("//"):
        raise ValueError("Invalid Plex library path")
    async with session.get(
        config["plex"]["url"].rstrip("/") + path,
        headers={"X-Plex-Token": config["plex"]["token"]},
        allow_redirects=False,
    ) as response:
        response.raise_for_status()
        return await _read_limited(response, maximum)


async def plex_node(config, session, rating, child):
    async def nodes(key, suffix=""):
        if not str(key).isdigit():
            raise ValueError("Invalid Plex rating key")
        data = await plex_bytes(config, session, f"/library/metadata/{key}{suffix}", 4 * 1024**2)
        return ElementTree.fromstring(data)

    parts = child.split(":")
    parents = config.get("_readback_parent_cache", {})
    for index in parts[1:]:
        if rating not in parents:
            parents[rating] = await nodes(rating, "/children")
        children = parents[rating]
        match = next((node for node in children if node.get("index") == index), None)
        if match is None:
            return None
        rating = match.get("ratingKey")
    return next(iter(await nodes(rating)), None)


async def cached_node(config, session, rating, child):
    cache = config.get("_readback_node_cache", {})
    key = (rating, child)
    if key not in cache:
        cache[key] = None  # Reuse an unavailable node for the remainder of this run.
        cache[key] = await plex_node(config, session, rating, child)
    return cache[key]


def metadata_entry(config, inventories, library, record):
    kind = record["media_type"]
    group = [
        r
        for rows in inventories.values()
        for r in rows
        if (r.get("media_type"), r.get("title"), r.get("year"))
        == (kind, record["title"], record.get("year"))
    ]
    key = metadata_key_for_meta(
        {
            **record,
            "ratingKey": record["rating_key"],
            "library_type": kind,
            "library_name": library,
            "edition_title": record.get("edition"),
            "requires_unique_key": len(group) > 1,
            "edition_key_collision": sum(r.get("edition") == record.get("edition") for r in group)
            > 1,
        }
    )
    return config["_readback_documents"].get(kind, {}).get(key, {})


async def inspect_output(config, session, scope, record, output, inventories, library):
    rating = record["rating_key"]
    if output.startswith("metadata"):
        documents = config.get("_readback_entry_cache", {})
        identity = (library, rating)
        if identity not in documents:
            documents[identity] = metadata_entry(config, inventories, library, record)
        entry = documents[identity]
        kind = "show" if record["media_type"] == "tv" else "movie"
        if output == "metadata":  # Expand a queue entry from the previous release.
            return sorted(
                {
                    f"metadata:{child or 'item'}/{field}"
                    for child, _, field, _ in _field_expectations(entry, kind)
                }
            )
        child, _, wanted = output.removeprefix("metadata:").partition("/")
        parts = child.split(":")
        for index, key in zip(parts[1:], ("seasons", "episodes"), strict=False):
            children = entry.get(key) or {}
            entry = children.get(int(index), children.get(index, {}))
        fields = list(
            _field_expectations(
                {k: v for k, v in entry.items() if k != "seasons"},
                kind if child == "item" else parts[0],
            )
        )
        if not wanted:
            return sorted({f"{output}/{field}" for _, _, field, _ in fields})
        fields = [f for f in fields if f[2] == wanted]
        node = await cached_node(config, session, rating, child)
        if node is None or not fields:
            return "unverifiable"
        for _, field_kind, field, expected in fields:
            if field_kind == "tag":
                if not _tags(expected) <= _tags(
                    [n.get("tag") for n in node.findall(field.capitalize())]
                ):
                    return "different"
            elif not scalar_matches(field, expected, node.get(SCALAR_ATTRIBUTES[field]), node.get("title")):
                return "different"
        return "confirmed"

    rows = find_media_state(libraries=[library], rating_keys=[rating])
    keys = [
        r["cache_key"] for r in rows if [str(r["server_id"]), str(r["library_uuid"])] == scope[:2]
    ]
    if not keys:
        return "unverifiable"
    claim = next((c for c in load_asset_ownership(keys) if c["destination"] == output), None)
    if not claim:
        return "unverifiable"
    asset = claim["asset_type"]
    child = "season:" + str(claim["season_number"]) if asset == "season" else "item"
    node = await cached_node(config, session, rating, child)
    if node is None:
        return "unverifiable"
    image = node.get("art" if asset == "background" else "thumb")
    if not image:
        return "different"
    maximum = min(25, max(1, int(config.get("runtime", {}).get("max_image_mb", 25)))) * 1024**2
    remote = await plex_bytes(config, session, image, maximum)
    path = Path(output)
    if path.is_symlink() or not path.is_file() or path.stat().st_size > maximum:
        return "unverifiable"

    def compare():
        local = path.read_bytes()
        if hashlib.sha256(local).hexdigest() != claim["checksum"]:
            return "unverifiable"
        if remote == local:
            return "confirmed"
        kind = "background" if asset == "background" else "poster"
        hashes = [
            analyze_image_content(data, asset_type=kind)["perceptual_hash"]
            for data in (local, remote)
        ]
        distance = _hash_distance(*hashes)
        if distance is not None and distance <= 8:
            return "confirmed"
        if asset in {"poster", "season"} and has_kometa_overlay(node) and overlay_preserves_poster(local, remote):
            return "confirmed_overlay"
        return "different"

    return await asyncio.to_thread(compare)


def output_group(output):
    # Changed fields sharing a Plex metadata node consume a single probe slot.
    return output.partition("/")[0] if output.startswith("metadata:") else output


def upgrade_queue(pending):
    upgraded = False
    for rating, entry in pending.items():
        if isinstance(entry.get("outputs"), list):
            written = entry["written"]
            pending[rating] = {
                out: {
                    "written": written,
                    "due": entry.get("due", written + HOUR),
                    "attempts": entry.get("attempts", 0),
                }
                for out in entry["outputs"]
            }
            upgraded = True
    return upgraded


async def verify_changed(config, sections, inventories, session, logger):
    config.pop("_readback_metrics", None)
    config.pop("_readback_summary", None)
    config.pop("_readback_attention", None)
    settings = config.get("settings", {})
    if (
        settings.get("mode", "kometa") != "kometa"
        or settings.get("dry_run")
        or not settings.get("path")
    ):
        return
    now = time.time_ns()
    deadline = time.monotonic() + BUDGET_SECONDS
    queues = {}
    due = []
    dirty = set()
    observations = defaultdict(list)
    finding_events = defaultdict(list)
    counts = Counter()
    try:
        changed = changes_by_library(config)
        for section in sections:
            name = section.title
            if name not in inventories or not getattr(section, "uuid", None):
                continue
            scope = readback_scope(section._server.machineIdentifier, section.uuid, settings["path"])
            key = queue_key(scope)
            pending = load_application_record(key) or {}
            queues[key] = (pending, scope, name)
            if upgrade_queue(pending):
                dirty.add(key)
            for rating, outputs in changed[name].items():
                entry = pending.setdefault(rating, {})
                for output in outputs:
                    entry[output] = {"written": now, "due": now + HOUR, "attempts": 0}
                dirty.add(key)
            guard = config.get("_findings_guard", {}).get(name, {})
            if config.get("_execution", {}).get("targeted") or guard.get("status") in {
                "held",
                "unverified",
            }:
                continue
            for rating, entry in pending.items():
                groups = defaultdict(list)
                for output, schedule in entry.items():
                    if schedule["due"] <= now:
                        groups[output_group(output)].append(output)
                for group, members in groups.items():
                    due.append((
                        all(entry[o].get("last_checked") for o in members),
                        min(entry[o]["due"] for o in members), key, rating, group, members,
                        min(entry[o]["written"] for o in members),
                    ))

        # Cache only for this observation window. The next run must read fresh Plex state.
        probe_config = {
            **config, "_readback_node_cache": {}, "_readback_entry_cache": {}, "_readback_parent_cache": {},
        }
        ranked = sorted(due)
        backlog = len(ranked) > MAX_METADATA_PROBES
        if backlog:
            # Keep retries for old output from starving behind new writes.
            overdue = sorted(
                (row for row in ranked if row[0] and now - row[6] >= 24 * HOUR),
                key=lambda row: (row[6], row[1]),
            )[:2]
            reserved = {row[2:5] for row in overdue}
            ranked = overdue + [row for row in ranked if row[2:5] not in reserved]
        primary = ranked[:MAX_PROBES]
        extra = [row for row in ranked[MAX_PROBES:] if row[4].startswith("metadata:")]
        planned = primary + extra[:BACKLOG_METADATA_PROBES - MAX_PROBES]
        inventory_by_rating = {}
        extended = False
        for index, (_, _, key, rating, _, outputs, _) in enumerate(planned):
            if backlog and not extended and counts["confirmed"] >= 2 and not counts["unverifiable"]:
                deadline += BACKLOG_EXTRA_SECONDS
                extended = True
            if index >= (BACKLOG_METADATA_PROBES if extended else MAX_METADATA_PROBES):
                break
            if time.monotonic() >= deadline:
                break
            pending, scope, library = queues[key]
            entry = pending.get(rating)
            if entry is None:  # A previous group retired this missing rating key.
                continue
            subject = {
                "library": library,
                "server_id": scope[0],
                "library_uuid": scope[1],
                "rating_key": rating,
            }
            if library not in inventory_by_rating:
                inventory_by_rating[library] = {
                    str(record.get("rating_key")): record for record in inventories[library]
                }
            record = inventory_by_rating[library].get(rating)
            dirty.add(key)
            if record is None:
                if tuple(scope[:2]) in config.get("_findings_inventory", {}):
                    del pending[rating]
                    for output in entry:
                        finding_events[key].append((
                            {**subject, "readback_root": scope[2]}, "application/readback/" + output, "no_longer_in_library", True, {}
                        ))
                    finding_events[key].append(
                        (subject, "kometa_readback", "no_longer_in_library", True, {})
                    )
                else:
                    for item in entry.values():
                        item["due"] = max(item["due"], now + HOUR)
                continue
            for output in outputs:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                schedule = entry[output]
                try:
                    result = await asyncio.wait_for(
                        inspect_output(
                            probe_config, session, scope, record, output, inventories, library
                        ),
                        remaining,
                    )
                except Exception:
                    result = "unverifiable"
                if isinstance(result, list) and result:
                    del entry[output]
                    for child in result:
                        entry.setdefault(child, {**schedule, "due": now})
                    continue
                overlay_match = result == "confirmed_overlay"
                status = "confirmed" if overlay_match else result or "unverifiable"
                counts[status] += 1
                if status == "confirmed":
                    del entry[output]
                else:
                    attempts = min(5, schedule["attempts"] + 1)
                    schedule.update(attempts=attempts, due=now + min(24, 2**attempts) * HOUR)
                checked = time.time_ns()
                observations[key].append({
                    "rating": rating, "output": output, "written": schedule["written"],
                    "checked": checked, "outcome": status,
                })
                if status != "confirmed":
                    previous_differences = schedule.get(
                        "different_checks", int(schedule.get("last_outcome") == "different")
                    )
                    schedule.update(
                        last_checked=checked, last_outcome=status,
                        different_checks=previous_differences + 1 if status == "different" else 0,
                    )
                evidence = {
                    "output": output, "observed": status, "output_root": scope[2],
                    "overlay_match": overlay_match,
                    "attempts": schedule["attempts"],
                    "consecutive_differences": schedule.get("different_checks", 0),
                    "written_at": datetime.fromtimestamp(schedule["written"] / 1e9, timezone.utc).isoformat(),
                    "checked_at": datetime.fromtimestamp(checked / 1e9, timezone.utc).isoformat(),
                    "next_eligible_at": (
                        None if status == "confirmed" else
                        datetime.fromtimestamp(schedule["due"] / 1e9, timezone.utc).isoformat()
                    ),
                }
                finding_events[key].append((
                    {**record, **subject, "readback_root": scope[2]}, "application/readback/" + output,
                    status, status == "confirmed", evidence,
                ))
                if not entry:
                    # Close a pre-field finding only after the item's entire queue clears.
                    finding_events[key].append((subject, "kometa_readback", "confirmed", True, {}))
            if not entry:
                del pending[rating]
        for key in dirty:
            related = {}
            if observations[key]:
                history_key = key + ":history"
                history = load_application_record(history_key) or {}
                events = history.get("events", []) + observations[key]
                related[history_key] = {"events": events[-HISTORY_LIMIT:]}
            save_application_record(key, queues[key][0], related=related, readback_events=finding_events[key])
            config.setdefault("_native_observations", []).extend(finding_events[key])
        end = time.time_ns()
        pending_count = due_count = waiting = overdue = 0
        oldest = end
        persistent = []
        for pending, _, library in queues.values():
            for rating, entry in pending.items():
                for output, schedule in entry.items():
                    pending_count += 1
                    due_count += schedule["due"] <= end
                    overdue += schedule["due"] <= end and end - schedule["written"] >= 24 * HOUR
                    oldest = min(oldest, schedule["written"])
                    waiting += schedule["attempts"] == 0 and schedule["due"] > end
                    if schedule.get("different_checks", 0) >= 2:
                        persistent.append((schedule["written"], library, rating, output, schedule["different_checks"]))
        oldest_minutes = (end - oldest) // (60 * 10**9)
        config["_readback_metrics"] = {
            "pending_outputs": pending_count,
            "due_outputs": due_count,
            "oldest_pending_minutes": oldest_minutes,
        }
        config["_readback_summary"] = (
            f"Plex readback | Confirmed: {counts['confirmed']} | Different in Plex: {counts['different']} | "
            f"Unverifiable: {counts['unverifiable']} | Due remaining: {due_count} | Pending outputs: {pending_count} | "
            f"Awaiting first check: {waiting} | Repeated differences: {len(persistent)} | "
            f"Oldest pending age: {oldest_minutes} min"
        )
        if overdue or persistent:
            config["_readback_attention"] = (
                f"Plex readback backlog | Due outputs at least 24 hours old: {overdue} | "
                f"Repeated differences: {len(persistent)}"
            )
        for written, library, rating, output, attempts in heapq.nsmallest(5, persistent):
            logger.info(
                "[Kometa] Plex readback difference | Library: %s | Plex rating key: %s | "
                "Output: %s | Consecutive differences: %d | Age: %d min",
                library, rating, output, attempts, (end - written) // (60 * 10**9),
            )
    except Exception as error:
        logger.warning("[Kometa] Application readback deferred | %s", error)
