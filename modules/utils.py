import asyncio
import datetime
import hashlib
import logging
import os
import re
import tempfile
import uuid
from io import BytesIO
from pathlib import Path
from urllib.parse import urlsplit

from helper.artwork_limits import fit_artwork_bytes
from helper.cache import load_cache
from helper.concurrency import CircuitOpenError, runtime_slot
from helper.config import mode_check
from helper.io import atomic_write_bytes, sha256_file
from helper.runtime import ensure_storage_available
from helper.state_db import (
    StateDatabaseError,
    load_artwork_analysis,
    save_artwork_analysis,
)
from helper.tmdb import tmdb_api_request

_CACHE_ENTRY_UNSET = object()
_ARTWORK_ANALYSIS_MEMORY = {}
_ARTWORK_QUALITY_MARGIN = 1.0
_ARTWORK_DIMENSION_AREA_GAIN = 1.10
_UNORDERED_METADATA_LIST_FIELDS = {
    "collection",
    "country",
    "director",
    "genre",
    "label",
    "producer",
    "writer",
}


def _artwork_content_analysis(image):
    analysis = image.get("content_analysis")
    provider = str(image.get("provider") or "tmdb").lower()
    source_path = image.get("file_path")
    if analysis is None and source_path:
        analysis_key = (provider, str(source_path))
        if analysis_key not in _ARTWORK_ANALYSIS_MEMORY:
            try:
                _ARTWORK_ANALYSIS_MEMORY[analysis_key] = load_artwork_analysis(
                    provider, source_path
                )
            except Exception:
                _ARTWORK_ANALYSIS_MEMORY[analysis_key] = None
        analysis = _ARTWORK_ANALYSIS_MEMORY.get(analysis_key)
    return analysis if isinstance(analysis, dict) else None


def _md5_file(path):
    digest = hashlib.md5()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()

def smart_meta_update(existing_metadata, new_metadata, exclude_fields=None):
    if exclude_fields is None:
        exclude_fields = {"last_updated", "cache_key", "poster_average", "season_average", "background_average"}
    changed_fields = []
    for key, new_value in new_metadata.items():
        if key in exclude_fields:
            continue
        existing_value = existing_metadata.get(key)
        if isinstance(new_value, list):
            def normalize_list(lst):
                return sorted([
                    str(item).strip()
                    for item in lst if item not in (None, "", [])
                ])
            normalized_existing = normalize_list(existing_value if isinstance(existing_value, list) else [])
            normalized_new = normalize_list(new_value)
            if normalized_existing != normalized_new:
                changed_fields.append(key)
        elif isinstance(new_value, dict):
            if not isinstance(existing_value, dict):
                changed_fields.append(key)
            else:
                nested_changes = smart_meta_update(
                    existing_value,
                    new_value,
                    exclude_fields=exclude_fields,
                )
                if nested_changes:
                    changed_fields.append(key)
        else:
            if str(existing_value or "").strip() != str(new_value or "").strip():
                changed_fields.append(key)
    return changed_fields

def get_meta_field(data, field, default=None, path=None):
    try:
        if path:
            for key in path:
                data = data.get(key, {})
        return data.get(field, default)
    except Exception:
        return default

def _unordered_metadata_values(values):
    """Return a deterministic set-like view of a Kometa tag list."""
    normalized = {
        str(value).strip()
        for value in values
        if value not in (None, "", []) and str(value).strip()
    }
    return sorted(normalized, key=lambda value: (value.casefold(), value))


def recursive_season_diff(old, new, path="", _field=None):
    """Return deterministic semantic changes for nested Kometa metadata.

    Kometa tag fields are set-like: provider ordering and duplicate entries do
    not change their meaning. Other lists retain positional comparison so an
    ordering change remains visible where sequence can be significant.
    """
    changes = []

    def strip_indices(p):
        return re.sub(r"\[\d+\]", "", p)

    if isinstance(old, dict) and isinstance(new, dict):
        all_keys = sorted(set(old.keys()) | set(new.keys()), key=str)
        for k in all_keys:
            new_path = f"{path}['{k}']" if path else f"['{k}']"
            if k not in old or k not in new:
                changes.append(strip_indices(new_path))
            else:
                changes.extend(
                    recursive_season_diff(old[k], new[k], new_path, _field=str(k))
                )
    elif isinstance(old, list) and isinstance(new, list):
        field = str(_field or "").removesuffix(".sync")
        if field in _UNORDERED_METADATA_LIST_FIELDS:
            return (
                []
                if _unordered_metadata_values(old) == _unordered_metadata_values(new)
                else [strip_indices(path)]
            )
        min_len = min(len(old), len(new))
        for i in range(min_len):
            new_path = f"{path}[{i}]"
            changes.extend(
                recursive_season_diff(old[i], new[i], new_path, _field=_field)
            )
        if len(old) != len(new):
            changes.append(strip_indices(path))
    else:
        if old != new:
            changes.append(strip_indices(path))
    return list(dict.fromkeys(changes))


