import asyncio
import copy
import logging
from collections.abc import Awaitable, Callable
from datetime import date, datetime, timedelta, timezone
from functools import partial
from typing import Any
from urllib.parse import urljoin

from helper.asset_registry import AssetDestinationRegistry
from helper.cache import load_cache, meta_cache_async
from helper.concurrency import bounded_callables, bounded_map
from helper.config import get_image_upgrade_days, mode_check
from helper.diagnostics import record_kometa_metadata_audit
from helper.episode_identity import (
    EPISODE_DETAIL_JOB_LIMIT,
    EPISODE_DETAIL_SHOW_LIMIT,
    EPISODE_LAYOUT_RULE_REVISION,
    TMDB_AIRED,
    anthology_sources,
    displaced_episode_by_guid,
    episode_detail_gaps,
    episode_evidence,
    episode_layout_holds,
    episode_target,
    fill_episode_detail_gaps,
    has_local_bonus_label,
    local_bonus_episodes,
    matches_episode_detail,
    normalize_episode,
    numbered_episode_rows,
    reciprocal_episode_ids,
    slot_evidence,
    verified_group,
)
from helper.fanart import fanart_artwork_candidates
from helper.identity import (
    cache_key_for_meta,
    match_for_meta,
    metadata_key_for_meta,
    plex_identity_fingerprint,
)
from helper.incremental import (
    canonical_confirmation_due,
    premiere_due_seasons,
    same_source_verification_due,
)
from helper.io import atomic_replace_file, sha256_file
from helper.kometa_reconciliation import record_generated_definition
from helper.logging import format_fields, log_asset_status, log_builder_event
from helper.metadata_provenance import (
    kometa_coverage_delta,
    kometa_provenance_records,
    value_fingerprint,
)
from helper.performance import tracker_for
from helper.plex import get_plex_country
from helper.provider_mappings import (
    resolve_episode_overrides,
    resolve_split_series_mapping,
    reviewed_episode_bindings,
)
from helper.provider_retry import (
    changed_binding,
    episode_binding,
    episode_overview_retry_after,
    held_episode_output,
)
from helper.report_identity import item_report_record
from helper.runtime import DiskPressureError
from helper.state_db import resolve_identity_reviews, save_identity_binding
from helper.tmdb import (
    artwork_language_codes,
    resolve_episode_group_mapping,
    resolve_tmdb_id,
    tmdb_api_request,
    tmdb_external_id_consensus,
    tmdb_identity_consistent,
    tmdb_unfiltered_images,
)
from helper.tmdb_change_details import verified_season_numbers
from modules.kometa import (
    EPISODE_BASIC_FIELDS,
    build_episode_metadata,
    kometa_tag_key,
    merge_generated_metadata,
)
from modules.utils import (
    artwork_candidate_acceptable,
    artwork_candidate_explanations,
    artwork_quality_score,
    asset_temp_path,
    asset_write_allowed,
    canonical_upgrade_decision,
    download_poster,
    get_asset_path,
    get_best_background,
    get_best_poster,
    get_best_season,
    get_meta_field,
    recursive_season_diff,
    smart_asset_upgrade,
    smart_season_asset_upgrade,
    stale_image,
)


class AssetDestinationCollisionError(RuntimeError):
    pass


def _candidate_provider(candidate):
    return str((candidate or {}).get("provider") or "tmdb").lower()


def _provider_label(candidate):
    return {
        "tmdb": "TMDb",
        "fanart": "Fanart.tv",
        "plex": "Plex",
    }.get(_candidate_provider(candidate), "Best available")


def _with_provider(candidate, provider="tmdb", **extra):
    if not candidate:
        return None
    normalized = dict(candidate)
    normalized["provider"] = provider
    normalized["provider_label"] = {
        "tmdb": "TMDb",
        "fanart": "Fanart.tv",
        "plex": "Plex",
    }.get(provider, provider.title())
    normalized.update(extra)
    return normalized


def _best_candidate(config, candidates, asset_type):
    preferred = str(config.get("tmdb", {}).get("language", "en-US")).split(
        "-", 1
    )[0].lower()
    if asset_type == "background":
        return get_best_background(config, candidates)
    if asset_type == "season":
        return get_best_season(config, candidates, preferred_language=preferred)
    return get_best_poster(config, candidates, preferred_language=preferred)


def _tmdb_canonical_candidate(candidates, canonical_path, observation=None):
    """Return TMDb's canonical candidate without trying to recreate its ranking."""
    if not canonical_path:
        return None
    canonical_path = str(canonical_path)
    for candidate in candidates:
        if str(candidate.get("file_path") or "") == canonical_path:
            selected = dict(candidate)
            selected["tmdb_canonical"] = True
            selected["tmdb_observation"] = observation
            return selected
    return None


def _artwork_language_allowed(config, candidate):
    language = (candidate or {}).get("iso_639_1")
    if language in {None, "", "00", "null"}:
        return True
    tmdb = config.get("tmdb", {})
    preferred = str(tmdb.get("language") or "en-US").split("-", 1)[0].lower()
    fallback = tmdb.get("fallback") or []
    if isinstance(fallback, str):
        fallback = [fallback]
    allowed = {
        preferred,
        *(str(value).split("-", 1)[0].lower() for value in fallback if value),
    }
    return (
        str(language).lower() in allowed
        or bool(tmdb.get("artwork_allow_any_language", True))
    )


def _plex_artwork_candidate(config, meta, asset_type, season_number=None):
    artwork = (meta or {}).get("plex_artwork") or {}
    if asset_type == "season":
        path = (artwork.get("seasons") or {}).get(season_number)
        if path is None:
            path = (artwork.get("seasons") or {}).get(str(season_number))
    else:
        path = artwork.get(asset_type)
    if not path:
        return None
    plex_url = str(config.get("plex", {}).get("url") or "").rstrip("/") + "/"
    source = str(path)
    if not source.startswith(("http://", "https://")):
        source = urljoin(plex_url, source.lstrip("/"))
    if not source.startswith(plex_url):
        return None
    return {
        "file_path": source,
        "provider": "plex",
        "provider_label": "Plex",
        "provider_image_id": str(path),
        "iso_639_1": None,
        "width": 0,
        "height": 0,
        "vote_average": 0,
        "asset_type": asset_type,
    }


async def _select_artwork_with_fallback(
    config,
    meta,
    tmdb_candidates,
    *,
    asset_type,
    media_type,
    tmdb_id,
    tvdb_id=None,
    season_number=None,
    plex_season_number=None,
    session=None,
    canonical_path=None,
    canonical_observation=None,
    attempts_out=None,
    excluded_providers=None,
):
    """Select TMDb, Fanart.tv, Plex, then the strongest below-minimum reserve."""
    attempts = []
    excluded = {
        str(provider).lower() for provider in (excluded_providers or set())
    }
    destination_season = (
        plex_season_number
        if plex_season_number is not None
        else season_number
    )
    try:
        destination = get_asset_path(
            config,
            meta,
            asset_type=asset_type,
            season_number=destination_season,
        )
    except (KeyError, OSError, TypeError, ValueError):
        # Selection can also be used by read-only diagnostics before a complete
        # output path is available. In that case the missing-only relaxation is
        # simply ineligible; the normal provider chain remains unchanged.
        destination = None
    destination_missing = bool(destination is not None and not destination.exists())
    tmdb_pool = [_with_provider(candidate) for candidate in (tmdb_candidates or [])]
    tmdb_pool = [candidate for candidate in tmdb_pool if candidate]
    tmdb_canonical = (
        None
        if "tmdb" in excluded
        else _tmdb_canonical_candidate(tmdb_pool, canonical_path, canonical_observation)
    )
    canonical_acceptable = artwork_candidate_acceptable(
        config, tmdb_canonical, asset_type=asset_type
    )
    tmdb_best = tmdb_canonical if canonical_acceptable else (
        None if "tmdb" in excluded else _best_candidate(config, tmdb_pool, asset_type)
    )
    unfiltered_response = None
    looked_up_unfiltered = False
    if (
        "tmdb" not in excluded
        and not artwork_candidate_acceptable(config, tmdb_best, asset_type=asset_type)
        and config.get("tmdb", {}).get("artwork_allow_any_language", True)
    ):
        looked_up_unfiltered = True
        unfiltered_response = await tmdb_unfiltered_images(
            config,
            media_type,
            tmdb_id,
            session=session,
            season_number=season_number,
        )
        key = "backdrops" if asset_type == "background" else "posters"
        combined = {
            str(candidate.get("file_path")): candidate
            for candidate in tmdb_pool
            if candidate.get("file_path")
        }
        for candidate in (unfiltered_response or {}).get(key, []) or []:
            normalized = _with_provider(candidate)
            if normalized and normalized.get("file_path"):
                combined[str(normalized["file_path"])] = normalized
        tmdb_pool = list(combined.values())
        tmdb_canonical = _tmdb_canonical_candidate(tmdb_pool, canonical_path, canonical_observation)
        canonical_acceptable = artwork_candidate_acceptable(
            config, tmdb_canonical, asset_type=asset_type
        )
        tmdb_best = (
            tmdb_canonical
            if canonical_acceptable
            else _best_candidate(config, tmdb_pool, asset_type)
        )
    tmdb_acceptable = artwork_candidate_acceptable(
        config, tmdb_best, asset_type=asset_type
    )
    attempts.append(
        {
            "provider": "TMDb",
            "status": "excluded_after_download_failure"
            if "tmdb" in excluded
            else "selected_canonical"
            if tmdb_acceptable and (tmdb_best or {}).get("tmdb_canonical")
            else "selected"
            if tmdb_acceptable
            else "reserve"
            if tmdb_best
            else "no_candidates",
            "candidates": len(tmdb_pool),
        }
    )
    if tmdb_acceptable:
        selected = dict(tmdb_best or {})
        if selected.get("tmdb_canonical"):
            selected["selection_stage"] = "tmdb_canonical"
            selected["selection_reason"] = (
                "TMDb canonical image met absolute artwork requirements"
            )
        else:
            selected["selection_reason"] = "primary provider met requirements"
        selected["provider_attempts"] = attempts
        selected["candidate_pool"] = tmdb_pool
        if attempts_out is not None:
            attempts_out.extend(attempts)
        return selected

    fanart_all_pool = []
    if "fanart" not in excluded:
        fanart_all_pool = await fanart_artwork_candidates(
            config,
            media_type,
            tmdb_id=tmdb_id,
            tvdb_id=tvdb_id,
            asset_type=asset_type,
            season_number=season_number,
            session=session,
        )
    fanart_pool = [
        candidate
        for candidate in fanart_all_pool
        if _artwork_language_allowed(config, candidate)
    ]
    fanart_best = _best_candidate(config, fanart_pool, asset_type)
    fanart_acceptable = artwork_candidate_acceptable(
        config, fanart_best, asset_type=asset_type
    )
    attempts.append(
        {
            "provider": "Fanart.tv",
            "status": (
                "excluded_after_download_failure"
                if "fanart" in excluded
                else "selected" if fanart_acceptable else (
                    "reserve" if fanart_best else "no_candidates"
                )
            ),
            "candidates": len(fanart_pool),
        }
    )
    if fanart_acceptable:
        selected = dict(fanart_best)
        selected["selection_reason"] = "TMDb had no acceptable candidate"
        selected["provider_attempts"] = attempts
        selected["candidate_pool"] = fanart_pool
        if attempts_out is not None:
            attempts_out.extend(attempts)
        return selected

    plex_candidate = None
    if "plex" not in excluded:
        plex_candidate = _plex_artwork_candidate(
            config,
            meta,
            asset_type,
            season_number=(
                plex_season_number
                if plex_season_number is not None
                else season_number
            ),
        )
    attempts.append(
        {
            "provider": "Plex",
            "status": (
                "excluded_after_download_failure"
                if "plex" in excluded
                else "selected" if plex_candidate else "no_candidate"
            ),
            "candidates": 1 if plex_candidate else 0,
        }
    )
    if plex_candidate:
        plex_candidate["selection_reason"] = (
            "TMDb and Fanart.tv had no acceptable candidate"
        )
        plex_candidate["provider_attempts"] = attempts
        plex_candidate["candidate_pool"] = [plex_candidate]
        if attempts_out is not None:
            attempts_out.extend(attempts)
        return plex_candidate

    reserves = [
        candidate
        for candidate in (tmdb_best, fanart_best)
        if candidate
        and not artwork_quality_score(
            config, candidate, asset_type=asset_type
        ).get("blank_penalty")
    ]
    if reserves:
        preferred = str(config.get("tmdb", {}).get("language", "en-US")).split(
            "-", 1
        )[0].lower()
        selected = max(
            reserves,
            key=lambda candidate: artwork_quality_score(
                config,
                candidate,
                asset_type=asset_type,
                preferred_language=preferred,
            )["score"],
        )
        selected = dict(selected)
        selected["selection_reason"] = (
            "best available candidate; no provider met minimum dimensions"
        )
        attempts.append(
            {
                "provider": _provider_label(selected),
                "status": "selected_best_available",
                "candidates": len(reserves),
            }
        )
        selected["provider_attempts"] = attempts
        selected["candidate_pool"] = (
            tmdb_pool if _candidate_provider(selected) == "tmdb" else fanart_pool
        )
        if attempts_out is not None:
            attempts_out.extend(attempts)
        return selected
    if destination_missing:
        relaxed_tmdb_pool = [] if "tmdb" in excluded else list(tmdb_pool)
        if "tmdb" not in excluded and not looked_up_unfiltered:
            unfiltered_response = await tmdb_unfiltered_images(
                config,
                media_type,
                tmdb_id,
                session=session,
                season_number=season_number,
            )
        key = "backdrops" if asset_type == "background" else "posters"
        combined = {
            str(candidate.get("file_path")): candidate
            for candidate in relaxed_tmdb_pool
            if candidate.get("file_path")
        }
        if "tmdb" not in excluded:
            for candidate in (unfiltered_response or {}).get(key, []) or []:
                normalized = _with_provider(candidate)
                if normalized and normalized.get("file_path"):
                    combined[str(normalized["file_path"])] = normalized
        relaxed_tmdb_pool = list(combined.values())
        relaxed_fanart_pool = (
            []
            if "fanart" in excluded
            else [
                candidate
                for candidate in fanart_all_pool
                if candidate and candidate.get("file_path")
            ]
        )
        relaxed_candidates = [
            candidate
            for candidate in (
                _best_candidate(config, relaxed_tmdb_pool, asset_type),
                _best_candidate(config, relaxed_fanart_pool, asset_type),
            )
            if candidate
            and not artwork_quality_score(
                config, candidate, asset_type=asset_type
            ).get("blank_penalty")
        ]
        if relaxed_candidates:
            preferred = str(config.get("tmdb", {}).get("language", "en-US")).split(
                "-", 1
            )[0].lower()
            selected = dict(
                max(
                    relaxed_candidates,
                    key=lambda candidate: artwork_quality_score(
                        config,
                        candidate,
                        asset_type=asset_type,
                        preferred_language=preferred,
                    )["score"],
                )
            )
            selected["automatic_relaxed"] = True
            selected["selection_stage"] = "missing_only_relaxed"
            selected["selection_reason"] = (
                "automatic missing-only relaxation; no standard source candidate"
            )
            attempts.append(
                {
                    "provider": _provider_label(selected),
                    "status": "selected_missing_only_relaxed",
                    "candidates": len(relaxed_candidates),
                }
            )
            selected["provider_attempts"] = attempts
            selected["candidate_pool"] = (
                relaxed_tmdb_pool
                if _candidate_provider(selected) == "tmdb"
                else relaxed_fanart_pool
            )
            if attempts_out is not None:
                attempts_out.extend(attempts)
            return selected
    outcomes = config.get("_lookup_outcomes", {})
    endpoint = f"{media_type}/{tmdb_id}"
    if season_number is not None:
        endpoint += f"/season/{season_number}"
    if "provider_unavailable" in (outcomes.get(endpoint), outcomes.get(endpoint + "/images")):
        attempts[0]["status"] = "provider_unavailable"
    fanart_id = tvdb_id if media_type == "tv" else tmdb_id
    fanart_status = outcomes.get(f"fanart/{'tv' if media_type == 'tv' else 'movies'}/{fanart_id}")
    if fanart_status or not fanart_id:
        attempts[1]["status"] = fanart_status or "identity_unresolved"
    if fanart_all_pool and not fanart_pool:
        attempts[1].update(status="policy_rejected", candidates=len(fanart_all_pool))
    if attempts_out is not None:
        attempts_out.extend(attempts)
    return None


async def _download_with_missing_failover(
    config,
    meta,
    initial_candidate,
    temp_path,
    destination,
    tmdb_candidates,
    *,
    asset_type,
    media_type,
    tmdb_id,
    tvdb_id=None,
    season_number=None,
    plex_season_number=None,
    session=None,
    canonical_path=None,
    canonical_observation=None,
):
    """Retry a failed missing-destination download through later providers."""
    candidate = initial_candidate
    failed_providers = set()
    failure_details: list[dict[str, Any]] = []
    tried = set()
    alternate_providers = set()
    retry_state = config.get("_provider_retry_state")
    cooldown = retry_state.artwork if retry_state is not None else None
    for _attempt in range(5):
        provider = _candidate_provider(candidate)
        source = candidate.get("file_path")
        known_status = cooldown.status(provider, source) if cooldown is not None else None
        if known_status is not None:
            _count_artwork_cooldown(config)
            success, status, error = False, known_status, "Source temporarily skipped after a confirmed missing response"
        else:
            success, status, error = await download_poster(
                config, source, temp_path, session=session, provider=provider,
                asset_type=asset_type, expected_image=candidate,
            )
            if not success and cooldown is not None:
                cooldown.remember(provider, source, status)
        if success:
            if failure_details:
                candidate = dict(candidate)
                candidate["selection_stage"] = "missing_only_download_failover"
                candidate["selection_reason"] = (
                    "missing destination; earlier provider downloads failed"
                )
                candidate["download_failures"] = list(failure_details)
            return candidate, True, status, error
        failure_details.append(
            {
                "provider": _provider_label(candidate),
                "status": status,
                "error": str(error or "download failed"),
            }
        )
        if destination.exists():
            break
        tried.add((provider, candidate.get("file_path")))
        if status in {404, 410, 422} and provider not in alternate_providers:
            pool = [
                image for image in candidate.get("candidate_pool", [])
                if (provider, image.get("file_path")) not in tried
                and (cooldown is None or cooldown.status(provider, image.get("file_path")) is None)
                and _artwork_language_allowed(config, image)
                and artwork_candidate_acceptable(config, image, asset_type=asset_type)
            ]
            alternate = _best_candidate(config, pool, asset_type)
            if alternate:
                alternate_providers.add(provider)
                candidate = {**alternate, "provider": provider}
                continue
        failed_providers.add(provider)
        candidate = await _select_artwork_with_fallback(
            config,
            meta,
            tmdb_candidates,
            asset_type=asset_type,
            media_type=media_type,
            tmdb_id=tmdb_id,
            tvdb_id=tvdb_id,
            season_number=season_number,
            plex_season_number=plex_season_number,
            session=session,
            canonical_path=canonical_path,
            canonical_observation=canonical_observation,
            excluded_providers=failed_providers,
        )
        if not candidate:
            break
    detail = "; ".join(
        f"{failure['provider']}: {failure['error']}"
        for failure in failure_details
    )
    return initial_candidate, False, (
        failure_details[-1]["status"] if failure_details else None
    ), detail or "Artwork download failed"


def _count_artwork_cooldown(config):
    tracker = tracker_for(config)
    if tracker:
        tracker.increment("artwork_missing_url_cooldown_hits")


_QUALITY_REJECTION_TTL = 24 * 3600
_QUALITY_REJECTION_CODES = {
    "QUALITY_GUARD_REJECTED", "QUALITY_GUARD_REJECTED_SEASON",
    "STALE_CANDIDATE_DOWNGRADE", "STALE_CANDIDATE_DOWNGRADE_SEASON",
}


def _quality_rejection_signature(config, candidate, destination, asset_type, entry, stale_days, tmdb_id):
    try:
        stat = destination.stat()
    except OSError:
        return None
    return value_fingerprint({
        "version": 1,
        "item": tmdb_id,
        "provider": _candidate_provider(candidate),
        "canonical": bool(candidate.get("tmdb_canonical")),
        "candidate": {key: candidate.get(key) for key in (
            "file_path", "provider_image_id", "iso_639_1", "width", "height", "vote_average", "vote_count",
        )},
        "destination": str(destination),
        "file": (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns),
        "installed": {key: entry.get(key) for key in (
            "bg_average" if asset_type == "background" else f"{asset_type}_average",
            *(f"{asset_type}_{field}" for field in ("checksum", "source_path", "provider", "vote_count", "language")),
        )},
        "stale": stale_image(entry.get(f"{asset_type}_last_upgraded"), stale_days),
        "upgrade_days": stale_days,
        "policy": config.get(asset_type + "_set", {}),
        "language": config.get("tmdb", {}).get("language"),
        "fallback": config.get("tmdb", {}).get("fallback"),
    })


async def _download_and_compare(
    config, meta, candidate, temp_path, destination, tmdb_candidates, *,
    cache_key, protection_status, **selection,
):
    asset_type = selection["asset_type"]
    season = selection.get("plex_season_number")
    media_type = selection["media_type"]
    interval_scope = "season" if season is not None else "series" if media_type == "tv" else "movie"
    stale_days = get_image_upgrade_days(config, interval_scope)
    signature = None
    memo_key = f"{asset_type}_quality_rejection"
    tracker = tracker_for(config)
    retry_state = config.get("_provider_retry_state")
    if (
        retry_state is not None and destination.exists()
        and retry_state.artwork.status(_candidate_provider(candidate), candidate.get("file_path")) is not None
    ):
        _count_artwork_cooldown(config)
        return candidate, True, None, None, (False, "ARTWORK_SOURCE_COOLDOWN", {"source_not_fetched": True})
    provider = _candidate_provider(candidate)
    memo_eligible = protection_status == "managed" and provider in {"tmdb", "fanart"}
    if memo_eligible:
        cached = load_cache().get(cache_key, {})
        entry = cached if season is None else cached.get("seasons", {}).get(str(season), {})
        if provider == "tmdb" and candidate.get("tmdb_canonical") and stale_days > 0 and destination.is_file():
            canonical = canonical_upgrade_decision(
                entry, candidate, asset_type=asset_type, source_key=f"{asset_type}_source_path",
                season=season is not None,
            )
            if canonical is not None and not canonical[0]:
                if tracker:
                    tracker.increment("artwork_canonical_downloads_avoided")
                return candidate, True, None, None, (False, canonical[1], {**canonical[2], "source_not_fetched": True})
    if memo_eligible:
        signature = _quality_rejection_signature(
            config, candidate, destination, asset_type, entry, stale_days, selection["tmdb_id"]
        )
        memo = entry.get(memo_key) or {}
        if (
            signature and memo.get("signature") == signature
            and memo.get("status") in _QUALITY_REJECTION_CODES
            and isinstance(memo.get("checked"), (int, float))
            and 0 <= datetime.now(timezone.utc).timestamp() - memo["checked"] < _QUALITY_REJECTION_TTL
        ):
            if tracker:
                tracker.increment("artwork_quality_rejections_reused")
            context = {**memo.get("scores", {}), "cached_quality_rejection": True}
            return candidate, True, None, None, (False, memo["status"], context)

    best, success, status, error = await _download_with_missing_failover(
        config, meta, candidate, temp_path, destination, tmdb_candidates, **selection,
    )
    if not success or not temp_path.exists():
        return best, success, status, error, None
    compare = smart_asset_upgrade if season is None else smart_season_asset_upgrade
    options = {"asset_type": asset_type} if season is None else {"season_number": season}
    cached = load_cache().get(cache_key, {})
    comparison = await asyncio.to_thread(
        compare, config, destination, best, new_image_path=temp_path, cache_key=cache_key,
        stale_days=stale_days, cached_entry=cached, **options,
    )
    _, code, context = comparison
    if tracker:
        tracker.increment("artwork_quality_comparisons")
        if code in _QUALITY_REJECTION_CODES:
            tracker.increment("artwork_quality_rejections")
    if signature and code in _QUALITY_REJECTION_CODES:
        entry = cached if season is None else cached.get("seasons", {}).get(str(season), {})
        if signature == _quality_rejection_signature(
            config, best, destination, asset_type, entry, stale_days, selection["tmdb_id"]
        ):
            await meta_cache_async(
                cache_key, meta.get("tmdb_id") or selection["tmdb_id"], meta.get("title"), meta.get("year"),
                media_type, update_timestamp=False, season_number=season,
                **{memo_key: {
                    "signature": signature, "status": code,
                    "checked": datetime.now(timezone.utc).timestamp(),
                    "scores": {key: (context or {}).get(key, "?") for key in (
                        "new_quality_score", "existing_quality_score", "quality_delta",
                    )},
                }},
            )
    return best, success, status, error, comparison


