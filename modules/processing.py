import asyncio
import copy
import hashlib
import logging
import math
import sqlite3
import stat
import time
from collections import Counter
from dataclasses import replace
from pathlib import Path

import yaml

from helper.cache import (
    load_cache,
    meta_cache_async,
    reset_cache_scope,
    set_cache_scope,
)
from helper.concurrency import concurrency_ceiling, runtime_slot
from helper.config import mode_check
from helper.findings import episode_layout_recheck_keys
from helper.identity import (
    cache_key_for_meta,
    item_identity,
    metadata_key_for_meta,
    plex_identity_fingerprint,
)
from helper.incremental import (
    artwork_schedule_summary,
    child_inventory_fingerprint,
    metadata_schedule_summary,
    normalize_plex_updated_at,
    plan_items,
    scoped_cache_by_rating_key,
    utc_now,
)
from helper.logging import (
    PlexMetadataProgress,
    capture_item_notices,
    format_log_counts,
    item_notice_lines,
    log_block,
    log_code_label,
    log_item_outcomes,
    log_processing_event,
    log_section,
    record_item_notices,
)
from helper.managed_poster_repair import repair_paths
from helper.performance import tracker_for
from helper.plex import get_plex_metadata, plex_listed_edition, plex_operation
from helper.plex_metadata import apply_plex_metadata
from helper.provider_retry import plex_recovery_policy
from helper.report_identity import item_report_record
from helper.state_db import (
    StateDatabaseError,
    clear_item_retries,
    load_due_item_retries,
    load_identity_binding,
    load_identity_overrides,
    load_item_exceptions,
    mark_items_started,
    prune_plex_metadata_library,
    record_item_failure,
)
from modules.builder import build_movie, build_tv
from modules.kometa import (
    normalize_metadata_order,
    remove_deprecated_metadata_fields,
    validate_metadata_document,
    verify_kometa_snapshot,
    write_kometa_metadata,
)
from modules.utils import get_asset_path


class ItemProcessingError(RuntimeError):
    pass


class LibraryProcessingError(RuntimeError):
    pass


class AmbiguousEditionError(LibraryProcessingError):
    pass


MAX_ITEM_FAILURE_DETAILS = 10


def _metadata_coverage_value(value):
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return max(0.0, min(100.0, parsed)) if math.isfinite(parsed) else None


def annotate_metadata_coverage(
    stats,
    cached_entry,
    *,
    tmdb_id=None,
    config_fingerprint=None,
):
    """Attach the durable field-coverage transition used by item logging."""
    if not isinstance(stats, dict) or stats.get("metadata_action") in {
        "failed",
        "not_due",
        "partial",
    }:
        return None
    current = _metadata_coverage_value(stats.get("percent"))
    if current is None:
        return None
    cached_entry = cached_entry if isinstance(cached_entry, dict) else {}
    cached_tmdb_id = cached_entry.get("tmdb_id")
    cached_fingerprint = cached_entry.get("config_fingerprint")
    if (
        (
            cached_tmdb_id is not None
            and tmdb_id is not None
            and str(cached_tmdb_id) != str(tmdb_id)
        )
        or (
            cached_fingerprint is not None
            and config_fingerprint is not None
            and str(cached_fingerprint) != str(config_fingerprint)
        )
    ):
        cached_entry = {}
    previous = _metadata_coverage_value(
        cached_entry.get("metadata_coverage_percent")
    )
    output_delta = stats.get("kometa_coverage_delta")
    if output_delta and output_delta["lost_fields"]:
        transition = "regressed"
    elif previous is None:
        transition = "first_incomplete" if current < 100.0 else "baseline"
    elif current > previous:
        transition = "improved"
    elif current < previous:
        if output_delta is None:
            transition = "regressed"
        elif output_delta["new_episodes"]:
            transition = "new_episodes"
        else:
            transition = "lower_source_coverage"
    else:
        transition = "unchanged"
    stats["metadata_previous_percent"] = previous
    stats["metadata_coverage_transition"] = transition
    return current


def _normalized_artwork_provider(value):
    provider = str(value or "").strip().lower()
    return provider if provider in {"tmdb", "fanart", "plex"} else "unknown"


def _recorded_artwork_provider(cached_entry, asset_type, path, season_number=None):
    """Describe the installed source without hashing every artwork file again."""
    if not isinstance(cached_entry, dict):
        return "existing"
    if asset_type == "season":
        seasons = cached_entry.get("seasons") or {}
        record = (
            seasons.get(str(season_number), {})
            if isinstance(seasons, dict)
            else {}
        )
        path_key = "season_path"
        checksum_key = "season_checksum"
        provider_key = "season_provider"
    else:
        record = cached_entry
        path_key = f"{asset_type}_path"
        checksum_key = f"{asset_type}_checksum"
        provider_key = f"{asset_type}_provider"
    recorded_path = record.get(path_key) if isinstance(record, dict) else None
    checksum = record.get(checksum_key) if isinstance(record, dict) else None
    if not recorded_path or not checksum:
        return "existing"
    try:
        path_matches = Path(recorded_path).absolute() == Path(path).absolute()
    except (OSError, TypeError, ValueError):
        return "existing"
    if not path_matches:
        return "existing"
    return _normalized_artwork_provider(record.get(provider_key))


def _current_artwork_provider(
    stats,
    cached_entry,
    asset_type,
    action,
    path,
    *,
    season_number=None,
):
    if action in {"downloaded", "upgraded", "adopted"}:
        if asset_type == "season":
            providers = stats.get("season_artwork_providers") or {}
            provider = providers.get(season_number)
            if provider is None:
                provider = providers.get(str(season_number))
        else:
            provider = (stats.get("artwork_providers") or {}).get(asset_type)
        return _normalized_artwork_provider(provider)
    if action in {"preserved", "policy_preserved"}:
        return "existing"
    if asset_type == "season":
        ownership = (stats.get("season_artwork_ownership") or {}).get(
            season_number
        )
        if ownership is None:
            ownership = (stats.get("season_artwork_ownership") or {}).get(
                str(season_number)
            )
    else:
        ownership = (stats.get("artwork_ownership") or {}).get(asset_type)
    if ownership not in {None, "managed", "shared"}:
        return "unknown" if ownership == "overwrite" else "existing"
    return _recorded_artwork_provider(
        cached_entry,
        asset_type,
        path,
        season_number=season_number,
    )


def _record_artwork_evaluation(
    config,
    meta,
    library_name,
    asset_type,
    action,
    path,
    *,
    season_number=None,
    provider=None,
):
    """Record an exact, successful destination check for ledger reconciliation."""
    records = config.get("_artwork_evaluations")
    if not isinstance(records, list):
        return
    media_type = str(meta.get("library_type") or "unknown").casefold()
    report_type = "TV Show" if media_type in {"show", "tv"} else "Movie"
    report_asset = (
        f"season {int(season_number)} poster"
        if asset_type == "season" and season_number is not None
        else asset_type
    )
    records.append(
        item_report_record(
            {
                "library": library_name,
                "media_type": report_type,
                "title": metadata_key_for_meta(meta),
                "asset_type": report_asset,
                "action": action,
                "provider": provider,
                "destination_state": "present",
                "destination": str(path),
            },
            meta,
            season_number=season_number,
        )
    )


def _read_existing_metadata(path, validate_schema):
    try:
        source = path.read_bytes()
    except FileNotFoundError:
        return {}, (False, None)
    document = yaml.safe_load(source.decode("utf-8")) or {}
    if validate_schema:
        validate_metadata_document(document)
    return document, (True, hashlib.sha256(source).hexdigest())


def apply_cached_tmdb_recovery(meta, cache):
    """Reuse a verified replacement while Plex still reports the stale ID."""
    if not isinstance(meta, dict) or not meta.get("tmdb_id"):
        return False
    entry = cache.get(cache_key_for_meta(meta), {})
    if not isinstance(entry, dict):
        return False
    source_id = entry.get("tmdb_recovery_source_id")
    replacement_id = entry.get("tmdb_id")
    plex_id = meta.get("tmdb_id")
    recovery_fingerprint = entry.get("tmdb_recovery_identity_fingerprint")
    current_fingerprint = plex_identity_fingerprint(meta)
    if (
        source_id is None
        or replacement_id is None
        or not recovery_fingerprint
        or recovery_fingerprint != current_fingerprint
        or str(source_id) != str(plex_id)
        or str(replacement_id) == str(plex_id)
    ):
        return False
    meta["plex_tmdb_id"] = str(plex_id)
    meta["tmdb_id"] = str(replacement_id)
    return True


def apply_learned_tmdb_identity(meta, *, touch=True, record_mismatch=False):
    """Reuse only a high-confidence binding whose provider GUIDs are unchanged."""
    if not isinstance(meta, dict) or meta.get("ratingKey") is None:
        return False
    fingerprint = plex_identity_fingerprint(meta)
    if not fingerprint:
        return False
    binding = load_identity_binding(
        meta.get("server_id") or "unknown",
        meta.get("library_uuid") or meta.get("library_name") or "unknown",
        meta.get("ratingKey"),
        fingerprint,
        touch=touch,
        record_mismatch=record_mismatch,
    )
    if not binding:
        return False
    current = meta.get("tmdb_id")
    learned = binding.get("tmdb_id")
    if not learned or str(current or "") == str(learned):
        return False
    if current:
        meta["plex_tmdb_id"] = str(current)
    meta["tmdb_id"] = str(learned)
    meta["identity_binding_reused"] = True
    return True