def artwork_quality_score(
    config,
    image,
    *,
    asset_type="poster",
    preferred_language=None,
):
    """Score TMDb artwork deterministically without requiring image downloads."""
    section_name = {
        "poster": "poster_set",
        "season": "season_set",
        "background": "background_set",
    }.get(asset_type, "poster_set")
    settings = config.get(section_name, {})
    analysis = _artwork_content_analysis(image)
    width = max(
        0,
        int(
            (analysis or {}).get("width")
            or image.get("width")
            or 0
        ),
    )
    height = max(
        0,
        int(
            (analysis or {}).get("height")
            or image.get("height")
            or 0
        ),
    )
    provider_rating = artwork_provider_rating(image)
    vote = provider_rating["average"]
    target_width = max(1, int(settings.get("max_width") or width or 1))
    target_height = max(1, int(settings.get("max_height") or height or 1))
    target_area = target_width * target_height
    resolution = min(1.0, (width * height) / target_area) * 45.0
    vote_score = (vote / 10.0) * 35.0
    target_ratio = 16 / 9 if asset_type == "background" else 2 / 3
    actual_ratio = width / height if height else 0.0
    ratio_error = abs(actual_ratio - target_ratio) / target_ratio if actual_ratio else 1.0
    aspect = max(0.0, 1.0 - min(1.0, ratio_error)) * 10.0
    language = image.get("iso_639_1")
    if preferred_language is None or language == preferred_language:
        language_score = 10.0
    elif language in config.get("tmdb", {}).get("fallback", []):
        language_score = 7.0
    elif language in (None, ""):
        language_score = 4.0
    else:
        language_score = 0.0
    content_score = 0.0
    blank_penalty = 0.0
    perceptual_hash = None
    if isinstance(analysis, dict):
        perceptual_hash = analysis.get("perceptual_hash")
        if analysis.get("blank"):
            blank_penalty = 100.0
        else:
            # Edge variance grows quickly. A logarithmic curve prevents one very
            # noisy image from overwhelming language, aspect, and provider votes.
            sharpness = max(0.0, float(analysis.get("sharpness") or 0.0))
            content_score = min(8.0, 1.5 * (sharpness + 1.0) ** 0.25)
    total = round(
        max(
            0.0,
            min(
                100.0,
                resolution + vote_score + aspect + language_score
                + content_score - blank_penalty,
            ),
        ),
        2,
    )
    return {
        "score": total,
        "resolution": round(resolution, 2),
        "vote": round(vote_score, 2),
        "aspect": round(aspect, 2),
        "language": round(language_score, 2),
        "content": round(content_score, 2),
        "blank_penalty": round(blank_penalty, 2),
        "perceptual_hash": perceptual_hash,
        "validated_width": width if analysis else None,
        "validated_height": height if analysis else None,
        "provider_average": provider_rating["average"],
        "provider_count": provider_rating["count"],
        "provider_confidence": provider_rating["confidence"],
    }


def artwork_provider_rating(image):
    """Expose the raw provider rating with supporting engagement confidence."""
    average = max(0.0, min(10.0, float(image.get("vote_average") or 0)))
    raw_count = image.get("vote_count")
    if raw_count is None:
        raw_count = image.get("provider_likes")
    try:
        count = max(0, int(float(raw_count or 0)))
    except (TypeError, ValueError):
        count = 0
    confidence = count / (count + 5.0) if count else 0.0
    return {
        "average": round(average, 4),
        "count": count,
        "confidence": round(confidence, 4),
    }


def _upgrade_quality_comparison(
    config,
    asset_path,
    new_image_data,
    cached,
    *,
    asset_type,
    existing_width,
    existing_height,
    average_key,
    count_key,
    provider_key,
    source_key,
    language_key,
):
    preferred_language = str(
        config.get("tmdb", {}).get("language") or "en-US"
    ).split("-", 1)[0].lower()
    cached_average = float(cached.get(average_key) or 0)
    candidate_language = new_image_data.get("iso_639_1")
    existing_image = {
        "provider": cached.get(provider_key) or "tmdb",
        "file_path": cached.get(source_key) or str(asset_path),
        "width": existing_width,
        "height": existing_height,
        "vote_average": cached_average,
        "vote_count": cached.get(count_key, 0),
        # Older state did not retain language. Treat it as equal to the new
        # candidate so an unknown historical value cannot manufacture a gain.
        "iso_639_1": cached.get(language_key, candidate_language),
    }
    new_quality = artwork_quality_score(
        config,
        new_image_data,
        asset_type=asset_type,
        preferred_language=preferred_language,
    )
    existing_quality = artwork_quality_score(
        config,
        existing_image,
        asset_type=asset_type,
        preferred_language=preferred_language,
    )
    new_width = int(
        new_quality.get("validated_width") or new_image_data.get("width") or 0
    )
    new_height = int(
        new_quality.get("validated_height") or new_image_data.get("height") or 0
    )
    existing_area = max(1, existing_width * existing_height)
    new_area = max(0, new_width * new_height)
    quality_delta = round(new_quality["score"] - existing_quality["score"], 2)
    new_rating = artwork_provider_rating(new_image_data)
    existing_rating = artwork_provider_rating(existing_image)
    provider_delta = round(new_rating["average"] - existing_rating["average"], 4)
    provider_count_delta = new_rating["count"] - existing_rating["count"]
    provider_count_tiebreak = (
        0 <= provider_delta <= 0.5 and provider_count_delta > 0
    )
    return {
        "new_width": new_width,
        "new_height": new_height,
        "existing_width": existing_width,
        "existing_height": existing_height,
        "new_quality": new_quality,
        "existing_quality": existing_quality,
        "new_quality_score": new_quality["score"],
        "existing_quality_score": existing_quality["score"],
        "quality_delta": quality_delta,
        "provider_delta": provider_delta,
        "provider_count_delta": provider_count_delta,
        "provider_count_tiebreak": provider_count_tiebreak,
        "quality_improved": quality_delta >= _ARTWORK_QUALITY_MARGIN,
        "quality_not_worse": quality_delta >= 0,
        "provider_improved": provider_delta > 0 or provider_count_tiebreak,
        "provider_not_worse": provider_delta >= 0,
        "dimensions_no_worse": (
            new_width >= existing_width and new_height >= existing_height
        ),
        "material_dimension_gain": (
            new_width >= existing_width
            and new_height >= existing_height
            and new_area >= existing_area * _ARTWORK_DIMENSION_AREA_GAIN
        ),
        "aspect_not_worse": (
            float(new_quality["aspect"]) >= float(existing_quality["aspect"])
        ),
        "candidate_valid": not bool(new_quality.get("blank_penalty")),
    }