def _asset_temp_path_or_defer(config, meta):
    try:
        return asset_temp_path(config, meta)
    except DiskPressureError as error:
        config["_disk_pressure"] = {
            "path": str(error.path),
            "free_bytes": error.free_bytes,
            "required_bytes": error.required_bytes,
        }
        config["_deferred_artwork"] = int(config.get("_deferred_artwork", 0)) + 1
        if not config.get("_disk_pressure_logged"):
            logging.getLogger(__name__).warning(
                "[Artwork] Disk pressure | %s",
                format_fields(
                    ("Status", "Writes deferred"),
                    ("Metadata processing", "Continuing"),
                    ("Path", error.path),
                    ("Free bytes", error.free_bytes),
                    ("Required bytes", error.required_bytes),
                    ("Error", error),
                ),
            )
            config["_disk_pressure_logged"] = True
        return None


def _identity_binding_source(
    meta,
    tmdb_id,
    *,
    recovered=False,
    split_mapping=False,
    consensus_reason=None,
):
    if (meta or {}).get("manual_identity_override"):
        return "manual_override"
    if recovered:
        return "stale_tmdb_recovery"
    provider_tmdb_id = (meta or {}).get("plex_provider_tmdb_id")
    if provider_tmdb_id and str(provider_tmdb_id) == str(tmdb_id):
        return "plex_tmdb_guid"
    if split_mapping:
        return "split_series_mapping"
    reason = str(consensus_reason or "")
    if "IMDb" in reason:
        return "imdb_external_id"
    if "TVDB" in reason:
        return "tvdb_external_id"
    return "trusted_external_id"


async def _save_high_confidence_identity(
    meta,
    tmdb_id,
    *,
    trusted,
    dry_run,
    source="trusted_external_id",
    match_reason=None,
):
    server_id = meta.get("server_id") if meta else None
    if (
        dry_run
        or not trusted
        or not meta
        or meta.get("ratingKey") is None
        or not server_id
        or server_id == "unknown"
    ):
        return False
    await asyncio.to_thread(
        resolve_identity_reviews,
        server_id,
        meta.get("library_uuid") or meta.get("library_name") or "unknown",
        meta.get("ratingKey"),
    )
    if meta.get("manual_identity_override"):
        return False
    fingerprint = plex_identity_fingerprint(meta)
    if not fingerprint:
        return False
    return await asyncio.to_thread(
        save_identity_binding,
        server_id,
        meta.get("library_uuid") or meta.get("library_name") or "unknown",
        meta.get("ratingKey"),
        "tv"
        if str(meta.get("library_type") or "").lower() in {"tv", "show"}
        else "movie",
        tmdb_id,
        fingerprint,
        title=meta.get("title"),
        year=meta.get("year"),
        source=source,
        match_reason=match_reason,
    )


def _record_artwork_gap(
    config,
    category,
    media_type,
    full_title,
    asset_type="metadata",
    detail=None,
    identity=None,
    attempts=None,
    destination=None,
    conflicting_owner=None,
    season_air_date=None,
):
    gaps = config.get("_artwork_gaps")
    if gaps is None:
        return
    identity = identity or config.get("_item_report_identities", {}).get(
        (str(media_type), str(full_title))
    )
    scope = config.get("_findings_scope", {})
    server_id = scope.get("server_id") or (identity.get("server_id") if isinstance(identity, dict) else None)
    library_uuid = scope.get("library_uuid") or (identity.get("library_uuid") if isinstance(identity, dict) else None)
    asset_parts = str(asset_type).split()
    season_number = (
        int(asset_parts[1])
        if len(asset_parts) > 1
        and asset_parts[0].casefold() == "season"
        and asset_parts[1].lstrip("-").isdigit()
        else None
    )
    if category in {"artwork_missing", "artwork_preserved"} and attempts:
        statuses = {attempt.get("status") for attempt in attempts}
        if "provider_unavailable" in statuses:
            category, detail = "provider_unavailable", "Artwork lookup incomplete; retry pending"
        elif category == "artwork_missing" and "policy_rejected" in statuses:
            category, detail = "no_eligible_candidate", "Available images did not meet artwork policy"
        elif category == "artwork_missing" and "identity_unresolved" in statuses:
            category, detail = "identity_unresolved", "A required provider identifier is unavailable"
    gaps.append(
        item_report_record({
            "library": config.get("_library_name"),
            "server_id": server_id,
            "library_uuid": library_uuid,
            "category": category,
            "media_type": media_type,
            "title": full_title,
            "year": identity.get("year") if isinstance(identity, dict) else None,
            "asset_type": asset_type,
            "detail": detail,
            **({"season_air_date": season_air_date} if season_air_date else {}),
            **({"conflicting_owner": conflicting_owner} if conflicting_owner else {}),
            **({"provider_attempts": attempts} if attempts is not None else {}),
            **({"destination": str(destination)} if destination else {}),
        }, identity, season_number=season_number)
    )


def _metadata_sections_ready(config, kind, identifier, meta, title):
    sections = (
        ("release_dates", "credits", "external_ids")
        if kind == "movie" else ("content_ratings", "external_ids")
    )
    unavailable = [name for name in sections if config.get("_lookup_outcomes", {}).get(
        f"{kind}/{identifier}/{name}") == "provider_unavailable"]
    if unavailable:
        _record_artwork_gap(config, "provider_unavailable", "Movie" if kind == "movie" else "TV Show",
                            title, "metadata_sections", "Preserving metadata until retry: " + ", ".join(unavailable))
        return False
    config.setdefault("_native_observations", []).append((
        meta or {}, "metadata_sections", "sections_available", True, {},
    ))
    return True


def _remember_item_report_identity(config, media_type, full_title, meta):
    if isinstance(meta, dict):
        config.setdefault("_item_report_identities", {})[
            (str(media_type), str(full_title))
        ] = meta


def _identity_source_hint(meta, tmdb_id, imdb_id=None, tvdb_id=None):
    if isinstance(meta, dict) and meta.get("identity_source"):
        return str(meta["identity_source"])
    provider_tmdb_id = (meta or {}).get("plex_provider_tmdb_id")
    if tmdb_id:
        return (
            "plex_tmdb_guid"
            if provider_tmdb_id and str(provider_tmdb_id) == str(tmdb_id)
            else "tmdb_id"
        )
    if imdb_id and tvdb_id:
        return "external_id_resolution"
    if imdb_id:
        return "imdb_external_id"
    if tvdb_id:
        return "tvdb_external_id"
    return "title_year_search"


def _asset_audit_enabled(config):
    return bool(config.get("_execution", {}).get("asset_audit", False))


def _candidate_summary(config, candidate, asset_type, candidate_pool=None):
    preferred_language = str(
        config.get("tmdb", {}).get("language", "en-US")
    ).split("-", 1)[0]
    quality = artwork_quality_score(
        config,
        candidate,
        asset_type=asset_type,
        preferred_language=preferred_language,
    )
    summary = {
        "provider": _provider_label(candidate),
        "provider_image_id": candidate.get("provider_image_id"),
        "tmdb_canonical": bool(candidate.get("tmdb_canonical")),
        "selection_stage": candidate.get("selection_stage"),
        "selection_reason": candidate.get("selection_reason"),
        "provider_attempts": list(candidate.get("provider_attempts") or []),
        "language": candidate.get("iso_639_1") or "untagged",
        "width": int(candidate.get("width") or 0),
        "height": int(candidate.get("height") or 0),
        "vote": float(candidate.get("vote_average") or 0),
        "vote_count": int(
            candidate.get("vote_count", candidate.get("provider_likes", 0)) or 0
        ),
        "quality_score": quality["score"],
        "quality_components": quality,
    }
    summary["rejected_candidates"] = artwork_candidate_explanations(
        config,
        candidate_pool or [],
        candidate,
        asset_type=asset_type,
        preferred_language=preferred_language,
    )
    return summary


def _existing_image_dimensions(path):
    if not path.exists():
        return None
    try:
        from PIL import Image

        with Image.open(path) as image:
            return tuple(int(value) for value in image.size)
    except (OSError, ValueError):
        return None


async def _audit_asset_candidate(
    config,
    meta,
    cache_key,
    candidate,
    *,
    media_type,
    full_title,
    asset_type,
    season_number=None,
    candidate_pool=None,
):
    """Record a value-safe, read-only assessment of one selected candidate."""
    if not _asset_audit_enabled(config):
        return
    record = item_report_record({
        "library": config.get("_library_name") or "Unknown library",
        "media_type": media_type,
        "title": full_title,
        "asset_type": asset_type,
        "season_number": season_number,
        "candidate": _candidate_summary(
            config, candidate, asset_type, candidate_pool=candidate_pool
        ),
    }, meta, season_number=season_number)
    asset_path = get_asset_path(
        config,
        meta,
        asset_type=asset_type,
        season_number=season_number,
    )
    if asset_path is None:
        record.update(action="unavailable", ownership="path_invalid")
        config.setdefault("_asset_audit_records", []).append(record)
        return

    normalized_media_type = "tv" if media_type == "TV Show" else "movie"
    claim_status, owner = _asset_registry(config).claim(
        cache_key,
        asset_path,
        media_type=normalized_media_type,
        tmdb_id=meta.get("tmdb_id"),
        asset_type=asset_type,
        source_path=candidate.get("file_path"),
        season_number=season_number,
    )
    if claim_status == "collision":
        record.update(action="collision", ownership=str(owner or "another item"))
        config.setdefault("_asset_audit_records", []).append(record)
        return
    if claim_status == "shared":
        record.update(action="shared", ownership="shared_destination")
        config.setdefault("_asset_audit_records", []).append(record)
        return

    exists = asset_path.exists()
    record["existing"] = bool(exists)
    if not exists:
        record.update(action="would_download", ownership="missing")
        config.setdefault("_asset_audit_records", []).append(record)
        return

    cached_entry = load_cache().get(cache_key, {})
    allowed, reason = await asyncio.to_thread(
        asset_write_allowed,
        config,
        cache_key,
        asset_path,
        asset_type,
        season_number=season_number,
        cached_entry=cached_entry,
    )
    dimensions = await asyncio.to_thread(_existing_image_dimensions, asset_path)
    if dimensions:
        record["existing_width"], record["existing_height"] = dimensions
    candidate_width = record["candidate"]["width"]
    candidate_height = record["candidate"]["height"]
    lower_quality = bool(
        dimensions
        and (candidate_width > dimensions[0] or candidate_height > dimensions[1])
    )
    record["lower_quality"] = lower_quality
    record["ownership"] = reason
    if allowed:
        record["action"] = "would_consider_upgrade" if lower_quality else "managed"
    elif reason in {"no_ownership_record", "missing_checksum"}:
        record["action"] = "would_verify_for_adoption"
    else:
        record["action"] = "preserve_unmanaged"
    config.setdefault("_asset_audit_records", []).append(record)


def _episode_pair_labels(pairs, limit=12):
    ordered = sorted((int(season), int(episode)) for season, episode in pairs)
    labels = [f"S{season:02d}E{episode:02d}" for season, episode in ordered[:limit]]
    if len(ordered) > limit:
        labels.append(f"+{len(ordered) - limit} more")
    return ", ".join(labels)


def _asset_registry(config):
    registry = config.get("_asset_destination_registry")
    if isinstance(registry, AssetDestinationRegistry):
        return registry
    converted = AssetDestinationRegistry()
    for destination, owner in (registry or {}).items():
        converted.add_persisted(
            {"cache_key": owner, "destination": destination}
        )
    config["_asset_destination_registry"] = converted
    return converted


def _media_asset_lock(config, meta, feature_flags):
    """Serialize artwork work by a destination resolved for the active mode."""
    feature_flags = feature_flags or {}
    if (
        feature_flags.get("dry_run", False)
        or not any(
            feature_flags.get(name, False)
            for name in ("poster", "background", "season")
        )
        or not meta
    ):
        return None
    destination = None
    if feature_flags.get("poster", False):
        destination = get_asset_path(config, meta, asset_type="poster")
    elif feature_flags.get("background", False):
        destination = get_asset_path(config, meta, asset_type="background")
    elif feature_flags.get("season", False):
        seasons = sorted(
            int(number) for number in (meta.get("seasons_episodes") or {})
        )
        if seasons:
            destination = get_asset_path(
                config, meta, asset_type="season", season_number=seasons[0]
            )
    if destination is None:
        return None
    return _asset_registry(config).lock_for(destination)


def _managed_shared_asset_checksum(
    config, cache_key, tmdb_id, source_path, asset_path, asset_type
):
    """Return a checksum from the job's indexed, verified shared ownership."""
    return _asset_registry(config).shared_checksum(
        cache_key,
        asset_path,
        media_type="movie",
        tmdb_id=tmdb_id,
        asset_type=asset_type,
        source_path=source_path,
    )


def regional_movie_certification(release_dates, region="US"):
    regions = [str(region or "US").upper()]
    if "US" not in regions:
        regions.append("US")
    for wanted in regions:
        for country in release_dates or []:
            if country.get("iso_3166_1") != wanted:
                continue
            releases = sorted(
                country.get("release_dates", []),
                key=lambda release: {
                    3: 0,  # Theatrical
                    4: 1,  # Digital
                    5: 2,  # Physical
                    6: 3,  # TV
                    2: 4,  # Limited theatrical
                    1: 5,  # Premiere
                }.get(release.get("type"), 99),
            )
            for release in releases:
                if release.get("certification"):
                    return release["certification"]
    return ""


def regional_tv_certification(content_ratings, region="US"):
    regions = [str(region or "US").upper()]
    if "US" not in regions:
        regions.append("US")
    for wanted in regions:
        for rating in content_ratings or []:
            if rating.get("iso_3166_1") == wanted and rating.get("rating"):
                return rating["rating"]
    return ""


def _cached_entry_source_matches(
    cached, source_path, asset_type, season_number=None
):
    if not isinstance(cached, dict):
        return False
    if asset_type == "season":
        season = (cached.get("seasons") or {}).get(str(season_number), {})
        return season.get("season_source_path") == source_path
    return cached.get(f"{asset_type}_source_path") == source_path


def cached_source_matches(cache_key, source_path, asset_path, asset_type, season_number=None):
    """Avoid downloading a known provider source when its managed file still exists."""
    if not source_path or not asset_path.exists():
        return False
    return _cached_entry_source_matches(
        load_cache().get(cache_key, {}),
        source_path,
        asset_type,
        season_number=season_number,
    )


def protected_asset_destination(
    config,
    cache_key,
    asset_path,
    asset_type,
    *,
    media_type,
    full_title,
    season_number=None,
    tmdb_id=None,
    source_path=None,
    shared_managed=False,
    automatic_relaxed=False,
    permission=None,
    known_protection=False,
):
    if automatic_relaxed and asset_path.exists():
        log_builder_event(
            "builder_preserving_existing_asset",
            media_type=media_type,
            asset_type=asset_type,
            full_title=full_title,
            destination=asset_path,
            reason="automatic relaxed fallback cannot replace existing artwork",
        )
        return False, "automatic_relaxed_existing_protected"
    registry = _asset_registry(config)
    normalized_media_type = str(media_type).lower()
    if normalized_media_type == "tv show":
        normalized_media_type = "tv"
    claim_status, owner = registry.claim(
        cache_key,
        asset_path,
        media_type=normalized_media_type,
        tmdb_id=tmdb_id,
        asset_type=asset_type,
        source_path=source_path,
        season_number=season_number,
    )
    if claim_status == "collision":
        log_builder_event(
            "builder_asset_destination_collision",
            media_type=media_type,
            asset_type=asset_type,
            full_title=full_title,
            destination=asset_path,
            owner=owner,
        )
        _record_artwork_gap(config, "ownership_collision", media_type, full_title,
                            f"season {season_number} poster" if season_number is not None else asset_type,
                            destination=asset_path, conflicting_owner=owner)
        raise AssetDestinationCollisionError(
            f"Artwork destination {asset_path} is already claimed by {owner}"
        )
    if (
        claim_status in {"self", "shared"}
        and shared_managed
        and asset_path.exists()
    ):
        return False, "shared"
    if claim_status == "shared" and asset_path.exists():
        log_builder_event(
            "builder_preserving_existing_asset",
            media_type=media_type,
            asset_type=asset_type,
            full_title=full_title,
            destination=asset_path,
            reason="shared_unverified",
        )
        return False, "shared_unverified"
    allowed, reason = permission or asset_write_allowed(
        config, cache_key, asset_path, asset_type, season_number=season_number
    )
    adoptable_unmanaged = (
        str(config.get("assets", {}).get("update_policy", "managed")).lower()
        == "managed"
        and reason in {"no_ownership_record", "missing_checksum"}
    )
    if not allowed and not adoptable_unmanaged and not known_protection:
        log_builder_event(
            "builder_preserving_existing_asset",
            media_type=media_type,
            asset_type=asset_type,
            full_title=full_title,
            destination=asset_path,
            reason=reason,
        )
    elif reason == "managed" and cached_source_matches(
        cache_key,
        source_path,
        asset_path,
        asset_type,
        season_number=season_number,
    ):
        registry.mark_verified(
            cache_key,
            asset_path,
            media_type=normalized_media_type,
            tmdb_id=tmdb_id,
            asset_type=asset_type,
            source_path=source_path,
            season_number=season_number,
        )
    return allowed, reason


async def protected_asset_destination_async(
    config,
    cache_key,
    asset_path,
    asset_type,
    **kwargs,
):
    """Run destination checksum I/O off the event loop without sharing SQLite."""
    cached_entry = load_cache().get(cache_key, {})
    season = kwargs.get("season_number")
    entry = cached_entry if season is None else cached_entry.get("seasons", {}).get(str(season), {})
    policy = str(config.get("assets", {}).get("update_policy", "managed")).strip().lower()
    def proof():
        return _quality_rejection_signature(
            config, {"file_path": kwargs.get("source_path")}, asset_path, asset_type,
            entry, 0, kwargs.get("tmdb_id"),
        )
    signature = proof() if (
        policy == "managed" and entry.get(f"{asset_type}_checksum") and not asset_path.is_symlink()
    ) else None
    memo_key = f"{asset_type}_modified_destination"
    known = bool(signature and signature == entry.get(memo_key))
    if known:
        if tracker := tracker_for(config):
            tracker.increment("artwork_ownership_comparisons_avoided")
        permission = (False, "modified")
    else:
        permission = await asyncio.to_thread(
            asset_write_allowed, config, cache_key, asset_path, asset_type,
            season_number=season, cached_entry=cached_entry,
        )
    result = protected_asset_destination(
        config, cache_key, asset_path, asset_type, permission=permission, known_protection=known, **kwargs,
    )
    if signature and not known and result == (False, "modified") and signature == proof():
        await meta_cache_async(
            cache_key, None, None, None, None, update_timestamp=False, season_number=season,
            **{memo_key: signature},
        )
    return result


def _mark_asset_verified(
    config,
    cache_key,
    asset_path,
    *,
    media_type,
    tmdb_id,
    asset_type,
    source_path,
    season_number=None,
    checksum=None,
    full_title=None,
    provider=None,
    identity=None,
):
    verified_checksum = _asset_registry(config).mark_verified(
        cache_key,
        asset_path,
        media_type=media_type,
        tmdb_id=tmdb_id,
        asset_type=asset_type,
        source_path=source_path,
        season_number=season_number,
        checksum=checksum,
    )
    status = "missing_after_write"
    try:
        if asset_path.is_file() and not asset_path.is_symlink():
            actual_checksum = sha256_file(asset_path)
            status = (
                "filesystem_verified"
                if verified_checksum and actual_checksum == verified_checksum
                else "checksum_mismatch"
            )
    except OSError:
        status = "verification_failed"
    record = item_report_record({
            "library": config.get("_library_name") or "Unknown library",
            "title": full_title or str(cache_key),
            "media_type": media_type,
            "asset_type": asset_type,
            "season_number": season_number,
            "provider": str(provider or "unknown"),
            "source_path": str(source_path or ""),
            "destination": str(asset_path),
            "status": status,
            "plex_visibility": (
                "pending_normal_plex_discovery"
                if mode_check(config, "plex") and status == "filesystem_verified"
                else "not_applicable"
            ),
        }, identity, tmdb_id=tmdb_id, season_number=season_number)
    config.setdefault("_adoption_audit_records", []).append(record)
    if status != "filesystem_verified":
        report_asset_type = (
            f"season {season_number} {asset_type}"
            if season_number is not None
            else asset_type
        )
        _record_artwork_gap(
            config,
            f"post_write_{status}",
            "TV Show" if str(media_type).lower() in {"tv", "show"} else "Movie",
            full_title or str(cache_key),
            report_asset_type,
            (
                f"Post-write verification status={status}; "
                f"provider={provider or 'unknown'}; destination={asset_path}"
            ),
            identity,
        )
    return verified_checksum


def managed_source_matches(
    protection_status,
    cache_key,
    source_path,
    asset_path,
    asset_type,
    season_number=None,
    *,
    config=None,
    media_type=None,
):
    """Skip a verified source except when its bounded byte recheck is due."""
    if protection_status != "managed" or not source_path or not asset_path.exists():
        return False
    cached = load_cache().get(cache_key, {})
    if not _cached_entry_source_matches(
        cached,
        source_path,
        asset_type,
        season_number=season_number,
    ):
        return False
    if config is None:
        return True
    return not same_source_verification_due(
        cached,
        media_type,
        asset_type,
        config,
        season_number=season_number,
        source_path=source_path,
    )


