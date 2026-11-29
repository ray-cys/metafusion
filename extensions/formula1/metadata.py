"""Kometa Formula 1 metadata document generation and safe merging."""

import hashlib
from collections import defaultdict
from copy import deepcopy
from pathlib import Path

import yaml

from extensions.formula1.sessions import session_date
from modules.kometa import merge_generated_metadata, write_kometa_metadata

SHOW_FIELD_ORDER = (
    "match",
    "title",
    "sort_title",
    "original_title",
    "originally_available",
    "content_rating",
    "studio",
    "tagline",
    "summary",
    "genre",
    "file_poster",
    "file_background",
    "f1_season",
    "round_prefix",
    "shorten_gp",
)
SEASON_FIELD_ORDER = ("title", "summary", "file_poster", "file_background")
EPISODE_FIELD_ORDER = (
    "title",
    "sort_title",
    "originally_available",
    "content_rating",
    "summary",
    "file_poster",
    "file_background",
)


def _read_document(path):
    path = Path(path)
    if not path.exists():
        return {"metadata": {}}
    try:
        document = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as error:
        raise RuntimeError(f"Unable to read existing Formula 1 metadata: {path}") from error
    if not isinstance(document, dict) or not isinstance(document.get("metadata", {}), dict):
        raise TypeError(f"Invalid existing Formula 1 metadata document: {path}")
    document.setdefault("metadata", {})
    return document


def _race_summary(race):
    sprint = " This is a Sprint weekend." if race.sprint else ""
    if (
        race.circuit_length_km is not None
        and race.lap_count is not None
        and race.race_distance_km is not None
    ):
        fact_text = (
            f" The circuit measures {race.circuit_length_km:.3f} km; the scheduled "
            f"race runs for {race.lap_count} laps and covers "
            f"{race.race_distance_km:.3f} km."
        )
    else:
        facts = []
        if race.circuit_length_km is not None:
            facts.append(f"Circuit length: {race.circuit_length_km:.3f} km")
        if race.lap_count is not None:
            facts.append(f"Lap count: {race.lap_count}")
        if race.race_distance_km is not None:
            facts.append(f"Race distance: {race.race_distance_km:.3f} km")
        fact_text = f" {'; '.join(facts)}." if facts else ""
    history = []
    if race.circuit_history:
        history.append(race.circuit_history)
    if race.first_grand_prix_year is not None:
        history.append(
            f"The venue first hosted a Formula 1 Grand Prix in {race.first_grand_prix_year}."
        )
    if race.circuit_profile:
        history.append(f"Formula1.com circuit profile: {race.circuit_profile}.")
    history_text = f" {' '.join(history)}" if history else ""
    return (
        f"Round {race.round_number} of the {race.year} Formula 1 season at "
        f"{race.circuit} in {race.locality}, {race.country}.{fact_text}{history_text}{sprint}"
    )


def _episode_summary(episode, race):
    return (
        f"{episode.program_title} from the {race.name} at {race.circuit}, "
        f"{race.locality}, {race.country}. {_race_summary(race)}"
    )


def _mapping_name(year):
    """Return the stable Kometa key used before and after the Plex title edit."""
    return f"F1 {int(year)}"


def _canonical_title(year):
    return f"Formula 1 ({int(year)})"


def _title_aliases(show, additional=None):
    aliases = [_mapping_name(show.year), _canonical_title(show.year), show.title]
    aliases.extend(name for name in additional or [] if name and
                   (name == show.title or name.strip().casefold() not in show.library_titles))
    return list(dict.fromkeys(str(value).strip() for value in aliases if str(value).strip()))


def _merge_preserved_fields(primary, secondary):
    """Merge alias entries without replacing values already held by the stable key."""
    merged = deepcopy(primary) if isinstance(primary, dict) else {}
    if not isinstance(secondary, dict):
        return merged
    for key, value in secondary.items():
        if key not in merged:
            merged[key] = deepcopy(value)
        elif isinstance(merged[key], dict) and isinstance(value, dict):
            merged[key] = _merge_preserved_fields(merged[key], value)
    return merged


def _ordered_fields(entry, preferred, trailing=None):
    """Return a predictable mapping while retaining unowned manual fields."""
    if not isinstance(entry, dict):
        return entry
    trailing_keys = tuple(trailing or ())
    trailing_set = set(trailing_keys)
    ordered = {
        key: entry[key] for key in preferred if key in entry and key not in trailing_set
    }
    ordered.update(
        (key, value)
        for key, value in entry.items()
        if key not in ordered and key not in trailing_set
    )
    ordered.update((key, entry[key]) for key in trailing_keys if key in entry)
    return ordered