def _quality_guard_decision(
    comparison,
    *,
    new_votes,
    cached_votes,
    vote_relaxed,
    vote_threshold,
    stale,
    season=False,
):
    suffix = "_SEASON" if season else ""
    no_score = float(new_votes or 0) == 0
    meets_vote_floor = no_score or float(new_votes) >= float(vote_relaxed)
    strict_no_downgrade = all(
        comparison[key]
        for key in (
            "candidate_valid",
            "quality_not_worse",
            "provider_not_worse",
            "dimensions_no_worse",
            "aspect_not_worse",
        )
    )
    if stale:
        if meets_vote_floor and strict_no_downgrade:
            return True, f"FORCE_UPGRADE_STALE{suffix}"
        return False, f"STALE_CANDIDATE_DOWNGRADE{suffix}"

    quality_upgrade = meets_vote_floor and comparison["quality_improved"]
    dimension_upgrade = (
        meets_vote_floor
        and comparison["quality_not_worse"]
        and comparison["provider_not_worse"]
        and comparison["aspect_not_worse"]
        and comparison["material_dimension_gain"]
    )
    provider_upgrade = (
        meets_vote_floor
        and comparison["quality_not_worse"]
        and comparison["provider_improved"]
        and comparison["dimensions_no_worse"]
        and comparison["aspect_not_worse"]
    )
    if not (
        comparison["candidate_valid"]
        and (quality_upgrade or dimension_upgrade or provider_upgrade)
    ):
        return False, f"QUALITY_GUARD_REJECTED{suffix}"
    if float(cached_votes or 0) < float(vote_threshold) <= float(new_votes or 0):
        return True, f"UPGRADE_THRESHOLD{suffix}"
    if (
        float(cached_votes or 0) < float(vote_relaxed)
        <= float(new_votes or 0)
        < float(vote_threshold)
    ):
        return True, f"UPGRADE_RELAXED{suffix}"
    if float(new_votes or 0) > float(cached_votes or 0) or provider_upgrade:
        return True, f"UPGRADE_VOTES{suffix}"
    if dimension_upgrade:
        if season and no_score and float(cached_votes or 0) == 0:
            return True, "UPGRADE_ZERO_VOTE_SEASON"
        return True, f"UPGRADE_DIMENSIONS{suffix}"
    return True, f"UPGRADE_QUALITY{suffix}"


def artwork_candidate_explanations(
    config,
    images,
    selected,
    *,
    asset_type="poster",
    preferred_language=None,
    limit=3,
):
    """Explain why the highest-scoring rejected artwork candidates lost."""
    if not selected or not images or limit <= 0:
        return []
    section_name = {
        "poster": "poster_set",
        "season": "season_set",
        "background": "background_set",
    }.get(asset_type, "poster_set")
    settings = config.get(section_name, {})
    selected_quality = artwork_quality_score(
        config,
        selected,
        asset_type=asset_type,
        preferred_language=preferred_language,
    )
    selected_path = str(selected.get("file_path") or "")
    selected_language = selected.get("iso_639_1")
    minimum_width = max(0, int(settings.get("min_width") or 0))
    minimum_height = max(0, int(settings.get("min_height") or 0))
    relaxed_vote = max(0.0, float(settings.get("vote_relaxed") or 0))
    rejected = []

    for image in images:
        if image is selected or (
            selected_path and str(image.get("file_path") or "") == selected_path
        ):
            continue
        quality = artwork_quality_score(
            config,
            image,
            asset_type=asset_type,
            preferred_language=preferred_language,
        )
        width = max(0, int(image.get("width") or 0))
        height = max(0, int(image.get("height") or 0))
        vote = max(0.0, float(image.get("vote_average") or 0))
        language = image.get("iso_639_1")
        reasons = []
        if preferred_language and language != preferred_language:
            if selected_language == preferred_language:
                reasons.append("lower language priority")
            elif language not in config.get("tmdb", {}).get("fallback", []):
                reasons.append("outside configured language fallback")
        if width < minimum_width or height < minimum_height:
            reasons.append("below minimum dimensions")
        if vote < relaxed_vote:
            reasons.append("below relaxed vote threshold")
        if quality["aspect"] < selected_quality["aspect"]:
            reasons.append("less suitable aspect ratio")
        if quality["resolution"] < selected_quality["resolution"]:
            reasons.append("lower resolution contribution")
        if quality["vote"] < selected_quality["vote"]:
            reasons.append("lower provider-score contribution")
        if quality["score"] < selected_quality["score"]:
            reasons.append("lower overall quality score")
        if quality.get("blank_penalty"):
            reasons.append("cached blank-image detection")
        if (
            quality.get("perceptual_hash")
            and quality.get("perceptual_hash")
            == selected_quality.get("perceptual_hash")
        ):
            reasons.append("visually duplicates the selected artwork")
        if not reasons:
            reasons.append("lost deterministic selection tie-break")
        rejected.append(
            {
                "language": language or "untagged",
                "width": width,
                "height": height,
                "vote": vote,
                "quality_score": quality["score"],
                "quality_components": quality,
                "reasons": reasons,
            }
        )

    rejected.sort(
        key=lambda candidate: (
            float(candidate["quality_score"]),
            float(candidate["vote"]),
            int(candidate["width"]) * int(candidate["height"]),
        ),
        reverse=True,
    )
    return rejected[: int(limit)]


def artwork_candidate_acceptable(config, image, *, asset_type="poster"):
    """Return whether a provider candidate meets the configured hard dimensions."""
    if not image or not image.get("file_path"):
        return False
    section_name = {
        "poster": "poster_set",
        "season": "season_set",
        "background": "background_set",
    }.get(asset_type, "poster_set")
    settings = config.get(section_name, {})
    try:
        width = int(image.get("width") or 0)
        height = int(image.get("height") or 0)
        minimum_width = int(settings.get("min_width") or 0)
        minimum_height = int(settings.get("min_height") or 0)
    except (TypeError, ValueError):
        return False
    analysis = _artwork_content_analysis(image)
    if analysis:
        if analysis.get("blank"):
            return False
        width = int(analysis.get("width") or width)
        height = int(analysis.get("height") or height)
    return width >= minimum_width and height >= minimum_height


def _artwork_quality_key(config, image, asset_type, preferred_language=None):
    score = artwork_quality_score(
        config,
        image,
        asset_type=asset_type,
        preferred_language=preferred_language,
    )["score"]
    return (
        score,
        float(image.get("vote_average") or 0),
        artwork_provider_rating(image)["count"],
        int(image.get("width") or 0) * int(image.get("height") or 0),
        str(image.get("file_path") or ""),
    )