async def _record_asset_observation(
    cache_key,
    tmdb_id,
    title,
    year,
    media_type,
    asset_type,
    candidate,
    *,
    asset_path=None,
    checksum=None,
    season_number=None,
    source_verified=False,
):
    """Record an artwork check, adding ownership only after exact verification."""
    source_path = candidate.get("file_path")
    vote = candidate.get("vote_average", 0)
    vote_count = candidate.get(
        "vote_count", candidate.get("provider_likes", 0)
    )
    language = candidate.get("iso_639_1")
    kwargs = {}
    flags = {"update_timestamp": False}
    if asset_type == "poster":
        flags["poster_checked"] = True
        flags["poster_source_verified"] = source_verified
        kwargs["poster_candidate_average"] = vote
        kwargs["poster_candidate_vote_count"] = vote_count
        kwargs["poster_candidate_provider"] = _candidate_provider(candidate)
        kwargs["poster_candidate_source_path"] = source_path
        kwargs["poster_candidate_observation"] = candidate.get("tmdb_observation")
        kwargs["poster_candidate_canonical"] = bool(
            candidate.get("tmdb_canonical")
        )
        if asset_path is not None and checksum:
            kwargs.update(
                poster_average=vote,
                poster_vote_count=vote_count,
                poster_language=language,
                poster_provider=_candidate_provider(candidate),
                poster_source_path=source_path,
                poster_path=str(asset_path.resolve()),
                poster_checksum=checksum,
            )
    elif asset_type == "background":
        flags["background_checked"] = True
        flags["background_source_verified"] = source_verified
        kwargs["background_candidate_average"] = vote
        kwargs["background_candidate_vote_count"] = vote_count
        kwargs["background_candidate_provider"] = _candidate_provider(candidate)
        kwargs["background_candidate_source_path"] = source_path
        kwargs["background_candidate_observation"] = candidate.get("tmdb_observation")
        kwargs["background_candidate_canonical"] = bool(
            candidate.get("tmdb_canonical")
        )
        if asset_path is not None and checksum:
            kwargs.update(
                bg_average=vote,
                background_vote_count=vote_count,
                background_language=language,
                background_provider=_candidate_provider(candidate),
                background_source_path=source_path,
                background_path=str(asset_path.resolve()),
                background_checksum=checksum,
            )
    elif asset_type == "season":
        flags["season_source_verified"] = source_verified
        kwargs.update(
            season_number=season_number,
            season_candidate_average=vote,
            season_candidate_vote_count=vote_count,
            season_candidate_provider=_candidate_provider(candidate),
            season_candidate_source_path=source_path,
            season_candidate_observation=candidate.get("tmdb_observation"),
            season_candidate_canonical=bool(candidate.get("tmdb_canonical")),
        )
        if asset_path is not None and checksum:
            kwargs.update(
                season_average=vote,
                season_vote_count=vote_count,
                season_language=language,
                season_provider=_candidate_provider(candidate),
                season_source_path=source_path,
                season_path=str(asset_path.resolve()),
                season_checksum=checksum,
            )
    await meta_cache_async(
        cache_key,
        tmdb_id,
        title,
        year,
        media_type,
        **flags,
        **kwargs,
    )


async def adopt_exact_tmdb_asset(
    config,
    meta,
    cache_key,
    asset_path,
    candidate,
    session,
    *,
    protection_status,
    media_type,
    log_media_type,
    full_title,
    tmdb_id,
    title,
    year,
    asset_type,
    season_number=None,
):
    """Adopt byte-identical TMDb artwork without rewriting the existing file."""
    adoptable = (
        str(config.get("assets", {}).get("update_policy", "managed")).lower()
        == "managed"
        and protection_status in {"no_ownership_record", "missing_checksum"}
        and asset_path.exists()
    )
    if not adoptable:
        if asset_type in {"poster", "background"}:
            await _record_asset_observation(
                cache_key,
                tmdb_id,
                title,
                year,
                media_type,
                asset_type,
                candidate,
            )
        return False

    if asset_path.is_symlink():
        log_builder_event(
            "builder_preserving_existing_asset",
            media_type=log_media_type,
            asset_type=asset_type,
            full_title=full_title,
            destination=asset_path,
            reason="symbolic link cannot be adopted",
        )
        if asset_type in {"poster", "background"}:
            await _record_asset_observation(
                cache_key,
                tmdb_id,
                title,
                year,
                media_type,
                asset_type,
                candidate,
            )
        return False

    cached = load_cache().get(cache_key, {})
    entry = cached if season_number is None else cached.get("seasons", {}).get(str(season_number), {})
    memo_key = f"{asset_type}_adoption_mismatch"
    signature = _quality_rejection_signature(config, candidate, asset_path, asset_type, entry, 0, tmdb_id)
    memo = entry.get(memo_key) or {}
    now = datetime.now(timezone.utc).timestamp()
    if (
        signature and signature == memo.get("signature") and memo.get("policy") == protection_status
        and isinstance(memo.get("checked"), (int, float)) and 0 <= now - memo["checked"] < _QUALITY_REJECTION_TTL
    ):
        tracker = tracker_for(config)
        if tracker:
            tracker.increment("artwork_adoption_comparisons_avoided")
        if asset_type in {"poster", "background"}:
            await _record_asset_observation(
                cache_key, tmdb_id, title, year, media_type, asset_type, candidate,
            )
        return False

    temp_path = _asset_temp_path_or_defer(config, meta)
    if temp_path is None:
        return None
    try:
        success, status, error = await download_poster(
            config,
            candidate.get("file_path"),
            temp_path,
            session=session,
            provider=_candidate_provider(candidate),
            asset_type=asset_type,
            expected_image=candidate,
        )
        if not success or not temp_path.exists():
            log_builder_event(
                "builder_preserving_existing_asset",
                media_type=log_media_type,
                asset_type=asset_type,
                full_title=full_title,
                destination=asset_path,
                reason=(
                    f"ownership could not be verified against {_provider_label(candidate)}"
                    f" ({format_fields(('Status', status), ('Error', error))})"
                ),
            )
            if asset_type in {"poster", "background"}:
                await _record_asset_observation(
                    cache_key,
                    tmdb_id,
                    title,
                    year,
                    media_type,
                    asset_type,
                    candidate,
                )
            return False

        try:
            existing_checksum, candidate_checksum = await asyncio.gather(
                asyncio.to_thread(sha256_file, asset_path),
                asyncio.to_thread(sha256_file, temp_path),
            )
        except OSError as error:
            log_builder_event(
                "builder_preserving_existing_asset",
                media_type=log_media_type,
                asset_type=asset_type,
                full_title=full_title,
                destination=asset_path,
                reason=f"ownership checksum could not be verified ({error})",
            )
            if asset_type in {"poster", "background"}:
                await _record_asset_observation(
                    cache_key,
                    tmdb_id,
                    title,
                    year,
                    media_type,
                    asset_type,
                    candidate,
                )
            return False

        if existing_checksum != candidate_checksum:
            if signature and signature == _quality_rejection_signature(
                config, candidate, asset_path, asset_type, entry, 0, tmdb_id
            ):
                await meta_cache_async(
                    cache_key, tmdb_id, title, year, media_type, update_timestamp=False,
                    season_number=season_number,
                    **{memo_key: {"signature": signature, "policy": protection_status, "checked": now}},
                )
            log_builder_event(
                "builder_preserving_existing_asset",
                media_type=log_media_type,
                asset_type=asset_type,
                full_title=full_title,
                destination=asset_path,
                reason="existing content differs from the selected provider source",
            )
            if asset_type in {"poster", "background"}:
                await _record_asset_observation(
                    cache_key,
                    tmdb_id,
                    title,
                    year,
                    media_type,
                    asset_type,
                    candidate,
                )
            return False

        _mark_asset_verified(
            config,
            cache_key,
            asset_path,
            media_type=media_type,
            tmdb_id=tmdb_id,
            asset_type=asset_type,
            source_path=candidate.get("file_path"),
            season_number=season_number,
            checksum=existing_checksum,
            full_title=full_title,
            provider=_provider_label(candidate),
            identity=meta,
        )
        await _record_asset_observation(
            cache_key,
            tmdb_id,
            title,
            year,
            media_type,
            asset_type,
            candidate,
            asset_path=asset_path,
            checksum=existing_checksum,
            season_number=season_number,
            source_verified=True,
        )
        log_builder_event(
            "builder_asset_ownership_adopted",
            media_type=log_media_type,
            asset_type=asset_type,
            full_title=full_title,
            destination=asset_path,
            source_path=candidate.get("file_path"),
        )
        return True
    finally:
        temp_path.unlink(missing_ok=True)


def _tag_value(metadata, field):
    return metadata.get(field, metadata.get(f"{field}.sync", []))


def _crew_names(crew, jobs):
    """Return ordered, case-insensitively deduplicated names for exact jobs."""
    names = []
    seen = set()
    for member in crew or []:
        if member.get("job") not in jobs:
            continue
        name = str(member.get("name") or "").strip()
        normalized = name.casefold()
        if not name or normalized in seen:
            continue
        seen.add(normalized)
        names.append(name)
    return names


def movie_plex_candidate(metadata):
    return {
        "root": {
            "fields": {
                "originalTitle": metadata.get("original_title"),
                "originallyAvailableAt": metadata.get("originally_available"),
                "contentRating": metadata.get("content_rating"),
                "studio": metadata.get("studio"),
                "tagline": metadata.get("tagline"),
                "summary": metadata.get("summary"),
            },
            "tags": {
                "country": _tag_value(metadata, "country"),
                "genre": _tag_value(metadata, "genre"),
                "director": _tag_value(metadata, "director"),
                "writer": _tag_value(metadata, "writer"),
                "producer": _tag_value(metadata, "producer"),
            },
        }
    }


def tv_plex_candidate(metadata, seasons, countries=None):
    return {
        "root": {
            "fields": {
                "originalTitle": metadata.get("original_title"),
                "originallyAvailableAt": metadata.get("originally_available"),
                "contentRating": metadata.get("content_rating"),
                "studio": metadata.get("studio"),
                "tagline": metadata.get("tagline"),
                "summary": metadata.get("summary"),
            },
            "tags": {
                "country": countries or [],
                "genre": _tag_value(metadata, "genre"),
            },
        },
        "seasons": seasons,
    }


def _tmdb_detail_options(config, sections, *, artwork, previous_sections=None):
    params = {
        "language": config.get("tmdb", {}).get("language", "en-US"),
        "region": config.get("tmdb", {}).get("region", "US"),
    }
    image_languages = artwork_language_codes(config)
    image_query = {
        "append_to_response": f"{sections},images" if sections else "images",
        "include_image_language": image_languages,
    }
    compatible = []
    if artwork:
        params.update(image_query)
    else:
        if sections:
            params["append_to_response"] = sections
        compatible.append(image_query)
    if previous_sections:
        if not artwork:
            compatible.append({"append_to_response": previous_sections})
        compatible.append({
            "append_to_response": f"{previous_sections},images",
            "include_image_language": image_languages,
        })
    return {"params": params, "cache_superset_params": tuple(compatible)}


async def tmdb_details_with_recovery(
    config,
    media_type,
    tmdb_id,
    *,
    imdb_id=None,
    tvdb_id=None,
    title=None,
    year=None,
    params=None,
    cache_superset_params=(),
    session=None,
    authoritative=False,
    refresh_reason=None,
    include_observation=False,
):
    """Fetch details and safely replace a stale Plex-supplied TMDb ID."""
    normalized_type = "tv" if str(media_type).lower() in {"tv", "show"} else "movie"

    async def fetch(candidate_id):
        return await tmdb_api_request(
            config,
            f"{normalized_type}/{candidate_id}",
            params=params,
            cache_superset_params=cache_superset_params,
            session=session,
            **({"include_observation": True} if include_observation else {}),
            **({"refresh_cache": True, "refresh_reason": refresh_reason} if refresh_reason else {}),
        )

    details = await fetch(tmdb_id)
    if authoritative or (not details and config.get("_lookup_outcomes", {}).get(f"{normalized_type}/{tmdb_id}") == "provider_unavailable"):
        return str(tmdb_id), details, None
    if details:
        split_mapping = resolve_split_series_mapping(
            config,
            tmdb_id=tmdb_id,
            tvdb_id=tvdb_id,
            imdb_id=imdb_id,
        )
        consensus_ok, _trusted, _reason = tmdb_external_id_consensus(
            normalized_type,
            details,
            imdb_id=imdb_id,
            tvdb_id=tvdb_id,
            allow_tvdb_mismatch=bool(split_mapping),
        )
        if consensus_ok:
            return str(tmdb_id), details, None

    replacement_id = await resolve_tmdb_id(
        config,
        normalized_type,
        imdb_id=imdb_id,
        tvdb_id=tvdb_id,
        title=title,
        year=year,
        session=session,
        excluded_ids={tmdb_id},
    )
    if not replacement_id:
        return str(tmdb_id), details, None
    replacement_details = await fetch(replacement_id)
    if not replacement_details:
        return str(tmdb_id), details, None
    replacement_mapping = resolve_split_series_mapping(
        config,
        tmdb_id=replacement_id,
        tvdb_id=tvdb_id,
        imdb_id=imdb_id,
    )
    replacement_ok, _trusted, _reason = tmdb_external_id_consensus(
        normalized_type,
        replacement_details,
        imdb_id=imdb_id,
        tvdb_id=tvdb_id,
        allow_tvdb_mismatch=bool(replacement_mapping),
    )
    if not replacement_ok:
        return str(tmdb_id), details, None
    return str(replacement_id), replacement_details, str(tmdb_id)

async def build_movie(
    config, consolidated_metadata, feature_flags=None, existing_yaml_data=None, session=None, ignored_fields=None,
    existing_assets=None, meta=None,
):
    lock = _media_asset_lock(config, meta, feature_flags)
    if lock is None:
        return await _build_movie(
            config,
            consolidated_metadata,
            feature_flags=feature_flags,
            existing_yaml_data=existing_yaml_data,
            session=session,
            ignored_fields=ignored_fields,
            existing_assets=existing_assets,
            meta=meta,
        )
    async with lock:
        return await _build_movie(
            config,
            consolidated_metadata,
            feature_flags=feature_flags,
            existing_yaml_data=existing_yaml_data,
            session=session,
            ignored_fields=ignored_fields,
            existing_assets=existing_assets,
            meta=meta,
        )