def apply_manual_tmdb_identity(meta, config):
    """Apply one explicit durable override before learned or provider identities."""
    if not isinstance(meta, dict) or meta.get("ratingKey") is None:
        return False
    override = (config.get("_identity_overrides_by_rating_key") or {}).get(
        str(meta.get("ratingKey"))
    )
    if not override:
        return False
    actual_type = "tv" if str(meta.get("library_type")).lower() in {"tv", "show"} else "movie"
    if str(override.get("media_type")) != actual_type:
        return False
    current = meta.get("tmdb_id")
    selected = str(override.get("tmdb_id"))
    if current and str(current) != selected:
        meta["plex_tmdb_id"] = str(current)
    meta["tmdb_id"] = selected
    meta["identity_source"] = "manual_override"
    meta["manual_identity_override"] = True
    meta["identity_override_reason"] = override.get("reason")
    return True


def _item_exception_scopes(config, meta):
    records = (config.get("_item_exceptions_by_rating_key") or {}).get(
        str(meta.get("ratingKey")), []
    )
    return {str(record.get("output_type") or "").lower() for record in records}


def _item_exception_seasons(config, meta):
    records = (config.get("_item_exceptions_by_rating_key") or {}).get(
        str(meta.get("ratingKey")), []
    )
    return {
        int(record["season_number"])
        for record in records
        if record.get("output_type") == "season"
        and int(record.get("season_number", -1)) >= 0
    }


def _item_failure_label(item):
    title = getattr(item, "title", None) or "Unknown"
    year = getattr(item, "year", None)
    label = f"{title} ({year})" if year is not None else str(title)
    rating_key = getattr(item, "ratingKey", None)
    if rating_key is not None:
        label += f" [rating key {rating_key}]"
    return label


def _root_error_message(error):
    cause = error
    seen = set()
    while getattr(cause, "__cause__", None) is not None and id(cause) not in seen:
        seen.add(id(cause))
        cause = cause.__cause__
    return str(cause) or cause.__class__.__name__


def format_item_failures(item_errors):
    ordered_errors = sorted(item_errors, key=lambda item: item[0].casefold())
    details = [
        f"{label}: {_root_error_message(error)}"
        for label, error in ordered_errors[:MAX_ITEM_FAILURE_DETAILS]
    ]
    remaining = len(item_errors) - len(details)
    if remaining:
        details.append(f"... and {remaining} more item(s)")
    return "; ".join(details)


def cleanup_inventory_errors(metadata, feature_flags):
    errors = []
    asset_cleanup_enabled = any(
        feature_flags.get(name, False) for name in ("poster", "season", "background")
    )
    for meta in metadata:
        media_type = (meta.get("library_type") or "").lower()
        if media_type == "show":
            media_type = "tv"
        missing = [
            field for field in ("title", "year", "ratingKey") if not meta.get(field)
        ]
        if asset_cleanup_enabled:
            if media_type == "movie" and not meta.get("movie_path"):
                missing.append("movie_path")
            if media_type == "tv" and not meta.get("show_path"):
                missing.append("show_path")
        tv_inventory_cleanup_enabled = media_type == "tv" and any(
            feature_flags.get(name, False)
            for name in ("metadata_basic", "metadata_enhanced", "season")
        )
        if tv_inventory_cleanup_enabled and not isinstance(
            meta.get("seasons_episodes"), dict
        ):
            missing.append("seasons_episodes")
        if missing:
            errors.append(
                f"{meta.get('title')} ({meta.get('year')}): {', '.join(missing)}"
            )
    return errors

def _confirmed_yaml_recoveries(document, recoveries):
    for title, claims in recoveries:
        seasons = document.get("metadata", {}).get(title, {}).get("seasons", {})
        for (season, episode), (receipt, proof) in claims.items():
            season_data = seasons.get(season, seasons.get(str(season), {}))
            episodes = season_data.get("episodes", {})
            entry = episodes.get(episode, episodes.get(str(episode), {}))
            if all(entry.get(field) == value for field, value in proof.items()):
                yield receipt