def get_best_poster(
    config, images, preferred_language="en", fallback=None, prefer_vote=None, max_width=None,
    max_height=None, relaxed_vote=None, min_width=None, min_height=None,
):
    if not images:
        return None
    if fallback is None:
        fallback = config["tmdb"].get("fallback", [])
    if isinstance(fallback, str):
        fallback = [fallback]
    else:
        fallback = list(fallback or [])
    for val in (None, ""):
        if val not in fallback:
            fallback.append(val)
    language_priority = [preferred_language] + fallback
    poster_sel = config["poster_set"]
    default_sel = poster_sel

    prefer_vote = prefer_vote if prefer_vote is not None else poster_sel.get("prefer_vote", default_sel.get("prefer_vote", 0))
    max_width = max_width if max_width is not None else poster_sel.get("max_width", default_sel.get("max_width", 0))
    max_height = max_height if max_height is not None else poster_sel.get("max_height", default_sel.get("max_height", 0))
    relaxed_vote = relaxed_vote if relaxed_vote is not None else poster_sel.get("vote_relaxed", default_sel.get("vote_relaxed", 0))
    min_width = min_width if min_width is not None else poster_sel.get("min_width", default_sel.get("min_width", 0))
    min_height = min_height if min_height is not None else poster_sel.get("min_height", default_sel.get("min_height", 0))
    
    for lang in language_priority:
        language_filtered = [img for img in images if img.get("iso_639_1") == lang]
        if not language_filtered:
            continue
        filtered = [
            img for img in language_filtered
            if img.get("vote_average", 0) >= prefer_vote and
               img.get("width", 0) >= max_width and
               img.get("height", 0) >= max_height
        ]
        if filtered:
            best = max(filtered, key=lambda x: _artwork_quality_key(config, x, "poster", preferred_language))
            return best
        filtered = [
            img for img in language_filtered
            if img.get("vote_average", 0) >= relaxed_vote and
               img.get("width", 0) >= min_width and
               img.get("height", 0) >= min_height
        ]
        if filtered:
            best = max(filtered, key=lambda x: _artwork_quality_key(config, x, "poster", preferred_language))
            return best
        filtered = [
            img for img in language_filtered
            if img.get("width", 0) >= min_width and img.get("height", 0) >= min_height
        ]
        if filtered:
            best = max(filtered, key=lambda x: _artwork_quality_key(config, x, "poster", preferred_language))
            return best

    return max(
        images,
        key=lambda x: _artwork_quality_key(config, x, "poster", preferred_language),
    )

def get_best_season(
    config, images, preferred_language="en", fallback=None, prefer_vote=None, max_width=None,
    max_height=None, relaxed_vote=None, min_width=None, min_height=None,
):
    if not images:
        return None
    if fallback is None:
        fallback = config["tmdb"].get("fallback", [])
    if isinstance(fallback, str):
        fallback = [fallback]
    else:
        fallback = list(fallback or [])
    for val in (None, ""):
        if val not in fallback:
            fallback.append(val)
    language_priority = [preferred_language] + fallback
    season_sel = config["season_set"]
    default_sel = season_sel

    prefer_vote = prefer_vote if prefer_vote is not None else season_sel.get("prefer_vote", default_sel.get("prefer_vote", 0))
    max_width = max_width if max_width is not None else season_sel.get("max_width", default_sel.get("max_width", 0))
    max_height = max_height if max_height is not None else season_sel.get("max_height", default_sel.get("max_height", 0))
    relaxed_vote = relaxed_vote if relaxed_vote is not None else season_sel.get("vote_relaxed", default_sel.get("vote_relaxed", 0))
    min_width = min_width if min_width is not None else season_sel.get("min_width", default_sel.get("min_width", 0))
    min_height = min_height if min_height is not None else season_sel.get("min_height", default_sel.get("min_height", 0))

    for lang in language_priority:
        language_filtered = [img for img in images if img.get("iso_639_1") == lang]
        if not language_filtered:
            continue
        filtered = [
            img for img in language_filtered
            if img.get("vote_average", 0) >= prefer_vote and
               img.get("width", 0) >= max_width and
               img.get("height", 0) >= max_height
        ]
        if filtered:
            best = max(filtered, key=lambda x: _artwork_quality_key(config, x, "season", preferred_language))
            return best
        filtered = [
            img for img in language_filtered
            if img.get("vote_average", 0) >= relaxed_vote and
               img.get("width", 0) >= min_width and
               img.get("height", 0) >= min_height
        ]
        if filtered:
            best = max(filtered, key=lambda x: _artwork_quality_key(config, x, "season", preferred_language))
            return best
        filtered = [
            img for img in language_filtered
            if img.get("width", 0) >= min_width and img.get("height", 0) >= min_height
        ]
        if filtered:
            best = max(filtered, key=lambda x: _artwork_quality_key(config, x, "season", preferred_language))
            return best

    return max(
        images,
        key=lambda x: _artwork_quality_key(config, x, "season", preferred_language),
    )

def get_best_background(
    config, images, prefer_vote=None, max_width=None, max_height=None, relaxed_vote=None,
    min_width=None, min_height=None
):
    if not images:
        return None
    
    bg_sel = config["background_set"]
    default_sel = bg_sel
        
    prefer_vote = prefer_vote if prefer_vote is not None else bg_sel.get("prefer_vote", default_sel.get("prefer_vote", 0))
    max_width = max_width if max_width is not None else bg_sel.get("max_width", default_sel.get("max_width", 0))
    max_height = max_height if max_height is not None else bg_sel.get("max_height", default_sel.get("max_height", 0))
    relaxed_vote = relaxed_vote if relaxed_vote is not None else bg_sel.get("vote_relaxed", default_sel.get("vote_relaxed", 0))
    min_width = min_width if min_width is not None else bg_sel.get("min_width", default_sel.get("min_width", 0))
    min_height = min_height if min_height is not None else bg_sel.get("min_height", default_sel.get("min_height", 0))
    
    filtered = [
        img for img in images
        if img.get("vote_average", 0) >= prefer_vote and
           img.get("width", 0) >= max_width and
           img.get("height", 0) >= max_height
    ]
    if filtered:
        best = max(filtered, key=lambda x: _artwork_quality_key(config, x, "background"))
        return best 
    filtered = [
        img for img in images
        if img.get("vote_average", 0) >= relaxed_vote and
           img.get("width", 0) >= min_width and
           img.get("height", 0) >= min_height
    ]
    if filtered:
        best = max(filtered, key=lambda x: _artwork_quality_key(config, x, "background"))
        return best    
    filtered = [
        img for img in images
        if img.get("width", 0) >= min_width and img.get("height", 0) >= min_height
    ]
    if filtered:
        best = max(filtered, key=lambda x: _artwork_quality_key(config, x, "background"))
        return best

    return max(images, key=lambda x: _artwork_quality_key(config, x, "background"))

def stale_image(last_upgraded, days=30):
    try:
        interval = datetime.timedelta(days=float(days))
    except (TypeError, ValueError, OverflowError):
        return True
    if interval <= datetime.timedelta(0):
        return False
    if not last_upgraded:
        return True
    try:
        last_dt = datetime.datetime.fromisoformat(str(last_upgraded).replace("Z", "+00:00"))
        if last_dt.tzinfo is None:
            last_dt = last_dt.astimezone()
        now = datetime.datetime.now(last_dt.tzinfo)
        return now - last_dt >= interval
    except (TypeError, ValueError):
        return True