async def _build_movie(
    config, consolidated_metadata, feature_flags=None, existing_yaml_data=None, session=None, ignored_fields=None,
    existing_assets=None, meta=None, 
):
    feature_flags = feature_flags or {}
    run_metadata = feature_flags.get("metadata_basic", True)
    run_poster = feature_flags.get("poster", False)
    run_background = feature_flags.get("background", False)
    metadata_action = "skipped" if run_metadata else "not_due"
    poster_action = "skipped" if run_poster else "not_due"
    background_action = "skipped" if run_background else "not_due"
    result: dict[str, Any] = {
        "poster": {"size": 0},
        "background": {"size": 0},
        "artwork_providers": {},
        "artwork_ownership": {},
        "artwork_selection_stages": {},
    }
    metadata_provenance = []
        
    if not any((run_metadata, run_poster, run_background)):
        return {
            "percent": 100,
            "incomplete_percent": 0,
            "is_complete": True,
            "metadata_action": metadata_action,
            "poster_action": poster_action,
            "background_action": background_action,
            **result,
        }
    if ignored_fields is None:
        ignored_fields = set()
    if existing_assets is None:
        existing_assets = set()
    title = meta.get("title", "Unknown") if meta else None
    year = meta.get("year", "Unknown") if meta else None
    full_title = metadata_key_for_meta(meta)
    _remember_item_report_identity(config, "Movie", full_title, meta)
    cache_key = cache_key_for_meta(meta)
    movie_path = meta.get("movie_path") if meta else None
    tmdb_id = meta.get("tmdb_id") if meta else None
    plex_tmdb_id = (
        meta.get("plex_provider_tmdb_id")
        if meta is not None and "plex_provider_tmdb_id" in meta
        else (meta.get("plex_tmdb_id") if meta is not None else None)
    )
    imdb_id = meta.get("imdb_id") if meta else None
    identity_source = _identity_source_hint(meta, tmdb_id, imdb_id)
    tmdb_id = await resolve_tmdb_id(
        config,
        "movie",
        tmdb_id=tmdb_id,
        imdb_id=imdb_id,
        title=title,
        year=year,
        session=session,
    )
    if meta is not None and tmdb_id:
        meta["tmdb_id"] = tmdb_id
        if not meta.get("identity_source"):
            meta["identity_source"] = identity_source
    if not tmdb_id:
        log_builder_event(
            "builder_no_tmdb_id", media_type="Movie", full_title=full_title
        )
        _record_artwork_gap(
            config, "tmdb_missing", "Movie", full_title,
            detail="No TMDb identity could be resolved",
        )
        return {
            "percent": 0,
            "incomplete_percent": 100,
            "is_complete": False,
            "metadata_action": "failed" if run_metadata else metadata_action,
            "metadata_failure_reason": "TMDb identity unresolved",
            "poster_action": "failed" if run_poster else poster_action,
            "background_action": "failed" if run_background else background_action,
            **result,
        }
    mapping_id = None

    if tmdb_id:
        mapping_id = int(tmdb_id)
    if not mapping_id and imdb_id:
        mapping_id = imdb_id
    if run_metadata and not mapping_id:
        result["metadata_failure_reason"] = "No TMDb or IMDb match ID"
        log_builder_event("builder_missing_tmdb_and_imdb_id", media_type="Movie", full_title=full_title)
        metadata_action = "failed"
        return {
            "percent": 0,
            "incomplete_percent": 100,
            "is_complete": False,
            "metadata_action": metadata_action,
            "poster_action": poster_action,
            "background_action": background_action,
            **result,
        }

    artwork_state = load_cache().get(cache_key, {}) if run_poster or run_background else {}
    artwork_confirmation = any(
        enabled and get_image_upgrade_days(config, meta.get("library_type")) > 0
        and canonical_confirmation_due(artwork_state, kind, datetime.now(timezone.utc))
        for kind, enabled in (("poster", run_poster), ("background", run_background))
    )
    tmdb_id, details, recovered_from_tmdb_id = await tmdb_details_with_recovery(
        config,
        "movie",
        tmdb_id,
        imdb_id=imdb_id,
        title=title,
        year=year,
        **_tmdb_detail_options(
            config, "credits,release_dates,external_ids", artwork=run_poster or run_background
        ),
        session=session,
        authoritative=bool(meta and meta.get("manual_identity_override")),
        refresh_reason="artwork" if artwork_confirmation else None,
        include_observation=run_poster or run_background,
    )
    if not details:
        log_builder_event("builder_invalid_tmdb_id", media_type="Movie", full_title=full_title)
        _record_artwork_gap(
            config, config.get("_lookup_outcomes", {}).get(f"movie/{tmdb_id}", "tmdb_failure"), "Movie", full_title,
            detail="TMDb details were unavailable",
        )
        metadata_action = "failed"
        return {
            "percent": 0,
            "incomplete_percent": 100,
            "is_complete": False,
            "metadata_action": "failed" if run_metadata else metadata_action,
            "metadata_failure_reason": "TMDb details unavailable",
            "poster_action": "failed" if run_poster else poster_action,
            "background_action": "failed" if run_background else background_action,
            **result,
        }
    if recovered_from_tmdb_id:
        recovery_source_id = (
            meta.get("plex_tmdb_id") or recovered_from_tmdb_id
            if meta is not None
            else recovered_from_tmdb_id
        )
        if meta is not None:
            meta["plex_tmdb_id"] = str(recovery_source_id)
            meta["tmdb_id"] = tmdb_id
            meta["identity_source"] = "stale_identity_recovery"
        mapping_id = int(tmdb_id)
        log_builder_event(
            "builder_tmdb_id_recovered",
            media_type="Movie",
            full_title=full_title,
            old_id=recovered_from_tmdb_id,
            new_id=tmdb_id,
        )
    if meta and meta.get("manual_identity_override"):
        consensus_ok, consensus_trusted = True, True
        consensus_reason = "explicit manual override"
        identity_ok, identity_reason = True, consensus_reason
    else:
        consensus_ok, consensus_trusted, consensus_reason = tmdb_external_id_consensus(
            "movie", details, imdb_id=imdb_id
        )
        if not consensus_ok:
            identity_ok, identity_reason = False, consensus_reason
        else:
            identity_ok, identity_reason = tmdb_identity_consistent(
                "movie", title, year, details,
                trusted_external_id=consensus_trusted,
            )
    if not identity_ok:
        log_builder_event(
            "builder_tmdb_identity_mismatch",
            media_type="Movie",
            full_title=full_title,
            reason=identity_reason,
        )
        _record_artwork_gap(
            config, "identity_rejected", "Movie", full_title,
            detail=identity_reason,
        )
        return {
            "percent": 0,
            "incomplete_percent": 100,
            "is_complete": False,
            "metadata_action": "failed" if run_metadata else metadata_action,
            "metadata_failure_reason": identity_reason,
            "poster_action": "failed" if run_poster else poster_action,
            "background_action": "failed" if run_background else background_action,
            **result,
        }
    config.setdefault("_native_observations", []).append((
        {k: meta.get(k) for k in ("library_name","server_id","library_uuid","ratingKey","title","tmdb_id")},
        "metadata", "identity_verified", True, {},
    ))
    if identity_reason.startswith("trusted external ID"):
        log_builder_event(
            "builder_tmdb_identity_alias",
            media_type="Movie",
            full_title=full_title,
            reason=identity_reason,
        )
    elif identity_reason != "matched":
        log_builder_event(
            "builder_tmdb_identity_warning",
            media_type="Movie",
            full_title=full_title,
            reason=identity_reason,
        )
    await _save_high_confidence_identity(
        meta,
        tmdb_id,
        trusted=bool(
            consensus_trusted
            or (plex_tmdb_id and str(plex_tmdb_id) == str(tmdb_id))
        ),
        dry_run=feature_flags.get("dry_run", False),
        source=_identity_binding_source(
            meta,
            tmdb_id,
            recovered=bool(recovered_from_tmdb_id),
            consensus_reason=consensus_reason,
        ),
        match_reason=f"{consensus_reason}; {identity_reason}",
    )
    if recovered_from_tmdb_id and not feature_flags.get("dry_run", False):
        await meta_cache_async(
            cache_key,
            tmdb_id,
            title,
            year,
            "movie",
            update_timestamp=False,
            tmdb_recovery_source_id=recovery_source_id,
            tmdb_recovery_identity_fingerprint=plex_identity_fingerprint(meta),
        )

    release_dates = get_meta_field(details, "results", [], path=["release_dates"])
    content_rating = regional_movie_certification(
        release_dates,
        config.get("tmdb", {}).get("region", "US"),
    )

    genres = [g.get("name", "") for g in get_meta_field(details, "genres", [])]
    studio = ", ".join([c.get("name", "") for c in get_meta_field(details, "production_companies", []) if c.get("name")]) or ""
    release_date = get_meta_field(details, "release_date", "")

    production_countries = get_meta_field(details, "production_countries", [])
    country_codes = [c.get("iso_3166_1", "") for c in production_countries if c.get("iso_3166_1")]
    countries = [get_plex_country(code) for code in country_codes]

    originally_available = release_date or ""
    director_jobs = {"Director", "Co-Director"}
    writer_jobs = {"Writer", "Screenplay", "Story", "Creator", "Co-Writer", "Author", "Adaptation"}
    producer_jobs = {"Producer", "Executive Producer", "Associate Producer", "Co-Producer", "Line Producer", "Co-Executive Producer"}
    
    credits = get_meta_field(details, "credits", {})
    crew = get_meta_field(credits, "crew", [])
    directors = _crew_names(crew, director_jobs)
    writers = _crew_names(crew, writer_jobs)
    producers = _crew_names(crew, producer_jobs)

    tag_policy = config.get("kometa", {}).get("tag_policy", "append")
    country_key = kometa_tag_key("country", tag_policy)
    genre_key = kometa_tag_key("genre", tag_policy)
    director_key = kometa_tag_key("director", tag_policy)
    writer_key = kometa_tag_key("writer", tag_policy)
    producer_key = kometa_tag_key("producer", tag_policy)

    basic_fields = [
        "sort_title", "original_title", "originally_available", "content_rating",
        "studio", "tagline", "summary", country_key, genre_key,
    ]
    enhanced_fields = [director_key, writer_key, producer_key]
    fields_to_write = basic_fields + (enhanced_fields if feature_flags.get("metadata_enhanced", True) else [])

    new_metadata = {}
    for k in fields_to_write:
        if k == "sort_title":
            new_metadata[k] = title or ""
        elif k == "original_title":
            new_metadata[k] = get_meta_field(details, "original_title", title) or ""
        elif k == "originally_available":
            new_metadata[k] = originally_available or ""
        elif k == "content_rating":
            new_metadata[k] = content_rating or ""
        elif k == "studio":
            new_metadata[k] = studio or ""
        elif k == "tagline":
            new_metadata[k] = get_meta_field(details, "tagline", "") or ""
        elif k == "summary":
            new_metadata[k] = get_meta_field(details, "overview", "") or ""
        elif k == country_key:
            new_metadata[k] = countries if countries else []
        elif k == genre_key:
            new_metadata[k] = genres if genres else []
        elif k == director_key:
            new_metadata[k] = directors if directors else []
        elif k == writer_key:
            new_metadata[k] = writers if writers else []
        elif k == producer_key:
            new_metadata[k] = producers if producers else []
    plex_candidate = movie_plex_candidate(new_metadata)

    expected_fields = fields_to_write
    filtered_fields = [f for f in expected_fields if f not in ignored_fields]
    if not filtered_fields:
        percent_filled = 100
        filled = 0
    else:
        filled = sum(
            bool(new_metadata.get(f)) and new_metadata.get(f) != [] and new_metadata.get(f) != ""
            for f in filtered_fields
        )
        percent_filled = round((filled / len(filtered_fields)) * 100)
    percent = percent_filled
    is_complete = (percent >= 90)

    if run_metadata and not _metadata_sections_ready(config, "movie", tmdb_id, meta, full_title):
        run_metadata = False
        metadata_action = "deferred"
    metadata_changed = False
    changes = []
    if run_metadata:
        existing_metadata = (existing_yaml_data or {}).get("metadata", {}).get(
            full_title, {}
        )
        if tracker := tracker_for(config):
            missing_fields = [field for field in filtered_fields if not new_metadata.get(field)]
            preserved = sum(bool(existing_metadata.get(field)) for field in missing_fields)
            tracker.increment("tmdb_movie_provider_missing_fields", len(missing_fields))
            tracker.increment("tmdb_movie_existing_fields_preserved", preserved)
        generated_entry = {
            "match": match_for_meta(meta, mapping_id),
            **new_metadata,
        }
        merged_entry, diagnostics = merge_generated_metadata(
            existing_metadata, generated_entry, "movie"
        )
        if mode_check(config, "kometa"):
            record_generated_definition(config, meta.get("library_type"), full_title, generated_entry)
            record_kometa_metadata_audit(
                config,
                library=config.get("_library_name") or "Unknown library",
                media_type="Movie",
                title=full_title,
                existing=existing_metadata,
                generated=generated_entry,
                diagnostics=diagnostics,
                identity=meta,
            )
            metadata_provenance = kometa_provenance_records(
                meta,
                existing=existing_metadata,
                generated=generated_entry,
                merged=merged_entry,
            )
        changes = recursive_season_diff(existing_metadata, merged_entry)
        if existing_metadata and mode_check(config, "kometa"):
            result["kometa_coverage_delta"] = (
                kometa_coverage_delta(existing_metadata, merged_entry)
                if changes else {"new_episodes": 0, "lost_fields": 0}
            )
        if changes:
            consolidated_metadata["metadata"][full_title] = merged_entry
            metadata_changed = True
            if existing_metadata:
                if mode_check(config, "kometa"):
                    log_builder_event(
                        "build_metadata_changed", media_type="Movie", full_title=full_title,
                        percent=percent, tmdb_id=tmdb_id, changes=changes
                    )
                metadata_action = "upgraded"
            else:
                if mode_check(config, "kometa"):
                    log_builder_event(
                        "builder_no_existing_metadata", media_type="Movie",
                        full_title=full_title, tmdb_id=tmdb_id
                    )
                metadata_action = "downloaded"
        else:
            if mode_check(config, "kometa"):
                log_builder_event(
                    "builder_no_metadata_changes", media_type="Movie", full_title=full_title,
                    percent=percent, incomplete_percent=100 - percent
                )
            metadata_action = "skipped"
        if mode_check(config, "plex"):
            log_builder_event(
                "builder_plex_candidate_ready", media_type="Movie",
                full_title=full_title, percent=percent,
                incomplete_percent=100 - percent,
            )
        log_builder_event(
            "builder_metadata_diagnostics",
            media_type="Movie",
            full_title=full_title,
            diagnostics=diagnostics,
        )

        if feature_flags.get("dry_run", False):
            log_builder_event("builder_dry_run_metadata", media_type="Movie", full_title=full_title)

        if not feature_flags.get("dry_run", False):
            if metadata_changed:
                await meta_cache_async(
                    cache_key, tmdb_id, title, year, "movie",
                )
                log_builder_event("builder_metadata_cached", media_type="Movie", full_title=full_title, cache_key=cache_key)
            else:
                await meta_cache_async(
                    cache_key, tmdb_id, title, year, "movie",
                    update_timestamp=False
                )

    async def process_poster():
        poster_size = 0
        nonlocal poster_action
        if not feature_flags or not feature_flags.get("poster", True):
            result["poster"]["size"] = poster_size
            poster_action = "not_due"
            return
        images = get_meta_field(details, "posters", [], path=["images"])
        provider_attempts: list[dict[str, Any]] = []
        best = await _select_artwork_with_fallback(
            config, meta, images, asset_type="poster", media_type="movie",
            tmdb_id=tmdb_id, session=session,
            canonical_path=details.get("poster_path"),
            canonical_observation=details.get("_metafusion_observation"),
            attempts_out=provider_attempts,
        )
        result.setdefault("artwork_provider_attempts", {})["poster"] = provider_attempts
        candidate_pool = list((best or {}).get("candidate_pool") or [])
        if not best:
            log_builder_event("builder_no_suitable_asset", media_type="Movie", asset_type="poster", full_title=full_title, extra="")
            existing_path = get_asset_path(config, meta, asset_type="poster")
            preserved = bool(existing_path and existing_path.exists())
            unavailable = any(a.get("status") == "provider_unavailable" for a in provider_attempts)
            _record_artwork_gap(
                config,
                "artwork_preserved" if preserved else "artwork_missing",
                "Movie",
                full_title,
                "poster",
                "No provider supplied a replacement; existing artwork was preserved"
                if preserved
                else "TMDb, Fanart.tv, Plex, and best-available fallback had no candidate",
                attempts=provider_attempts, destination=existing_path,
            )
            if not unavailable and not feature_flags.get("dry_run", False):
                await meta_cache_async(
                    cache_key, tmdb_id, title, year, "movie",
                    update_timestamp=False, poster_checked=True,
                )
            poster_size = existing_path.stat().st_size if preserved else 0
            if preserved:
                existing_assets.add(str(existing_path.resolve()))
            result["poster"]["size"] = poster_size
            poster_action = "deferred" if unavailable else ("preserved" if preserved else "missing")
            return
        result["artwork_providers"]["poster"] = _candidate_provider(best)
        result["artwork_selection_stages"]["poster"] = best.get("selection_stage")

        await _audit_asset_candidate(
            config, meta, cache_key, best, media_type="Movie",
            full_title=full_title, asset_type="poster",
            candidate_pool=candidate_pool,
        )

        if feature_flags.get("dry_run", False):
            log_builder_event(
                "builder_dry_run_asset_selected", media_type="Movie",
                asset_type="poster", full_title=full_title,
                source_path=best.get("file_path"), provider=_provider_label(best),
            )
            result["poster"]["size"] = poster_size
            poster_action = "skipped"
            return

        if not movie_path:
            log_builder_event("builder_no_asset_path", media_type="Movie", full_title=full_title, asset_type="poster", extra="")
            _record_artwork_gap(
                config, "path_invalid", "Movie", full_title, "poster",
                "Movie output directory was not resolved",
            )
            result["poster"]["size"] = poster_size
            poster_action = "failed"
            return

        asset_path = get_asset_path(config, meta, asset_type="poster")
        if asset_path is None:
            log_builder_event("builder_no_asset_path", media_type="Movie", full_title=full_title, asset_type="poster", extra="")
            _record_artwork_gap(
                config, "path_invalid", "Movie", full_title, "poster",
                "Poster destination is unavailable or not writable",
            )
            result["poster"]["size"] = poster_size
            poster_action = "failed"
            return

        source_path = best.get("file_path")
        shared_checksum = _managed_shared_asset_checksum(
            config, cache_key, tmdb_id, source_path, asset_path, "poster"
        )
        if shared_checksum:
            await meta_cache_async(
                cache_key, tmdb_id, title, year, "movie",
                update_timestamp=False, poster_checked=True,
                poster_average=best.get("vote_average", 0),
                poster_vote_count=best.get("vote_count", best.get("provider_likes", 0)),
                poster_language=best.get("iso_639_1"),
                poster_provider=_candidate_provider(best),
                poster_source_path=source_path,
                poster_path=str(asset_path.resolve()),
                poster_checksum=shared_checksum,
            )
        allowed, protection_status = await protected_asset_destination_async(
            config, cache_key, asset_path, "poster",
            media_type="Movie", full_title=full_title,
            tmdb_id=tmdb_id,
            source_path=source_path,
            shared_managed=bool(shared_checksum),
            automatic_relaxed=bool(best.get("automatic_relaxed")),
        )
        result["artwork_ownership"]["poster"] = protection_status
        if not allowed:
            adopted = await adopt_exact_tmdb_asset(
                config, meta, cache_key, asset_path, best, session,
                protection_status=protection_status,
                media_type="movie", log_media_type="Movie",
                full_title=full_title, tmdb_id=tmdb_id,
                title=title, year=year, asset_type="poster",
            )
            poster_size = asset_path.stat().st_size if asset_path.exists() else 0
            if asset_path.exists():
                existing_assets.add(str(asset_path.resolve()))
            if protection_status == "shared":
                log_builder_event(
                    "builder_reusing_shared_asset",
                    media_type="Movie",
                    asset_type="poster",
                    full_title=full_title,
                    destination=asset_path,
                )
            result["poster"]["size"] = poster_size
            poster_action = (
                "deferred"
                if adopted is None
                else ("adopted" if adopted else "skipped")
            )
            return

        if managed_source_matches(
            protection_status,
            cache_key, best.get("file_path"), asset_path, "poster",
            config=config, media_type="movie",
        ):
            poster_size = asset_path.stat().st_size
            existing_assets.add(str(asset_path.resolve()))
            await meta_cache_async(
                cache_key, tmdb_id, title, year, "movie",
                update_timestamp=False, poster_checked=True,
                poster_average=best.get("vote_average", 0),
                poster_vote_count=best.get("vote_count", best.get("provider_likes", 0)),
                poster_language=best.get("iso_639_1"),
                poster_provider=_candidate_provider(best),
                poster_source_path=best.get("file_path"),
            )
            result["poster"]["size"] = poster_size
            poster_action = "skipped"
            return

        temp_path = _asset_temp_path_or_defer(config, meta)
        if temp_path is None:
            result["poster"]["size"] = (
                asset_path.stat().st_size if asset_path.exists() else 0
            )
            poster_action = "deferred"
            return
        try:
            best, success, status, error, comparison = await _download_and_compare(
                config,
                meta,
                best,
                temp_path,
                asset_path,
                images,
                cache_key=cache_key,
                protection_status=protection_status,
                asset_type="poster",
                media_type="movie",
                tmdb_id=tmdb_id,
                session=session,
                canonical_path=details.get("poster_path"),
                canonical_observation=details.get("_metafusion_observation"),
            )
            result["artwork_providers"]["poster"] = _candidate_provider(best)
            result["artwork_selection_stages"]["poster"] = best.get(
                "selection_stage"
            )
            if not success:
                log_builder_event(
                    "builder_asset_download_failed", media_type="Movie", asset_type="poster",
                    full_title=full_title, status=status, error=error,
                    provider=_provider_label(best),
                )
                _record_artwork_gap(
                    config, "provider_failure", "Movie", full_title, "poster",
                    f"Artwork provider chain failed: {error}",
                )
                poster_action = "failed"
            if comparison is not None:
                should_upgrade, status_code, context = comparison
                stale_days = get_image_upgrade_days(config, "movie")
                await _record_asset_observation(
                    cache_key, tmdb_id, title, year, "movie", "poster", best,
                    source_verified=not any((context or {}).get(key) for key in ("cached_quality_rejection", "source_not_fetched")),
                )
                if should_upgrade:
                    asset_path.parent.mkdir(parents=True, exist_ok=True)
                    atomic_replace_file(temp_path, asset_path)
                    if temp_path.exists():
                        temp_path.unlink(missing_ok=True)
                    poster_size = asset_path.stat().st_size if asset_path.exists() else 0
                    asset_checksum = await asyncio.to_thread(sha256_file, asset_path)
                    _mark_asset_verified(
                        config, cache_key, asset_path,
                        media_type="movie", tmdb_id=tmdb_id,
                        asset_type="poster", source_path=best.get("file_path"),
                        checksum=asset_checksum, full_title=full_title,
                        provider=_provider_label(best),
                        identity=meta,
                    )
                    await meta_cache_async(
                        cache_key, tmdb_id, title, year, "movie",
                        poster_average=best.get("vote_average", 0),
                        poster_vote_count=best.get("vote_count", best.get("provider_likes", 0)),
                        poster_language=best.get("iso_639_1"),
                        poster_provider=_candidate_provider(best),
                        poster_source_path=best.get("file_path"),
                        poster_path=str(asset_path.resolve()),
                        poster_checksum=asset_checksum,
                        poster_upgraded=True,
                        update_timestamp=False,
                    )
                    if status_code == "FORCE_UPGRADE_STALE":
                        log_builder_event(
                            "builder_force_upgrade_stale", media_type="Movie", full_title=full_title, filesize=poster_size,
                            last_upgraded=context.get("last_upgraded"), stale_days=stale_days)
                        poster_action = "upgraded"
                    elif status_code == "NO_EXISTING_ASSET":
                        log_builder_event(
                            "builder_downloading_asset", media_type="Movie", asset_type="poster",
                            full_title=full_title, filesize=poster_size,
                            provider=_provider_label(best),
                        )
                        poster_action = "downloaded"
                    else:
                        log_builder_event(
                            "builder_asset_upgraded", media_type="Movie", asset_type="Poster",
                            full_title=full_title, status_code=status_code, context=context,
                            filesize=poster_size, provider=_provider_label(best),
                        )
                        poster_action = "upgraded"
                    existing_assets.add(str(asset_path.resolve()))
                else:
                    poster_size = asset_path.stat().st_size if asset_path.exists() else 0
                    log_asset_status(
                        status_code, media_type="Movie", asset_type="poster", full_title=full_title,
                        filesize=poster_size, error=context.get("error") if context else None, extra="", season_number=None,
                        context=context,
                    )
                    poster_action = "skipped"
                    if asset_path.exists():
                        existing_assets.add(str(asset_path.resolve()))
        finally:
            if temp_path.exists():
                temp_path.unlink(missing_ok=True)
        result["poster"]["size"] = poster_size

    async def process_background():
        background_size = 0
        nonlocal background_action
        if not feature_flags or not feature_flags.get("background", True):
            result["background"]["size"] = background_size
            background_action = "not_due"
            return
        images = get_meta_field(details, "backdrops", [], path=["images"])
        provider_attempts: list[dict[str, Any]] = []
        best = await _select_artwork_with_fallback(
            config, meta, images, asset_type="background", media_type="movie",
            tmdb_id=tmdb_id, session=session,
            canonical_path=details.get("backdrop_path"),
            canonical_observation=details.get("_metafusion_observation"),
            attempts_out=provider_attempts,
        )
        result.setdefault("artwork_provider_attempts", {})["background"] = provider_attempts
        candidate_pool = list((best or {}).get("candidate_pool") or [])
        if not best:
            log_builder_event("builder_no_suitable_asset", media_type="Movie", asset_type="background", full_title=full_title, extra="")
            existing_path = get_asset_path(config, meta, asset_type="background")
            preserved = bool(existing_path and existing_path.exists())
            unavailable = any(a.get("status") == "provider_unavailable" for a in provider_attempts)
            _record_artwork_gap(
                config,
                "artwork_preserved" if preserved else "artwork_missing",
                "Movie",
                full_title,
                "background",
                "No provider supplied a replacement; existing artwork was preserved"
                if preserved
                else "TMDb, Fanart.tv, Plex, and best-available fallback had no candidate",
                attempts=provider_attempts, destination=existing_path,
            )
            if not unavailable and not feature_flags.get("dry_run", False):
                await meta_cache_async(
                    cache_key, tmdb_id, title, year, "movie",
                    update_timestamp=False, background_checked=True,
                )
            background_size = existing_path.stat().st_size if preserved else 0
            if preserved:
                existing_assets.add(str(existing_path.resolve()))
            result["background"]["size"] = background_size
            background_action = "deferred" if unavailable else ("preserved" if preserved else "missing")
            return
        result["artwork_providers"]["background"] = _candidate_provider(best)
        result["artwork_selection_stages"]["background"] = best.get("selection_stage")

        await _audit_asset_candidate(
            config, meta, cache_key, best, media_type="Movie",
            full_title=full_title, asset_type="background",
            candidate_pool=candidate_pool,
        )

        if feature_flags.get("dry_run", False):
            log_builder_event(
                "builder_dry_run_asset_selected", media_type="Movie",
                asset_type="background", full_title=full_title,
                source_path=best.get("file_path"), provider=_provider_label(best),
            )
            result["background"]["size"] = background_size
            background_action = "skipped"
            return

        if not movie_path:
            log_builder_event("builder_no_asset_path", media_type="Movie", full_title=full_title, asset_type="background", extra="")
            _record_artwork_gap(
                config, "path_invalid", "Movie", full_title, "background",
                "Movie output directory was not resolved",
            )
            result["background"]["size"] = background_size
            background_action = "failed"
            return

        asset_path = get_asset_path(config, meta, asset_type="background")
        if asset_path is None:
            log_builder_event("builder_no_asset_path", media_type="Movie", full_title=full_title, asset_type="background", extra="")
            _record_artwork_gap(
                config, "path_invalid", "Movie", full_title, "background",
                "Background destination is unavailable or not writable",
            )
            result["background"]["size"] = background_size
            background_action = "failed"
            return

        source_path = best.get("file_path")
        shared_checksum = _managed_shared_asset_checksum(
            config, cache_key, tmdb_id, source_path, asset_path, "background"
        )
        if shared_checksum:
            await meta_cache_async(
                cache_key, tmdb_id, title, year, "movie",
                update_timestamp=False, background_checked=True,
                bg_average=best.get("vote_average", 0),
                background_vote_count=best.get("vote_count", best.get("provider_likes", 0)),
                background_language=best.get("iso_639_1"),
                background_provider=_candidate_provider(best),
                background_source_path=source_path,
                background_path=str(asset_path.resolve()),
                background_checksum=shared_checksum,
            )
        allowed, protection_status = await protected_asset_destination_async(
            config, cache_key, asset_path, "background",
            media_type="Movie", full_title=full_title,
            tmdb_id=tmdb_id,
            source_path=source_path,
            shared_managed=bool(shared_checksum),
            automatic_relaxed=bool(best.get("automatic_relaxed")),
        )
        result["artwork_ownership"]["background"] = protection_status
        if not allowed:
            adopted = await adopt_exact_tmdb_asset(
                config, meta, cache_key, asset_path, best, session,
                protection_status=protection_status,
                media_type="movie", log_media_type="Movie",
                full_title=full_title, tmdb_id=tmdb_id,
                title=title, year=year, asset_type="background",
            )
            background_size = asset_path.stat().st_size if asset_path.exists() else 0
            if asset_path.exists():
                existing_assets.add(str(asset_path.resolve()))
            if protection_status == "shared":
                log_builder_event(
                    "builder_reusing_shared_asset",
                    media_type="Movie",
                    asset_type="background",
                    full_title=full_title,
                    destination=asset_path,
                )
            result["background"]["size"] = background_size
            background_action = (
                "deferred"
                if adopted is None
                else ("adopted" if adopted else "skipped")
            )
            return

        if managed_source_matches(
            protection_status,
            cache_key, best.get("file_path"), asset_path, "background",
            config=config, media_type="movie",
        ):
            background_size = asset_path.stat().st_size
            existing_assets.add(str(asset_path.resolve()))
            await meta_cache_async(
                cache_key, tmdb_id, title, year, "movie",
                update_timestamp=False, background_checked=True,
                bg_average=best.get("vote_average", 0),
                background_vote_count=best.get("vote_count", best.get("provider_likes", 0)),
                background_language=best.get("iso_639_1"),
                background_provider=_candidate_provider(best),
                background_source_path=best.get("file_path"),
            )
            result["background"]["size"] = background_size
            background_action = "skipped"
            return

        temp_path = _asset_temp_path_or_defer(config, meta)
        if temp_path is None:
            result["background"]["size"] = (
                asset_path.stat().st_size if asset_path.exists() else 0
            )
            background_action = "deferred"
            return
        try:
            best, success, status, error, comparison = await _download_and_compare(
                config,
                meta,
                best,
                temp_path,
                asset_path,
                images,
                cache_key=cache_key,
                protection_status=protection_status,
                asset_type="background",
                media_type="movie",
                tmdb_id=tmdb_id,
                session=session,
                canonical_path=details.get("backdrop_path"),
                canonical_observation=details.get("_metafusion_observation"),
            )
            result["artwork_providers"]["background"] = _candidate_provider(best)
            result["artwork_selection_stages"]["background"] = best.get(
                "selection_stage"
            )
            if not success:
                log_builder_event(
                    "builder_asset_download_failed", media_type="Movie", asset_type="background",
                    full_title=full_title, status=status, error=error,
                    provider=_provider_label(best),
                )
                _record_artwork_gap(
                    config, "provider_failure", "Movie", full_title, "background",
                    f"Artwork provider chain failed: {error}",
                )
                background_action = "failed"
            if comparison is not None:
                should_upgrade, status_code, context = comparison
                stale_days = get_image_upgrade_days(config, "movie")
                await _record_asset_observation(
                    cache_key, tmdb_id, title, year, "movie", "background", best,
                    source_verified=not any((context or {}).get(key) for key in ("cached_quality_rejection", "source_not_fetched")),
                )
                if should_upgrade:
                    asset_path.parent.mkdir(parents=True, exist_ok=True)
                    atomic_replace_file(temp_path, asset_path)
                    if temp_path.exists():
                        temp_path.unlink(missing_ok=True)
                    background_size = asset_path.stat().st_size if asset_path.exists() else 0
                    asset_checksum = await asyncio.to_thread(sha256_file, asset_path)
                    _mark_asset_verified(
                        config, cache_key, asset_path,
                        media_type="movie", tmdb_id=tmdb_id,
                        asset_type="background", source_path=best.get("file_path"),
                        checksum=asset_checksum, full_title=full_title,
                        provider=_provider_label(best),
                        identity=meta,
                    )
                    await meta_cache_async(
                        cache_key, tmdb_id, title, year, "movie",
                        bg_average=best.get("vote_average", 0),
                        background_vote_count=best.get("vote_count", best.get("provider_likes", 0)),
                        background_language=best.get("iso_639_1"),
                        background_provider=_candidate_provider(best),
                        background_source_path=best.get("file_path"),
                        background_path=str(asset_path.resolve()),
                        background_checksum=asset_checksum,
                        background_upgraded=True,
                        update_timestamp=False,
                    )
                    if status_code == "FORCE_UPGRADE_STALE":
                        log_builder_event(
                            "builder_force_upgrade_stale", media_type="Movie", full_title=full_title, filesize=background_size,
                            last_upgraded=context.get("last_upgraded"), stale_days=stale_days)
                        background_action = "upgraded"
                    elif status_code == "NO_EXISTING_ASSET":
                        log_builder_event(
                            "builder_downloading_asset", media_type="Movie", asset_type="background",
                            full_title=full_title, filesize=background_size,
                            provider=_provider_label(best),
                        )
                        background_action = "downloaded"
                    else:
                        log_builder_event(
                        "builder_asset_upgraded", media_type="Movie", asset_type="Background",
                        full_title=full_title, status_code=status_code, context=context,
                        filesize=background_size, provider=_provider_label(best),
                        )
                        background_action = "upgraded"
                    existing_assets.add(str(asset_path.resolve()))
                else:
                    background_size = asset_path.stat().st_size if asset_path.exists() else 0
                    log_asset_status(
                        status_code, media_type="Movie", asset_type="background", full_title=full_title,
                        filesize=background_size, error=context.get("error") if context else None, extra="", season_number=None,
                        context=context,
                    )
                    background_action = "skipped"
                    if asset_path.exists():
                        existing_assets.add(str(asset_path.resolve()))
        finally:
            if temp_path.exists():
                temp_path.unlink(missing_ok=True)
        result["background"]["size"] = background_size

    await bounded_callables(
        [process_poster, process_background],
        config=config,
    )

    return {
        "percent": percent,
        "incomplete_percent": 100 - percent,
        "is_complete": is_complete,
        "metadata_action": metadata_action,
        "metadata_changes": changes,
        "poster_action": poster_action,
        "background_action": background_action,
        "plex_candidate": plex_candidate if run_metadata else None,
        "_metadata_provenance": metadata_provenance,
        **result
    }

