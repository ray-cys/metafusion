"""Delayed, read-only verification of Formula 1 output after Kometa applies it."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

from extensions.formula1.state import utc_now, verification_artwork_key
from helper.io import atomic_write_json
from helper.kometa_application_verification import compare_kometa_entry
from helper.plex_artwork_verification import _download_plex_image, _hash_distance
from helper.plex_metadata import _existing_children
from modules.utils import analyze_image_content

ARTWORK_CHECK_LIMIT = 12
ARTWORK_CHECK_SECONDS = 8.0


def _selected_path(show_item, child_key, asset_type, children=None):
    target = show_item if not child_key else (
        _existing_children(show_item) if children is None else children
    ).get(child_key)
    if target is None:
        return None
    return getattr(target, "art" if asset_type == "background" else "thumb", None)


async def _verify_artwork(show_item, expectation, core_config, extension_config, session, *, children=None):
    destination = Path(expectation["destination"])
    record = dict(expectation)
    if not destination.is_file():
        record.update(status="local_missing", reason="generated local artwork is missing")
        return record
    child_key = expectation.get("child_key") or ""
    selected = _selected_path(show_item, child_key, expectation["asset_type"], children)
    image_type = "background" if child_key.startswith("episode:") else expectation["asset_type"]
    plex_content, error = await _download_plex_image(core_config, selected, session)
    if not plex_content:
        record.update(status="plex_unavailable", reason=error)
        return record
    try:
        local_content = await asyncio.to_thread(destination.read_bytes)
        local_analysis, plex_analysis = await asyncio.gather(
            asyncio.to_thread(
                analyze_image_content,
                local_content,
                asset_type=image_type,
            ),
            asyncio.to_thread(
                analyze_image_content,
                plex_content,
                asset_type=image_type,
            ),
        )
    except (OSError, ValueError) as validation_error:
        record.update(status="unverifiable", reason=str(validation_error))
        return record
    distance = _hash_distance(
        local_analysis.get("perceptual_hash"), plex_analysis.get("perceptual_hash")
    )
    exact = local_analysis.get("content_sha256") == plex_analysis.get("content_sha256")
    accepted = exact or (
        distance is not None
        and distance <= extension_config["verification"]["perceptual_distance"]
    )
    record.update(
        status="selected" if accepted else "not_selected",
        exact_match=exact,
        perceptual_distance=distance,
        reason=(
            "Plex-selected artwork matches generated output"
            if accepted
            else "Plex currently exposes different selected artwork"
        ),
    )
    return record


async def verify_due_applications(
    state, shows, config, core_config, session, run_id, detail_logger
):
    """Verify prior-run expectations only after their configured delay has elapsed."""
    if not config["verification"]["enabled"]:
        return [], None
    by_identity = {(show.year, str(show.plex_rating_key)): show for show in shows}
    records = []
    remaining = ARTWORK_CHECK_LIMIT
    artwork_seconds = ARTWORK_CHECK_SECONDS
    now = utc_now().isoformat()
    for queued in state.due_application_verifications():
        show = by_identity.get((queued["season_year"], str(queued["plex_rating_key"])))
        if show is None or show.plex_item is None:
            records.append(
                {
                    "season_year": queued["season_year"],
                    "plex_rating_key": queued["plex_rating_key"],
                    "status": "unverifiable",
                    "reason": "the original Plex show identity is not present",
                }
            )
            state.complete_application_verification(queued["season_year"])
            continue
        payload = queued["payload"]
        if "metadata_result" not in payload and payload.get("metadata_due", queued["due_at"]) <= now:
            try:
                payload["metadata_result"] = await asyncio.to_thread(
                    compare_kometa_entry, payload["metadata"], show.plex_item, "show"
                )
            except Exception as error:
                payload["metadata_result"] = {
                    "status": "unverifiable",
                    "reason": f"Plex metadata readback failed: {type(error).__name__}",
                }
        metadata = payload.get("metadata_result", {"status": "pending"})
        artwork = []
        deferred = []
        timed_out = []
        children = None
        for expectation in payload.get("artwork", []):
            expectation.setdefault("due_at", queued["due_at"])
            if remaining <= 0 or artwork_seconds <= 0 or expectation["due_at"] > now:
                deferred.append(expectation)
                continue
            started = time.monotonic()
            try:
                async with asyncio.timeout(artwork_seconds):
                    if expectation.get("child_key") and children is None:
                        children = await asyncio.to_thread(_existing_children, show.plex_item)
                    artwork.append(await _verify_artwork(
                        show.plex_item, expectation, core_config, config, session, children=children
                    ))
            except TimeoutError:
                retries = expectation.get("timeouts", 0) + 1
                if retries < 2:
                    timed_out.append({**expectation, "timeouts": retries})
                else:
                    artwork.append({**expectation, "status": "unverifiable", "reason": "artwork check timed out twice"})
                artwork_seconds = 0
            except Exception as error:
                artwork.append({**expectation, "status": "unverifiable", "reason": type(error).__name__})
            finally:
                remaining -= 1
                artwork_seconds -= time.monotonic() - started

        selected = sum(item["status"] == "selected" for item in artwork)
        unmatched = set(payload.get("unmatched_keys", []))
        unmatched.update(verification_artwork_key(item) for item in artwork if item["status"] != "selected")
        deferred.extend(timed_out)
        pending_dates = [item["due_at"] for item in deferred]
        if metadata["status"] == "pending":
            pending_dates.append(payload["metadata_due"])
        if pending_dates:
            status = "pending"
            state.save_application_verification_progress(
                queued["season_year"],
                {**payload, "artwork": deferred, "unmatched_keys": sorted(unmatched)},
                min(pending_dates),
            )
        else:
            status = "applied" if metadata["status"] == "applied" and not unmatched else "partial"
            state.complete_application_verification(queued["season_year"])
        records.append({
            "season_year": queued["season_year"],
            "plex_rating_key": queued["plex_rating_key"],
            "show": show.title,
            "status": status,
            "metadata": metadata,
            "artwork": artwork,
            "artwork_remaining": len(deferred),
            "artwork_unmatched": len(unmatched),
        })
        detail_logger.info(
            "[Verification] %s | Status: %s | Metadata: %s | Artwork selected this run: %d/%d | Artwork remaining: %d",
            show.title, status, metadata["status"], selected, len(artwork), len(deferred),
        )
    if not records or config["dry_run"]:
        return records, None
    report_dir = config["paths"]["reports"]
    report_dir.mkdir(parents=True, exist_ok=True)
    report = report_dir / f"formula1-application-verification-{run_id}.json"
    atomic_write_json(report, {"records": records})
    files = sorted(report_dir.glob("formula1-application-verification-*.json"), reverse=True)
    for path in files[config["verification"]["retention"] :]:
        path.unlink(missing_ok=True)
    return records, report


def queue_application_verification(
    state, show, entry, artwork, config
):
    if config["dry_run"] or not config["verification"]["enabled"]:
        return
    state.queue_application_verification(
        show.year,
        show.plex_rating_key,
        {"metadata": entry, "artwork": artwork},
        config["verification"]["delay_hours"],
    )