def _normalized_asset_path(path):
    return str(Path(path).absolute()) if path else None


def asset_write_allowed(
    config,
    cache_key,
    asset_path,
    asset_type,
    season_number=None,
    cached_entry=_CACHE_ENTRY_UNSET,
):
    """Return whether an existing artwork file is still owned by MetaFusion."""
    if not asset_path.exists():
        return True, "missing"

    policy = str(config.get("assets", {}).get("update_policy", "managed")).strip().lower()
    if policy == "overwrite":
        return True, "overwrite"
    if policy == "fill_missing":
        return False, "fill_missing"

    cached = (
        load_cache().get(cache_key, {})
        if cached_entry is _CACHE_ENTRY_UNSET
        else cached_entry
    )
    if not isinstance(cached, dict):
        return False, "no_ownership_record"
    if asset_type == "season":
        asset_record = (cached.get("seasons") or {}).get(str(season_number), {})
        expected_checksum = asset_record.get("season_checksum")
        expected_path = asset_record.get("season_path")
    else:
        expected_checksum = cached.get(f"{asset_type}_checksum")
        expected_path = cached.get(f"{asset_type}_path")
    if expected_path and _normalized_asset_path(expected_path) != _normalized_asset_path(asset_path):
        return False, "recorded_path_mismatch"
    if not expected_checksum:
        return False, (
            "missing_checksum" if expected_path else "no_ownership_record"
        )
    try:
        current_checksum = sha256_file(asset_path)
    except OSError:
        return False, "unverifiable"
    if current_checksum != expected_checksum:
        return False, "modified"
    return True, "managed"


def claim_asset_destination(registry, cache_key, asset_path):
    """Reserve a destination synchronously so concurrent builders cannot collide."""
    normalized = _normalized_asset_path(asset_path)
    existing_owner = registry.get(normalized)
    if existing_owner not in (None, cache_key):
        return False, existing_owner
    registry[normalized] = cache_key
    return True, cache_key


def _canonical_upgrade_decision(
    cached,
    new_image_data,
    *,
    asset_type,
    source_key,
    season=False,
):
    """Follow a validated TMDb canonical change after two observations."""
    if (
        not new_image_data.get("tmdb_canonical")
        or str(new_image_data.get("provider") or "tmdb").lower() != "tmdb"
    ):
        return None
    source_path = str(new_image_data.get("file_path") or "")
    if not source_path:
        return None
    applied_source = str(cached.get(source_key) or "")
    pending_path = str(
        cached.get(f"{asset_type}_canonical_pending_path") or ""
    )
    try:
        pending_observations = int(
            cached.get(f"{asset_type}_canonical_pending_observations") or 0
        )
    except (TypeError, ValueError):
        pending_observations = 0
    context = {
        "canonical_source_path": source_path,
        "applied_source_path": applied_source,
        "canonical_pending_path": pending_path,
        "canonical_observations": pending_observations,
    }
    suffix = "_SEASON" if season else ""
    if applied_source == source_path:
        return True, f"UPGRADE_TMDB_CANONICAL{suffix}", context
    if pending_path == source_path and pending_observations >= 1:
        return True, f"UPGRADE_TMDB_CANONICAL{suffix}", context
    return False, f"TMDB_CANONICAL_CHANGE_PENDING{suffix}", context


def smart_asset_upgrade(
    config, asset_path, new_image_data, new_image_path=None, cache_key=None,
    asset_type="poster", stale_days=30, cached_entry=_CACHE_ENTRY_UNSET,
):
    from PIL import Image

    new_votes = new_image_data.get("vote_average", 0)
    if asset_type == "background":
        vote_relaxed = config["background_set"].get("vote_relaxed", 3.5)
        vote_threshold = config["background_set"].get("vote_threshold", 5.0)
        cache_key_name = "bg_average"
        count_key_name = "background_vote_count"
        provider_key_name = "background_provider"
        source_key_name = "background_source_path"
        language_key_name = "background_language"
        last_upgraded_key = "background_last_upgraded"
    elif asset_type == "poster":
        vote_relaxed = config["poster_set"].get("vote_relaxed", 3.5)
        vote_threshold = config["poster_set"].get("vote_threshold", 5.0)
        cache_key_name = "poster_average"
        count_key_name = "poster_vote_count"
        provider_key_name = "poster_provider"
        source_key_name = "poster_source_path"
        language_key_name = "poster_language"
        last_upgraded_key = "poster_last_upgraded"

    cached_votes = 0
    last_upgraded = None
    cached = {}
    if cache_key:
        cached = (
            load_cache().get(cache_key, {})
            if cached_entry is _CACHE_ENTRY_UNSET
            else cached_entry
        )
        cached_votes = cached.get(cache_key_name, 0)
        last_upgraded = cached.get(last_upgraded_key)

    context = {
        "new_width": new_image_data.get("width", 0),
        "new_height": new_image_data.get("height", 0),
        "new_votes": new_votes,
        "cached_votes": cached_votes,
        "vote_threshold": vote_threshold,
        "vote_relaxed": vote_relaxed,
        "asset_path_exists": asset_path.exists(),
        "new_image_path_exists": new_image_path.exists() if new_image_path else False,
        "last_upgraded": last_upgraded
    }

    if not asset_path.exists():
        return True, "NO_EXISTING_ASSET", context

    if new_image_path and new_image_path.exists():
        try:
            existing_checksum = _md5_file(asset_path)
            new_checksum = _md5_file(new_image_path)
            context["existing_checksum"] = existing_checksum
            context["new_checksum"] = new_checksum
            if existing_checksum == new_checksum:
                return False, "ALREADY_UP_TO_DATE", context
        except Exception as e:
            context["error"] = str(e)
            return False, "ERROR_IMAGE_COMPARE", context
    else:
        return False, "NO_IMAGE_FOR_COMPARE", context

    try:
        with Image.open(asset_path) as img:
            existing_width, existing_height = img.size
        context["existing_width"] = existing_width
        context["existing_height"] = existing_height
    except Exception as e:
        context["error"] = str(e)
        return False, "ERROR_IMAGE_COMPARE", context

    canonical_decision = _canonical_upgrade_decision(
        cached if isinstance(cached, dict) else {},
        new_image_data,
        asset_type=asset_type,
        source_key=source_key_name,
    )
    if canonical_decision is not None:
        decision, status, canonical_context = canonical_decision
        context.update(canonical_context)
        return decision, status, context

    comparison = _upgrade_quality_comparison(
        config,
        asset_path,
        new_image_data,
        cached if isinstance(cached, dict) else {},
        asset_type=asset_type,
        existing_width=existing_width,
        existing_height=existing_height,
        average_key=cache_key_name,
        count_key=count_key_name,
        provider_key=provider_key_name,
        source_key=source_key_name,
        language_key=language_key_name,
    )
    context.update(comparison)
    decision, status = _quality_guard_decision(
        comparison,
        new_votes=new_votes,
        cached_votes=cached_votes,
        vote_relaxed=vote_relaxed,
        vote_threshold=vote_threshold,
        stale=stale_image(last_upgraded, stale_days),
    )
    return decision, status, context