async def build_tv(
    config, consolidated_metadata, feature_flags=None, existing_yaml_data=None,
    session=None, ignored_fields=None, existing_assets=None, meta=None,
):
    lock = _media_asset_lock(config, meta, feature_flags)
    if lock is None:
        return await _build_tv(
            config,
            consolidated_metadata,
            feature_flags=feature_flags,
            existing_yaml_data=existing_yaml_data,
            session=session,
            ignored_fields=ignored_fields,
            existing_assets=existing_assets,
            meta=meta,
        )
    async with lock:
        return await _build_tv(
            config,
            consolidated_metadata,
            feature_flags=feature_flags,
            existing_yaml_data=existing_yaml_data,
            session=session,
            ignored_fields=ignored_fields,
            existing_assets=existing_assets,
            meta=meta,
        )


async def _retry_tv_episode_slots(config, document, existing_yaml, meta, feature_flags, session):
    """Retry only verified episode work without rebuilding the show or its season inventory."""
    retry = config.get("_provider_retry_state")
    scope = config.get("_provider_retry_scope")
    if retry is None or not scope or not meta.get("child_inventory_complete"):
        return None
    queue = retry.episodes
    rows = queue.selected((*scope, str(meta.get("ratingKey"))))
    if not rows:
        return None
    tmdb_id = str(meta.get("tmdb_id") or "")
    identity = {"tmdb_id": tmdb_id, "tvdb_id": meta.get("tvdb_id"), "imdb_id": meta.get("imdb_id")}
    if (not tmdb_id or len(meta.get("plex_tmdb_ids") or ()) > 1
            or resolve_split_series_mapping(config, **identity) or resolve_episode_overrides(config, **identity)):
        return None
    language = config.get("tmdb", {}).get("language")
    title = metadata_key_for_meta(meta)
    kometa = mode_check(config, "kometa")
    existing = (existing_yaml or {}).get("metadata", {}).get(title, {})
    inventory = meta.get("seasons_episodes") or {}
    evidence = meta.get("episode_evidence") or {}
    season_documents = {}
    output_only = {}
    for key, row in rows:
        hold_slot = tuple(row.get("slot", ()))
        if not kometa and row.get("language") == language and row.get("policy_hold") and row["source"][0] == tmdb_id:
            proof = held_episode_output(row, evidence.get(hold_slot, {}))
            if proof and hold_slot[1] in inventory.get(hold_slot[0], ()) and hold_slot[0] not in config.get("_excluded_seasons", ()):
                output_only[key] = proof
                continue
        if (not row.get("direct") or row["source"][0] != tmdb_id or row["language"] != language
                or any(peer[0] != tmdb_id for peer in row.get("related_slots", ()))):
            return None
        season, number = row["slot"]
        local = evidence.get((season, number), {})
        if changed_binding(row.get("binding", {}), episode_binding(local)):
            return None
        if number not in inventory.get(season, ()) or season in config.get("_excluded_seasons", ()):
            return None
        if row["kind"] == "fields" and str(evidence.get((season, number), {}).get("tmdb_id")) != row["source"][2]:
            return None
        if row["kind"] == "mapping" and (
            str(meta.get("episode_ordering") or "").casefold() not in TMDB_AIRED
            or has_local_bonus_label(local)
        ):
            # The complete builder can compare labelled bonus material against
            # the show catalogue and respect reviewed bindings.
            return None
        if kometa:
            seasons = (existing or {}).get("seasons", {})
            season_key = season if season in seasons else str(season)
            if not isinstance(seasons.get(season_key, {}).get("episodes"), dict):
                return None
            season_documents[season] = season_key

    budget = config.setdefault("_tmdb_episode_detail_budget", [EPISODE_DETAIL_JOB_LIMIT])
    routes = {
        (row["source"][0], row["target"][0], None if row["kind"] in {"conflict", "mapping"} else row["target"][1])
        for key, row in rows if key not in output_only
    }
    routes.update(
        (show, season, None) for key, row in rows if key not in output_only
        for show, season, _ in row.get("related_slots", ())
    )
    if len(routes) > min(budget[0], EPISODE_DETAIL_SHOW_LIMIT):
        return None
    budget[0] -= len(routes)
    updated = {}
    receipts = {}
    held = {}
    mapping_held = set()
    fetched_seasons: dict[int, Any] = {}
    for key, row in rows:
        season, number = row["slot"]
        if key in output_only:
            receipts[season, number] = queue.receipt(key)
            updated[season, number] = output_only[key]
            continue
        season_route = f"tv/{tmdb_id}/season/{season}"
        queue.claim(key, len(routes), EPISODE_DETAIL_SHOW_LIMIT)
        kind = row["kind"]
        if kind in {"conflict", "mapping"}:
            affected = {season} | {peer[1] for peer in row.get("related_slots", ())}
            for affected_season in affected - fetched_seasons.keys():
                fetched_seasons[affected_season] = await tmdb_api_request(
                    config, f"tv/{tmdb_id}/season/{affected_season}", session=session, refresh_cache=True,
                    refresh_reason="episode_conflict", retries=1, timeout=3,
                )
            details = fetched_seasons[season]
            indexed, conflicts = numbered_episode_rows(details or {})
            # Hand a shifted season to the normal builder so every affected slot is held.
            if episode_layout_holds(meta, season, indexed):
                return None
            source = normalize_episode(indexed.get(number, {}))
            verified = number in indexed and episode_evidence(evidence.get((season, number), {}), source) in {"id", "title_date"}
            if verified and kind == "mapping":
                identifier = str(source.get("id") or "")
                verified = (
                    sum(str(episode.get("id") or "") == identifier for episode in indexed.values()) == 1
                    and all(identifier not in ids for ids in conflicts.values())
                    and not any(
                        slot != (season, number) and str(local.get("tmdb_id") or "") == identifier
                        for slot, local in evidence.items()
                    )
                )
            source_slot = (season, number)
            if not verified and kind == "mapping":
                moved = displaced_episode_by_guid(
                    source_slot, inventory, evidence, {
                        season_number: numbered_episode_rows(season_details)
                        for season_number, season_details in fetched_seasons.items()
                        if isinstance(season_details, dict)
                    },
                )
                if moved:
                    source_slot, source = moved
                    source = normalize_episode(source)
                    verified = True
            if verified and row.get("related_slots"):
                for _, peer_season, peer_number in row["related_slots"]:
                    peer_details = fetched_seasons[peer_season]
                    peers, peer_conflicts = numbered_episode_rows(peer_details or {})
                    peer_ids = peer_conflicts.get(peer_number) or [str(peers.get(peer_number, {}).get("id"))]
                    if not isinstance((peer_details or {}).get("episodes"), list) or str(source.get("id")) in peer_ids:
                        verified = False
                        break
            ids = []
            catalogue_gap = row.get("catalogue_gap") and number > max(indexed.keys() | conflicts.keys(), default=0)
            if verified:
                fields = {"title": source["name"], "summary": source["overview"], "originally_available": source["air_date"]}
            elif kind == "mapping":
                if not catalogue_gap:
                    mapping_held.add((season, number))
            else:
                ids = conflicts.get(number, row["conflicting_ids"])
                held[(season, number)] = ids
                row["conflicting_ids"] = ids
            if verified:
                receipts[(season, number)] = queue.receipt(key)
            else:
                queue.finish(key, recovered=False, confirmed=bool(details))
            details_for_finding = {
                "source_tmdb_id": tmdb_id, "source_season_number": source_slot[0],
                "source_episode_number": source_slot[1], "tmdb_episode_ids": ids,
            }
            if kind == "mapping":
                plex_episode = evidence.get((season, number), {})
                details_for_finding.update(
                    plex_air_date=plex_episode.get("date"), plex_tmdb_episode_id=plex_episode.get("tmdb_id"),
                    plex_episode_order=meta.get("episode_ordering"), expected_tmdb_slot=[season, number],
                    last_tmdb_episode_number=max(indexed.keys() | conflicts.keys(), default=0),
                    verified_binding=episode_binding(plex_episode) if verified else {},
                )
            config.setdefault("_native_observations", []).append((
                {"library": config.get("_library_name"), "rating_key": meta.get("ratingKey"),
                 "title": title, "media_type": "tv", "tmdb_id": tmdb_id,
                 "season_number": season, "episode_number": number},
                "episode_mapping", "mapped" if verified else (
                    ("awaiting_provider_episode" if catalogue_gap else "episode_order_unresolved")
                    if kind == "mapping" else "tmdb_slot_conflict"
                ), verified, details_for_finding,
            ))
            if not verified:
                continue
        else:
            detail = await tmdb_api_request(
                config, f"{season_route}/episode/{number}", session=session, refresh_cache=True,
                refresh_reason="episode_retry", retries=1, timeout=3,
            )
            expected = {"id": row["source"][2]}
            verified = matches_episode_detail(expected, detail, season, number)
            filled = fill_episode_detail_gaps(expected, detail, season, number, row["fields"])
            if all(field in filled for field in row["fields"]):
                receipts[(season, number)] = queue.receipt(key)
            else:
                queue.finish(key, recovered=False, confirmed=verified)
            names = {"name": "title", "overview": "summary", "air_date": "originally_available"}
            fields = {names[field]: filled[field] for field in row["fields"] if field in filled}
            tracker = tracker_for(config)
            if tracker:
                tracker.increment("tmdb_episode_gap_lookups")
                tracker.increment("tmdb_episode_fields_recovered", len(fields))

        fields = {field: value for field, value in fields.items() if value}
        if fields:
            updated[(season, number)] = fields

    episode_writes = 0
    plex_seasons: dict[int, dict] = {}
    if kometa and updated:
        revised = copy.deepcopy(existing)
        for (season, number), fields in updated.items():
            episodes = revised["seasons"][season_documents[season]]["episodes"]
            slot = str(number) if str(number) in episodes and number not in episodes else number
            previous = episodes.get(slot, {})
            merged = {**previous, **fields}
            if merged != previous:
                episodes[slot] = merged
                episode_writes += 1
        if episode_writes:
            document["metadata"][title] = revised
    elif updated:
        for (season, number), fields in updated.items():
            plex_fields = {("originallyAvailableAt" if name == "originally_available" else name): value
                           for name, value in fields.items()}
            plex_seasons.setdefault(season, {"episodes": {}})["episodes"][number] = {"fields": plex_fields}
    reasons = []
    if held:
        reasons.append("Conflicting TMDb episode records: " + _episode_pair_labels(held))
    if mapping_held:
        reasons.append("Past-airdate Plex episodes need mapping review: " + _episode_pair_labels(mapping_held))
    return {
        "metadata_action": "partial" if reasons else "upgraded" if episode_writes else "skipped",
        "metadata_recovery_only": True,
        "metadata_episodes_held": len(held) + len(mapping_held),
        "metadata_episodes_updated": episode_writes,
        "_episode_recoveries": {pair: (receipt, updated[pair]) for pair, receipt in receipts.items() if pair in updated},
        "_episode_recovery_title": title,
        **({"metadata_failure_reason": " | ".join(reasons)} if reasons else {}),
        "poster_action": "not_due", "background_action": "not_due", "season_poster_actions": {},
        "is_complete": False, "percent": None,
        "plex_candidate": {"seasons": plex_seasons, "_count_episode_writes": True, "_episode_scope_only": True} if plex_seasons else None,
    }


