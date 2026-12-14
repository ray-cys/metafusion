"""Evidence for matching a Plex episode to the provider episode at a numbered slot."""


import re
from collections import Counter
from datetime import date
from hashlib import sha256
from pathlib import PurePath

EPISODE_DETAIL_JOB_LIMIT = 24
EPISODE_DETAIL_SHOW_LIMIT = 2
EPISODE_LAYOUT_RULE_REVISION = 1

TMDB_AIRED = {"tmdb", "tmdbaired", "tmdbairing", "tmdb_aired"}


def has_local_bonus_label(plex):
    title = str(plex.get("title") or "").strip()
    return not plex.get("date") and bool(re.search(
        r"(?:^|:\s*)(?:on location|behind the scenes|featurette)(?=\s*[:–—-]|$)",
        title,
        re.IGNORECASE,
    ))


def local_bonus_episodes(meta, season, details, expected_count, reviews):
    """Recognize explicitly labelled extras beyond a complete numbered season."""
    if season <= 0 or not meta.get("child_inventory_complete") or (
        str(meta.get("episode_ordering") or "").casefold() not in TMDB_AIRED
    ):
        return set()
    inventory = Counter((meta.get("seasons_episodes") or {}).get(season, ()))
    evidence = meta.get("episode_evidence") or {}
    candidates = {
        number for number, count in inventory.items()
        if count == 1 and (season, number) not in reviews
        and has_local_bonus_label(evidence.get((season, number), {}))
    }
    if not candidates:
        return set()
    rows, conflicts = numbered_episode_rows(details)
    if not rows or conflicts or len(details["episodes"]) != len(rows) or (
        expected_count not in (None, len(rows)) or min(rows) != 1 or max(rows) != len(rows)
    ):
        return set()
    return {number for number in candidates if number > len(rows)}


def episode_evidence(plex, source):
    if not source:
        return "missing"
    if plex.get("tmdb_id") and source.get("id"):
        return "id" if str(plex["tmdb_id"]) == str(source["id"]) else "conflict"
    date = plex.get("date")
    title = str(plex.get("title") or "").strip().casefold()
    other = str(source.get("name") or "").strip().casefold()
    if date and source.get("air_date"):
        if date == source["air_date"]:
            return "title_date" if title and title == other else "date"
        if title and other and title != other:
            return "conflict"
    return "number"



def _valid_episode_field(field, value):
    if not isinstance(value, str) or not value.strip():
        return ""
    if field != "air_date":
        return value
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        return ""


def numbered_episode_rows(season):
    """Index unique rows and report slots with conflicting provider records."""
    episodes = season.get("episodes")
    indexed = {}
    conflicts = {}
    if isinstance(episodes, list):
        for episode in episodes:
            if not isinstance(episode, dict) or not str(episode.get("episode_number")).isdecimal():
                continue
            number = int(episode["episode_number"])
            if number in conflicts:
                conflicts[number].add(_episode_id_label(episode))
                continue
            previous = indexed.setdefault(number, episode)
            if previous != episode:
                conflicts[number] = {_episode_id_label(previous), _episode_id_label(episode)}
                del indexed[number]
    slots_by_id = {}
    for number, episode in indexed.items():
        identifier = _episode_id_label(episode)
        if identifier != "unknown":
            slots_by_id.setdefault(identifier, []).append(number)
    for number, ids in conflicts.items():
        for identifier in ids - {"unknown"}:
            slots_by_id.setdefault(identifier, []).append(number)
    for identifier, slots in slots_by_id.items():
        if len(slots) > 1:
            for number in slots:
                conflicts.setdefault(number, set()).add(identifier)
                indexed.pop(number, None)
    return indexed, {number: sorted(ids) for number, ids in conflicts.items()}


def _episode_id_label(episode):
    value = str(episode.get("id"))
    return value if value.isascii() and value.isdecimal() else "unknown"