async def process_item(
    plex_item, consolidated_metadata, config, feature_flags=None, existing_yaml_data=None,  library_name="Unknown",
    existing_assets=None, session=None, ignored_fields=None, incremental_fingerprint=None,
    work_reasons=None,
    premiere_seasons=(), episode_gap_only=False,
):
    if ignored_fields is None:
        ignored_fields = set()
    if not plex_item:
        log_processing_event("processing_no_item")
        return None

    meta = await get_plex_metadata(plex_item, _plex_config=config.get("plex", {}))
    apply_manual_tmdb_identity(meta, config)
    title = meta.get("title", "Unknown")
    year = meta.get("year", "Unknown")
    full_title = f"{title} ({year})"

    if library_name == "Unknown":
        library_name = meta.get("library_name", "Unknown")
    library_type = meta.get("library_type", "unknown")

    effective_flags = dict(feature_flags or {})
    exception_scopes = _item_exception_scopes(config, meta)
    if "all" in exception_scopes:
        exception_scopes.update(
            {"metadata", "plex_metadata", "poster", "background", "season"}
        )
    if "metadata" in exception_scopes:
        effective_flags["metadata_basic"] = False
        effective_flags["metadata_enhanced"] = False
    for output in ("poster", "background", "season"):
        if output in exception_scopes:
            effective_flags[output] = False
    item_config = {**config, "_episode_gap_only": True} if episode_gap_only else config
    if exception_scopes or _item_exception_seasons(config, meta):
        item_config = dict(item_config)
        item_config["plex_metadata"] = dict(config.get("plex_metadata", {}))
        if {"all", "metadata", "plex_metadata"} & exception_scopes:
            item_config["plex_metadata"]["enabled"] = False
            effective_flags["plex_metadata"] = False
        item_config["_excluded_seasons"] = _item_exception_seasons(config, meta)
    if premiere_seasons and meta.get("child_inventory_complete"):
        item_config = {**item_config, "_premiere_seasons": premiere_seasons}
    artwork_gaps = config.get("_artwork_gaps")
    gap_start = len(artwork_gaps) if isinstance(artwork_gaps, list) else 0
    if work_reasons is not None:
        work_reasons = set(work_reasons)
        effective_flags["metadata_basic"] = bool(
            effective_flags.get("metadata_basic", True) and "metadata" in work_reasons
        )
        effective_flags["metadata_enhanced"] = bool(
            effective_flags.get("metadata_enhanced", False)
            and "metadata" in work_reasons
        )
        effective_flags["plex_metadata"] = bool(effective_flags.get("plex_metadata") and "metadata" in work_reasons)
        effective_flags["poster"] = bool(
            effective_flags.get("poster", False) and "poster" in work_reasons
        )
        effective_flags["background"] = bool(
            effective_flags.get("background", False) and "background" in work_reasons
        )
        effective_flags["season"] = bool(
            effective_flags.get("season", False) and "season" in work_reasons
        )

        if {"repair_only_poster", "repair_only_season"} & work_reasons:
            vacant = repair_paths(item_config, meta, work_reasons, get_asset_path)
            if "repair_only_poster" in work_reasons:
                effective_flags["poster"] &= "poster" in vacant
            if "repair_only_season" in work_reasons:
                seasons = {int(output.split()[1]) for output in vacant if output.startswith("season ")}
                effective_flags["season"] &= bool(seasons)
                item_config = {**item_config, "_repair_seasons": seasons}

    notices = {}
    try:
        with capture_item_notices() as notices:
            if library_type == "movie":
                stats = await build_movie(
                    item_config, consolidated_metadata,
                    existing_yaml_data=existing_yaml_data, session=session,
                    ignored_fields=ignored_fields, existing_assets=existing_assets,
                    meta=meta, feature_flags=effective_flags
                )
            elif library_type in ("show", "tv"):
                stats = await build_tv(
                    item_config, consolidated_metadata,
                    existing_yaml_data=existing_yaml_data, session=session,
                    ignored_fields=ignored_fields, existing_assets=existing_assets,
                    meta=meta, feature_flags=effective_flags
                )
            else:
                raise ItemProcessingError(f"Unsupported library type: {library_type}")
    except asyncio.CancelledError:
        raise
    except Exception as e:
        failure_label = _item_failure_label(plex_item)
        identity = f"{library_name} · {failure_label}"
        record_item_notices(identity, {("error", "Processing failed"), *((level, cause) for level, cause, _ in notices)})
        details = ["Errors", "  Processing failed", f"    Reason: {e}", *item_notice_lines(notices, "error")]
        if warnings := list(item_notice_lines(notices, "warning")):
            details.extend(["Warnings", *warnings])
        log_block(logging.getLogger(), "Item", identity, details, level="error")
        raise ItemProcessingError(f"Failed to process {failure_label}") from e
    failed_actions = []
    deferred_actions = []
    if isinstance(stats, dict):
        failed_actions.extend(
            stats.get(name)
            for name in ("metadata_action", "poster_action", "background_action")
            if stats.get(name) == "failed"
        )
        failed_actions.extend(
            action
            for action in stats.get("season_poster_actions", {}).values()
            if action == "failed"
        )
        deferred_actions.extend(
            stats.get(name)
            for name in ("metadata_action", "poster_action", "background_action")
            if stats.get(name) == "deferred"
        )
        deferred_actions.extend(
            action
            for action in stats.get("season_poster_actions", {}).values()
            if action == "deferred"
        )
    if not isinstance(stats, dict):
        raise ItemProcessingError(f"Builder returned no result for {full_title}")
    candidate = stats.pop("plex_candidate", None)
    recoveries = stats.get("_episode_recoveries") or {}
    if recoveries and candidate and effective_flags.get("plex_metadata"):
        if not effective_flags.get("dry_run", False):
            item_config["_provider_retry_state"].checkpoint(receipt for receipt, _ in recoveries.values())
        candidate["_episode_recovery_slots"] = {
            f"episode:{season}:{episode}": {
                ("originallyAvailableAt" if field == "originally_available" else field): value
                for field, value in proof.items()
            }
            for (season, episode), (_, proof) in recoveries.items()
        }
    with capture_item_notices(notices):
        plex_result = await apply_plex_metadata(plex_item, candidate, item_config, meta)
    if recoveries and mode_check(item_config, "plex"):
        stats.pop("_episode_recoveries", None)
        queue = item_config["_provider_retry_state"].episodes
        confirmed = plex_result.get("confirmed_episode_recoveries", set())
        held = plex_result.get("held_episode_recoveries", {})
        for (season, episode), (receipt, proof) in recoveries.items():
            child = f"episode:{season}:{episode}"
            if child in confirmed:
                queue.acknowledge((receipt,))
            elif child in held:
                reasons = held[child]
                if queue.hold_output(
                    receipt, proof, reasons, plex_recovery_policy(item_config),
                    meta.get("episode_evidence", {}).get((season, episode), {}), meta.get("updatedAt"),
                ):
                    log_processing_event(
                        "processing_episode_policy_hold", library_name=library_name, full_title=full_title,
                        episode=f"S{season:02d}E{episode:02d}",
                        reasons=", ".join(sorted({
                            "locked_skipped": "Locked Plex field",
                            "existing_skipped": "Existing Plex value",
                            "policy_excluded": "Excluded by Plex metadata settings",
                            "conflict": "Plex value was edited",
                        }[reason] for reason in reasons.values())),
                    )
    stats["plex_metadata_writes"] = plex_result.get("writes", 0)
    if "episode_writes" in plex_result:
        stats["metadata_episodes_updated"] = plex_result["episode_writes"]
    if stats.get("metadata_action") == "partial" and plex_result.get("failures"):
        stats["metadata_action"] = "failed"
        stats["metadata_failure_reason"] += f" | Plex metadata API failures: {plex_result['failures']}"
    if effective_flags.get("plex_metadata", False) and stats.get("metadata_action") not in {"deferred", "failed", "partial"}:
        stats["metadata_action"] = (
            "failed"
            if plex_result.get("failures")
            else ("upgraded" if plex_result.get("writes") else "skipped")
        )
        if plex_result.get("failures"):
            stats["metadata_failure_reason"] = f"Plex metadata API failures: {plex_result['failures']}"
    if plex_result.get("writes") and hasattr(plex_item, "reload"):
        await plex_operation(
            lambda: plex_item.reload(),
            config.get("runtime", {}),
            description=f"Reload Plex metadata identity for {full_title}",
        )
        updated_at = getattr(plex_item, "updatedAt", None)
        meta["updatedAt"] = (
            updated_at.isoformat()
            if hasattr(updated_at, "isoformat")
            else (str(updated_at) if updated_at is not None else None)
        )
    if effective_flags.get("plex_metadata", False) and stats.get("metadata_action") not in {"deferred", "failed", "partial"} and not stats.get("metadata_recovery_only") and not effective_flags.get(
        "dry_run", False
    ):
        normalized_type = "tv" if library_type == "show" else library_type
        await meta_cache_async(
            cache_key_for_meta(meta),
            meta.get("tmdb_id"),
            title,
            year,
            normalized_type,
            update_timestamp=False,
            plex_metadata_checked=True,
        )
    if plex_result.get("failures"):
        failed_actions.append("failed")
    if plex_result.get("deferred"):
        deferred_actions.append("deferred")
    stats["_incremental_success"] = not failed_actions and not deferred_actions
    if deferred_actions:
        stats["_retry_error"] = (
            "Plex metadata writes deferred by the per-run safety limit"
            if plex_result.get("deferred")
            else "Output deferred; see provider and storage findings for this item"
        )
    if failed_actions:
        new_gaps = (
            artwork_gaps[gap_start:] if isinstance(artwork_gaps, list) else []
        )
        permanent_gap = next(
            (
                gap
                for gap in new_gaps
                if gap.get("category") in {"identity_rejected", "path_invalid"}
            ),
            None,
        )
        if permanent_gap:
            stats["_retry_failure_class"] = "permanent"
            stats["_retry_error"] = permanent_gap.get("detail") or (
                "Identity or output path requires user correction"
            )
        else:
            stats["_retry_error"] = stats.get("metadata_failure_reason") or stats.get("_retry_error") or (
                "Builder or Plex metadata action reported a recoverable failure"
            )
    item_cache_key = cache_key_for_meta(meta)
    cached_entry = load_cache().get(item_cache_key, {})
    coverage_value = annotate_metadata_coverage(
        stats,
        cached_entry,
        tmdb_id=meta.get("tmdb_id"),
        config_fingerprint=incremental_fingerprint,
    )
    if (
        coverage_value is not None
        and stats.get("metadata_action") not in {"failed", "deferred", "not_due", "partial"}
        and not effective_flags.get("dry_run", False)
    ):
        normalized_type = "tv" if library_type == "show" else library_type
        await meta_cache_async(
            item_cache_key,
            meta.get("tmdb_id"),
            title,
            year,
            normalized_type,
            update_timestamp=False,
            metadata_coverage_percent=coverage_value,
            metadata_incomplete_percent=max(0.0, 100.0 - coverage_value),
        )
        cached_entry = load_cache().get(item_cache_key, cached_entry)
    storage_files = []
    poster_evidence = {}
    artwork_file_counts = Counter()
    file_counts_by_type = Counter()
    artwork_current_providers = Counter()
    if not effective_flags.get("dry_run", False):
        storage_targets = []
        if effective_flags.get("poster", False):
            storage_targets.append(
                (
                    "poster",
                    None,
                    stats.get("poster_action"),
                    get_asset_path(item_config, meta, asset_type="poster"),
                )
            )
        if effective_flags.get("background", False):
            storage_targets.append(
                (
                    "background",
                    None,
                    stats.get("background_action"),
                    get_asset_path(item_config, meta, asset_type="background"),
                )
            )
        if effective_flags.get("season", False):
            for season_number in stats.get("season_poster_actions", {}):
                if season_number is None:
                    continue
                storage_targets.append(
                    (
                        "season",
                        season_number,
                        stats.get("season_poster_actions", {}).get(season_number),
                        get_asset_path(
                            item_config,
                            meta,
                            asset_type="season",
                            season_number=int(season_number),
                        ),
                    )
                )
        for asset_type, season_number, action, path in storage_targets:
            output = f"season {season_number} poster" if asset_type == "season" else asset_type
            if asset_type != "background" and action != "not_due":
                state = "source_missing" if action == "missing" else "policy_protected" if action in {
                    "policy_missing", "policy_preserved"
                } else "deferred"
                poster_evidence[output] = [state, str(path) if path else None]
            file_counts_by_type[asset_type + "_checked"] += 1
            artwork_file_counts["expected"] += 1
            if path is None:
                artwork_file_counts["absent"] += 1
                continue
            try:
                info = path.stat()
                if not stat.S_ISREG(info.st_mode):
                    raise OSError("artwork destination is not a regular file")
                resolved = path.resolve()
            except (FileNotFoundError, NotADirectoryError):
                artwork_file_counts["absent"] += 1
                continue
            except OSError:
                artwork_file_counts["unreadable"] += 1
                file_counts_by_type[asset_type + "_unreadable"] += 1
                if output in poster_evidence:
                    poster_evidence[output][0] = "deferred"
                continue
            size = info.st_size
            if output in poster_evidence and size and action not in {"failed", "deferred"}:
                poster_evidence[output][0] = "policy_protected" if action in {"preserved", "policy_preserved"} else "verified"
            storage_files.append(
                {
                    "asset_type": asset_type,
                    "path": str(resolved),
                    "bytes": size,
                }
            )
            file_counts_by_type[asset_type + "_present"] += 1
            artwork_file_counts["present"] += 1
            provider = _current_artwork_provider(
                stats, cached_entry, asset_type, action, path, season_number=season_number
            )
            artwork_current_providers[provider] += 1
            _record_artwork_evaluation(
                config,
                meta,
                library_name,
                asset_type,
                action,
                resolved,
                provider=provider,
                season_number=season_number,
            )
    if "_coverage_items" in config:
        child_inventory = meta.get("seasons_episodes")
        children = None if child_inventory is None or not meta.get("child_inventory_complete", True) else {
            str(n): list(child_inventory.get(n, child_inventory.get(str(n), [])))
            for n in set(meta.get("plex_seasons") or []) | set(child_inventory)
        }
        config["_coverage_items"][library_name, str(meta.get("ratingKey"))] = {
            "children": children, "posters": poster_evidence, "exceptions": sorted(exception_scopes),
            "excluded_seasons": sorted(item_config.get("_excluded_seasons", ())),
            "metadata_deferred": (
                stats.get("metadata_action") in {"failed", "deferred", "partial"} or bool(stats.get("metadata_recovery_only"))
            ),
        }
    stats["storage_files"] = storage_files
    stats["file_counts_by_type"] = dict(file_counts_by_type)
    stats["artwork_file_counts"] = dict(artwork_file_counts)
    stats["artwork_current_providers"] = dict(artwork_current_providers)
    log_item_outcomes(
        library_name,
        full_title,
        stats,
        effective_flags,
        rating_key=meta.get("ratingKey"),
        work=", ".join(log_code_label(reason) for reason in sorted(work_reasons or ())) or "Configured work",
        notices=notices,
    )
    stats.pop("artwork_provider_attempts", None)
    return stats

