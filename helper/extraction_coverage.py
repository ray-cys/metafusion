"""Account for configured core outputs using Plex inventory and compact local evidence."""

import json
import math
import time
from bisect import bisect
from collections import Counter, defaultdict
from dataclasses import dataclass

from helper.config import get_feature_flags
from helper.managed_poster_repair import file_state, queue_key, read_queue
from helper.metadata_provenance import value_fingerprint

EMPTY = {None, value_fingerprint(""), value_fingerprint([])}
ROOT_FIELDS = {
    "kometa": {
        "sort_title",
        "original_title",
        "originally_available",
        "content_rating",
        "studio",
        "tagline",
        "summary",
        "genre",
    },
    "plex": {
        "originalTitle",
        "originallyAvailableAt",
        "contentRating",
        "studio",
        "tagline",
        "summary",
        "genre",
        "country",
    },
}


def expected_fields(mode, kind, children, flags, allowed):
    if not flags["metadata_basic"]:
        return
    root = set(ROOT_FIELDS[mode])
    if kind == "movie":
        root.add("country")
        if flags["metadata_enhanced"]:
            root.update(("director", "producer", "writer"))
    for field in root:
        if not allowed or field in allowed:
            yield "item/" + field
    episode_fields = (
        {"title", "summary", "originallyAvailableAt"}
        if mode == "plex"
        else {
            "title",
            "sort_title",
            "summary",
            "originally_available",
        }
    )
    if flags["metadata_enhanced"]:
        episode_fields.update(("director", "writer"))
    for season, episodes in children.items():
        for field in ("title", "summary"):
            if not allowed or field in allowed:
                yield f"season:{season}/{field}"
        for episode in episodes:
            for field in episode_fields:
                if not allowed or field in allowed:
                    yield f"episode:{season}:{episode}/{field}"


def field_state(row):
    action = row["action"]
    if action in {"locked_skipped", "policy_excluded", "preserved", "existing_skipped", "conflict"}:
        return "policy_protected"
    if action in {"created", "updated", "unchanged", "filled", "tags_added", "removed"}:
        return "source_missing" if row.get("value_fingerprint") in EMPTY else "verified"
    return "source_missing" if action == "source_missing" else "deferred"


def _managed_outputs(db, scope):
    return {
        (r[0], f"season {r[2]} poster" if r[1] == "season" else r[1], r[3])
        for r in db.execute(
            "SELECT m.rating_key,a.asset_type,a.season_number,a.destination FROM asset_ownership a JOIN media_state m USING(cache_key) "
            "WHERE m.server_id=? AND m.library_uuid=?",
            scope,
        )
    }


@dataclass
class LibrarySample:
    args: tuple
    stored: dict
    rows: list
    counts: dict
    eligible: set
    cursor_key: str
    batch: list
    probes: dict
    obsolete: set
    recovered_provenance: set


def probe_posters(sample, cursor, revisits, settings):
    slots = len(set(settings.get("run_times") or [])) if settings.get("schedule", True) else 0
    quota = min(64, max(8, math.ceil(len(sample) / (14 * max(1, slots)))))
    start = bisect(sample, tuple(json.loads(cursor[0]))) if cursor else 0
    probes = {target: file_state(target[2]) for target in revisits}
    batch = []
    deadline = time.monotonic() + 0.25
    for offset in range(min(len(sample), quota)):
        if batch and time.monotonic() >= deadline:
            break
        target = sample[(start + offset) % len(sample)]
        if target not in probes:
            probes[target] = file_state(target[2])
        batch.append(target)
    runs = math.ceil(len(sample) / max(1, len(batch)))
    return (
        batch,
        probes,
        {
            "eligible_posters": len(sample),
            "estimated_sweep_runs": runs,
            "estimated_sweep_days": math.ceil(runs / slots) if slots else None,
        },
    )