def displaced_episode_by_guid(pair, inventory, evidence, source_seasons):
    """Return the sole unclaimed provider slot for an exact, unique Plex TMDb ID."""
    season, number = pair
    identifier = _episode_id_label({"id": evidence.get(pair, {}).get("tmdb_id")})
    if identifier in {"unknown", "0"} or list(inventory.get(season, ())).count(number) != 1:
        return None
    if any(slot != pair and str(local.get("tmdb_id")) == identifier for slot, local in evidence.items()):
        return None
    matches = []
    for source_season, (rows, conflicts) in source_seasons.items():
        if any(identifier in ids for ids in conflicts.values()):
            return None
        matches.extend(
            ((source_season, source_number), episode) for source_number, episode in rows.items()
            if _episode_id_label(episode) == identifier
        )
    if len(matches) != 1:
        return None
    source_slot, episode = matches[0]
    if source_slot == pair:
        return None
    occupants = list(inventory.get(source_slot[0], ())).count(source_slot[1])
    if occupants:
        other = _episode_id_label({"id": evidence.get(source_slot, {}).get("tmdb_id")})
        if occupants != 1 or other in {"unknown", "0", identifier}:
            return None
    return source_slot, episode


def normalize_episode(episode):
    """Keep malformed provider text or dates out of matching and output."""
    changes = {}
    for field in ("name", "overview", "air_date"):
        value = episode.get(field)
        normalized = _valid_episode_field(field, value)
        if value != normalized:
            changes[field] = normalized
    return episode | changes if changes else episode


def episode_detail_gaps(episode, decision):
    if decision not in {"id", "title_date", "reviewed", "reciprocal_id_swap"} or not episode.get("id"):
        return ()
    return tuple(
        field for field in ("name", "overview", "air_date")
        if not str(episode.get(field) or "").strip()
    )


def matches_episode_detail(episode, detail, season_number, episode_number):
    return (
        isinstance(detail, dict)
        and str(detail.get("id")) == str(episode["id"])
        and detail.get("season_number") == season_number
        and detail.get("episode_number") == episode_number
    )


def fill_episode_detail_gaps(episode, detail, season_number, episode_number, gaps):
    if not matches_episode_detail(episode, detail, season_number, episode_number):
        return episode
    recovered = {
        field: normalized
        for field in gaps
        if (normalized := _valid_episode_field(field, detail.get(field)))
    }
    return episode | recovered


def reciprocal_episode_ids(meta, season, indexed, overrides, mapping):
    """Recognize two exchanged IDs only when each numbered record corroborates the other."""
    if (mapping or not meta.get("child_inventory_complete")
            or str(meta.get("episode_ordering") or "").casefold() not in TMDB_AIRED):
        return set()
    inventory = Counter((meta.get("seasons_episodes") or {}).get(season, []))
    evidence = meta.get("episode_evidence", {})
    blocked = set(overrides) | set(overrides.values())
    provider_ids = Counter(str(row.get("id") or "") for row in indexed.values())
    local_ids = Counter(str(evidence.get((season, n), {}).get("tmdb_id") or "") for n in inventory)
    def signature(title, date):
        return str(title or "").strip().casefold(), date

    local_signatures = Counter(
        signature(row.get("title"), row.get("date"))
        for n in inventory
        if (row := evidence.get((season, n)))
    )
    source_signatures = Counter(signature(row.get("name"), row.get("air_date")) for row in indexed.values())
    candidates = {}
    for n, count in inventory.items():
        local = evidence.get((season, n), {})
        remote = indexed.get(n, {})
        old, new = str(local.get("tmdb_id") or ""), str(remote.get("id") or "")
        if (count != 1 or (season, n) in blocked or not old or not new or old == new
                or local_ids[old] != 1 or provider_ids[new] != 1):
            continue
        key = signature(local.get("title"), local.get("date"))
        title, date = key
        if (title and date and key == signature(remote.get("name"), remote.get("air_date"))
                and local_signatures[key] == source_signatures[key] == 1
                and not re.fullmatch(r"(?:episode|ep|part)\s*[.#:-]?\s*\d+|s\d+e\d+|\d+", title)):
            candidates[new] = (old, n)
    return {
        n for new, (old, n) in candidates.items()
        if old in candidates and candidates[old][0] == new
    }