def smart_season_asset_upgrade(
    config, asset_path, new_image_data, new_image_path=None, cache_key=None, 
    season_number=None, stale_days=30, cached_entry=_CACHE_ENTRY_UNSET,
):
    from PIL import Image

    new_votes = new_image_data.get("vote_average", 0)

    vote_relaxed = config["season_set"].get("vote_relaxed", 0.5)
    vote_threshold = config["season_set"].get("vote_threshold", 3.0)
    cache_key_name = "season_average"

    cached_votes = 0
    last_upgraded = None
    cached = {}
    if cache_key:
        cached = (
            load_cache().get(cache_key)
            if cached_entry is _CACHE_ENTRY_UNSET
            else cached_entry
        )
        if isinstance(cached, dict) and season_number is not None:
            seasons = cached.get("seasons", {})
            season_entry = seasons.get(str(season_number), {})
            cached_votes = season_entry.get(cache_key_name, 0)
            last_upgraded = season_entry.get("season_last_upgraded")

    context = {
        "new_width": new_image_data.get("width", 0),
        "new_height": new_image_data.get("height", 0),
        "new_votes": new_votes,
        "cached_votes": cached_votes,
        "vote_threshold": vote_threshold,
        "vote_relaxed": vote_relaxed,
        "asset_path_exists": asset_path.exists(),
        "new_image_path_exists": new_image_path.exists() if new_image_path else False,
        "last_upgraded": last_upgraded
    }

    if not asset_path.exists():
        return True, "NO_EXISTING_ASSET_SEASON", context

    if new_image_path and new_image_path.exists():
        try:
            existing_checksum = _md5_file(asset_path)
            new_checksum = _md5_file(new_image_path)
            context["existing_checksum"] = existing_checksum
            context["new_checksum"] = new_checksum
            if existing_checksum == new_checksum:
                return False, "ALREADY_UP_TO_DATE_SEASON", context
        except Exception as e:
            context["error"] = str(e)
            return False, "ERROR_IMAGE_COMPARE_SEASON", context
    else:
        return False, "NO_IMAGE_FOR_COMPARE_SEASON", context

    try:
        with Image.open(asset_path) as img:
            existing_width, existing_height = img.size
        context["existing_width"] = existing_width
        context["existing_height"] = existing_height
    except Exception as e:
        context["error"] = str(e)
        return False, "ERROR_IMAGE_COMPARE_SEASON", context

    season_entry = {}
    if isinstance(cached, dict) and season_number is not None:
        season_entry = (cached.get("seasons") or {}).get(str(season_number), {})
    canonical_decision = _canonical_upgrade_decision(
        season_entry if isinstance(season_entry, dict) else {},
        new_image_data,
        asset_type="season",
        source_key="season_source_path",
        season=True,
    )
    if canonical_decision is not None:
        decision, status, canonical_context = canonical_decision
        context.update(canonical_context)
        return decision, status, context
    comparison = _upgrade_quality_comparison(
        config,
        asset_path,
        new_image_data,
        season_entry if isinstance(season_entry, dict) else {},
        asset_type="season",
        existing_width=existing_width,
        existing_height=existing_height,
        average_key="season_average",
        count_key="season_vote_count",
        provider_key="season_provider",
        source_key="season_source_path",
        language_key="season_language",
    )
    context.update(comparison)
    decision, status = _quality_guard_decision(
        comparison,
        new_votes=new_votes,
        cached_votes=cached_votes,
        vote_relaxed=vote_relaxed,
        vote_threshold=vote_threshold,
        stale=stale_image(last_upgraded, stale_days),
        season=True,
    )
    return decision, status, context

async def _download_external_artwork(
    config, url, *, provider, session, retries=3
):
    parsed = urlsplit(str(url or ""))
    plex_base = urlsplit(str(config.get("plex", {}).get("url") or ""))
    if provider == "fanart":
        if parsed.scheme != "https" or not (
            parsed.hostname == "fanart.tv"
            or str(parsed.hostname or "").endswith(".fanart.tv")
        ):
            return None, None, "Rejected untrusted Fanart.tv artwork URL"
        headers = {}
        lane = "fanart"
    elif provider == "plex":
        if (
            parsed.scheme not in {"http", "https"}
            or parsed.scheme != plex_base.scheme
            or parsed.netloc != plex_base.netloc
        ):
            return None, None, "Rejected artwork URL outside the configured Plex server"
        headers = {"X-Plex-Token": str(config.get("plex", {}).get("token") or "")}
        lane = "plex"
    else:
        return None, None, f"Unsupported external artwork provider: {provider}"

    max_bytes = max(
        1, int(config.get("runtime", {}).get("max_image_mb", 25))
    ) * 1024 * 1024
    last_status = None
    for attempt in range(1, max(1, int(retries)) + 1):
        try:
            async with runtime_slot(config, lane) as concurrency:
                async with session.get(
                    url, headers=headers, allow_redirects=False
                ) as response:
                    last_status = response.status
                    if response.status == 200:
                        content_type = str(response.headers.get("Content-Type") or "")
                        if content_type and not content_type.lower().startswith("image/"):
                            return None, response.status, "Response is not an image"
                        content_length = response.headers.get("Content-Length")
                        try:
                            if content_length and int(content_length) > max_bytes:
                                return None, response.status, "Artwork exceeds MAX_IMAGE_MB"
                        except (TypeError, ValueError):
                            pass
                        chunks = []
                        total = 0
                        async for chunk in response.content.iter_chunked(64 * 1024):
                            total += len(chunk)
                            if total > max_bytes:
                                return None, response.status, "Artwork exceeds MAX_IMAGE_MB"
                            chunks.append(chunk)
                        return b"".join(chunks), response.status, None
                    if response.status == 429:
                        try:
                            retry_after = min(
                                60,
                                max(1, int(response.headers.get("Retry-After", 2))),
                            )
                        except (TypeError, ValueError):
                            retry_after = 2
                        concurrency.failure("rate_limit", cooldown=retry_after)
                        if attempt < retries:
                            await asyncio.sleep(retry_after)
                            continue
                    elif response.status >= 500:
                        concurrency.failure("server_error")
                    else:
                        return (
                            None,
                            response.status,
                            f"{provider} artwork returned HTTP {response.status}",
                        )
        except CircuitOpenError as error:
            return None, last_status, str(error)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            if attempt >= retries:
                return None, last_status, str(error)
        if attempt < retries:
            await asyncio.sleep(2 ** (attempt - 1))
    return None, last_status, f"{provider} artwork download failed"