def _recover_provenance(db, scope, target, inventory):
    """Reuse old, unscoped evidence only for the same current item and source."""
    fields = defaultdict(dict)
    identities = set()
    if scope[0] == "unknown" or not inventory:
        return fields, identities
    active = {str(row["rating_key"]): row for row in inventory}
    for row in db.execute(
        """
        SELECT p.cache_key, p.rating_key, p.media_type, p.tmdb_id,
               p.child_key, p.field_name, p.action, p.value_fingerprint
        FROM media_state m
        JOIN metadata_field_provenance p ON p.cache_key=m.cache_key
          AND p.rating_key=m.rating_key AND p.media_type=m.media_type
          AND p.tmdb_id=m.tmdb_id
        WHERE m.server_id=? AND m.library_uuid=? AND p.target=?
          AND lower(p.library_name) IN ('unknown', 'unknown library')
          AND p.server_id='unknown'
          AND (lower(p.library_uuid) IN ('unknown', 'unknown library') OR p.library_uuid=m.library_uuid)
          AND p.tmdb_id != ''
        """,
        (*scope, target),
    ):
        rating = row["rating_key"]
        item = active.get(rating)
        if not item or item["media_type"] != row["media_type"]:
            continue
        source_id = item.get("tmdb_id")
        if source_id and str(source_id) != row["tmdb_id"]:
            continue
        fields[rating][row["child_key"] + "/" + row["field_name"].removesuffix(".sync")] = field_state(dict(row))
        identities.add((row["cache_key"], target, rating, row["tmdb_id"]))
    return fields, identities


def prepare_coverage(db, config):
    plans = {}
    if not config.get("_coverage_inventory"):
        return plans
    mode = config.get("settings", {}).get("mode", "kometa").lower()
    target = "plex_api" if mode == "plex" else "kometa_yaml"
    current = defaultdict(dict)
    for row in config.get("_metadata_provenance_records", []):
        if row["target"] == target:
            field = row["field_name"].removesuffix(".sync")
            current[row["library_name"], str(row["rating_key"])][row["child_key"] + "/" + field] = (
                field_state(row)
            )
    reasons = {
        (gap.get("library"), gap.get("plex_rating_key"), gap.get("asset_type")): gap.get("category")
        for gap in config.get("_artwork_gaps", [])
    }
    for library, inventory in config.get("_coverage_inventory", {}).items():
        scope = config["_findings_scopes"][library]
        args = (mode, scope["server_id"], scope["library_uuid"])
        evidence = {
            r[0]: json.loads(r[1])
            for r in db.execute(
                "SELECT rating,payload FROM extraction_inventory WHERE mode=? AND server=? AND library=?",
                args,
            )
        }
        recovered_fields, recovered_provenance = _recover_provenance(db, args[1:], target, inventory)
        managed = _managed_outputs(db, args[1:])
        stored = {}
        sample = []
        rows = []
        plex_settings = {
            **config.get("plex_metadata", {}),
            **config.get("library_overrides", {}).get(library, {}).get("plex_metadata", {}),
        }
        flags = get_feature_flags({**config, "plex_metadata": plex_settings})
        allowed = set(plex_settings.get("fields", [])) if mode == "plex" else set()
        counts = {"fields": Counter(), "posters": Counter(), "unknown_child_inventories": 0}
        for record in inventory:
            rating = str(record["rating_key"])
            key = (library, rating)
            saved = evidence.get(rating, {})
            before = json.dumps(saved, sort_keys=True)
            observation = config.get("_coverage_items", {}).get(key, {})
            if observation:
                saved["exceptions"] = observation.get("exceptions", [])
                saved["excluded_seasons"] = observation.get("excluded_seasons", [])
            protected = saved.get("exceptions", [])
            children = observation.get("children")
            if children is not None:
                saved["children"] = children
            elif record["media_type"] == "tv" and (observation or "children" not in saved):
                counts["unknown_child_inventories"] += 1
            children = saved.get("children", {})
            fields = saved.setdefault("fields", {})
            posters = saved.setdefault("posters", {})
            for field, state in recovered_fields.get(rating, {}).items():
                fields.setdefault(field, state)
            fields.update(current[key])
            posters.update(observation.get("posters", {}))
            for output in expected_fields(mode, record["media_type"], children, flags, allowed):
                state = fields.get(output, "never_checked")
                if observation.get("metadata_deferred") and output not in current[key]:
                    state = fields[output] = "deferred"
                if state == "verified" and output not in current[key]:
                    state = "previously_verified"
                if "metadata" in protected or (mode == "plex" and "plex_metadata" in protected):
                    state = "policy_protected"
                counts["fields"][state] += 1
            expected = (["poster"] if flags["poster"] else []) + (
                [f"season {n} poster" for n in children] if flags["season"] else []
            )
            for output in expected:
                state, path = posters.get(output, ["never_checked", None])
                reason = reasons.get((library, rating, output))
                if reason in {
                    "identity_unresolved",
                    "provider_unavailable",
                    "no_eligible_candidate",
                }:
                    state = "policy_protected" if reason == "no_eligible_candidate" else "deferred"
                    posters[output] = [state, path]
                if output.split()[0] in protected or (
                    output.startswith("season ")
                    and int(output.split()[1]) in saved.get("excluded_seasons", [])
                ):
                    state, path = "policy_protected", None
                fresh = output in observation.get("posters", {})
                rows.append((rating, output, state, fresh))
                if (rating, output, path) in managed:
                    sample.append((rating, output, path))
            stored[rating] = (saved, before)
        cursor_key = "coverage_sample:" + json.dumps(args)
        cursor = db.execute(
            "SELECT state_value FROM application_state WHERE state_key=?", (cursor_key,)
        ).fetchone()
        sample.sort()
        eligible = set(sample)
        attempted = config.get("_managed_repair_batches", {}).get(library, {})
        revisits = [
            (rating, output, path)
            for rating, outputs in attempted.items()
            for output, path in outputs.items()
            if (rating, output, path) in eligible
        ]
        batch, probes, cadence = probe_posters(sample, cursor, revisits, config.get("settings", {}))
        counts.update(cadence)
        plans[library] = LibrarySample(
            args,
            stored,
            rows,
            counts,
            eligible,
            cursor_key,
            batch,
            probes,
            evidence.keys() - stored.keys(),
            recovered_provenance,
        )
    return plans