plex_metadata_dict = {}
def _plan_episode_layout_rechecks(config, section, server_id, library_uuid, items, flags, eligible, full_scan):
    budget = config.get("_episode_layout_recheck_budget")
    if (not eligible or not budget or not budget[0]
            or getattr(section, "type", None) not in {"show", "tv"}
            or (full_scan and not config.get("_tmdb_selective_planning"))
            or not (flags.get("metadata_basic") or flags.get("metadata_enhanced"))):
        return
    execution = config.get("_execution", {})
    if execution.get("targeted") or execution.get("plan") or execution.get("library_audit"):
        return
    try:
        keys = episode_layout_recheck_keys(
            config.get("settings", {}).get("mode", "kometa"), server_id, library_uuid,
            {str(getattr(item, "ratingKey", "")) for item in items}, limit=budget[0],
        )
    except (StateDatabaseError, sqlite3.Error) as error:
        logging.getLogger(__name__).warning("[Mapping] Episode-layout recheck list unavailable | %s", error)
        return
    config["_episode_layout_recheck_keys"] = keys
    budget[0] -= len(keys)


async def process_library(
    library_section, config, feature_flags=None, library_item_counts=None, library_filesize=None, metadata_summaries=None,
    season_cache=None, episode_cache=None, movie_cache=None, session=None, ignored_fields=None,
    full_scan=True, rating_keys=None, incremental_fingerprint=None,
    all_items=None, global_identity_counts=None, global_edition_counts=None,
    explain_selection=False, change_rating_keys=None, collect_item_results=True, unchanged_documents=None,
    library_available=None, hydrate_planned_items=None,
):
    global plex_metadata_dict

    library_name = library_section.title
    timings = config.get("_library_timings", {})
    processing_started = time.monotonic()
    if ignored_fields is None:
        ignored_fields = {"runtime", "guest"}
    existing_yaml_data = {}
    output_changed = False
    normalized_metadata_order = 0

    if library_item_counts is not None:
        library_item_counts[library_name] = 0
    if library_filesize is not None:
        library_filesize[library_name] = 0

    poster_size = background_size = season_poster_size = total_asset_size = 0
    completed = incomplete = 0
    metadata_coverage_improved = metadata_coverage_regressed = 0
    metadata_coverage_first_incomplete = 0
    season_count = episode_count = 0
    meta_downloaded = meta_upgraded = meta_skipped = meta_failed = meta_partial = 0
    meta_not_scheduled = meta_deferred = 0
    metadata_episodes_held = metadata_episodes_updated = 0
    plex_metadata_writes = 0
    poster_downloaded = poster_upgraded = poster_adopted = poster_skipped = poster_not_due = poster_preserved = poster_missing = poster_deferred = poster_failed = 0
    poster_policy_preserved = poster_policy_missing = 0
    background_downloaded = background_upgraded = background_adopted = background_skipped = background_not_due = background_preserved = background_missing = background_deferred = background_failed = 0
    background_policy_preserved = background_policy_missing = 0
    season_poster_downloaded = season_poster_upgraded = season_poster_adopted = season_poster_skipped = season_poster_not_due = season_poster_preserved = season_poster_missing = season_poster_deferred = season_poster_failed = 0
    artwork_provider_writes = Counter()
    artwork_deferred = 0
    artwork_storage_files = {}
    artwork_automatic_relaxed = 0
    artwork_download_failover = 0
    artwork_file_expected = artwork_file_present = artwork_file_absent = 0
    artwork_current_provider_counts = Counter()
    metadata_provenance_records = []

    server = getattr(library_section, "_server", None)
    server_id = getattr(server, "machineIdentifier", None) or "unknown"
    library_uuid = (
        getattr(library_section, "uuid", None)
        or getattr(library_section, "key", None)
        or library_name
    )
    persistent_recovery = (
        not (feature_flags or {}).get("dry_run", False)
        and server_id != "unknown"
    )
    scope_token = set_cache_scope(
        server_id=server_id,
        library_uuid=library_uuid,
        library_name=library_name,
    )
    exception_records = load_item_exceptions(server_id, library_uuid)
    config["_item_exceptions_by_rating_key"] = {}
    for record in exception_records:
        config["_item_exceptions_by_rating_key"].setdefault(
            str(record.get("rating_key")), []
        ).append(record)
    override_records = load_identity_overrides(server_id, library_uuid)
    config["_identity_overrides_by_rating_key"] = {
        str(record.get("rating_key")): record for record in override_records
    }

    try:
        library_name = library_section.title
        if all_items is None:
            all_items = await plex_operation(
                lambda: list(library_section.all()),
                config.get("runtime", {}),
                description=f"List library {library_name}",
            )
        due_retries = (
            load_due_item_retries(server_id, library_uuid)
            if persistent_recovery
            else {}
        )
        incremental_cache = load_cache()
        target_keys = {str(key) for key in (rating_keys or ()) if str(key).strip()}
        scope_items = all_items if not target_keys else [
            item for item in all_items if str(getattr(item, "ratingKey", "")) in target_keys
        ]
        _plan_episode_layout_rechecks(config, library_section, server_id, library_uuid, scope_items,
                                      feature_flags or {}, persistent_recovery and not target_keys and not explain_selection,
                                      full_scan)
        snapshot = scoped_cache_by_rating_key(
            incremental_cache, scope_items, server_id=server_id, library_uuid=library_uuid
        ) if scope_items else {}
        schedule_now = utc_now()
        def build_plan(inventory):
            return plan_items(
                inventory,
                incremental_cache,
                incremental_fingerprint,
                full_scan=full_scan and not config.get("_tmdb_selective_planning"),
                rating_keys=rating_keys,
                config=config,
                feature_flags=feature_flags,
                server_id=server_id,
                library_uuid=library_uuid,
                retry_rating_keys=due_retries,
                change_rating_keys=change_rating_keys,
                now=schedule_now,
                cache_by_rating_key=snapshot,
            )
        planned_items = build_plan(all_items)
        if hydrate_planned_items is not None:
            hydrated, fallback = await hydrate_planned_items([planned.item for planned in planned_items])
            if fallback is not None:
                all_items = fallback
                planned_items = build_plan(all_items)
            else:
                planned_items = [
                    replace(planned, item=item)
                    for planned, item in zip(planned_items, hydrated, strict=True)
                ]
        metadata_schedule = metadata_schedule_summary(
            all_items,
            incremental_cache,
            planned_items,
            config,
            feature_flags=feature_flags,
            rating_keys=rating_keys,
            now=schedule_now,
            cache_by_rating_key=snapshot,
            server_id=server_id,
            library_uuid=library_uuid,
        )
        items = [planned.item for planned in planned_items]
        total_library_items = len(all_items)
        total_items = len(items)
        if persistent_recovery and items:
            started_items = []
            for item in items:
                updated_at = getattr(item, "updatedAt", None)
                started_items.append(
                    {
                        "rating_key": getattr(item, "ratingKey", None),
                        "library_name": library_name,
                        "media_type": getattr(item, "type", None),
                        "plex_updated_at": (
                            updated_at.isoformat()
                            if hasattr(updated_at, "isoformat")
                            else (
                                str(updated_at)
                                if updated_at is not None
                                else None
                            )
                        ),
                    }
                )
            await asyncio.to_thread(
                mark_items_started,
                server_id,
                library_uuid,
                started_items,
            )
        log_section(logging.getLogger(), "Processing", library_name)
        log_processing_event(
            "processing_library_items",
            library_name=library_name,
            library_items=total_library_items,
            total_items=total_items,
            scan_mode="full" if full_scan else "incremental",
        )
        selection_reports = config.get("_run_selection")
        if selection_reports is not None:
            selection_reports[library_name] = {
                "scan": "targeted" if target_keys or config.get("_execution", {}).get("tmdb_ids")
                else "full" if full_scan else "incremental",
                "available": total_library_items if library_available is None else library_available,
                "eligible": len(scope_items),
                "selected": total_items,
                "causes": dict(Counter(cause for planned in planned_items for cause in planned.selection_causes)),
                "operations": dict(Counter(reason for planned in planned_items for reason in planned.reasons)),
            }
        if explain_selection:
            target_keys = {
                str(value) for value in (rating_keys or []) if str(value).strip()
            }
            candidate_count = sum(
                not target_keys
                or str(getattr(item, "ratingKey", "")) in target_keys
                for item in all_items
            )
            cause_counts = Counter(
                cause
                for planned in planned_items
                for cause in planned.selection_causes
            )
            for planned in planned_items:
                log_processing_event(
                    "processing_selection_reason",
                    library_name=library_name,
                    rating_key=getattr(planned.item, "ratingKey", "unknown"),
                    title=getattr(planned.item, "title", "Unknown"),
                    causes=", ".join(map(log_code_label, sorted(planned.selection_causes))),
                    work=", ".join(map(log_code_label, sorted(planned.reasons))),
                )
            log_processing_event(
                "processing_selection_summary",
                library_name=library_name,
                selected=len(planned_items),
                skipped=max(0, candidate_count - len(planned_items)),
                causes=format_log_counts(cause_counts),
            )
            return []

        preloaded_metadata = []
        metadata_errors = []
        item_errors = []
        for item in items:
            try:
                meta = await get_plex_metadata(
                    item,
                    _season_cache=season_cache,
                    _episode_cache=episode_cache,
                    _movie_cache=movie_cache,
                    _runtime_config=config.get("runtime", {}),
                    _plex_config=config.get("plex", {}),
                )
                preloaded_metadata.append(meta)
            except Exception as e:
                title = getattr(item, "title", None)
                year = getattr(item, "year", None)
                media_type = getattr(item, "type", None)
                if media_type == "show":
                    media_type = "tv"
                preloaded_metadata.append({
                    "title": title,
                    "year": year,
                    "library_type": media_type,
                    "ratingKey": getattr(item, "ratingKey", None),
                })
                metadata_errors.append((item, e))
                identity = f"{library_name} · {_item_failure_label(item)}"
                record_item_notices(identity, {("error", "Plex metadata read failed")})
                log_block(logging.getLogger(), "Item", identity, (
                    "Errors", "  Could not read Plex metadata", f"    Reason: {e}",
                ), level="error")

        artwork_schedule = artwork_schedule_summary(
            all_items,
            incremental_cache,
            planned_items,
            config,
            feature_flags=feature_flags,
            rating_keys=rating_keys,
            now=schedule_now,
            cache_by_rating_key=snapshot,
            server_id=server_id,
            library_uuid=library_uuid,
            live_seasons={
                str(meta.get("ratingKey")): meta["plex_seasons"]
                for meta in preloaded_metadata
                if meta.get("child_inventory_complete") and "plex_seasons" in meta
            },
        )
        if metadata_errors:
            if persistent_recovery:
                for failed_item, failure in metadata_errors:
                    rating_key = getattr(failed_item, "ratingKey", None)
                    if rating_key is None:
                        continue
                    updated_at = getattr(failed_item, "updatedAt", None)
                    updated_at = (
                        updated_at.isoformat()
                        if hasattr(updated_at, "isoformat")
                        else (str(updated_at) if updated_at is not None else None)
                    )
                    await asyncio.to_thread(
                        record_item_failure,
                        server_id,
                        library_uuid,
                        rating_key,
                        failure,
                        library_name=library_name,
                        media_type=getattr(failed_item, "type", None),
                        plex_updated_at=updated_at,
                    )
            descriptions = [
                f"{_item_failure_label(item)}: {_root_error_message(error)}"
                for item, error in metadata_errors
            ]
            if (feature_flags or {}).get("cleanup", False):
                raise LibraryProcessingError(
                    "Plex metadata inventory was incomplete: "
                    + "; ".join(descriptions)
                )
            failed_keys = {
                str(getattr(item, "ratingKey", "")) for item, _error in metadata_errors
            }
            planned_items = [
                planned
                for planned in planned_items
                if str(getattr(planned.item, "ratingKey", "")) not in failed_keys
            ]
            items = [planned.item for planned in planned_items]
            item_errors.extend(
                (_item_failure_label(item), error) for item, error in metadata_errors
            )
            total_items = len(planned_items) + len(metadata_errors)
        cache = load_cache()
        for meta in preloaded_metadata:
            overridden = apply_manual_tmdb_identity(meta, config)
            if not overridden:
                apply_cached_tmdb_recovery(meta, cache)
                apply_learned_tmdb_identity(
                    meta,
                    touch=False,
                    record_mismatch=not feature_flags.get("dry_run", False),
                )
        retry_state = config.get("_provider_retry_state")
        if full_scan and not metadata_errors and retry_state and config.get("_provider_retry_scope"):
            retry_state.episodes.note_inventory(
                config["_provider_retry_scope"], preloaded_metadata,
                {str(item.ratingKey): vars(item)["leafCount"] for item in items
                 if isinstance(vars(item).get("leafCount"), int)},
            )
        if feature_flags.get("cleanup", False):
            inventory_errors = cleanup_inventory_errors(
                preloaded_metadata, feature_flags
            )
            if inventory_errors:
                raise LibraryProcessingError(
                    "Cleanup requires complete Plex identity/path metadata: "
                    + "; ".join(inventory_errors)
                )

        edition_inventory = preloaded_metadata if full_scan else [
            {
                "title": getattr(item, "title", None),
                "year": getattr(item, "year", None),
                "library_type": (getattr(item, "type", None) or "").lower(),
                "library_name": library_name,
                "ratingKey": getattr(item, "ratingKey", None),
                "edition_title": plex_listed_edition(item),
            }
            for item in all_items
        ]
        identity_groups = global_identity_counts or Counter(
            (
                ("tv" if (meta.get("library_type") or "").lower() == "show" else (meta.get("library_type") or "").lower()),
                meta.get("title"),
                meta.get("year"),
            )
            for meta in edition_inventory
        )
        edition_groups = global_edition_counts or Counter(
            (meta.get("title"), meta.get("year"), meta.get("edition_title"))
            for meta in edition_inventory
            if (meta.get("library_type") or "").lower() == "movie"
        )
        ambiguous_editions = []
        for meta in edition_inventory:
            if (meta.get("library_type") or "").lower() != "movie":
                continue
            group = (meta.get("title"), meta.get("year"))
            if (
                identity_groups.get(("movie", *group), 0) > 1
                and edition_groups.get((*group, meta.get("edition_title")), 0) > 1
            ):
                edition = meta.get("edition_title") or "blank"
                description = f"{meta.get('title')} ({meta.get('year')}): duplicate edition {edition}"
                if description not in ambiguous_editions:
                    ambiguous_editions.append(description)
        if ambiguous_editions and mode_check(config, "kometa"):
            description = "; ".join(ambiguous_editions)
            if not config.get("safety", {}).get("allow_ambiguous_editions", False):
                log_processing_event(
                    "processing_ambiguous_editions",
                    library_name=library_name,
                    description=description,
                )
                raise AmbiguousEditionError(
                    "Kometa cannot uniquely match these versions. Give every copy "
                    f"a unique Plex edition: {description}"
                )
            log_processing_event(
                "processing_ambiguous_editions_allowed",
                library_name=library_name,
                description=description,
            )
        for meta in preloaded_metadata:
            media_type = (meta.get("library_type") or "").lower()
            if media_type == "show":
                media_type = "tv"
            if media_type == "movie":
                group = (meta.get("title"), meta.get("year"))
                meta["requires_unique_key"] = identity_groups[("movie", *group)] > 1
                edition_group = (*group, meta.get("edition_title"))
                meta["edition_key_collision"] = bool(
                    meta.get("edition_title") and edition_groups[edition_group] > 1
                )
            elif media_type == "tv":
                meta["requires_unique_key"] = identity_groups[
                    ("tv", meta.get("title"), meta.get("year"))
                ] > 1
            key = (meta.get("title"), meta.get("year"), media_type, item_identity(meta))
            plex_metadata_dict[key] = meta

        library_type = getattr(library_section, "type", None)
        if library_type is not None:
            library_type = library_type.lower()
            if library_type == "movies":
                library_type = "movie"
            elif library_type in ("show", "shows"):
                library_type = "tv"
        else:
            if "movies" in library_name.lower():
                library_type = "movie"
            elif "tv shows" in library_name.lower() or "show" in library_name.lower():
                library_type = "tv"
            else:
                library_type = "unknown"

        output_path = None
        output_snapshot = None
        consolidated_metadata = {"metadata": {}}
        if mode_check(config, "kometa"):
            kometa_root = config.get("settings", {}).get("path", ".")
            metadata_dir = Path(kometa_root) / "metadata"
            if not feature_flags["dry_run"]:
                metadata_dir.mkdir(parents=True, exist_ok=True)
            output_path = metadata_dir / f"{library_type}_metadata.yml"
            if unchanged_documents is not None:
                unchanged_documents.pop(output_path, None)
            try:
                existing_yaml_data, output_snapshot = await asyncio.to_thread(
                    _read_existing_metadata, output_path, config.get("output", {}).get("validate_schema", True)
                )
            except Exception as e:
                log_processing_event("processing_failed_parse_yaml", output_path=output_path, error=str(e))
                raise LibraryProcessingError(f"Unable to parse existing metadata file: {output_path}") from e
            removed_fields = remove_deprecated_metadata_fields(existing_yaml_data, library_type)
            normalized_metadata_order = normalize_metadata_order(existing_yaml_data)
            output_changed = bool(removed_fields or normalized_metadata_order or not existing_yaml_data)
            consolidated_metadata = existing_yaml_data or {"metadata": {}}

        existing_assets = set()
        failure_examples = []
        partial_examples = []
        file_counts_by_type = Counter()
        all_stats = []
        successful_retry_keys = set()
        pending_incremental = []
        kometa_episode_recoveries = []

        async def process_and_collect(planned):
            nonlocal consolidated_metadata, output_changed, poster_size, background_size, season_poster_size, total_asset_size
            nonlocal completed, incomplete, season_count, episode_count
            nonlocal meta_downloaded, meta_upgraded, meta_skipped, meta_failed, meta_partial
            nonlocal meta_not_scheduled, meta_deferred
            nonlocal metadata_episodes_held, metadata_episodes_updated
            nonlocal metadata_coverage_improved, metadata_coverage_regressed
            nonlocal metadata_coverage_first_incomplete
            nonlocal plex_metadata_writes
            nonlocal poster_downloaded, poster_upgraded, poster_adopted, poster_skipped, poster_not_due, poster_missing, poster_deferred, poster_failed
            nonlocal background_downloaded, background_upgraded, background_adopted, background_skipped, background_not_due, background_missing, background_deferred, background_failed
            nonlocal season_poster_downloaded, season_poster_upgraded, season_poster_adopted, season_poster_skipped, season_poster_not_due, season_poster_missing, season_poster_deferred, season_poster_failed
            nonlocal poster_preserved, background_preserved, season_poster_preserved
            nonlocal poster_policy_preserved, poster_policy_missing
            nonlocal background_policy_preserved, background_policy_missing
            nonlocal artwork_deferred
            nonlocal artwork_automatic_relaxed
            nonlocal artwork_download_failover
            nonlocal artwork_file_expected, artwork_file_present, artwork_file_absent

            item = planned.item
            item_metadata = {"metadata": {}}
            item_started = time.monotonic()
            episode_gap_only = planned.selection_causes == {"episode_gap_retry_due"}
            rating_key = getattr(item, "ratingKey", None)
            plex_updated_at = getattr(item, "updatedAt", None)
            plex_updated_at = (
                plex_updated_at.isoformat()
                if hasattr(plex_updated_at, "isoformat")
                else (str(plex_updated_at) if plex_updated_at is not None else None)
            )
            writable_state = persistent_recovery
            try:
                # A worker may edit nested season, episode or tag values. Give it
                # an isolated title only when it actually has metadata work.
                working_entries = {}
                entries = existing_yaml_data.get("metadata", {})
                if entries and "metadata" in planned.reasons:
                    item_meta = meta_by_rating_key.get(str(getattr(item, "ratingKey", item)))
                    if item_meta:
                        title_key = metadata_key_for_meta(item_meta)
                        if title_key in entries:
                            working_entries[title_key] = copy.deepcopy(entries[title_key])
                stats = await process_item(
                    plex_item=item, consolidated_metadata=item_metadata, config=config,
                    feature_flags=feature_flags, existing_yaml_data={"metadata": working_entries},
                    library_name=library_name, existing_assets=existing_assets,
                    session=session, ignored_fields=ignored_fields,
                    incremental_fingerprint=incremental_fingerprint,
                    work_reasons=planned.reasons,
                    premiere_seasons=getattr(planned, "premiere_seasons", ()),
                    episode_gap_only=episode_gap_only,
                )
            except asyncio.CancelledError:
                if writable_state and rating_key is not None:
                    await asyncio.to_thread(
                        record_item_failure,
                        server_id,
                        library_uuid,
                        rating_key,
                        "Processing was interrupted before completion",
                        library_name=library_name,
                        media_type=getattr(item, "type", None),
                        plex_updated_at=plex_updated_at,
                        failure_class="transient",
                    )
                raise
            except Exception as error:
                if writable_state and rating_key is not None:
                    await asyncio.to_thread(
                        record_item_failure,
                        server_id,
                        library_uuid,
                        rating_key,
                        error,
                        library_name=library_name,
                        media_type=getattr(item, "type", None),
                        plex_updated_at=plex_updated_at,
                    )
                raise
            finally:
                performance = tracker_for(config)
                if performance:
                    duration = time.monotonic() - item_started
                    performance.record_item(library_name, getattr(item, "ratingKey", None), duration)
                    performance.record_episode_gap_item(episode_gap_only, duration)
            if stats and isinstance(stats, dict):
                # Third-party/test builders predating the private marker are
                # successful unless they explicitly report a deferred action.
                incremental_success = stats.pop("_incremental_success", True)
                retry_error = stats.pop("_retry_error", None)
                retry_failure_class = stats.pop("_retry_failure_class", None)
                metadata_provenance_records.extend(
                    stats.pop("_metadata_provenance", [])
                )
                if writable_state and rating_key is not None:
                    if retry_error:
                        await asyncio.to_thread(
                            record_item_failure,
                            server_id,
                            library_uuid,
                            rating_key,
                            retry_error,
                            library_name=library_name,
                            media_type=getattr(item, "type", None),
                            plex_updated_at=plex_updated_at,
                            failure_class=retry_failure_class,
                        )
                    elif incremental_success:
                        successful_retry_keys.add(str(rating_key))
                generated_entries = item_metadata.get("metadata", {})
                # Include in-place edits even when a builder returns no replacement.
                # No worker has a reference into the shared output document.
                working_entries = {name: entry for name, entry in working_entries.items() if entry != entries[name]}
                if isinstance(generated_entries, dict):
                    working_entries.update(generated_entries)
                for name, entry in working_entries.items():
                    destination = consolidated_metadata.get("metadata", {})
                    if name not in destination or destination[name] != entry:
                        if consolidated_metadata is existing_yaml_data:
                            destination = destination.copy()
                            consolidated_metadata = {**existing_yaml_data, "metadata": destination}
                        destination[name] = copy.deepcopy(entry)
                        output_changed = True
                recovery_title = stats.pop("_episode_recovery_title", None)
                if verified := stats.pop("_episode_recoveries", None):
                    kometa_episode_recoveries.append((recovery_title, verified))
                if collect_item_results:
                    all_stats.append(stats)
                file_counts_by_type.update(stats.get("file_counts_by_type", {}))
                file_counts = stats.get("artwork_file_counts") or {}
                artwork_file_expected += int(file_counts.get("expected", 0) or 0)
                artwork_file_present += int(file_counts.get("present", 0) or 0)
                artwork_file_absent += int(file_counts.get("absent", 0) or 0)
                artwork_current_provider_counts.update(
                    stats.get("artwork_current_providers") or {}
                )
                for storage_file in stats.get("storage_files", []):
                    path = storage_file.get("path")
                    if path:
                        artwork_storage_files[str(path)] = {
                            "asset_type": storage_file.get("asset_type"),
                            "bytes": max(0, int(storage_file.get("bytes") or 0)),
                        }
                if (
                    incremental_success
                    and not feature_flags.get("dry_run", False)
                ):
                    metadata_planned = "metadata" in planned.reasons and not stats.get("metadata_recovery_only")
                    metadata_action = stats.get("metadata_action")
                    metadata_evaluated = metadata_planned and metadata_action in {None, "downloaded", "upgraded", "skipped", "partial"}
                    pending_count = stats.get("metadata_pending_count", 0) if metadata_planned else None
                    item_identity = meta_by_rating_key.get(str(getattr(item, "ratingKey", "")))
                    pending_incremental.append(
                        (
                            item_identity,
                            pending_count,
                            stats.get("metadata_pending_signature"),
                            metadata_evaluated,
                            child_inventory_fingerprint(item, config, item_identity),
                        )
                    )

                action = stats.get("metadata_action")
                if action == "downloaded":
                    meta_downloaded += 1
                elif action == "upgraded":
                    meta_upgraded += 1
                elif action == "skipped":
                    meta_skipped += 1
                elif action == "partial":
                    meta_partial += 1
                    partial_examples.append((_item_failure_label(item), stats.get("metadata_failure_reason", "See item log")))
                elif action == "failed":
                    meta_failed += 1
                    failure_examples.append((_item_failure_label(item), stats.get("metadata_failure_reason", "See item log")))
                elif action == "deferred":
                    meta_deferred += 1
                elif action == "not_due" or (action is None and "metadata" not in planned.reasons):
                    meta_not_scheduled += 1
                metadata_episodes_held += stats.get("metadata_episodes_held", 0)
                metadata_episodes_updated += stats.get("metadata_episodes_updated", 0)
                plex_metadata_writes += stats.get("plex_metadata_writes", 0)
                coverage_transition = stats.get("metadata_coverage_transition")
                if coverage_transition == "improved":
                    metadata_coverage_improved += 1
                elif coverage_transition == "regressed":
                    metadata_coverage_regressed += 1
                elif coverage_transition == "first_incomplete":
                    metadata_coverage_first_incomplete += 1

                action = stats.get("poster_action")
                if action == "downloaded":
                    poster_downloaded += 1
                elif action == "upgraded":
                    poster_upgraded += 1
                elif action == "adopted":
                    poster_adopted += 1
                elif action == "skipped":
                    poster_skipped += 1
                elif action == "not_due":
                    poster_not_due += 1
                elif action == "preserved":
                    poster_preserved += 1
                elif action == "policy_preserved":
                    poster_policy_preserved += 1
                elif action == "policy_missing":
                    poster_policy_missing += 1
                elif action == "missing":
                    poster_missing += 1
                elif action == "failed":
                    poster_failed += 1
                elif action == "deferred":
                    poster_deferred += 1
                    artwork_deferred += 1
                if action in {"downloaded", "upgraded", "adopted"}:
                    provider = (stats.get("artwork_providers") or {}).get("poster")
                    artwork_provider_writes[str(provider or "unknown")] += 1
                    if (stats.get("artwork_selection_stages") or {}).get(
                        "poster"
                    ) == "missing_only_relaxed":
                        artwork_automatic_relaxed += 1
                    if (stats.get("artwork_selection_stages") or {}).get(
                        "poster"
                    ) == "missing_only_download_failover":
                        artwork_download_failover += 1

                action = stats.get("background_action")
                if action == "downloaded":
                    background_downloaded += 1
                elif action == "upgraded":
                    background_upgraded += 1
                elif action == "adopted":
                    background_adopted += 1
                elif action == "skipped":
                    background_skipped += 1
                elif action == "not_due":
                    background_not_due += 1
                elif action == "preserved":
                    background_preserved += 1
                elif action == "policy_preserved":
                    background_policy_preserved += 1
                elif action == "policy_missing":
                    background_policy_missing += 1
                elif action == "missing":
                    background_missing += 1
                elif action == "failed":
                    background_failed += 1
                elif action == "deferred":
                    background_deferred += 1
                    artwork_deferred += 1
                if action in {"downloaded", "upgraded", "adopted"}:
                    provider = (stats.get("artwork_providers") or {}).get("background")
                    artwork_provider_writes[str(provider or "unknown")] += 1
                    if (stats.get("artwork_selection_stages") or {}).get(
                        "background"
                    ) == "missing_only_relaxed":
                        artwork_automatic_relaxed += 1
                    if (stats.get("artwork_selection_stages") or {}).get(
                        "background"
                    ) == "missing_only_download_failover":
                        artwork_download_failover += 1

                season_actions = stats.get("season_poster_actions", {})
                for season_number, season_action in season_actions.items():
                    if season_action == "downloaded":
                        season_poster_downloaded += 1
                    elif season_action == "upgraded":
                        season_poster_upgraded += 1
                    elif season_action == "adopted":
                        season_poster_adopted += 1
                    elif season_action == "skipped":
                        season_poster_skipped += 1
                    elif season_action == "not_due":
                        season_poster_not_due += 1
                    elif season_action == "preserved":
                        season_poster_preserved += 1
                    elif season_action == "missing":
                        season_poster_missing += 1
                    elif season_action == "failed":
                        season_poster_failed += 1
                    elif season_action == "deferred":
                        season_poster_deferred += 1
                        artwork_deferred += 1
                    if season_action in {"downloaded", "upgraded", "adopted"}:
                        provider = (stats.get("season_artwork_providers") or {}).get(
                            season_number
                        )
                        if provider is None:
                            provider = (stats.get("season_artwork_providers") or {}).get(
                                str(season_number)
                            )
                        artwork_provider_writes[str(provider or "unknown")] += 1
                        stage = (stats.get("season_artwork_selection_stages") or {}).get(
                            season_number
                        )
                        if stage is None:
                            stage = (
                                stats.get("season_artwork_selection_stages") or {}
                            ).get(str(season_number))
                        if stage == "missing_only_relaxed":
                            artwork_automatic_relaxed += 1
                        if stage == "missing_only_download_failover":
                            artwork_download_failover += 1

                if feature_flags["poster"]:
                    poster_size += stats.get("poster", {}).get("size", 0)
                if feature_flags["background"]:
                    background_size += stats.get("background", {}).get("size", 0)
                if feature_flags["season"]:
                    if "season_posters" in stats:
                        season_poster_size += sum(stats["season_posters"].values())
                    else:
                        season_poster_size += stats.get("season_poster", {}).get("size", 0)
                total_asset_size = poster_size + background_size + season_poster_size

                if library_type in ("tv", "show"):
                    seasons_data = stats.get("seasons", {})
                    season_count += len(seasons_data)
                    for season in seasons_data.values():
                        episode_count += len(season.get("episodes", {}))

                if (
                    any(
                        feature_flags.get(name, False)
                        for name in (
                            "metadata_basic",
                            "metadata_enhanced",
                            "plex_metadata",
                        )
                    )
                    and stats.get("metadata_action") not in {"not_due", "partial"}
                    and not stats.get("metadata_recovery_only")
                ):
                    is_complete = stats.get("field_coverage_met", stats.get("is_complete", False))
                    if is_complete:
                        completed += 1
                    else:
                        incomplete += 1

            if library_item_counts is not None and library_name != "Unknown":
                library_item_counts[library_name] = library_item_counts.get(library_name, 0) + 1

        max_concurrency = concurrency_ceiling(config, "item")
        meta_by_rating_key = {
            str(meta.get("ratingKey")): meta
            for meta in preloaded_metadata
            if meta.get("ratingKey") is not None
        }
        queue = asyncio.Queue()
        for planned in planned_items:
            queue.put_nowait(planned)
        processed_items = len(metadata_errors)
        library_progress = None
        progress_task = None
        direct_plex_progress = mode_check(config, "plex") and feature_flags.get("plex_metadata", False)
        if total_items:
            library_progress = PlexMetadataProgress(library_name, total_items, direct_plex=direct_plex_progress)
            library_progress.start()

        def update_library_progress(*, force=False):
            library_progress.update(
                processed_items,
                changed=meta_upgraded,
                api_batches=plex_metadata_writes,
                unchanged=meta_skipped,
                failed=meta_failed + len(item_errors),
                force=force,
            )

        async def progress_heartbeat():
            check_seconds = max(
                1.0,
                min(
                    library_progress.minimum_seconds,
                    library_progress.heartbeat_seconds,
                ),
            )
            while processed_items < total_items:
                await asyncio.sleep(check_seconds)
                if processed_items >= total_items:
                    return
                update_library_progress()

        async def worker():
            nonlocal processed_items
            while True:
                planned = await queue.get()
                try:
                    async with runtime_slot(config, "item"):
                        await process_and_collect(planned)
                except asyncio.CancelledError:
                    raise
                except Exception as error:
                    item_errors.append((_item_failure_label(planned.item), error))
                finally:
                    processed_items += 1
                    if processed_items < total_items or direct_plex_progress:
                        update_library_progress(force=processed_items >= total_items)
                    queue.task_done()

        queue_started = time.monotonic()
        timings["Loading and planning"] = queue_started - processing_started
        workers = [
            asyncio.create_task(worker())
            for _ in range(min(max_concurrency, total_items))
        ]
        if library_progress is not None:
            progress_task = asyncio.create_task(progress_heartbeat())
        worker_cancelled = False
        try:
            await queue.join()
        finally:
            worker_cancelled = any(
                worker_task.done() and worker_task.cancelled()
                for worker_task in workers
            )
            if progress_task is not None:
                progress_task.cancel()
            for worker_task in workers:
                worker_task.cancel()
            pending_tasks = [*workers]
            if progress_task is not None:
                pending_tasks.append(progress_task)
            await asyncio.gather(*pending_tasks, return_exceptions=True)
            timings["Item processing (metadata and artwork)"] = time.monotonic() - queue_started
        if worker_cancelled:
            raise asyncio.CancelledError

        if (
            full_scan
            and not item_errors
            and mode_check(config, "plex")
            and feature_flags.get("plex_metadata", False)
            and not feature_flags.get("dry_run", False)
        ):
            prune_plex_metadata_library(
                getattr(server, "machineIdentifier", None) or "unknown",
                getattr(library_section, "uuid", None)
                or getattr(library_section, "key", None)
                or library_name,
                {
                    str(getattr(item, "ratingKey", ""))
                    for item in all_items
                    if getattr(item, "ratingKey", None) is not None
                },
            )

        if artwork_storage_files:
            poster_size = sum(
                record["bytes"]
                for record in artwork_storage_files.values()
                if record["asset_type"] == "poster"
            )
            background_size = sum(
                record["bytes"]
                for record in artwork_storage_files.values()
                if record["asset_type"] == "background"
            )
            season_poster_size = sum(
                record["bytes"]
                for record in artwork_storage_files.values()
                if record["asset_type"] == "season"
            )
            total_asset_size = poster_size + background_size + season_poster_size
        if library_filesize is not None:
            library_filesize[library_name] = total_asset_size

        if mode_check(config, "kometa") and not feature_flags["dry_run"] and items:
            if output_changed or kometa_episode_recoveries:
                try:
                    receipts = list(_confirmed_yaml_recoveries(consolidated_metadata, kometa_episode_recoveries))
                    if receipts:
                        config["_provider_retry_state"].checkpoint(receipts)
                    if output_changed:
                        output_config = config.get("output", {})
                        output_started = time.monotonic()
                        write_kometa_metadata(
                            output_path, consolidated_metadata,
                            validate_schema=output_config.get("validate_schema", True),
                            backup_count=output_config.get("backup_count", 3),
                            library_type=library_type,
                            expected_snapshot=output_snapshot,
                        )
                        timings["Kometa YAML write"] = time.monotonic() - output_started
                        log_processing_event(
                            "processing_metadata_saved",
                            library_name=library_name, output_path=output_path,
                            changed_items=meta_downloaded + meta_upgraded,
                            normalized_entries=normalized_metadata_order,
                        )
                    else:
                        verify_kometa_snapshot(output_path, output_snapshot)
                except Exception as e:
                    log_processing_event(
                        "processing_failed_write_metadata", library_name=library_name,
                        output_path=output_path, error=str(e),
                    )
                    raise LibraryProcessingError(
                        f"Unable to save metadata file: {output_path}"
                    ) from e
                if receipts:
                    config["_provider_retry_state"].episodes.acknowledge(receipts)
        elif mode_check(config, "kometa") and feature_flags["dry_run"]:
            log_processing_event("processing_metadata_dry_run", library_name=library_name)

        if unchanged_documents is not None and output_snapshot and output_snapshot[0] and not output_changed:
            unchanged_documents[output_path] = (output_snapshot, existing_yaml_data)

        for meta, metadata_pending_count, pending_signature, metadata_evaluated, plex_child_fingerprint in pending_incremental:
            if not meta:
                continue
            media_type = (meta.get("library_type") or "unknown").lower()
            if media_type == "show":
                media_type = "tv"
            await meta_cache_async(
                cache_key_for_meta(meta),
                meta.get("tmdb_id"),
                meta.get("title"),
                meta.get("year"),
                media_type,
                update_timestamp=False,
                rating_key=meta.get("ratingKey"),
                imdb_id=meta.get("imdb_id"),
                tvdb_id=meta.get("tvdb_id"),
                edition=meta.get("edition_title"),
                identity_source=meta.get("identity_source"),
                plex_updated_at=normalize_plex_updated_at(meta.get("updatedAt")),
                plex_child_fingerprint=plex_child_fingerprint,
                config_fingerprint=incremental_fingerprint,
                metadata_pending_count=metadata_pending_count,
                metadata_pending_signature=pending_signature,
                **({"metadata_provider_checked_at": schedule_now.isoformat()} if metadata_evaluated else {}),
            )

        if (
            mode_check(config, "kometa")
            and not feature_flags.get("dry_run", False)
            and metadata_provenance_records
        ):
            config.setdefault("_metadata_provenance_records", []).extend(
                metadata_provenance_records
            )

        if persistent_recovery and successful_retry_keys:
            await asyncio.to_thread(
                clear_item_retries,
                server_id,
                library_uuid,
                successful_retry_keys,
            )

            config.setdefault("_native_observations", []).extend(
                ({"server_id": server_id, "library_uuid": library_uuid, "library": library_name,
                  "rating_key": key}, "item_processing", "retry_succeeded", True, {})
                for key in successful_retry_keys
            )

        run_metadata = feature_flags["metadata_basic"] or feature_flags["metadata_enhanced"]
        percent_complete = round((completed / total_items) * 100, 2) if total_items else 100.0
        percent_incomplete = round((incomplete / total_items) * 100, 2) if total_items else 0.0

        metadata_bytes = 0
        if output_path is not None and output_path.exists():
            try:
                metadata_bytes = output_path.stat().st_size
            except OSError:
                metadata_bytes = 0
        library_summary = {
            "meta_downloaded": meta_downloaded, "meta_upgraded": meta_upgraded,
            "meta_skipped": meta_skipped, "meta_failed": meta_failed + len(item_errors),
            "meta_partial": meta_partial,
            "meta_not_scheduled": meta_not_scheduled,
            "meta_deferred": meta_deferred,
            "metadata_episodes_held": metadata_episodes_held,
            "metadata_episodes_updated": metadata_episodes_updated,
            "metadata_partial_examples": partial_examples[:5],
            "metadata_complete": completed,
            "metadata_incomplete": incomplete,
            "metadata_coverage_improved": metadata_coverage_improved,
            "metadata_coverage_regressed": metadata_coverage_regressed,
            "metadata_coverage_first_incomplete": metadata_coverage_first_incomplete,
            "plex_metadata_writes": plex_metadata_writes,
            "poster_downloaded": poster_downloaded, "poster_upgraded": poster_upgraded, "poster_adopted": poster_adopted, "poster_skipped": poster_skipped, "poster_not_due": poster_not_due,
            "poster_preserved": poster_preserved, "poster_failed": poster_failed, "poster_missing": poster_missing, "poster_deferred": poster_deferred,
            "poster_policy_preserved": poster_policy_preserved, "poster_policy_missing": poster_policy_missing,
            "background_downloaded": background_downloaded, "background_upgraded": background_upgraded, "background_adopted": background_adopted, "background_skipped": background_skipped, "background_not_due": background_not_due,
            "background_preserved": background_preserved, "background_failed": background_failed, "background_missing": background_missing, "background_deferred": background_deferred,
            "background_policy_preserved": background_policy_preserved, "background_policy_missing": background_policy_missing,
            "season_poster_downloaded": season_poster_downloaded, "season_poster_upgraded": season_poster_upgraded, "season_poster_adopted": season_poster_adopted, "season_poster_skipped": season_poster_skipped, "season_poster_not_due": season_poster_not_due,
            "season_poster_preserved": season_poster_preserved, "season_poster_failed": season_poster_failed, "season_poster_missing": season_poster_missing, "season_poster_deferred": season_poster_deferred,
            "artwork_provider_writes": dict(sorted(artwork_provider_writes.items())),
            "incremental_skipped": total_library_items - total_items,
            "file_counts_by_type": dict(file_counts_by_type),
            "metadata_failure_examples": sorted(failure_examples + [(label, error.__class__.__name__) for label, error in item_errors])[:5],
            "item_failures": len(item_errors),
            "artwork_deferred": artwork_deferred,
            "artwork_automatic_relaxed": artwork_automatic_relaxed,
            "artwork_download_failover": artwork_download_failover,
            "artwork_file_expected": artwork_file_expected,
            "artwork_file_present": artwork_file_present,
            "artwork_file_absent": artwork_file_absent,
            "artwork_file_unreadable": sum(file_counts_by_type[k + "_unreadable"] for k in ("poster", "background", "season")),
            "artwork_current_providers": dict(sorted(artwork_current_provider_counts.items())),
            "poster_bytes": poster_size,
            "background_bytes": background_size,
            "season_poster_bytes": season_poster_size,
            "artwork_bytes": total_asset_size,
            "metadata_bytes": metadata_bytes,
            "storage_scope": "full inventory" if full_scan else "processed items",
        }
        for lane, counts in artwork_schedule.items():
            for state, count in counts.items():
                library_summary[f"{lane}_schedule_{state}"] = count
        for state, count in metadata_schedule.items():
            library_summary[f"metadata_schedule_{state}"] = count

        if metadata_summaries is not None:
            metadata_summaries[library_name] = {
                "complete": completed,
                "incomplete": incomplete,
                "total_items": total_items,
                "library_items": total_library_items,
                "percent_complete": percent_complete if run_metadata else None,
                "percent_incomplete": percent_incomplete if run_metadata else None,
                "library_summary": library_summary,
                "library_type": library_type,
                "season_count": season_count,
                "episode_count": episode_count,
                "status": "failed" if item_errors else "success",
            }

        log_processing_event(
            "processing_library_finished", library_name=library_name, checked=processed_items,
            created=meta_downloaded, updated=meta_upgraded, partial=meta_partial,
            failed=meta_failed + len(item_errors),
        )
        if item_errors:
            raise LibraryProcessingError(
                f"{len(item_errors)} of {total_items} items failed in {library_name}; "
                f"failed items: {format_item_failures(item_errors)}; "
                "successful item output was preserved"
            ) from item_errors[0][1]

        return all_stats
    except asyncio.CancelledError:
        raise
    except Exception as e:
        log_processing_event("processing_failed_library", library_name=library_name, error=str(e))
        if isinstance(e, LibraryProcessingError):
            raise
        raise LibraryProcessingError(f"Failed to process library: {library_name}") from e
    finally:
        reset_cache_scope(scope_token)