async def download_poster(
    config,
    image_path,
    save_path,
    session=None,
    retries=3,
    provider=None,
    asset_type="poster",
    expected_image=None,
):
    if session is None:
        return False, None, "HTTP session failed"
    try:
        source = str(image_path or "")
        normalized_provider = str(provider or "").strip().lower()
        if not normalized_provider:
            hostname = str(urlsplit(source).hostname or "")
            if hostname == "fanart.tv" or hostname.endswith(".fanart.tv"):
                normalized_provider = "fanart"
            elif source.startswith(("http://", "https://")):
                normalized_provider = "plex"
            else:
                normalized_provider = "tmdb"
        if normalized_provider == "tmdb":
            url = f"https://image.tmdb.org/t/p/original{source}"
            response_content = await tmdb_api_request(
                config,
                url,
                raw=True,
                cache=False,
                session=session,
                retries=retries,
            )
            lookup_status = config.get("_lookup_outcomes", {}).get(url)
            status = {"source_empty": 404, "invalid_image": 422}.get(lookup_status)
            request_error = None
        else:
            response_content, status, request_error = await _download_external_artwork(
                config,
                source,
                provider=normalized_provider,
                session=session,
                retries=retries,
            )
        if not response_content:
            return (
                False,
                status,
                request_error
                or (
                    "Empty or rejected response from TMDb"
                    if normalized_provider == "tmdb"
                    else f"Empty or rejected response from {normalized_provider}"
                ),
            )
        result, error = await save_poster(
            response_content,
            save_path,
            config=config,
            provider=normalized_provider,
            source_path=source,
            asset_type=asset_type,
            expected_image=expected_image,
        )
        if result is True or result == "ALREADY_UP_TO_DATE":
            return True, status or 200, error
        return False, 422 if isinstance(error, ArtworkValidationFailure) else status, error or "File not saved after download"
    except Exception as error:
        return False, getattr(error, "status", None), str(error)

def get_asset_path(config, meta, asset_type="poster", season_number=None):
    mode = config.get("settings", {}).get("mode", "kometa")
    library_type = meta.get("library_type")
    show_path = meta.get("show_path")
    movie_path = meta.get("movie_path")

    if mode == "plex":
        def writable_directory(value):
            if not value:
                return None
            directory = Path(value)
            if not directory.is_dir() or not os.access(directory, os.W_OK):
                return None
            return directory

        if asset_type == "poster":
            if library_type == "movie":
                directory = writable_directory(meta.get("movie_dir"))
                return directory / "poster.jpg" if directory else None
            elif library_type in ("show", "tv"):
                directory = writable_directory(meta.get("show_dir"))
                return directory / "poster.jpg" if directory else None
        elif asset_type == "background":
            if library_type == "movie":
                directory = writable_directory(meta.get("movie_dir"))
                return directory / "fanart.jpg" if directory else None
            elif library_type in ("show", "tv"):
                directory = writable_directory(meta.get("show_dir"))
                return directory / "fanart.jpg" if directory else None
        elif asset_type == "season" and season_number is not None:
            season_dir = (meta.get("season_dirs") or {}).get(season_number)
            if season_dir is None:
                season_dir = (meta.get("season_dirs") or {}).get(str(season_number))
            if not season_dir:
                return None
            filename = (
                "season-specials-poster.jpg"
                if int(season_number) == 0
                else f"Season{int(season_number):02}.jpg"
            )
            directory = writable_directory(season_dir)
            return directory / filename if directory else None
    else:
        kometa_root = config.get("settings", {}).get("path", ".")
        assets_path = Path(kometa_root) / "assets" / library_type
        if asset_type == "poster":
            if library_type == "movie":
                return assets_path / movie_path / "poster.jpg" if movie_path else None
            elif library_type in ("show", "tv"):
                return assets_path / show_path / "poster.jpg" if show_path else None
        elif asset_type == "background":
            if library_type == "movie":
                return assets_path / movie_path / "fanart.jpg" if movie_path else None
            elif library_type in ("show", "tv"):
                return assets_path / show_path / "fanart.jpg" if show_path else None
        elif asset_type == "season" and season_number is not None and show_path:
            return assets_path / show_path / f"Season{season_number:02}.jpg"
    return None

def asset_temp_path(config, meta, extension="jpg"):
    if config.get("settings", {}).get("dry_run", False):
        assets_path = Path(tempfile.gettempdir()) / "metafusion-artwork"
    elif mode_check(config, "kometa"):
        kometa_root = config.get("settings", {}).get("path", ".")
        library_type = meta.get("library_type", "movie")
        assets_path = Path(kometa_root) / "assets" / library_type
    else:
        library_type = meta.get("library_type", "movie")
        if library_type == "movie":
            assets_path = Path(meta["movie_dir"])
        elif library_type in ("show", "tv"):
            assets_path = Path(meta["show_dir"])
        else:
            assets_path = Path(".")
    if config.get("settings", {}).get("dry_run", False) or mode_check(
        config, "kometa"
    ):
        assets_path.mkdir(parents=True, exist_ok=True)
    ensure_storage_available(
        config,
        assets_path,
        create=(
            config.get("settings", {}).get("dry_run", False)
            or mode_check(config, "kometa")
        ),
        description="artwork destination",
    )
    temp_filename = f"temp_{uuid.uuid4().hex}.{extension}"
    return assets_path / temp_filename