def slot_evidence(meta, pair, indexed, number, overrides, reviews, swapped=()):
    """Keep a reviewed exception valid only for the exact records originally reviewed."""
    evidence = meta.get("episode_evidence", {})
    local = evidence.get(pair, {})
    source = indexed.get(number) or {}
    if pair in reviews:
        review = reviews[pair]
        fields = (
            (local.get("rating_key"), review["rating_key"]),
            (source.get("id"), review["tmdb_id"]),
            (local.get("title"), review["title"]),
            (source.get("name"), review["title"]),
            (local.get("date"), review["air_date"]),
            (source.get("air_date"), review["air_date"]),
        )
        if all(str(actual or "").strip().casefold() == str(expected).strip().casefold()
               for actual, expected in fields):
            if episode_evidence(local, source) == "id":
                return "id"
            if str(local.get("tmdb_id")) == str(review["plex_tmdb_id"]):
                return "reviewed"
        return "conflict"
    if number == pair[1] and number in swapped:
        return "reciprocal_id_swap"
    result = episode_evidence(local, source)
    if result != "missing" or overrides or number != pair[1] or number + 1 not in indexed:
        return result
    if local.get("tmdb_id") and any(str(e.get("id")) == str(local["tmdb_id"]) for e in indexed.values()):
        return "conflict"
    first = indexed.get(number - 1, {})
    previous = evidence.get((pair[0], number - 1), {})
    date = first.get("air_date")
    if not date or date != previous.get("date") or date != local.get("date"):
        return result
    if episode_evidence(previous, first) not in {"id", "title_date"}:
        return result
    title = str(first.get("name") or "").strip().casefold()
    prior_title = str(previous.get("title") or "").strip().casefold()
    second = str(local.get("title") or "").strip().casefold()
    parts = [part.strip() for part in title.split(";")]
    if (title and prior_title == title and second == f"{title} (2)") or (
        len(parts) == 2 and all(parts) and prior_title in {title, parts[0]} and second == parts[1]
    ):
        return "split_preserved"
    return result


async def anthology_sources(meta, mapping, fetch):
    """Resolve additional installments only with unique corroborating episode evidence."""
    ids = set(meta.get("plex_tmdb_ids") or ())
    if len(ids) < 2 or meta.get("manual_identity_override"):
        return mapping
    sources = dict((mapping or {}).get("seasons", {}))
    remaining = ids - {str(s["tmdb_id"]) for s in sources.values()}
    evidence = meta.get("episode_evidence") or {}
    candidates = {}
    for identifier in sorted(remaining):
        details = await fetch(identifier)
        if not isinstance(details, dict) or not isinstance(details.get("episodes"), list):
            # An unavailable candidate could tie a successful candidate.
            return {**(mapping or {}), "seasons": sources, "ambiguous_installments": True}
        candidates[identifier] = numbered_episode_rows(details)
    proposals = {}
    for season, episodes in (meta.get("seasons_episodes") or {}).items():
        if int(season) in sources or any(conflicts.keys() & episodes for _, conflicts in candidates.values()):
            continue
        matches = []
        for identifier, (indexed, _) in candidates.items():
            results = [
                episode_evidence(evidence.get((int(season), int(n)), {}), indexed.get(n))
                for n in episodes
            ]
            if "conflict" not in results and ("id" in results or results.count("title_date") >= 2):
                matches.append(identifier)
        if len(matches) == 1:
            proposals[int(season)] = matches[0]
    for season, identifier in proposals.items():
        if list(proposals.values()).count(identifier) == 1:
            sources[season] = {"tmdb_id": identifier, "season_number": 1}
    return {**(mapping or {}), "seasons": sources, "ambiguous_installments": True}


def episode_target(mapping, overrides, tmdb_id, season, episode):
    source = (mapping or {}).get("seasons", {}).get(season, {})
    if not source and (mapping or {}).get("ambiguous_installments"):
        return None
    source_season, source_episode = overrides.get(
        (season, episode), (source.get("season_number", season), episode)
    )
    return str(source.get("tmdb_id") or tmdb_id), int(source_season), int(source_episode)


def verified_group(meta, group, missing_pairs, preserved=()):
    if not group:
        return None
    direct = str(meta.get("episode_ordering") or "").casefold() in TMDB_AIRED
    selected = {}
    seen = set()
    for pair, episode in group.get("episodes", {}).items():
        if pair in preserved:
            continue
        identifier = _episode_id_label(episode)
        if identifier != "unknown":
            if identifier in seen:
                return None
            seen.add(identifier)
        evidence = episode_evidence(meta.get("episode_evidence", {}).get(pair, {}), episode)
        if evidence == "conflict":
            return None
        if direct and pair in missing_pairs and evidence not in {"id", "title_date"}:
            return None
        if not direct or pair in missing_pairs:
            selected[pair] = episode
    return {**group, "episodes": selected}


def _normalized_episode_name(value):
    return " ".join(re.findall(r"[^\W_]+", str(value or "").casefold().replace("'", "").replace("’", "")))


