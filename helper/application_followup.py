"""Verify changed Kometa output after a successful coordinated consumer run."""

import asyncio
import copy
import json
import time
from pathlib import Path

from helper.state_db import load_application_record, save_application_record


async def verification_inventory(section, config, loader, *, records_only=False):
    context = config.get("_verification_inventory")
    if context is None:
        if records_only:
            return await loader(section, config.get("runtime", {}), records_only=True)
        return await loader(section, config.get("runtime", {}))
    records, wanted, cache = context
    if records_only:
        return records[section.title]
    if section.title not in cache:
        keys = wanted.intersection(str(row["rating_key"]) for row in records[section.title])
        cache[section.title] = [
            await asyncio.to_thread(section._server.fetchItem, int(key)) for key in sorted(keys)
        ]
    return cache[section.title]


async def verify_changed(config, sections, inventories, session, verifier, logger):
    settings = config.get("settings", {})
    if (
        settings.get("mode", "kometa") != "kometa"
        or settings.get("dry_run")
        or not settings.get("path")
    ):
        return
    directory = Path(settings["path"]) / ".metafusion"
    if not (directory / "kometa-coordinator.json").is_file():
        return
    try:
        receipt = directory / "kometa-success.json"
        started = json.loads(receipt.read_text())["started_ns"] if receipt.is_file() else 0
        for section in sections:
            if section.title not in inventories:
                continue
            scope = [section._server.machineIdentifier, section.uuid, str(directory.resolve())]
            key = "kometa_readback:" + json.dumps(scope)
            old = load_application_record(key) or {}
            pending = copy.deepcopy(old)
            for row in (
                *config.get("_metadata_provenance_records", []),
                *config.get("_artwork_evaluations", []),
            ):
                if (row.get("library_name") or row.get("library")) != section.title:
                    continue
                rating = row.get("rating_key") or row.get("plex_rating_key")
                if rating and row.get("action") in {"created", "updated", "downloaded", "upgraded"}:
                    entry = pending.setdefault(str(rating), {"written": 0, "outputs": []})
                    entry["written"] = time.time_ns()
                    output = row.get("destination") or "metadata"
                    if output not in entry["outputs"]:
                        entry["outputs"].append(output)
            if pending != old:
                save_application_record(key, pending)
                logger.info(
                    "[Kometa] Generated output awaiting application | Library: %s | Pending items: %d",
                    section.title,
                    len(pending),
                )
            if config.get("_execution", {}).get("targeted"):
                continue
            due = sorted(
                (k for k, v in pending.items() if v["written"] < started),
                key=lambda k: pending[k]["written"],
            )
            if due:
                batch = set(due[:25])
                audit_config = {**config, "_verification_inventory": (inventories, batch, {})}
                metadata, artwork = await verifier([section], audit_config, sorted(batch), session)
                for rating in batch:
                    observed = {
                        row.get("destination") or "metadata": row["status"]
                        for row in artwork
                        if str(row["plex_rating_key"]) == rating and row.get("destination")
                    }
                    for row in metadata:
                        if str(row["plex_rating_key"]) == rating:
                            observed["metadata"] = row["status"]
                    outcomes = {
                        output: observed.get(output, "unverifiable")
                        for output in pending[rating]["outputs"]
                    }
                    applied = all(status in {"applied", "selected"} for status in outcomes.values())
                    subject = {
                        "library": section.title,
                        "server_id": scope[0],
                        "library_uuid": scope[1],
                        "rating_key": rating,
                    }
                    config.setdefault("_native_observations", []).append(
                        (
                            subject,
                            "kometa_readback",
                            "confirmed" if applied else "unconfirmed",
                            applied,
                            {"outcomes": outcomes},
                        )
                    )
                    if applied or observed.get("metadata") == "not_found":
                        pending.pop(rating)
                    else:
                        pending[rating]["written"] = time.time_ns()
                save_application_record(key, pending)
                logger.info(
                    "[Kometa] Application readback | Library: %s | Checked: %d | Pending: %d",
                    section.title,
                    len(batch),
                    len(pending),
                )
    except Exception as error:
        logger.warning("[Kometa] Application readback deferred | %s", error)