def _normalize_show_order(entry):
    """Keep show edits above seasons and season edits above episodes."""
    ordered = _ordered_fields(entry, SHOW_FIELD_ORDER, trailing=("seasons",))
    seasons = ordered.get("seasons") if isinstance(ordered, dict) else None
    if not isinstance(seasons, dict):
        return ordered
    for season_key, season in list(seasons.items()):
        season = _ordered_fields(season, SEASON_FIELD_ORDER, trailing=("episodes",))
        episodes = season.get("episodes") if isinstance(season, dict) else None
        if isinstance(episodes, dict):
            season["episodes"] = {
                episode_key: _ordered_fields(episode, EPISODE_FIELD_ORDER)
                for episode_key, episode in episodes.items()
            }
        seasons[season_key] = season
    ordered["seasons"] = seasons
    return ordered


def _existing_show_entry(document, show, previous_title=None):
    metadata = document["metadata"]
    stable = _mapping_name(show.year)
    candidates = [stable, show.title, previous_title, _canonical_title(show.year)]
    candidates.extend(
        key
        for key, entry in metadata.items()
        if isinstance(entry, dict) and str(entry.get("f1_season")) == str(show.year)
    )
    keys = list(dict.fromkeys(key for key in candidates if key in metadata))
    existing: dict = {}
    for key in keys:
        existing = _merge_preserved_fields(existing, metadata[key])
    return existing, keys


def build_show_entry(
    show,
    races,
    poster_references,
    config,
    show_artwork=None,
    episode_poster_references=None,
    title_aliases=None,
):
    episode_poster_references = episode_poster_references or {}
    by_round = {race.round_number: race for race in races}
    seasons: dict[int, dict] = {}
    authoritative_episodes: defaultdict[int, set[int]] = defaultdict(set)
    for episode in show.episodes:
        race = by_round.get(episode.round_number)
        if race is None:
            continue
        available, _session_field = session_date(episode, race, config)
        generated_episode = {
            "title": episode.program_title,
            "originally_available": available,
            "summary": _episode_summary(episode, race),
        }
        episode_reference = episode_poster_references.get(
            (episode.round_number, episode.episode_number)
        )
        if episode_reference:
            generated_episode["file_poster"] = episode_reference
        season = seasons.setdefault(
            episode.round_number,
            {
                "title": race.name,
                "summary": _race_summary(race),
                "file_poster": poster_references.get(episode.round_number),
                "episodes": {},
            },
        )
        season["episodes"][episode.episode_number] = generated_episode
        authoritative_episodes[episode.round_number].add(episode.episode_number)
    metadata_config = config["metadata"]
    generated = {
        "match": {"title": _title_aliases(show, title_aliases)},
        "title": _canonical_title(show.year),
        "sort_title": _canonical_title(show.year),
        "original_title": metadata_config.get("original_title"),
        "originally_available": metadata_config.get("originally_available"),
        "content_rating": metadata_config.get("content_rating"),
        "studio": metadata_config.get("studio"),
        "tagline": metadata_config.get("tagline"),
        "summary": f"The {show.year} FIA Formula One World Championship.",
        "genre": metadata_config.get("genre"),
    }
    if show_artwork:
        generated["file_poster"] = show_artwork.get("poster")
        generated["file_background"] = show_artwork.get("background")
    generated.update(
        {
            "f1_season": show.year,
            "round_prefix": bool(metadata_config.get("round_prefix", True)),
            "shorten_gp": bool(metadata_config.get("shorten_gp", False)),
            "seasons": seasons,
        }
    )
    return generated, set(seasons), dict(authoritative_episodes)


def write_show_metadata(
    show,
    races,
    poster_references,
    config,
    show_artwork=None,
    *,
    authoritative_seasons=None,
    authoritative_episodes=None,
    previous_title=None,
    episode_poster_references=None,
):
    destination = config["paths"]["metadata"] / f"formula1_{show.year}.yml"
    document = _read_document(destination)
    generated, seasons, episodes = build_show_entry(
        show,
        races,
        poster_references,
        config,
        show_artwork,
        episode_poster_references,
        [previous_title] if previous_title else None,
    )
    mapping_name = _mapping_name(show.year)
    existing, migrated_keys = _existing_show_entry(document, show, previous_title)
    merged, diagnostics = merge_generated_metadata(
        existing,
        generated,
        "show",
        authoritative_seasons=(seasons if authoritative_seasons is None else authoritative_seasons),
        authoritative_episodes=(
            episodes if authoritative_episodes is None else authoritative_episodes
        ),
    )
    merged = _normalize_show_order(merged)
    updated = {"metadata": dict(document["metadata"])}
    for key in migrated_keys:
        if key != mapping_name:
            updated["metadata"].pop(key, None)
    updated["metadata"][mapping_name] = merged
    changed = updated != document
    if changed and not config["dry_run"]:
        write_kometa_metadata(
            destination,
            updated,
            library_type="tv",
            backup_count=3,
        )
    # A merged document can contain manual fields. Only the exact serialization
    # generated from an empty document can establish whole-file ownership.
    pristine, _ = merge_generated_metadata({}, generated, "show")
    expected = {"metadata": {mapping_name: _normalize_show_order(pristine)}}
    encoded = yaml.dump(expected, allow_unicode=True, default_flow_style=False, sort_keys=False).encode()
    diagnostics["generated_digest"] = hashlib.sha256(encoded).hexdigest()
    return destination, changed, diagnostics