def _file_episode_name(filename):
    match = re.search(r"s\d{1,3}e\d{1,4}(?:-e\d{1,4})?[ ._-]+([^\[]+)", filename, re.I)
    return _normalized_episode_name(match[1]) if match else ""


def plex_episode_layout_evidence(episode, order):
    """Collect one unambiguous Plex part, without opening media files."""
    # Pace depends on the inventory response. Accessing PlexAPI's empty
    # partial fields can fetch each episode again, so use only loaded fields.
    loaded = vars(episode)
    xml = loaded.get("_data")
    if xml is not None:
        files = {path for part in xml.iterfind("./Media/Part") if (path := part.get("file"))}
        duration_text = str(xml.get("duration") or "")
        duration = int(duration_text) if duration_text.isdecimal() else None
    else:
        files = {
            path for media in (loaded.get("media") or ())
            for part in (vars(media).get("parts") or ())
            if (path := vars(part).get("file"))
        }
        duration = loaded.get("duration")
    if len(files) != 1:
        return {}
    path = files.pop()
    return {
        "media_key": sha256(path.encode()).hexdigest(),
        "file_episode_title": _file_episode_name(PurePath(path).stem),
        "duration_ms": duration,
        "episode_order": order,
    }


def _fits_combined_runtime(source, first, second):
    runtime = source.get("runtime")
    parts = first.get("duration_ms"), second.get("duration_ms")
    if not isinstance(runtime, (int, float)) or not all(isinstance(p, (int, float)) and p > 0 for p in parts):
        return False
    combined = runtime * 60000
    return combined >= 1.5 * max(parts) and 0.8 * combined <= sum(parts) <= 1.2 * combined


def _matches_combined_parts(source, first, second):
    # One corroborated anchor and two title hints are required. Plex may have
    # assigned the next episode's date and GUID to a shifted second part.
    if not _fits_combined_runtime(source, first, second):
        return False
    if episode_evidence(first, source) not in {"id", "title_date"}:
        return False
    title = _normalized_episode_name(source.get("name"))
    first_name = first.get("file_episode_title")
    second_name = second.get("file_episode_title")
    if not (title and first_name and second_name):
        return False
    parts = [_normalized_episode_name(s) for s in str(source.get("name") or "").split(";")]
    if len(parts) == 2 and [first_name, second_name] == parts:
        return True
    base = re.sub(r" \d+$", "", title)
    numbered_first = re.fullmatch(re.escape(base) + r" (?:part )?([1-9]\d*)", first_name)
    numbered_second = re.fullmatch(re.escape(base) + r" (?:part )?([1-9]\d*)", second_name)
    return bool(numbered_first and numbered_second and int(numbered_first[1]) + 1 == int(numbered_second[1]))


def episode_layout_holds(meta, season, indexed, overrides=None, mapping=None, reviews=None, *, bonus_episodes=()):
    """Hold unsafe Plex destinations before any numbered TMDb write."""
    if (season <= 0 or overrides or mapping or not meta.get("child_inventory_complete")
            or str(meta.get("episode_ordering") or "").casefold() not in TMDB_AIRED):
        return {}
    inventory = Counter((meta.get("seasons_episodes") or {}).get(season, ()))
    evidence = meta.get("episode_evidence", {})
    plex = {number: evidence.get((season, number), {}) for number, count in inventory.items() if count == 1 and number not in bonus_episodes}
    holds = {}
    shifted_from = None
    for number, current in sorted(plex.items()):
        if (season, number) in (reviews or {}):
            continue
        previous = plex.get(number - 1, {})
        if current.get("media_key") and current["media_key"] == previous.get("media_key"):
            if number not in indexed or episode_evidence(current, indexed[number]) != "id":
                holds[number] = {"layout": "shared_file", "related_episode": number - 1}
            continue
        if shifted_from is not None:
            source = indexed.get(number, {})
            title = _normalized_episode_name(source.get("name"))
            if title and title == current.get("file_episode_title") and episode_evidence(current, source) in {"id", "title_date"}:
                shifted_from = None
            else:
                holds[number] = {"layout": "shifted_after_combined_episode", "related_episode": shifted_from}
                continue
        if (season, number - 1) not in (reviews or {}) and _matches_combined_parts(indexed.get(number - 1, {}), previous, current):
            shifted_from = number - 1
            holds[number - 1] = {"layout": "combined_episode_parts", "related_episode": number}
            holds[number] = {"layout": "combined_episode_parts", "related_episode": number - 1}
    return holds
