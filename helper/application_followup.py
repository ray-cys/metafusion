"""Bounded, read-only Plex verification for outputs produced in Kometa mode."""

import asyncio
import hashlib
import heapq
import json
import time
from collections import defaultdict
from pathlib import Path
from xml.etree import ElementTree

from helper.identity import metadata_key_for_meta
from helper.kometa_application_verification import (
    SCALAR_ATTRIBUTES,
    _field_expectations,
    _scalar,
    _tags,
)
from helper.plex_artwork_verification import _hash_distance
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
BUDGET_SECONDS = 5


def changes_by_library(config):
    changed = defaultdict(lambda: defaultdict(set))
    for row in config.get("_metadata_provenance_records", ()):
        if row["action"] in {"created", "updated"}:
            field = row["field_name"].removesuffix(".sync")
            if field in SCALAR_ATTRIBUTES or field in {
                "country",
                "genre",
                "director",
                "writer",
                "producer",
            }:
                changed[row["library_name"]][str(row["rating_key"])].add(
                    "metadata:" + row["child_key"]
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
    for index in parts[1:]:
        children = await nodes(rating, "/children")
        match = next((node for node in children if node.get("index") == index), None)
        if match is None:
            return None
        rating = match.get("ratingKey")
    return next(iter(await nodes(rating)), None)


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
        entry = metadata_entry(config, inventories, library, record)
        kind = "show" if record["media_type"] == "tv" else "movie"
        if output == "metadata":  # Expand a queue entry from the previous release.
            return sorted(
                {"metadata:" + (child or "item") for child, *_ in _field_expectations(entry, kind)}
            )
        child = output.removeprefix("metadata:")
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
        node = await plex_node(config, session, rating, child)
        if node is None or not fields:
            return "unverifiable"
        for _, field_kind, field, expected in fields:
            if field_kind == "tag":
                if not _tags(expected) <= _tags(
                    [n.get("tag") for n in node.findall(field.capitalize())]
                ):
                    return "different"
            elif _scalar(expected) != _scalar(node.get(SCALAR_ATTRIBUTES[field])):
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
    node = await plex_node(config, session, rating, child)
    image = node.get("art" if asset == "background" else "thumb") if node is not None else None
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
        return "confirmed" if distance is not None and distance <= 8 else "different"

    return await asyncio.to_thread(compare)


async def verify_changed(config, sections, inventories, session, logger):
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
    try:
        changed = changes_by_library(config)
        for section in sections:
            name = section.title
            if name not in inventories or not getattr(section, "uuid", None):
                continue
            scope = [
                str(section._server.machineIdentifier),
                str(section.uuid),
                str((Path(settings["path"]) / ".metafusion").resolve()),
            ]
            key = "kometa_readback:" + json.dumps(scope)
            pending = load_application_record(key) or {}
            queues[key] = (pending, scope, name)
            for rating, outputs in changed[name].items():
                entry = pending.setdefault(rating, {"outputs": []})
                entry.update(
                    written=now,
                    due=now + HOUR,
                    attempts=0,
                    outputs=sorted(outputs.union(entry["outputs"])),
                )
                dirty.add(key)
            if not config.get("_execution", {}).get("targeted") and name not in {
                lib
                for lib, report in config.get("_findings_guard", {}).items()
                if report.get("status") in {"held", "unverified"}
            }:
                due.extend(
                    (entry.get("due", entry["written"] + HOUR), key, rating)
                    for rating, entry in pending.items()
                    if entry.get("due", entry["written"] + HOUR) <= now
                )
        checked = 0
        for _, key, rating in heapq.nsmallest(MAX_PROBES, due):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            pending, scope, library = queues[key]
            entry = pending[rating]
            record = next(
                (r for r in inventories[library] if str(r.get("rating_key")) == rating), None
            )
            dirty.add(key)
            if record is None:
                if tuple(scope[:2]) in config.get("_findings_inventory", {}):
                    del pending[rating]
                    config.setdefault("_native_observations", []).append(
                        (
                            {
                                "library": library,
                                "server_id": scope[0],
                                "library_uuid": scope[1],
                                "rating_key": rating,
                            },
                            "kometa_readback",
                            "no_longer_in_library",
                            True,
                            {},
                        )
                    )
                else:
                    entry["due"] = now + HOUR
                continue
            output = entry["outputs"][0]
            try:
                result = await asyncio.wait_for(
                    inspect_output(config, session, scope, record, output, inventories, library),
                    remaining,
                )
            except Exception:
                result = "unverifiable"
            checked += 1
            if result == "confirmed" or (isinstance(result, list) and result):
                entry["outputs"].pop(0)
                if isinstance(result, list):
                    entry["outputs"] = list(dict.fromkeys(entry["outputs"] + result))
                entry.update(attempts=0, due=now)
            else:
                entry["outputs"].append(entry["outputs"].pop(0))
                attempts = min(5, entry.get("attempts", 0) + 1)
                entry.update(attempts=attempts, due=now + min(24, 2**attempts) * HOUR)
            finished = not entry["outputs"]
            if finished or result in ("different", "unverifiable") or result == []:
                config.setdefault("_native_observations", []).append(
                    (
                        {
                            "library": library,
                            "server_id": scope[0],
                            "library_uuid": scope[1],
                            "rating_key": rating,
                        },
                        "kometa_readback",
                        "confirmed" if finished else "awaiting_application",
                        finished,
                        {"output": output, "observed": result},
                    )
                )
            if finished:
                del pending[rating]
        for key in dirty:
            save_application_record(key, queues[key][0])
        if dirty:
            logger.info(
                "[Kometa] Plex readback | Outputs checked: %d | Items pending: %d",
                checked,
                sum(len(q[0]) for q in queues.values()),
            )
    except Exception as error:
        logger.warning("[Kometa] Application readback deferred | %s", error)