def collect_coverage(db, config, plans):
    result = {}
    for library, plan in plans.items():
        args, stored, counts = plan.args, plan.stored, plan.counts
        db.executemany(
            """
            UPDATE metadata_field_provenance
            SET server_id=?, library_uuid=?, library_name=?
            WHERE cache_key=? AND target=? AND rating_key=? AND tmdb_id=?
              AND lower(library_name) IN ('unknown', 'unknown library')
              AND server_id='unknown'
              AND (lower(library_uuid) IN ('unknown', 'unknown library') OR library_uuid=?)
            """,
            ((*args[1:], library, *identity, args[2]) for identity in plan.recovered_provenance),
        )
        managed = _managed_outputs(db, args[1:])
        queue = read_queue(db, args)
        original = dict(queue)
        attempted = config.get("_managed_repair_batches", {}).get(library, {})
        for key, entry in original.items():
            target = (entry["rating"], entry["output"], entry["path"])
            if (
                target not in managed
                or (target[0] in stored and target not in plan.eligible)
                or (args[1:] in config.get("_findings_inventory", {}) and target[0] not in stored)
            ):
                del queue[key]
        sampled = {}
        for target, observed in plan.probes.items():
            if target not in managed:
                continue
            rating, output, path = target
            present = observed == "verified"
            state = "local_missing" if observed in {"missing", "empty"} else observed
            key = json.dumps([rating, output])
            if observed == "missing":
                entry = dict(
                    queue.get(key, {"rating": rating, "output": output, "path": path, "due": 0})
                )
                if attempted.get(rating, {}).get(output) == path:
                    entry["due"] = time.time() + 86400
                queue[key] = entry
            else:
                queue.pop(key, None)
            sampled[rating, output] = state
            stored[rating][0]["posters"][output] = [state, path]
            subject = {
                "library": library,
                "rating_key": rating,
                "server_id": args[1],
                "library_uuid": args[2],
            }
            config.setdefault("_native_observations", []).append(
                (subject, "managed_file/" + output, state, bool(present), {"destination": path})
            )
        if queue != original:
            db.execute(
                "INSERT OR REPLACE INTO application_state VALUES(?,?,CURRENT_TIMESTAMP)",
                (queue_key(args), json.dumps(queue)),
            )
        if plan.batch:
            db.execute(
                "INSERT OR REPLACE INTO application_state VALUES(?,?,CURRENT_TIMESTAMP)",
                (plan.cursor_key, json.dumps(plan.batch[-1])),
            )
        for rating, output, state, fresh in plan.rows:
            previous = "previously_verified" if state == "verified" and not fresh else state
            counts["posters"][sampled.get((rating, output), previous)] += 1
        for rating, (saved, before) in stored.items():
            payload = json.dumps(saved, sort_keys=True)
            if payload != before:
                db.execute(
                    "INSERT OR REPLACE INTO extraction_inventory VALUES(?,?,?,?,?)",
                    (*args, rating, payload),
                )
        if tuple(args[1:]) in config.get("_findings_inventory", {}):
            db.executemany(
                "DELETE FROM extraction_inventory WHERE mode=? AND server=? AND library=? AND rating=?",
                [(*args, rating) for rating in plan.obsolete],
            )
        counts["managed_files_sampled"] = len(plan.batch)
        result[library] = counts
    return result