def analyze_image_content(image_content, *, asset_type="poster", expected_image=None):
    """Decode artwork and return deterministic validation and content signals."""
    from PIL import Image, ImageFilter, ImageStat

    with Image.open(BytesIO(image_content)) as image:
        image.load()
        width, height = (int(value) for value in image.size)
        image_format = str(image.format or "unknown").upper()
        if image_format not in {"JPEG", "PNG", "WEBP"}:
            raise ValueError(f"Unsupported artwork format: {image_format}")
        ratio = width / height
        if asset_type == "background":
            if not 0.8 <= ratio <= 4.0:
                raise ValueError(
                    f"Background aspect ratio is implausible: {width}x{height}"
                )
        elif not 0.25 <= ratio <= 1.25:
            raise ValueError(f"Poster aspect ratio is implausible: {width}x{height}")
        expected = expected_image or {}
        expected_width = int(expected.get("width") or 0)
        expected_height = int(expected.get("height") or 0)
        if expected_width and expected_height:
            width_error = abs(width - expected_width) / expected_width
            height_error = abs(height - expected_height) / expected_height
            if width_error > 0.15 or height_error > 0.15:
                raise ValueError(
                    "Downloaded artwork dimensions differ from provider metadata: "
                    f"expected {expected_width}x{expected_height}, got {width}x{height}"
                )

        grayscale = image.convert("L")
        statistics = ImageStat.Stat(grayscale)
        variance = float(statistics.var[0])
        extrema = grayscale.getextrema()
        blank = variance < 2.0 or (int(extrema[1]) - int(extrema[0])) < 4
        edges = grayscale.resize((128, 128)).filter(ImageFilter.FIND_EDGES)
        sharpness = float(ImageStat.Stat(edges).var[0])
        reduced = grayscale.resize((9, 8))
        pixel_reader = getattr(reduced, "get_flattened_data", reduced.getdata)
        pixels = list(pixel_reader())
        bits = []
        for row in range(8):
            offset = row * 9
            bits.extend(
                pixels[offset + column] > pixels[offset + column + 1]
                for column in range(8)
            )
        fingerprint = 0
        for bit in bits:
            fingerprint = (fingerprint << 1) | int(bit)
        return {
            "content_sha256": hashlib.sha256(image_content).hexdigest(),
            "width": width,
            "height": height,
            "format": image_format,
            "sharpness": round(sharpness, 4),
            "blank": blank,
            "perceptual_hash": f"{fingerprint:016x}",
            "analyzed_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        }


class ArtworkValidationFailure(str):
    """A rejected image, distinguishable from a storage failure by callers."""


async def save_poster(
    image_content,
    save_path,
    *,
    config=None,
    provider=None,
    source_path=None,
    asset_type="poster",
    expected_image=None,
):
    try:
        loop = asyncio.get_running_loop()
        image_settings = (config or {}).get({
            "poster": "poster_set", "season": "season_set", "background": "background_set",
        }.get(asset_type, "poster_set"), {})
        # Validate provider-declared dimensions against original bytes first.
        # Intentional normalization must not look like a mismatched download.
        try:
            analysis = await asyncio.to_thread(
                analyze_image_content, image_content,
                asset_type=asset_type, expected_image=expected_image,
            )
            normalized = await asyncio.to_thread(
                fit_artwork_bytes, image_content,
                minimum=(max(1, int(image_settings.get("min_width") or 1)),
                         max(1, int(image_settings.get("min_height") or 1))),
            )
            if normalized is not image_content:
                image_content = normalized
                analysis = await asyncio.to_thread(
                    analyze_image_content, image_content, asset_type=asset_type,
                )
        except (OSError, ValueError, SyntaxError) as error:
            return False, ArtworkValidationFailure(str(error))
        if (
            config
            and provider
            and source_path
            and not config.get("settings", {}).get("dry_run", False)
        ):
            try:
                await asyncio.to_thread(
                    save_artwork_analysis,
                    provider,
                    source_path,
                    analysis,
                )
            except (OSError, StateDatabaseError, TypeError, ValueError) as error:
                logging.getLogger(__name__).warning(
                    "[Artwork] Content analysis cache | Status: Degraded | Error: %s",
                    type(error).__name__,
                )
            _ARTWORK_ANALYSIS_MEMORY[(str(provider), str(source_path))] = analysis
        section_name = {
            "poster": "poster_set",
            "season": "season_set",
            "background": "background_set",
        }.get(asset_type, "poster_set")
        image_settings = (config or {}).get(section_name, {})
        minimum_width = max(0, int(image_settings.get("min_width") or 0))
        minimum_height = max(0, int(image_settings.get("min_height") or 0))
        below_minimum = (
            int(analysis.get("width") or 0) < minimum_width
            or int(analysis.get("height") or 0) < minimum_height
        )
        declared_fallback = bool(expected_image) and not artwork_candidate_acceptable(
            config or {}, expected_image, asset_type=asset_type
        )
        if below_minimum and not declared_fallback:
            return (
                False,
                ArtworkValidationFailure("Downloaded artwork is below configured minimum dimensions: "
                f"required {minimum_width}x{minimum_height}, got "
                f"{analysis.get('width')}x{analysis.get('height')}"),
            )
        if config and analysis.get("blank"):
            return False, ArtworkValidationFailure("Artwork was rejected because it appears blank")
        new_checksum = hashlib.md5(image_content).hexdigest()
        if save_path.exists():
            existing_checksum = await asyncio.to_thread(_md5_file, save_path)
            if existing_checksum == new_checksum:
                return "ALREADY_UP_TO_DATE", None
        await loop.run_in_executor(None, atomic_write_bytes, save_path, image_content)
        return True, None
    except Exception as e:
        return False, str(e)

def format_runtime(minutes):
    if minutes is None or minutes == "":
        return ""
    try:
        minutes = int(minutes)
        hours = minutes // 60
        mins = minutes % 60
        if hours > 0:
            return f"{hours} hr{'s' if hours > 1 else ''} {mins} min{'s' if mins != 1 else ''}"
        else:
            return f"{mins} min{'s' if mins != 1 else ''}"
    except (ValueError, TypeError):
        return str(minutes)