async def _build_tv(
    config, consolidated_metadata, feature_flags=None, existing_yaml_data=None, session=None, ignored_fields=None,
    existing_assets=None, meta=None, 
):
    feature_flags = feature_flags or {}
    run_metadata = feature_flags.get("metadata_basic", True)
    run_poster = feature_flags.get("poster", False)
    run_background = feature_flags.get("background", False)
    run_season = feature_flags.get("season", False)
    metadata_action = "skipped" if run_metadata else "not_due"
    poster_action = "skipped" if run_poster else "not_due"
    background_action = "skipped" if run_background else "not_due"
    if config.get("_episode_gap_only") and run_metadata and not any((run_poster, run_background, run_season)) and meta:
        scoped = await _retry_tv_episode_slots(config, consolidated_metadata, existing_yaml_data, meta, feature_flags, session)
        if scoped is not None:
            return scoped
    season_poster_actions: dict[int | None, str] = {}
    season_candidate_sources: dict[int, str] = {}
    result: dict[str, Any] = {
        "poster": {"size": 0},
        "background": {"size": 0},
        "season_poster": {"size": 0},
        "season_posters": {}, 
        "artwork_providers": {},
        "artwork_ownership": {},
        "artwork_selection_stages": {},
        "season_artwork_providers": {},
        "season_artwork_ownership": {},
        "season_artwork_selection_stages": {},
        "season_artwork_attempts": {},
    }
    metadata_provenance = []
    if not any((run_metadata, run_poster, run_background, run_season)):
        return {
            "percent": 100,
            "incomplete_percent": 0,
            "is_complete": True,
            "metadata_action": metadata_action,
            "poster_action": poster_action,
            "background_action": background_action,
            "seasons": {},
            "season_poster_actions": season_poster_actions,
            **result,
        }
    if ignored_fields is None:
        ignored_fields = set()
    if existing_assets is None:
        existing_assets = set()
    title = meta.get("title", "Unknown") if meta else None
    year = meta.get("year", "Unknown") if meta else None
    full_title = metadata_key_for_meta(meta)
    _remember_item_report_identity(config, "TV Show", full_title, meta)
    cache_key = cache_key_for_meta(meta)
    show_path = meta.get("show_path") if meta else None
    seasons_episodes = meta.get("seasons_episodes") if meta else None
    tmdb_id = meta.get("tmdb_id") if meta else None
    plex_tmdb_id = (
        meta.get("plex_provider_tmdb_id")
        if meta is not None and "plex_provider_tmdb_id" in meta
        else (meta.get("plex_tmdb_id") if meta is not None else None)
    )
    tvdb_id = meta.get("tvdb_id") if meta else None
    imdb_id = meta.get("imdb_id") if meta else None
    identity_source = _identity_source_hint(meta, tmdb_id, imdb_id, tvdb_id)
    tmdb_id = await resolve_tmdb_id(
        config,
        "tv",
        tmdb_id=tmdb_id,
        imdb_id=imdb_id,
        tvdb_id=tvdb_id,
        title=title,
        year=year,
        session=session,
    )
    if meta is not None and tmdb_id:
        meta["tmdb_id"] = tmdb_id
        if not meta.get("identity_source"):
            meta["identity_source"] = identity_source
    if not tmdb_id:
        log_builder_event(
            "builder_no_tmdb_id", media_type="TV Show", full_title=full_title
        )
        _record_artwork_gap(
            config, "tmdb_missing", "TV Show", full_title,
            detail="No TMDb identity could be resolved",
        )
        return {
            "percent": 0,
            "incomplete_percent": 100,
            "is_complete": False,
            "metadata_action": "failed" if run_metadata else metadata_action,
            "metadata_failure_reason": "TMDb identity unresolved",
            "poster_action": "failed" if run_poster else poster_action,
            "background_action": "failed" if run_background else background_action,
            "seasons": {},
            "season_poster_actions": season_poster_actions,
            **result,
        }
    artwork_state = load_cache().get(cache_key, {}) if run_poster or run_background else {}
    artwork_confirmation = any(
        enabled and get_image_upgrade_days(config, meta.get("library_type")) > 0
        and canonical_confirmation_due(artwork_state, kind, datetime.now(timezone.utc))
        for kind, enabled in (("poster", run_poster), ("background", run_background))
    )
    tmdb_id, details, recovered_from_tmdb_id = await tmdb_details_with_recovery(
        config,
        "tv",
        tmdb_id,
        imdb_id=imdb_id,
        tvdb_id=tvdb_id,
        title=title,
        year=year,
        **_tmdb_detail_options(
            config, "content_ratings,external_ids", artwork=run_poster or run_background,
            previous_sections="credits,keywords,content_ratings,external_ids",
        ),
        session=session,
        authoritative=bool(meta and meta.get("manual_identity_override")),
        refresh_reason="artwork" if artwork_confirmation else None,
        include_observation=run_poster or run_background,
    )
    if not details:
        log_builder_event("builder_invalid_tmdb_id", media_type="TV Show", full_title=full_title)
        _record_artwork_gap(
            config, config.get("_lookup_outcomes", {}).get(f"tv/{tmdb_id}", "tmdb_failure"), "TV Show", full_title,
            detail="TMDb details were unavailable",
        )
        metadata_action = "failed"
        return {
            "percent": 0,
            "incomplete_percent": 100,
            "is_complete": False,
            "metadata_action": "failed" if run_metadata else metadata_action,
            "metadata_failure_reason": "TMDb details unavailable",
            "poster_action": "failed" if run_poster else poster_action,
            "background_action": "failed" if run_background else background_action,
            "seasons": {},
            "season_poster_actions": season_poster_actions,
            **result,
        }
    recovery_source_id = None
    if recovered_from_tmdb_id:
        recovery_source_id = (
            meta.get("plex_tmdb_id") or recovered_from_tmdb_id
            if meta is not None
            else recovered_from_tmdb_id
        )
        if meta is not None:
            meta["plex_tmdb_id"] = str(recovery_source_id)
            meta["tmdb_id"] = tmdb_id
            meta["identity_source"] = "stale_identity_recovery"
        log_builder_event(
            "builder_tmdb_id_recovered",
            media_type="TV Show",
            full_title=full_title,
            old_id=recovered_from_tmdb_id,
            new_id=tmdb_id,
        )
    series_mapping = resolve_split_series_mapping(
        config,
        tmdb_id=tmdb_id,
        tvdb_id=tvdb_id,
        imdb_id=imdb_id,
    )
    if meta and meta.get("manual_identity_override"):
        consensus_ok, consensus_trusted = True, True
        consensus_reason = "explicit manual override"
        identity_ok, identity_reason = True, consensus_reason
    else:
        consensus_ok, consensus_trusted, consensus_reason = tmdb_external_id_consensus(
            "tv",
            details,
            imdb_id=imdb_id,
            tvdb_id=tvdb_id,
            allow_tvdb_mismatch=bool(series_mapping),
        )
        if not consensus_ok:
            identity_ok, identity_reason = False, consensus_reason
        else:
            identity_ok, identity_reason = tmdb_identity_consistent(
                "tv", title, year, details,
                trusted_external_id=consensus_trusted or bool(series_mapping),
            )
    if not identity_ok:
        log_builder_event(
            "builder_tmdb_identity_mismatch",
            media_type="TV Show",
            full_title=full_title,
            reason=identity_reason,
        )
        _record_artwork_gap(
            config, "identity_rejected", "TV Show", full_title,
            detail=identity_reason,
        )
        return {
            "percent": 0,
            "incomplete_percent": 100,
            "is_complete": False,
            "metadata_action": "failed" if run_metadata else metadata_action,
            "metadata_failure_reason": identity_reason,
            "poster_action": "failed" if run_poster else poster_action,
            "background_action": "failed" if run_background else background_action,
            "seasons": {},
            "season_poster_actions": season_poster_actions,
            **result,
        }
    config.setdefault("_native_observations", []).append((
        {k: meta.get(k) for k in ("library_name","server_id","library_uuid","ratingKey","title","tmdb_id")},
        "metadata", "identity_verified", True, {},
    ))
    if identity_reason.startswith("trusted external ID"):
        log_builder_event(
            "builder_tmdb_identity_alias",
            media_type="TV Show",
            full_title=full_title,
            reason=identity_reason,
        )
    elif identity_reason != "matched":
        log_builder_event(
            "builder_tmdb_identity_warning",
            media_type="TV Show",
            full_title=full_title,
            reason=identity_reason,
        )

    await _save_high_confidence_identity(
        meta,
        tmdb_id,
        trusted=bool(
            consensus_trusted
            or bool(series_mapping)
            or (plex_tmdb_id and str(plex_tmdb_id) == str(tmdb_id))
        ),
        dry_run=feature_flags.get("dry_run", False),
        source=_identity_binding_source(
            meta,
            tmdb_id,
            recovered=bool(recovered_from_tmdb_id),
            split_mapping=bool(series_mapping),
            consensus_reason=consensus_reason,
        ),
        match_reason=f"{consensus_reason}; {identity_reason}",
    )

    async def installment(identifier):
        return await tmdb_api_request(config, f"tv/{identifier}/season/1", session=session)

    series_mapping = await anthology_sources(meta or {}, series_mapping, installment)
    if not feature_flags.get("dry_run", False):
        cache_fields = {
            "episode_mapping": {
                "ordering": meta.get("episode_ordering"),
                "season_sources": (series_mapping or {}).get("seasons", {}),
            }
        }
        if recovery_source_id is not None:
            cache_fields["tmdb_recovery_source_id"] = recovery_source_id
            cache_fields["tmdb_recovery_identity_fingerprint"] = (
                plex_identity_fingerprint(meta)
            )
        await meta_cache_async(
            cache_key,
            tmdb_id,
            title,
            year,
            "tv",
            update_timestamp=False,
            **cache_fields,
        )

    # Kometa's numeric show mapping IDs use TVDb, even when Plex uses TMDb ordering.
    mapping_id = None
    if tvdb_id:
        mapping_id = int(tvdb_id)
    elif imdb_id:
        mapping_id = imdb_id
    elif run_metadata and mode_check(config, "kometa"):
        external_ids = details.get("external_ids") or await tmdb_api_request(
            config,
            f"tv/{tmdb_id}/external_ids",
            session=session,
        )
        if external_ids:
            mapping_id = external_ids.get("tvdb_id") or external_ids.get("imdb_id")

    if run_metadata and mode_check(config, "kometa") and not mapping_id:
        result["metadata_failure_reason"] = "No TVDb or IMDb match ID for Kometa"
        log_builder_event("builder_missing_tvdb_id_and_imdb_id", media_type="TV Show", full_title=full_title)
        metadata_action = "failed"
        run_metadata = False

    content_ratings = get_meta_field(details, "results", [], path=["content_ratings"])
    content_rating = regional_tv_certification(
        content_ratings,
        config.get("tmdb", {}).get("region", "US"),
    )
    
    genres = [g.get("name", "") for g in get_meta_field(details, "genres", [])]
    studios = [n.get("name", "") for n in get_meta_field(details, "networks", []) if n.get("name")]
    if not studios:
        studios = [
            company.get("name", "")
            for company in get_meta_field(details, "production_companies", [])
            if company.get("name")
        ]
    studio = ", ".join(studios) if studios else ""
    originally_available = get_meta_field(details, "first_air_date", "") or ""
    country_codes = get_meta_field(details, "origin_country", [])
    countries = [get_plex_country(code) for code in country_codes]

    season_sources = (series_mapping or {}).get("seasons", {})
    preserve_split_show = bool(
        series_mapping and series_mapping.get("show_policy", "preserve") == "preserve"
    )
    episode_overrides = resolve_episode_overrides(
        config,
        tmdb_id=tmdb_id,
        tvdb_id=tvdb_id,
        imdb_id=imdb_id,
    )
    reviews = reviewed_episode_bindings(config, tmdb_id=tmdb_id, tvdb_id=tvdb_id, imdb_id=imdb_id)
    provider_seasons = get_meta_field(details, "seasons", [])
    season_info_by_number = {
        int(info["season_number"]): info
        for info in provider_seasons
        if info.get("season_number") is not None
    }
    season_request_config = config
    changed_season_ids = (config.get("_tmdb_refresh_window") or {}).get("season_ids", {}).get(str(tmdb_id))
    if (changed_season_ids and not (series_mapping or episode_overrides)
            and len(season_info_by_number) == len(provider_seasons)):
        numbers = verified_season_numbers(changed_season_ids, season_info_by_number)
        if numbers is not None:
            season_request_config = {**config, "_tmdb_season_refresh": (str(tmdb_id), frozenset(map(str, numbers)))}
            if tracker := tracker_for(config):
                tracker.increment("tmdb_shows_with_scoped_season_refresh")
    mapped_inventory_seasons = {
        int(number)
        for number in (seasons_episodes or {})
        if int(number) in season_sources
    }
    override_inventory_seasons = {
        int(number)
        for number in (seasons_episodes or {})
        if any(source_season == int(number) for source_season, _episode in episode_overrides)
    }
    for season_number in mapped_inventory_seasons | override_inventory_seasons:
        season_info_by_number.setdefault(
            season_number, {"season_number": season_number}
        )
    season_infos = [
        season_info_by_number[number] for number in sorted(season_info_by_number)
        if not (series_mapping or {}).get("ambiguous_installments") or number in season_sources
    ]
    plex_season_numbers = {
        int(number)
        for number in (
            meta.get("plex_seasons")
            or (seasons_episodes or {}).keys()
        )
    }
    selected_seasons = config.get("_repair_seasons", config.get("_premiere_seasons", plex_season_numbers))
    artwork_season_numbers = plex_season_numbers.intersection(selected_seasons)
    artwork_season_infos = [
        season_info_by_number.get(number, {"season_number": number})
        for number in sorted(artwork_season_numbers)
    ]
    use_season_artwork = bool(feature_flags and feature_flags.get("season", True))
    excluded_seasons = set(config.get("_excluded_seasons", set()))
    if mapped_inventory_seasons:
        log_builder_event(
            "builder_split_series_mapping",
            media_type="TV Show",
            full_title=full_title,
            seasons=", ".join(str(number) for number in sorted(mapped_inventory_seasons)),
        )
    if episode_overrides:
        log_builder_event(
            "builder_episode_overrides",
            media_type="TV Show",
            full_title=full_title,
            count=len(episode_overrides),
        )
    if preserve_split_show:
        log_builder_event(
            "builder_split_series_show_preserved",
            media_type="TV Show",
            full_title=full_title,
        )
    retry_state = config.get("_provider_retry_state")
    queue = retry_state.episodes if retry_state is not None else None
    scope = config.get("_provider_retry_scope")
    rating = meta.get("ratingKey")
    queue_item = (*scope, str(rating)) if scope and rating is not None else None
    queued_rows = queue.selected(queue_item) if queue is not None and queue_item is not None and run_metadata else ()
    queued_conflicts = {
        (row["source"][0], row["target"][0]) for _, row in queued_rows if row.get("kind") == "conflict" and not row.get("policy_hold")
    }
    queued_conflicts.update(
        (show, season) for _, row in queued_rows if not row.get("policy_hold")
        for show, season, _ in row.get("related_slots", ())
    )

    season_details_by_number: dict[tuple[int, str, int], Any] = {}

    def season_source(season_number):
        source = season_sources.get(int(season_number), {})
        return (
            source.get("tmdb_id", tmdb_id),
            int(source.get("season_number", season_number)),
        )

    season_state = load_cache().get(cache_key, {})
    premiere_due = premiere_due_seasons(season_state, datetime.now(timezone.utc))
    gap_air_dates = {}

    async def get_season_details(season_number, target_season_number=None):
        source_tmdb_id, default_source_season = season_source(season_number)
        source_season_number = (
            default_source_season
            if target_season_number is None
            else int(target_season_number)
        )
        cache_key = (int(season_number), str(source_tmdb_id), source_season_number)
        if cache_key in season_details_by_number:
            return season_details_by_number[cache_key]
        artwork_due = (
            use_season_artwork and season_number in artwork_season_numbers
            and season_number not in excluded_seasons and source_season_number == default_source_season
        )
        refresh_reason = None
        if (str(source_tmdb_id), source_season_number) in queued_conflicts:
            refresh_reason = "episode_conflict"
        elif str(season_number) in premiere_due:
            refresh_reason = "premiere"
        elif artwork_due and get_image_upgrade_days(config, "season") > 0 and canonical_confirmation_due(
            {"seasons": {str(season_number): season_state.get("seasons", {}).get(str(season_number))}},
            "season", datetime.now(timezone.utc),
        ):
            refresh_reason = "artwork"
        season_details = await tmdb_api_request(
            season_request_config,
            f"tv/{source_tmdb_id}/season/{source_season_number}",
            **({"refresh_cache": True, "refresh_reason": refresh_reason} if refresh_reason else {}),
            **_tmdb_detail_options(
                config,
                "",
                previous_sections="credits",
                artwork=artwork_due,
            ),
            session=session,
            **({"include_observation": True} if artwork_due else {}),
        )
        if season_details:
            season_details_by_number[cache_key] = season_details
        return season_details

    seasons_data = {}
    plex_seasons = {}
    is_complete = metadata_action != "failed"
    grand_percent = 100 if is_complete else 0
    metadata_fetch_failed = False
    if run_metadata and not _metadata_sections_ready(config, "tv", tmdb_id, meta, full_title):
        run_metadata = False
        metadata_action = "deferred"
    metadata_pending_count = 0
    metadata_pending_signature = None
    changes = []
    episode_receipts: dict[tuple[int, int], tuple] = {}
    if run_metadata:
        inventory = {
            int(season): {int(episode) for episode in episodes}
            for season, episodes in (seasons_episodes or {}).items()
        }
        tag_policy = config.get("kometa", {}).get("tag_policy", "append")
        genre_key = kometa_tag_key("genre", tag_policy)
        director_key = kometa_tag_key("director", tag_policy)
        writer_key = kometa_tag_key("writer", tag_policy)
        show_basic_fields = [
            "sort_title", "original_title", "originally_available", "content_rating",
            "studio", "tagline", "summary", genre_key, "seasons",
        ]
        show_fields_to_write = [] if preserve_split_show else list(show_basic_fields)
        episode_fields_to_write = list(EPISODE_BASIC_FIELDS)
        if feature_flags.get("metadata_enhanced", True):
            episode_fields_to_write.extend((director_key, writer_key))

        new_metadata = {}
        for key in show_fields_to_write:
            values = {
                "sort_title": title or "",
                "original_title": details.get("original_name", title) or "",
                "originally_available": originally_available or "",
                "content_rating": content_rating or "",
                "studio": studio or "",
                "tagline": details.get("tagline", "") or "",
                "summary": details.get("overview", "") or "",
                genre_key: genres if genres else [],
            }
            new_metadata[key] = values.get(key, "")

        director_jobs = {"Director", "Co-Director"}
        writer_jobs = {
            "Writer", "Screenplay", "Story", "Creator", "Co-Writer",
            "Author", "Adaptation", "Novel",
        }

        def episode_metadata(episode):
            crew = get_meta_field(episode, "crew", []) or []
            crew = [
                member for member in crew
                if isinstance(member, dict) and isinstance(member.get("job"), str)
                and isinstance(member.get("name"), str)
            ] if isinstance(crew, list) else []
            generated = build_episode_metadata(
                episode,
                directors=_crew_names(crew, director_jobs),
                writers=_crew_names(crew, writer_jobs),
                enhanced=feature_flags.get("metadata_enhanced", True),
            )
            if feature_flags.get("metadata_enhanced", True):
                generated[director_key] = generated.pop("director", [])
                generated[writer_key] = generated.pop("writer", [])
            return generated

        def plex_season_candidate(season_metadata):
            return {
                "fields": {
                    "title": season_metadata.get("title"),
                    "summary": season_metadata.get("summary"),
                },
                "episodes": {
                    episode_number: {
                        "fields": {
                            "title": episode.get("title"),
                            "summary": episode.get("summary"),
                            "originallyAvailableAt": episode.get(
                                "originally_available"
                            ),
                        },
                        "tags": {
                            field: values
                            for field in ("director", "writer")
                            if (values := _tag_value(episode, field))
                        },
                    }
                    for episode_number, episode in season_metadata.get(
                        "episodes", {}
                    ).items()
                },
            }

        split_pairs = set()
        local_bonus_pairs = set()
        layout_holds = {}
        conflicting_pairs = {}
        primary_slots: dict[tuple[int, int], tuple[tuple[str, int, int], list[str], Any]] = {}
        held_cross_slots: dict[tuple[int, int], tuple] = {}
        source_indexes: dict[tuple[str, int], tuple] = {}

        def register_conflict(pair, source, ids, season_id, related=()):
            source_id, target_season, target_episode = source
            conflicting_pairs[pair] = {
                "source_tmdb_id": source_id, "source_season_number": target_season,
                "source_episode_number": target_episode, "tmdb_episode_ids": ids,
            }
            if queue is None or queue_item is None:
                return
            signature = value_fingerprint((source, ids, related))
            conflict_key = queue.observe(
                queue_item, pair, signature, ("identity",),
                source=(source_id, str(season_id) if season_id else None, None),
                target=(target_season, target_episode), kind="conflict",
                language=config.get("tmdb", {}).get("language"),
                evidence=meta.get("episode_evidence", {}).get(pair),
                direct=(not series_mapping and not episode_overrides and source_id == str(tmdb_id)
                        and pair == (target_season, target_episode)),
            )
            row = queue.rows[conflict_key]
            row["conflicting_ids"] = ids
            row["related_slots"] = [list(peer) for peer in related]
            if not row["due"] or conflict_key in queue.reserved:
                queue.finish(conflict_key, recovered=False, confirmed=True)

        episode_detail_budget = config.setdefault(
            "_tmdb_episode_detail_budget", [EPISODE_DETAIL_JOB_LIMIT]
        )
        show_probes_remaining = EPISODE_DETAIL_SHOW_LIMIT

        async def fill_missing_episode_fields(episode, decision, source_id, season_id, season_number, episode_number, slot):
            nonlocal show_probes_remaining
            gaps = episode_detail_gaps(episode, decision)
            queue_key = None
            local_evidence = meta.get("episode_evidence", {}).get(slot, {})
            if queue is not None and queue_item is not None and mode_check(config, "plex"):
                key = queue.key(queue_item, slot)
                row = queue.rows.get(key, {})
                if (row.get("source", [None])[0] == str(source_id)
                        and row.get("target") == [season_number, episode_number]
                        and row.get("language") == config.get("tmdb", {}).get("language")):
                    proof = held_episode_output(row, local_evidence)
                    if proof:
                        episode_receipts[slot] = queue.receipt(key)
                        names = {"title": "name", "summary": "overview", "originally_available": "air_date"}
                        return {**episode, **{names[field]: value for field, value in proof.items() if not episode.get(names[field])}}
            if queue is not None and queue_item is not None and gaps:
                premiere = episode_overview_retry_after(episode, gaps)
                signature = value_fingerprint((
                    source_id, season_number, episode_number, episode.get("id"), gaps,
                    local_evidence or meta.get("episode_evidence", {}).get(slot),
                    config.get("tmdb", {}).get("language"),
                    *((premiere,) if premiere and premiere > queue.now else ()),
                ))
                queue_key = queue.observe(
                    queue_item, slot, signature, gaps,
                    source=(str(source_id), str(season_id) if season_id else None, str(episode.get("id"))),
                    target=(season_number, episode_number), language=config.get("tmdb", {}).get("language"),
                    evidence=local_evidence, not_before=premiere,
                    direct=(decision == "id" and not series_mapping and not episode_overrides
                            and str(source_id) == str(tmdb_id) and slot == (season_number, episode_number)),
                )
            if not gaps and queue is not None and queue_item is not None:
                key = queue.key(queue_item, slot)
                row = queue.rows.get(key)
                if (row and row.get("kind") in {"fields", "mapping"}
                        and decision in {"id", "title_date", "reviewed", "reciprocal_id_swap"}
                        and (row["kind"] == "mapping" or row.get("source", [None, None, None])[2] == str(episode.get("id")))):
                    episode_receipts[slot] = queue.receipt(key)
            if not gaps or not show_probes_remaining or not episode_detail_budget[0]:
                return episode
            if queue is not None and queue_key and not queue.claim(queue_key, episode_detail_budget[0], show_probes_remaining):
                return episode
            show_probes_remaining -= 1
            episode_detail_budget[0] -= 1
            endpoint = f"tv/{source_id}/season/{season_number}/episode/{episode_number}"
            detail = await tmdb_api_request(
                season_request_config, endpoint, session=session, retries=1, timeout=3,
                **({"refresh_cache": True, "refresh_reason": "episode_retry"} if queue is not None and queue_key and queue.retrying(queue_key) else {}),
            )
            filled = fill_episode_detail_gaps(episode, detail, season_number, episode_number, gaps)
            if queue is not None and queue_key:
                if all(filled.get(field) != episode.get(field) for field in gaps):
                    episode_receipts[slot] = queue.receipt(queue_key)
                else:
                    queue.finish(
                        queue_key, recovered=False,
                        confirmed=matches_episode_detail(episode, detail, season_number, episode_number),
                    )
            tracker = tracker_for(config)
            if tracker:
                tracker.increment("tmdb_episode_gap_lookups")
                tracker.increment(
                    "tmdb_episode_fields_recovered",
                    sum(filled.get(field) != episode.get(field) for field in gaps),
                )
            return filled

        async def process_season(season_info):
            season_number = season_info.get("season_number")
            if (
                season_number is None
                or not inventory
                or season_number not in inventory
            ):
                return season_number, None, None, False
            season_details = await get_season_details(season_number)
            if not season_details:
                log_builder_event(
                    "builder_no_tmdb_season_data", media_type="TV Shows",
                    season_number=season_number, full_title=full_title
                )
                _record_artwork_gap(
                    config, "tmdb_failure", "TV Show", full_title,
                    f"season {season_number}", "TMDb season details were unavailable",
                )
                return season_number, None, None, True

            episode_sources: dict[int, list[tuple[int, int]]] = {}
            for plex_episode in inventory[season_number]:
                target = episode_target(series_mapping, episode_overrides, tmdb_id, int(season_number), int(plex_episode))
                _, target_season, target_episode = target
                episode_sources.setdefault(int(target_season), []).append(
                    (int(plex_episode), int(target_episode))
                )
            source_details = {season_source(season_number)[1]: season_details}
            for target_season in episode_sources:
                if target_season not in source_details:
                    source_details[target_season] = await get_season_details(
                        season_number, target_season
                    )

            episodes = {}
            for target_season, pairs in episode_sources.items():
                target_details = source_details.get(target_season) or {}
                rows, conflicts = numbered_episode_rows(target_details)
                indexed = {number: normalize_episode(episode) for number, episode in rows.items()}
                swapped = reciprocal_episode_ids(meta, target_season, indexed, episode_overrides, series_mapping)
                source_id, _ = season_source(season_number)
                if isinstance(target_details.get("episodes"), list):
                    source_indexes[str(source_id), target_season] = (indexed, conflicts)
                bonus_episodes = set()
                if not (episode_overrides or series_mapping):
                    bonus_episodes = local_bonus_episodes(
                        meta, season_number, target_details, season_info.get("episode_count"), reviews,
                    )
                layout = episode_layout_holds(
                    meta, season_number, indexed, episode_overrides, series_mapping, reviews,
                    bonus_episodes=bonus_episodes,
                )
                for plex_episode, target_episode in pairs:
                    pair = (season_number, plex_episode)
                    if plex_episode in bonus_episodes:
                        local_bonus_pairs.add(pair)
                        if queue is not None and queue_item is not None:
                            key = queue.key(queue_item, pair)
                            if queue.rows.get(key, {}).get("kind") == "mapping":
                                queue.finish(key, recovered=True, confirmed=True)
                        continue
                    if plex_episode in layout:
                        layout_holds[pair] = layout[plex_episode]
                        if queue is not None and queue_item is not None:
                            queue.finish(queue.key(queue_item, pair), recovered=True, confirmed=True)
                        continue
                    ids = conflicts.get(target_episode)
                    source = (str(source_id), target_season, target_episode)
                    season_id = target_details.get("id")
                    previous_conflict = queue.conflict(queue_item, pair) if queue is not None and queue_item is not None else None
                    decision = slot_evidence(meta, pair, indexed, target_episode, episode_overrides, reviews, swapped if season_number == target_season else ())
                    prior_row = queue.rows[previous_conflict] if queue is not None and previous_conflict else {}
                    if ids:
                        register_conflict(pair, source, ids, season_id, tuple(map(tuple, prior_row.get("related_slots", ()))))
                        primary_slots[pair] = (source, ids, season_id)
                        continue
                    if prior_row.get("related_slots"):
                        held_cross_slots[pair] = (source, season_id, decision, previous_conflict, prior_row)
                    if target_episode in indexed:
                        episode_id = str(indexed[target_episode].get("id"))
                        if episode_id.isascii() and episode_id.isdecimal():
                            primary_slots[pair] = (source, [episode_id], season_id)
                    if pair in held_cross_slots:
                        continue
                    if previous_conflict and queue is not None:
                        if (str(source_id), target_season) in queued_conflicts and decision in {"id", "title_date", "reviewed"}:
                            episode_receipts[pair] = queue.receipt(previous_conflict)
                            episodes[plex_episode] = episode_metadata(indexed[target_episode])
                            continue
                        else:
                            register_conflict(pair, source, prior_row["conflicting_ids"], season_id)
                            continue
                    if decision == "split_preserved":
                        split_pairs.add(pair)
                    elif target_episode in indexed and decision != "conflict":
                        episode = await fill_missing_episode_fields(
                            indexed[target_episode], decision, source_id, target_details.get("id"),
                            target_season, target_episode, pair
                        )
                        episodes[plex_episode] = episode_metadata(episode)
            season_metadata = {
                "title": get_meta_field(season_details, "name", "") or "",
                "summary": get_meta_field(season_details, "overview", "") or "",
                "episodes": episodes,
            }
            return (
                season_number,
                season_metadata,
                plex_season_candidate(season_metadata),
                False,
            )

        results = await bounded_map(
            process_season,
            season_infos,
            config=config,
        )
        failed_seasons = set()
        for season_number, season_data, plex_season, failed in results:
            if failed:
                failed_seasons.add(int(season_number))
            if season_data:
                seasons_data[season_number] = season_data
            if plex_season:
                plex_seasons[season_number] = plex_season

        sources_by_id: dict[str, set[tuple[str, int, int]]] = {}
        sources_by_pair = {source: ids for source, ids, _ in primary_slots.values()}
        for source, ids in sources_by_pair.items():
            for identifier in ids:
                if identifier != "unknown":
                    sources_by_id.setdefault(identifier, set()).add(source)
        for pair, (source, ids, season_id) in primary_slots.items():
            duplicate_sources = set().union(*(sources_by_id.get(identifier, set()) for identifier in ids)) - {source}
            if duplicate_sources:
                register_conflict(pair, source, ids, season_id, tuple(sorted(duplicate_sources)))
                seasons_data[pair[0]]["episodes"].pop(pair[1], None)
                plex_seasons[pair[0]]["episodes"].pop(pair[1], None)
        cross_updates = set()
        for pair, (source, season_id, decision, key, row) in held_cross_slots.items():
            if pair in conflicting_pairs:
                continue
            related = tuple(map(tuple, row["related_slots"]))
            if (queue is not None and source[:2] in queued_conflicts and decision in {"id", "title_date", "reviewed"}
                    and all(peer[:2] in queued_conflicts and peer[:2] in source_indexes for peer in related)):
                episode = source_indexes[source[:2]][0][source[2]]
                episode_id = str(episode.get("id"))
                if all(
                    episode_id not in (source_indexes[peer[:2]][1].get(peer[2])
                                       or [str(source_indexes[peer[:2]][0].get(peer[2], {}).get("id"))])
                    for peer in related
                ):
                    episode_receipts[pair] = queue.receipt(key)
                    seasons_data[pair[0]]["episodes"][pair[1]] = episode_metadata(episode)
                    cross_updates.add(pair[0])
                    continue
            register_conflict(pair, source, row["conflicting_ids"], season_id, related)
        for season in cross_updates:
            plex_seasons[season] = plex_season_candidate(seasons_data[season])

        wanted_pairs = {
            (season, episode)
            for season, episodes in inventory.items()
            for episode in episodes
        }
        generated_pairs = {
            (int(season), int(episode))
            for season, season_data in seasons_data.items()
            for episode in season_data.get("episodes", {})
        }
        missing_pairs = wanted_pairs - generated_pairs - split_pairs - conflicting_pairs.keys() - layout_holds.keys() - local_bonus_pairs
        direct_episode_evidence = (
            meta.get("child_inventory_complete") and not failed_seasons and not series_mapping
            and not episode_overrides and str(meta.get("episode_ordering") or "").casefold() in TMDB_AIRED
        )
        displaced_sources = {}
        if missing_pairs and direct_episode_evidence:
            direct_seasons = {
                season_number: rows for (show_id, season_number), rows in source_indexes.items()
                if show_id == str(tmdb_id)
            }
            plex_evidence = meta.get("episode_evidence") or {}
            unreviewed = sorted(missing_pairs - reviews.keys())
            nearby = set()
            for pair in unreviewed:
                if str(plex_evidence.get(pair, {}).get("tmdb_id", "")).isdigit() and not displaced_episode_by_guid(
                    pair, seasons_episodes, plex_evidence, direct_seasons
                ):
                    nearby.update(({pair[0] - 1, pair[0] + 1} & season_info_by_number.keys()) - direct_seasons.keys())
            extra_seasons: dict[int, tuple] = {}
            for number in sorted(nearby - {0})[:min(show_probes_remaining, episode_detail_budget[0])]:
                episode_detail_budget[0] -= 1
                extra = await tmdb_api_request(
                    season_request_config, f"tv/{tmdb_id}/season/{number}", session=session, retries=1, timeout=3,
                )
                provider_id = season_info_by_number[number].get("id")
                if not isinstance(extra, dict) or not provider_id or extra.get("id") != provider_id or (
                    extra.get("season_number") != number or not isinstance(extra.get("episodes"), list)
                ):
                    extra_seasons.clear()
                    break
                extra_seasons[number] = numbered_episode_rows(extra)
            inspected = {**direct_seasons, **extra_seasons}
            for pair in unreviewed:
                # An additional season can establish a match only for its adjacent Plex season.
                moved = displaced_episode_by_guid(pair, seasons_episodes, plex_evidence, inspected)
                if (not moved or pair[0] not in seasons_data
                        or (moved[0][0] in extra_seasons and abs(moved[0][0] - pair[0]) != 1)):
                    continue
                source_slot, episode = moved
                seasons_data[pair[0]]["episodes"][pair[1]] = episode_metadata(episode)
                plex_seasons[pair[0]] = plex_season_candidate(seasons_data[pair[0]])
                displaced_sources[pair] = source_slot
                if queue is not None and queue_item is not None:
                    key = queue.key(queue_item, pair)
                    if queue.rows.get(key, {}).get("kind") == "mapping":
                        episode_receipts[pair] = queue.receipt(key)
            missing_pairs.difference_update(displaced_sources)
        pending_pairs = set()
        unresolved_pairs = set()
        mature_unmapped = {}
        confirmed_catalogue_gaps = {}
        if missing_pairs:
            group_mapping = None if episode_overrides or series_mapping else await resolve_episode_group_mapping(
                config,
                tmdb_id,
                inventory,
                episode_ordering=meta.get("episode_ordering"),
                session=session,
            )
            if group_mapping:
                group_mapping = {
                    **group_mapping,
                    "episodes": {
                        pair: normalize_episode(episode)
                        for pair, episode in group_mapping["episodes"].items()
                    },
                }
            group_mapping = verified_group(meta, group_mapping, missing_pairs, split_pairs | conflicting_pairs.keys() | episode_receipts.keys() | layout_holds.keys())
            if group_mapping:
                for (season_number, episode_number), episode in sorted(
                    group_mapping["episodes"].items()
                ):
                    context = group_mapping["seasons"].get(season_number, {})
                    season_metadata = seasons_data.setdefault(
                        season_number,
                        {
                            "title": context.get("title") or "",
                            "summary": context.get("summary") or "",
                            "episodes": {},
                        },
                    )
                    season_metadata["episodes"][episode_number] = episode_metadata(
                        episode
                    )
                plex_seasons = {
                    season_number: plex_season_candidate(season_metadata)
                    for season_number, season_metadata in seasons_data.items()
                }
                failed_seasons.clear()
                missing_pairs.clear()
                log_builder_event(
                    "builder_episode_group_fallback", media_type="TV Show",
                    full_title=full_title,
                    group_id=group_mapping["group_id"],
                )
            else:
                for season_number, episode_number in missing_pairs:
                    default_target_season = season_source(season_number)[1]
                    target_season, target_episode = episode_overrides.get(
                        (int(season_number), int(episode_number)),
                        (default_target_season, int(episode_number)),
                    )
                    source_tmdb_id = season_source(season_number)[0]
                    season_details = season_details_by_number.get(
                        (int(season_number), str(source_tmdb_id), int(target_season))
                    )
                    rows, conflicts = numbered_episode_rows(season_details or {})
                    available = rows.keys() | conflicts.keys()
                    if (season_number, episode_number) not in reviews and season_details and (
                        not available or target_episode > max(available)
                    ):
                        pair = (season_number, episode_number)
                        plex_episode = (meta.get("episode_evidence") or {}).get(pair, {})
                        plex_air_date = plex_episode.get("date")
                        catalogue_air_date = None
                        if not plex_air_date and not series_mapping and not episode_overrides and (
                            str(details.get("status") or "").casefold() in {"ended", "canceled"}
                            or 0 < target_season < max(season_info_by_number, default=0)
                        ):
                            catalogue_air_date = max(
                                (normalize_episode(row)["air_date"] for row in rows.values()),
                                default="",
                            ) or normalize_episode(season_info_by_number.get(target_season, {}))["air_date"]
                        try:
                            air_date = date.fromisoformat(plex_air_date or catalogue_air_date or "")
                        except ValueError:
                            air_date = None
                        if air_date and air_date < datetime.now(timezone.utc).date() - timedelta(days=30):
                            slot_details = {
                                "plex_air_date": plex_air_date,
                                "catalogue_air_date": catalogue_air_date,
                                "plex_tmdb_episode_id": plex_episode.get("tmdb_id"),
                                "plex_episode_order": meta.get("episode_ordering"),
                                "expected_tmdb_slot": [target_season, target_episode],
                                "last_tmdb_episode_number": max(available, default=0),
                            }
                            catalogue_gap = bool(rows and not plex_episode.get("tmdb_id") and plex_air_date
                                                 and not series_mapping and not episode_overrides
                                                 and str(meta.get("episode_ordering") or "").casefold() in TMDB_AIRED)
                            if catalogue_gap:
                                confirmed_catalogue_gaps[pair] = slot_details
                                pending_pairs.add(pair)
                            else:
                                mature_unmapped[pair] = slot_details
                            if (queue is not None and queue_item is not None
                                    and not series_mapping and not episode_overrides
                                    and str(meta.get("episode_ordering") or "").casefold() in TMDB_AIRED):
                                season_id = season_details.get("id")
                                episode_id = plex_episode.get("tmdb_id")
                                key = queue.observe(
                                    queue_item, pair, value_fingerprint((str(tmdb_id), pair, plex_episode)), (),
                                    source=(str(tmdb_id), str(season_id) if season_id else None,
                                            str(episode_id) if episode_id else None),
                                    target=pair, kind="mapping", evidence=plex_episode, direct=True,
                                    language=config.get("tmdb", {}).get("language"),
                                )
                                if catalogue_gap:
                                    queue.rows[key]["catalogue_gap"] = True
                                if queue.rows[key]["due"] <= queue.now or key in queue.reserved:
                                    queue.finish(key, recovered=False, confirmed=True)

                        else:
                            pending_pairs.add(pair)
                    else:
                        unresolved_pairs.add((season_number, episode_number))
                if pending_pairs:
                    log_builder_event(
                        "builder_episode_metadata_pending", media_type="TV Show",
                        full_title=full_title, count=len(pending_pairs),
                        episodes=_episode_pair_labels(pending_pairs),
                    )
                if mature_unmapped:
                    log_builder_event(
                        "builder_episode_order_unresolved", media_type="TV Show",
                        full_title=full_title, count=len(mature_unmapped),
                        episodes=_episode_pair_labels(mature_unmapped),
                    )
                if unresolved_pairs:
                    metadata_fetch_failed = True
                    log_builder_event(
                        "builder_episode_order_unresolved", media_type="TV Show",
                        full_title=full_title, count=len(unresolved_pairs),
                        episodes=_episode_pair_labels(unresolved_pairs),
                    )
        if conflicting_pairs:
            log_builder_event(
                "builder_episode_rows_conflicting", media_type="TV Show", full_title=full_title,
                count=len(conflicting_pairs),
                episodes="; ".join(
                    f"{_episode_pair_labels([pair])} (TMDb episode IDs: {', '.join(details['tmdb_episode_ids'])})"
                    for pair, details in sorted(conflicting_pairs.items())[:12]
                ),
            )
        for season, episode in wanted_pairs:
            subject = {"library": config.get("_library_name"), "rating_key": meta.get("ratingKey"),
                       "title": full_title, "media_type": "tv", "tmdb_id": tmdb_id,
                       "season_number": season, "episode_number": episode}
            mapped = episode in seasons_data.get(season, {}).get("episodes", {})
            if (season, episode) in split_pairs:
                config.setdefault("_native_observations", []).append((subject, "episode_mapping", "split_preserved", True, {}))
            elif (season, episode) in local_bonus_pairs:
                config.setdefault("_native_observations", []).append((
                    subject, "episode_mapping", "local_bonus_material", True,
                    {"existing_metadata_preserved": True},
                ))
            elif (season, episode) in layout_holds:
                config.setdefault("_native_observations", []).append((
                    subject, "episode_mapping", "episode_layout_conflict", False,
                    {**layout_holds[(season, episode)], "existing_metadata_preserved": True,
                     "layout_rule_revision": EPISODE_LAYOUT_RULE_REVISION},
                ))
            elif (season, episode) in conflicting_pairs:
                config.setdefault("_native_observations", []).append(
                    (subject, "episode_mapping", "tmdb_slot_conflict", False, conflicting_pairs[(season, episode)])
                )
            elif (season, episode) in displaced_sources:
                source_season, source_episode = displaced_sources[(season, episode)]
                config.setdefault("_native_observations", []).append((
                    subject, "episode_mapping", "mapped", True,
                    {"source_season_number": source_season, "source_episode_number": source_episode,
                     "binding": "unique_plex_tmdb_guid"},
                ))
            elif (season, episode) in mature_unmapped:
                config.setdefault("_native_observations", []).append((
                    subject, "episode_mapping", "episode_order_unresolved", False, mature_unmapped[(season, episode)],
                ))
            elif mapped or (season, episode) in pending_pairs or (season, episode) in unresolved_pairs:
                reason = "mapped" if mapped else "awaiting_provider_episode" if (season, episode) in pending_pairs else "episode_order_unresolved"
                config.setdefault("_native_observations", []).append((subject, "episode_mapping", reason, mapped, confirmed_catalogue_gaps.get((season, episode), {})))
        metadata_pending_count = len(pending_pairs)
        if pending_pairs:
            metadata_pending_signature = value_fingerprint((tmdb_id, sorted(pending_pairs)))
        if failed_seasons:
            metadata_fetch_failed = True

        episode_filled = 0
        episode_total = 0
        for season in seasons_data.values():
            for episode in season.get("episodes", {}).values():
                for field in episode_fields_to_write:
                    episode_total += 1
                    if episode.get(field) not in (None, "", []):
                        episode_filled += 1

        generated_entry = {
            "match": match_for_meta(meta, mapping_id),
            **new_metadata,
            "seasons": seasons_data,
        }
        expected_fields = [field for field in show_fields_to_write if field != "seasons"]
        filtered_fields = [field for field in expected_fields if field not in ignored_fields]
        show_fields_filled = sum(
            new_metadata.get(field) not in (None, "", []) for field in filtered_fields
        )
        all_filled = show_fields_filled + episode_filled
        all_total = len(filtered_fields) + episode_total
        grand_percent = round((all_filled / all_total) * 100) if all_total else 100
        is_complete = grand_percent >= 70
        result["field_coverage_met"] = is_complete

        metadata_changed = False
        existing_metadata = (existing_yaml_data or {}).get("metadata", {}).get(
            full_title, {}
        )
        merged_entry, diagnostics = merge_generated_metadata(
            existing_metadata,
            generated_entry,
            "show",
            authoritative_seasons=inventory,
            authoritative_episodes=inventory,
        )
        if mode_check(config, "kometa"):
            record_generated_definition(config, meta.get("library_type"), full_title, generated_entry)
            record_kometa_metadata_audit(
                config,
                library=config.get("_library_name") or "Unknown library",
                media_type="TV Show",
                title=full_title,
                existing=existing_metadata,
                generated=generated_entry,
                diagnostics=diagnostics,
                identity=meta,
            )
            metadata_provenance = kometa_provenance_records(
                meta,
                existing=existing_metadata,
                generated=generated_entry,
                merged=merged_entry,
            )
        changes = recursive_season_diff(existing_metadata, merged_entry)
        if existing_metadata and mode_check(config, "kometa"):
            result["kometa_coverage_delta"] = (
                kometa_coverage_delta(existing_metadata, merged_entry)
                if changes else {"new_episodes": 0, "lost_fields": 0}
            )
        if changes:
            consolidated_metadata["metadata"][full_title] = merged_entry
            metadata_changed = True
            if existing_metadata:
                metadata_action = "upgraded"
                if mode_check(config, "kometa"):
                    log_builder_event(
                        "build_metadata_changed", media_type="TV Show",
                        full_title=full_title, percent=grand_percent,
                        tmdb_id=tmdb_id, changes=changes,
                    )
            else:
                if mode_check(config, "kometa"):
                    log_builder_event(
                        "builder_no_existing_metadata", media_type="TV Show",
                        full_title=full_title, tmdb_id=tmdb_id,
                    )
                metadata_action = "downloaded"
        else:
            metadata_action = "skipped"
            if mode_check(config, "kometa"):
                log_builder_event(
                    "builder_no_metadata_changes", media_type="TV Show",
                    full_title=full_title, percent=grand_percent,
                    incomplete_percent=100 - grand_percent,
                )
        if mode_check(config, "plex"):
            log_builder_event(
                "builder_plex_candidate_ready", media_type="TV Show",
                full_title=full_title, percent=grand_percent,
                incomplete_percent=100 - grand_percent,
            )
        diagnostics["fetch_failed"] = len(failed_seasons) + len(unresolved_pairs) + len(conflicting_pairs)
        diagnostics["pending"] = len(pending_pairs)
        log_builder_event(
            "builder_metadata_diagnostics", media_type="TV Show",
            full_title=full_title, diagnostics=diagnostics,
        )
        if metadata_fetch_failed or conflicting_pairs or mature_unmapped or layout_holds:
            reasons = []
            if failed_seasons:
                reasons.append("Season data unavailable: " + ", ".join(map(str, sorted(failed_seasons))))
            if unresolved_pairs:
                reasons.append("Episode mapping unresolved: " + _episode_pair_labels(unresolved_pairs))
            if mature_unmapped:
                reasons.append("Past-airdate Plex episodes need mapping review: " + _episode_pair_labels(mature_unmapped))
            if layout_holds:
                reasons.append("Plex episode file layout differs from TMDb: " + _episode_pair_labels(layout_holds))
            if conflicting_pairs:
                reasons.append("Conflicting TMDb episode records: " + _episode_pair_labels(conflicting_pairs))
            result["metadata_failure_reason"] = " | ".join(reasons)
            metadata_action = "failed" if metadata_fetch_failed else "partial"
            is_complete = False
            result["metadata_episodes_held"] = len(mature_unmapped) + len(conflicting_pairs) + len(layout_holds)
            if conflicting_pairs or layout_holds:
                previous_seasons = existing_metadata.get("seasons", {})
                result["metadata_episodes_updated"] = sum(
                    episode != previous_seasons.get(season, {}).get("episodes", {}).get(number)
                    for season, data in merged_entry.get("seasons", {}).items()
                    for number, episode in data.get("episodes", {}).items()
                    if (season, number) in generated_pairs
                ) if mode_check(config, "kometa") else 0

        if feature_flags.get("dry_run", False):
            log_builder_event(
                "builder_dry_run_metadata", media_type="TV Show", full_title=full_title
            )
        if metadata_changed and not feature_flags.get("dry_run", False):
            await meta_cache_async(cache_key, tmdb_id, title, year, "tv")
            log_builder_event(
                "builder_metadata_cached", media_type="TV Show",
                full_title=full_title, cache_key=cache_key,
            )

    async def process_tv_poster():
        poster_size = 0
        nonlocal poster_action
        if not feature_flags or not feature_flags.get("poster", True):
            result["poster"]["size"] = poster_size
            poster_action = "not_due"
            return
        if preserve_split_show:
            asset_path = get_asset_path(config, meta, asset_type="poster")
            present = bool(asset_path and asset_path.is_file())
            if present:
                try:
                    poster_size = asset_path.stat().st_size
                    existing_assets.add(str(asset_path.resolve()))
                except OSError:
                    present = False
                    poster_size = 0
            if not present:
                _record_artwork_gap(
                    config,
                    "policy_preserved_missing",
                    "TV Show",
                    full_title,
                    "poster",
                    "Split-series preserve policy prevents an ambiguous top-level replacement",
                )
            result["poster"]["size"] = poster_size
            poster_action = "policy_preserved" if present else "policy_missing"
            return
        images = get_meta_field(details, "posters", [], path=["images"])
        provider_attempts: list[dict[str, Any]] = []
        best = await _select_artwork_with_fallback(
            config, meta, images, asset_type="poster", media_type="tv",
            tmdb_id=tmdb_id,
            tvdb_id=tvdb_id or (details.get("external_ids") or {}).get("tvdb_id"),
            session=session,
            canonical_path=details.get("poster_path"),
            canonical_observation=details.get("_metafusion_observation"),
            attempts_out=provider_attempts,
        )
        result.setdefault("artwork_provider_attempts", {})["poster"] = provider_attempts
        candidate_pool = list((best or {}).get("candidate_pool") or [])
        if not best:
            log_builder_event("builder_no_suitable_asset", media_type="TV Show", asset_type="poster", full_title=full_title, extra="")
            existing_path = get_asset_path(config, meta, asset_type="poster")
            preserved = bool(existing_path and existing_path.exists())
            unavailable = any(a.get("status") == "provider_unavailable" for a in provider_attempts)
            _record_artwork_gap(
                config,
                "artwork_preserved" if preserved else "artwork_missing",
                "TV Show",
                full_title,
                "poster",
                "No provider supplied a replacement; existing artwork was preserved"
                if preserved
                else "TMDb, Fanart.tv, Plex, and best-available fallback had no candidate",
                attempts=provider_attempts, destination=existing_path,
            )
            if not unavailable and not feature_flags.get("dry_run", False):
                await meta_cache_async(
                    cache_key, tmdb_id, title, year, "tv",
                    update_timestamp=False, poster_checked=True,
                )
            poster_size = existing_path.stat().st_size if preserved else 0
            if preserved:
                existing_assets.add(str(existing_path.resolve()))
            result["poster"]["size"] = poster_size
            poster_action = "deferred" if unavailable else ("preserved" if preserved else "missing")
            return
        result["artwork_providers"]["poster"] = _candidate_provider(best)
        result["artwork_selection_stages"]["poster"] = best.get("selection_stage")

        await _audit_asset_candidate(
            config, meta, cache_key, best, media_type="TV Show",
            full_title=full_title, asset_type="poster",
            candidate_pool=candidate_pool,
        )

        if feature_flags.get("dry_run", False):
            log_builder_event(
                "builder_dry_run_asset_selected", media_type="TV Show",
                asset_type="poster", full_title=full_title,
                source_path=best.get("file_path"), provider=_provider_label(best),
            )
            result["poster"]["size"] = poster_size
            poster_action = "skipped"
            return

        if not show_path:
            log_builder_event("builder_no_asset_path", media_type="TV Show", full_title=full_title, asset_type="poster", extra="")
            _record_artwork_gap(
                config, "path_invalid", "TV Show", full_title, "poster",
                "Show output directory was not resolved",
            )
            result["poster"]["size"] = poster_size
            poster_action = "failed"
            return

        asset_path = get_asset_path(config, meta, asset_type="poster")
        if asset_path is None:
            log_builder_event("builder_no_asset_path", media_type="TV Show", full_title=full_title, asset_type="poster", extra="")
            _record_artwork_gap(
                config, "path_invalid", "TV Show", full_title, "poster",
                "Poster destination is unavailable or not writable",
            )
            result["poster"]["size"] = poster_size
            poster_action = "failed"
            return

        allowed, protection_status = await protected_asset_destination_async(
            config, cache_key, asset_path, "poster",
            media_type="TV Show", full_title=full_title,
            tmdb_id=tmdb_id,
            source_path=best.get("file_path"),
            automatic_relaxed=bool(best.get("automatic_relaxed")),
        )
        result["artwork_ownership"]["poster"] = protection_status
        if not allowed:
            adopted = await adopt_exact_tmdb_asset(
                config, meta, cache_key, asset_path, best, session,
                protection_status=protection_status,
                media_type="tv", log_media_type="TV Show",
                full_title=full_title, tmdb_id=tmdb_id,
                title=title, year=year, asset_type="poster",
            )
            poster_size = asset_path.stat().st_size if asset_path.exists() else 0
            if asset_path.exists():
                existing_assets.add(str(asset_path.resolve()))
            result["poster"]["size"] = poster_size
            poster_action = (
                "deferred"
                if adopted is None
                else ("adopted" if adopted else "skipped")
            )
            return

        if managed_source_matches(
            protection_status,
            cache_key, best.get("file_path"), asset_path, "poster",
            config=config, media_type="tv",
        ):
            poster_size = asset_path.stat().st_size
            existing_assets.add(str(asset_path.resolve()))
            await meta_cache_async(
                cache_key, tmdb_id, title, year, "tv",
                update_timestamp=False, poster_checked=True,
                poster_average=best.get("vote_average", 0),
                poster_vote_count=best.get("vote_count", best.get("provider_likes", 0)),
                poster_language=best.get("iso_639_1"),
                poster_provider=_candidate_provider(best),
                poster_source_path=best.get("file_path"),
            )
            result["poster"]["size"] = poster_size
            poster_action = "skipped"
            return

        temp_path = _asset_temp_path_or_defer(config, meta)
        if temp_path is None:
            result["poster"]["size"] = (
                asset_path.stat().st_size if asset_path.exists() else 0
            )
            poster_action = "deferred"
            return
        try:
            best, success, status, error, comparison = await _download_and_compare(
                config,
                meta,
                best,
                temp_path,
                asset_path,
                images,
                cache_key=cache_key,
                protection_status=protection_status,
                asset_type="poster",
                media_type="tv",
                tmdb_id=tmdb_id,
                tvdb_id=tvdb_id,
                session=session,
                canonical_path=details.get("poster_path"),
                canonical_observation=details.get("_metafusion_observation"),
            )
            result["artwork_providers"]["poster"] = _candidate_provider(best)
            result["artwork_selection_stages"]["poster"] = best.get(
                "selection_stage"
            )
            if not success:
                log_builder_event(
                    "builder_asset_download_failed", media_type="TV Show", asset_type="poster",
                    full_title=full_title, status=status, error=error,
                    provider=_provider_label(best),
                )
                _record_artwork_gap(
                    config, "provider_failure", "TV Show", full_title, "poster",
                    f"Artwork provider chain failed: {error}",
                )
                poster_action = "failed"
            if comparison is not None:
                should_upgrade, status_code, context = comparison
                stale_days = get_image_upgrade_days(config, "series")
                await _record_asset_observation(
                    cache_key, tmdb_id, title, year, "tv", "poster", best,
                    source_verified=not any((context or {}).get(key) for key in ("cached_quality_rejection", "source_not_fetched")),
                )
                if should_upgrade:
                    asset_path.parent.mkdir(parents=True, exist_ok=True)
                    atomic_replace_file(temp_path, asset_path)
                    if temp_path.exists():
                        temp_path.unlink(missing_ok=True)
                    poster_size = asset_path.stat().st_size if asset_path.exists() else 0
                    asset_checksum = await asyncio.to_thread(sha256_file, asset_path)
                    _mark_asset_verified(
                        config, cache_key, asset_path,
                        media_type="tv", tmdb_id=tmdb_id,
                        asset_type="poster", source_path=best.get("file_path"),
                        checksum=asset_checksum, full_title=full_title,
                        provider=_provider_label(best),
                        identity=meta,
                    )
                    await meta_cache_async(
                        cache_key, tmdb_id, title, year, "tv",
                        poster_average=best.get("vote_average", 0),
                        poster_vote_count=best.get("vote_count", best.get("provider_likes", 0)),
                        poster_language=best.get("iso_639_1"),
                        poster_provider=_candidate_provider(best),
                        poster_source_path=best.get("file_path"),
                        poster_path=str(asset_path.resolve()),
                        poster_checksum=asset_checksum,
                        poster_upgraded=True,
                        update_timestamp=False,
                    )
                    if status_code == "FORCE_UPGRADE_STALE":
                        log_builder_event(
                            "builder_force_upgrade_stale", media_type="TV Show", full_title=full_title, filesize=poster_size,
                            last_upgraded=context.get("last_upgraded"), stale_days=stale_days)
                        poster_action = "upgraded"
                    elif status_code == "NO_EXISTING_ASSET":
                        log_builder_event(
                            "builder_downloading_asset", media_type="TV Show", asset_type="poster",
                            full_title=full_title, filesize=poster_size,
                            provider=_provider_label(best),
                        )
                        poster_action = "downloaded"
                    else:
                        log_builder_event(
                            "builder_asset_upgraded", media_type="TV Show", asset_type="Poster",
                            full_title=full_title, status_code=status_code, context=context,
                            filesize=poster_size, provider=_provider_label(best),
                        )
                        poster_action = "upgraded"
                    existing_assets.add(str(asset_path.resolve()))
                else:
                    poster_size = asset_path.stat().st_size if asset_path.exists() else 0
                    log_asset_status(
                        status_code, media_type="TV Show", asset_type="poster", full_title=full_title,
                        filesize=poster_size, error=context.get("error") if context else None, extra="", season_number=None,
                        context=context,
                    )
                    poster_action = "skipped"
                    if asset_path.exists():
                        existing_assets.add(str(asset_path.resolve()))
        finally:
            if temp_path.exists():
                temp_path.unlink(missing_ok=True)
        result["poster"]["size"] = poster_size

    async def process_tv_background():
        background_size = 0
        nonlocal background_action
        if not feature_flags or not feature_flags.get("background", True):
            result["background"]["size"] = background_size
            background_action = "not_due"
            return
        if preserve_split_show:
            asset_path = get_asset_path(config, meta, asset_type="background")
            present = bool(asset_path and asset_path.is_file())
            if present:
                try:
                    background_size = asset_path.stat().st_size
                    existing_assets.add(str(asset_path.resolve()))
                except OSError:
                    present = False
                    background_size = 0
            if not present:
                _record_artwork_gap(
                    config,
                    "policy_preserved_missing",
                    "TV Show",
                    full_title,
                    "background",
                    "Split-series preserve policy prevents an ambiguous top-level replacement",
                )
            result["background"]["size"] = background_size
            background_action = "policy_preserved" if present else "policy_missing"
            return
        images = get_meta_field(details, "backdrops", [], path=["images"])
        provider_attempts: list[dict[str, Any]] = []
        best = await _select_artwork_with_fallback(
            config, meta, images, asset_type="background", media_type="tv",
            tmdb_id=tmdb_id,
            tvdb_id=tvdb_id or (details.get("external_ids") or {}).get("tvdb_id"),
            session=session,
            canonical_path=details.get("backdrop_path"),
            canonical_observation=details.get("_metafusion_observation"),
            attempts_out=provider_attempts,
        )
        result.setdefault("artwork_provider_attempts", {})["background"] = provider_attempts
        candidate_pool = list((best or {}).get("candidate_pool") or [])
        if not best:
            log_builder_event("builder_no_suitable_asset", media_type="TV Show", asset_type="background", full_title=full_title, extra="")
            existing_path = get_asset_path(config, meta, asset_type="background")
            preserved = bool(existing_path and existing_path.exists())
            unavailable = any(a.get("status") == "provider_unavailable" for a in provider_attempts)
            _record_artwork_gap(
                config,
                "artwork_preserved" if preserved else "artwork_missing",
                "TV Show",
                full_title,
                "background",
                "No provider supplied a replacement; existing artwork was preserved"
                if preserved
                else "TMDb, Fanart.tv, Plex, and best-available fallback had no candidate",
                attempts=provider_attempts, destination=existing_path,
            )
            if not unavailable and not feature_flags.get("dry_run", False):
                await meta_cache_async(
                    cache_key, tmdb_id, title, year, "tv",
                    update_timestamp=False, background_checked=True,
                )
            background_size = existing_path.stat().st_size if preserved else 0
            if preserved:
                existing_assets.add(str(existing_path.resolve()))
            result["background"]["size"] = background_size
            background_action = "deferred" if unavailable else ("preserved" if preserved else "missing")
            return
        result["artwork_providers"]["background"] = _candidate_provider(best)
        result["artwork_selection_stages"]["background"] = best.get("selection_stage")

        await _audit_asset_candidate(
            config, meta, cache_key, best, media_type="TV Show",
            full_title=full_title, asset_type="background",
            candidate_pool=candidate_pool,
        )

        if feature_flags.get("dry_run", False):
            log_builder_event(
                "builder_dry_run_asset_selected", media_type="TV Show",
                asset_type="background", full_title=full_title,
                source_path=best.get("file_path"), provider=_provider_label(best),
            )
            result["background"]["size"] = background_size
            background_action = "skipped"
            return

        if not show_path:
            log_builder_event("builder_no_asset_path", media_type="TV Show", full_title=full_title, asset_type="background", extra="")
            _record_artwork_gap(
                config, "path_invalid", "TV Show", full_title, "background",
                "Show output directory was not resolved",
            )
            result["background"]["size"] = background_size
            background_action = "failed"
            return
    
        asset_path = get_asset_path(config, meta, asset_type="background")
        if asset_path is None:
            log_builder_event("builder_no_asset_path", media_type="TV Show", full_title=full_title, asset_type="background", extra="")
            _record_artwork_gap(
                config, "path_invalid", "TV Show", full_title, "background",
                "Background destination is unavailable or not writable",
            )
            result["background"]["size"] = background_size
            background_action = "failed"
            return

        allowed, protection_status = await protected_asset_destination_async(
            config, cache_key, asset_path, "background",
            media_type="TV Show", full_title=full_title,
            tmdb_id=tmdb_id,
            source_path=best.get("file_path"),
            automatic_relaxed=bool(best.get("automatic_relaxed")),
        )
        result["artwork_ownership"]["background"] = protection_status
        if not allowed:
            adopted = await adopt_exact_tmdb_asset(
                config, meta, cache_key, asset_path, best, session,
                protection_status=protection_status,
                media_type="tv", log_media_type="TV Show",
                full_title=full_title, tmdb_id=tmdb_id,
                title=title, year=year, asset_type="background",
            )
            background_size = asset_path.stat().st_size if asset_path.exists() else 0
            if asset_path.exists():
                existing_assets.add(str(asset_path.resolve()))
            result["background"]["size"] = background_size
            background_action = (
                "deferred"
                if adopted is None
                else ("adopted" if adopted else "skipped")
            )
            return

        if managed_source_matches(
            protection_status,
            cache_key, best.get("file_path"), asset_path, "background",
            config=config, media_type="tv",
        ):
            background_size = asset_path.stat().st_size
            existing_assets.add(str(asset_path.resolve()))
            await meta_cache_async(
                cache_key, tmdb_id, title, year, "tv",
                update_timestamp=False, background_checked=True,
                bg_average=best.get("vote_average", 0),
                background_vote_count=best.get("vote_count", best.get("provider_likes", 0)),
                background_language=best.get("iso_639_1"),
                background_provider=_candidate_provider(best),
                background_source_path=best.get("file_path"),
            )
            result["background"]["size"] = background_size
            background_action = "skipped"
            return
    
        temp_path = _asset_temp_path_or_defer(config, meta)
        if temp_path is None:
            result["background"]["size"] = (
                asset_path.stat().st_size if asset_path.exists() else 0
            )
            background_action = "deferred"
            return
        try:
            best, success, status, error, comparison = await _download_and_compare(
                config,
                meta,
                best,
                temp_path,
                asset_path,
                images,
                cache_key=cache_key,
                protection_status=protection_status,
                asset_type="background",
                media_type="tv",
                tmdb_id=tmdb_id,
                tvdb_id=tvdb_id,
                session=session,
                canonical_path=details.get("backdrop_path"),
                canonical_observation=details.get("_metafusion_observation"),
            )
            result["artwork_providers"]["background"] = _candidate_provider(best)
            result["artwork_selection_stages"]["background"] = best.get(
                "selection_stage"
            )
            if not success:
                log_builder_event(
                    "builder_asset_download_failed", media_type="TV Show", asset_type="background",
                    full_title=full_title, status=status, error=error,
                    provider=_provider_label(best),
                )
                _record_artwork_gap(
                    config, "provider_failure", "TV Show", full_title, "background",
                    f"Artwork provider chain failed: {error}",
                )
                background_action = "failed"
            if comparison is not None:
                should_upgrade, status_code, context = comparison
                stale_days = get_image_upgrade_days(config, "series")
                await _record_asset_observation(
                    cache_key, tmdb_id, title, year, "tv", "background", best,
                    source_verified=not any((context or {}).get(key) for key in ("cached_quality_rejection", "source_not_fetched")),
                )
                if should_upgrade:
                    asset_path.parent.mkdir(parents=True, exist_ok=True)
                    atomic_replace_file(temp_path, asset_path)
                    if temp_path.exists():
                        temp_path.unlink(missing_ok=True)
                    background_size = asset_path.stat().st_size if asset_path.exists() else 0
                    asset_checksum = await asyncio.to_thread(sha256_file, asset_path)
                    _mark_asset_verified(
                        config, cache_key, asset_path,
                        media_type="tv", tmdb_id=tmdb_id,
                        asset_type="background", source_path=best.get("file_path"),
                        checksum=asset_checksum, full_title=full_title,
                        provider=_provider_label(best),
                        identity=meta,
                    )
                    await meta_cache_async(
                        cache_key, tmdb_id, title, year, "tv",
                        bg_average=best.get("vote_average", 0),
                        background_vote_count=best.get("vote_count", best.get("provider_likes", 0)),
                        background_language=best.get("iso_639_1"),
                        background_provider=_candidate_provider(best),
                        background_source_path=best.get("file_path"),
                        background_path=str(asset_path.resolve()),
                        background_checksum=asset_checksum,
                        background_upgraded=True,
                        update_timestamp=False,
                    )
                    if status_code == "FORCE_UPGRADE_STALE":
                        log_builder_event(
                            "builder_force_upgrade_stale", media_type="TV Show", full_title=full_title, filesize=background_size,
                            last_upgraded=context.get("last_upgraded"), stale_days=stale_days)
                        background_action = "upgraded"
                    elif status_code == "NO_EXISTING_ASSET":
                        log_builder_event(
                            "builder_downloading_asset", media_type="TV Show", asset_type="background",
                            full_title=full_title, filesize=background_size,
                            provider=_provider_label(best),
                        )
                        background_action = "downloaded"
                    else:
                        log_builder_event(
                            "builder_asset_upgraded", media_type="TV Show", asset_type="Background",
                            full_title=full_title, status_code=status_code, context=context,
                            filesize=background_size, provider=_provider_label(best),
                        )
                        background_action = "upgraded"
                    existing_assets.add(str(asset_path.resolve()))
                else:
                    background_size = asset_path.stat().st_size if asset_path.exists() else 0
                    log_asset_status(
                        status_code, media_type="TV Show", asset_type="background", full_title=full_title,
                        filesize=background_size, error=context.get("error") if context else None, extra="", season_number=None,
                        context=context,
                    )
                    background_action = "skipped"
                    if asset_path.exists():
                        existing_assets.add(str(asset_path.resolve()))
        finally:
            if temp_path.exists():
                temp_path.unlink(missing_ok=True)
        result["background"]["size"] = background_size
    
    async def process_season_poster(season_info):
        season_poster_size = 0
        season_number = season_info.get("season_number")
        nonlocal season_poster_actions
        if int(season_number) in excluded_seasons:
            season_poster_actions[season_number] = "not_due"
            return
        
        season_details = await get_season_details(season_number) or {}
        images = get_meta_field(season_details, "posters", [], path=["images"])
        source_tmdb_id, source_season_number = season_source(season_number)
        provider_attempts: list[dict[str, Any]] = []
        best = await _select_artwork_with_fallback(
            config, meta, images, asset_type="season", media_type="tv",
            tmdb_id=source_tmdb_id,
            tvdb_id=tvdb_id or (details.get("external_ids") or {}).get("tvdb_id"),
            season_number=source_season_number,
            plex_season_number=season_number,
            session=session,
            canonical_path=season_details.get("poster_path"),
            canonical_observation=season_details.get("_metafusion_observation"),
            attempts_out=provider_attempts,
        )
        candidate_pool = list((best or {}).get("candidate_pool") or [])
        if not best:
            result["season_artwork_attempts"][season_number] = provider_attempts
            log_builder_event(
                "builder_no_suitable_asset_season", media_type="TV Show", asset_type="poster",
                full_title=full_title, season_number=season_number
            )
            existing_path = get_asset_path(
                config, meta, asset_type="season", season_number=season_number
            )
            preserved = bool(existing_path and existing_path.exists())
            unavailable = any(a.get("status") == "provider_unavailable" for a in provider_attempts)
            air_date = season_details.get("air_date", season_info.get("air_date") if season_number not in season_sources else None)
            if not preserved and air_date:
                try:
                    gap_air_dates[str(season_number)] = date.fromisoformat(air_date).isoformat()
                except (TypeError, ValueError):
                    pass
            _record_artwork_gap(
                config,
                "artwork_preserved" if preserved else "artwork_missing",
                "TV Show", full_title,
                f"season {season_number} poster",
                "No provider supplied a replacement; existing artwork was preserved"
                if preserved
                else "TMDb, Fanart.tv, Plex, and best-available fallback had no candidate",
                attempts=provider_attempts, destination=existing_path,
                season_air_date=gap_air_dates.get(str(season_number)),
            )
            season_candidate_sources[int(season_number)] = ""
            if preserved:
                result["season_posters"][season_number] = existing_path.stat().st_size
                existing_assets.add(str(existing_path.resolve()))
            season_poster_actions[season_number] = (
                "deferred" if unavailable else ("preserved" if preserved else "missing")
            )
            return

        result["season_artwork_providers"][season_number] = _candidate_provider(best)
        result["season_artwork_selection_stages"][season_number] = best.get(
            "selection_stage"
        )

        season_candidate_sources[int(season_number)] = str(
            best.get("file_path") or ""
        )

        await _audit_asset_candidate(
            config, meta, cache_key, best, media_type="TV Show",
            full_title=full_title, asset_type="season",
            season_number=season_number,
            candidate_pool=candidate_pool,
        )

        if feature_flags.get("dry_run", False):
            log_builder_event(
                "builder_dry_run_asset_selected", media_type="TV Show",
                asset_type=f"season {season_number} poster", full_title=full_title,
                source_path=best.get("file_path"), provider=_provider_label(best),
            )
            result["season_posters"][season_number] = season_poster_size
            season_poster_actions[season_number] = "skipped"
            return

        if not show_path:
            log_builder_event("builder_no_asset_path_season", media_type="TV Show", full_title=full_title, season_number=season_number)
            _record_artwork_gap(
                config, "path_invalid", "TV Show", full_title,
                f"season {season_number} poster", "Show output directory was not resolved",
            )
            season_poster_actions[season_number] = "failed"
            return

        asset_path = get_asset_path(config, meta, asset_type="season", season_number=season_number)
        if asset_path is None:
            log_builder_event("builder_no_asset_path_season", media_type="TV Show", full_title=full_title, season_number=season_number)
            _record_artwork_gap(
                config, "path_invalid", "TV Show", full_title,
                f"season {season_number} poster",
                "Season destination is unavailable or not writable",
            )
            season_poster_actions[season_number] = "failed"
            return

        allowed, protection_status = await protected_asset_destination_async(
            config, cache_key, asset_path, "season",
            media_type="TV Show", full_title=full_title, season_number=season_number,
            tmdb_id=tmdb_id,
            source_path=best.get("file_path"),
            automatic_relaxed=bool(best.get("automatic_relaxed")),
        )
        result["season_artwork_ownership"][season_number] = protection_status
        if not allowed:
            adopted = await adopt_exact_tmdb_asset(
                config, meta, cache_key, asset_path, best, session,
                protection_status=protection_status,
                media_type="tv", log_media_type="TV Show",
                full_title=full_title, tmdb_id=tmdb_id,
                title=title, year=year, asset_type="season",
                season_number=season_number,
            )
            season_poster_size = asset_path.stat().st_size if asset_path.exists() else 0
            if asset_path.exists():
                existing_assets.add(str(asset_path.resolve()))
            result["season_posters"][season_number] = season_poster_size
            season_poster_actions[season_number] = (
                "deferred"
                if adopted is None
                else ("adopted" if adopted else "skipped")
            )
            return

        if managed_source_matches(
            protection_status,
            cache_key,
            best.get("file_path"),
            asset_path,
            "season",
            season_number=season_number,
            config=config,
            media_type="tv",
        ):
            season_poster_size = asset_path.stat().st_size
            existing_assets.add(str(asset_path.resolve()))
            await meta_cache_async(
                cache_key, tmdb_id, title, year, "tv",
                update_timestamp=False, season_number=season_number,
                season_average=best.get("vote_average", 0),
                season_vote_count=best.get("vote_count", best.get("provider_likes", 0)),
                season_language=best.get("iso_639_1"),
                season_provider=_candidate_provider(best),
                season_source_path=best.get("file_path"),
            )
            result["season_posters"][season_number] = season_poster_size
            season_poster_actions[season_number] = "skipped"
            return

        temp_path = _asset_temp_path_or_defer(config, meta)
        if temp_path is None:
            result["season_posters"][season_number] = (
                asset_path.stat().st_size if asset_path.exists() else 0
            )
            season_poster_actions[season_number] = "deferred"
            return
        try:
            best, success, status, error, comparison = await _download_and_compare(
                config,
                meta,
                best,
                temp_path,
                asset_path,
                images,
                cache_key=cache_key,
                protection_status=protection_status,
                asset_type="season",
                media_type="tv",
                tmdb_id=source_tmdb_id,
                tvdb_id=tvdb_id or (details.get("external_ids") or {}).get("tvdb_id"),
                season_number=source_season_number,
                plex_season_number=season_number,
                session=session,
                canonical_path=season_details.get("poster_path"),
                canonical_observation=season_details.get("_metafusion_observation"),
            )
            result["season_artwork_providers"][season_number] = _candidate_provider(
                best
            )
            result["season_artwork_selection_stages"][season_number] = best.get(
                "selection_stage"
            )
            if not success:
                log_builder_event(
                    "builder_asset_download_failed_season", media_type="TV Show", asset_type="poster",
                    full_title=full_title, season_number=season_number, status=status,
                    error=error, provider=_provider_label(best),
                )
                _record_artwork_gap(
                    config, "provider_failure", "TV Show", full_title,
                    f"season {season_number} poster",
                    f"Artwork provider chain failed: {error}",
                )
                season_poster_actions[season_number] = "failed"
            if comparison is not None:
                should_upgrade, status_code, context = comparison
                stale_days = get_image_upgrade_days(config, "season")
                await _record_asset_observation(
                    cache_key, tmdb_id, title, year, "tv", "season", best,
                    season_number=season_number,
                    source_verified=not any((context or {}).get(key) for key in ("cached_quality_rejection", "source_not_fetched")),
                )
                if should_upgrade:
                    asset_path.parent.mkdir(parents=True, exist_ok=True)
                    atomic_replace_file(temp_path, asset_path)
                    if temp_path.exists():
                        temp_path.unlink(missing_ok=True)
                    season_poster_size = asset_path.stat().st_size if asset_path.exists() else 0
                    asset_checksum = await asyncio.to_thread(sha256_file, asset_path)
                    _mark_asset_verified(
                        config, cache_key, asset_path,
                        media_type="tv", tmdb_id=tmdb_id,
                        asset_type="season", source_path=best.get("file_path"),
                        season_number=season_number, checksum=asset_checksum,
                        full_title=full_title, provider=_provider_label(best),
                        identity=meta,
                    )
                    await meta_cache_async(
                        cache_key, tmdb_id, title, year, "tv",
                        season_number=season_number,
                        season_average=best.get("vote_average", 0),
                        season_vote_count=best.get("vote_count", best.get("provider_likes", 0)),
                        season_language=best.get("iso_639_1"),
                        season_provider=_candidate_provider(best),
                        season_source_path=best.get("file_path"),
                        season_path=str(asset_path.resolve()),
                        season_checksum=asset_checksum,
                        season_upgraded=season_number,
                        update_timestamp=False,
                    )
                    if status_code == "FORCE_UPGRADE_STALE_SEASON":
                        log_builder_event(
                            "builder_force_upgrade_stale_season", media_type="TV Show", full_title=full_title,
                            season_number=season_number, filesize=season_poster_size, last_upgraded=context.get("last_upgraded"),
                            stale_days=stale_days)
                        season_poster_actions[season_number] = "upgraded"
                    elif status_code == "NO_EXISTING_ASSET_SEASON":
                        log_builder_event(
                            "builder_downloading_asset_season", media_type="TV Show", asset_type="poster",
                            full_title=full_title, season_number=season_number,
                            filesize=season_poster_size, provider=_provider_label(best),
                        )
                        season_poster_actions[season_number] = "downloaded"
                    else:
                        log_builder_event(
                            "builder_asset_upgraded_season", media_type="TV Show", asset_type="poster",
                            full_title=full_title, season_number=season_number, status_code=status_code, context=context,
                            filesize=season_poster_size, provider=_provider_label(best),
                        )
                        season_poster_actions[season_number] = "upgraded" 
                    existing_assets.add(str(asset_path.resolve()))
                else:
                    season_poster_size = asset_path.stat().st_size if asset_path.exists() else 0
                    log_asset_status(
                        status_code, media_type="TV Show", asset_type="poster", full_title=full_title,
                        filesize=season_poster_size, error=context.get("error") if context else None, extra="", season_number=season_number,
                        context=context,
                    )
                    season_poster_actions[season_number] = "skipped"
                    if asset_path.exists():
                        existing_assets.add(str(asset_path.resolve()))
        finally:
            if temp_path.exists():
                temp_path.unlink(missing_ok=True)
        result["season_posters"][season_number] = season_poster_size
    
    artwork_operations: list[Callable[[], Awaitable[None]]] = [
        process_tv_poster,
        process_tv_background,
    ]
    if use_season_artwork:
        for season_info in artwork_season_infos:
            season_number = season_info.get("season_number")
            if season_number is not None:
                artwork_operations.append(
                    partial(process_season_poster, season_info)
                )

    await bounded_callables(
        artwork_operations,
        config=config,
    )
    if (
        use_season_artwork
        and not feature_flags.get("dry_run", False)
        and "_repair_seasons" not in config
        and meta.get("child_inventory_complete", True)
        and "_premiere_seasons" not in config
        and not {"failed", "deferred"}.intersection(
            season_poster_actions.values()
        )
    ):
        await meta_cache_async(
            cache_key, tmdb_id, title, year, "tv",
            update_timestamp=False, season_checked=True, season_gap_air_dates=gap_air_dates,
            season_candidate_fingerprint="|".join(
                f"{number}:{source}"
                for number, source in sorted(season_candidate_sources.items())
            ),
            season_missing_count=sum(
                action == "missing" for action in season_poster_actions.values()
            ),
        )

    if config.get("_premiere_seasons") and feature_flags.get("season") and not feature_flags.get("dry_run"):
        # Consume only finished premiere checks; retain other dates and the full-season clock.
        remaining = dict(season_state.get("season_gap_air_dates") or {})
        for number in config["_premiere_seasons"]:
            if number not in plex_season_numbers or season_poster_actions.get(number) in {
                "downloaded", "upgraded", "skipped", "adopted", "missing", "preserved", "not_due",
            }:
                remaining.pop(str(number), None)
                revised = gap_air_dates.get(str(number))
                if revised and revised > datetime.now(timezone.utc).date().isoformat():
                    remaining[str(number)] = revised
        if remaining != season_state.get("season_gap_air_dates"):
            await meta_cache_async(cache_key, tmdb_id, title, year, "tv", update_timestamp=False,
                                   season_gap_air_dates=remaining)

    recoveries = {}
    for (season, episode), receipt in episode_receipts.items():
        published = seasons_data.get(season, {}).get("episodes", {}).get(episode, {})
        proof = {field: published[field] for field in ("title", "summary", "originally_available") if published.get(field)}
        if proof:
            recoveries[season, episode] = receipt, proof
    return {
        "percent": grand_percent,
        "incomplete_percent": 100 - grand_percent,
        "is_complete": is_complete,
        "metadata_action": metadata_action,
        "metadata_changes": changes,
        "poster_action": poster_action,
        "background_action": background_action,
        "seasons": seasons_data,
        "season_poster_actions": season_poster_actions,
        "metadata_pending_count": metadata_pending_count,
        "metadata_pending_signature": metadata_pending_signature,
        "_episode_recoveries": recoveries,
        "_episode_recovery_title": full_title,
        "plex_candidate": (
            tv_plex_candidate(
                new_metadata,
                plex_seasons,
                countries=[] if preserve_split_show else countries,
            ) | ({"_count_episode_writes": True} if result.get("metadata_episodes_held") else {})
            if run_metadata else None
        ),
        "_metadata_provenance": metadata_provenance,
        **result
    }
