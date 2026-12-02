"""Preserve absent generated definitions without taking ownership of manual YAML."""

import copy
import hashlib
import json
from pathlib import Path

import yaml

from helper.io import atomic_write_json
from modules.kometa import validate_metadata_document, write_kometa_metadata

CAPABILITY_VERSION = 1


def record_generated_definition(config, media_type, key, entry):
    if config.get("settings", {}).get("mode", "kometa").lower() != "kometa":
        return
    kind = "movie" if media_type == "movie" else "tv"
    config.setdefault("_kometa_generated_definitions", {}).setdefault(kind, {})[key] = {
        "match": copy.deepcopy(entry.get("match") or {}),
        "library": config.get("_kometa_reconciliation_library"),
        "scope": config.get("_kometa_reconciliation_scope"),
    }


def _title_year(record):
    title, year = record.get("title"), record.get("year")
    if isinstance(title, str) and title.strip() and str(year).isdigit():
        return title.casefold(), str(year)
    return None


def _identity(match, kind):
    value = str(match.get("mapping_id") or "")
    if value.isdigit():
        return ("tmdb_id" if kind == "movie" else "tvdb_id", value)
    if value.startswith("tt") and value[2:].isdigit():
        return "imdb_id", value
    title_year = _title_year(match)
    return ("title_year", title_year) if kind == "tv" and title_year else None


class InventoryIndex:
    """Lookup equivalent to checking the provider evidence in one inventory."""

    def __init__(self, records):
        self.matches = {}
        self.editions = {}
        self.complete = {"tmdb_id", "tvdb_id", "imdb_id", "title_year"} if records else set()
        for record in records:
            for provider, value in (
                ("tmdb_id", str(record.get("tmdb_id") or "")),
                ("tvdb_id", str(record.get("tvdb_id") or "")),
                ("imdb_id", str(record.get("imdb_id") or "")),
                ("title_year", _title_year(record)),
            ):
                if value:
                    identity = (provider, value)
                    self.matches.setdefault(identity, []).append(record)
                    self.editions.setdefault(identity, set()).add(record.get("edition") or None)
                else:
                    self.complete.discard(provider)

    def present(self, match, kind):
        identity = _identity(match, kind)
        if identity is None:
            return None
        matching = self.matches.get(identity)
        if matching:
            if identity[0] == "title_year" and len(matching) != 1:
                return None
            if match.get("edition"):
                return isinstance(match["edition"], str) and match["edition"] in self.editions[identity]
            if match.get("blank_edition"):
                return None in self.editions[identity]
            return True
        return False if identity[0] in self.complete else None


def _restored_entry(entry):
    """JSON object keys are strings; restore canonical Kometa season/episode numbers."""
    restored = copy.deepcopy(entry)
    def numbered(mapping):
        return {
            int(k) if isinstance(k, str) and k.isascii() and k.isdecimal() and str(int(k)) == k else k: v
            for k, v in mapping.items()
        }
    seasons = restored.get("seasons")
    if isinstance(seasons, dict):
        restored["seasons"] = numbered(seasons)
        for season in seasons.values():
            if isinstance(season, dict) and isinstance(season.get("episodes"), dict):
                season["episodes"] = numbered(season["episodes"])
    return restored


def reconcile_kometa_metadata(config, inventories, *, complete, unchanged_documents=None):
    """Run even on incremental jobs, but never infer absence from partial scans.

    Freshly generated entries establish ownership. Restore deferred definitions
    from the native catalogue and preserve unowned active entries.
    Persist a catalogue superset before replacing YAML, then compact afterwards.
    """
    result = {
        "schema": 1,
        "deferred": 0,
        "restored": 0,
        "protected": 0,
        "actions": [],
    }
    config["_kometa_reconciliation"] = result
    if config.get("settings", {}).get("mode", "kometa").lower() != "kometa":
        return {**result, "status": "not_applicable"}
    if not complete or config.get("settings", {}).get("dry_run", False):
        result["status"] = "deferred"
        return result
    root = Path(config.get("settings", {}).get("path", "."))
    state_path = root / ".metafusion" / "metadata-reconciliation.json"
    try:
        state = json.loads(state_path.read_text())
    except FileNotFoundError:
        state = {"schema": 1, "owned": {}, "deferred": {}}
    if state.get("schema") != 1 or not all(
        isinstance(state.get(k), dict) for k in ("owned", "deferred")
    ):
        raise ValueError("Unsupported Kometa reconciliation catalogue; originals preserved")
    for kind in ("movie", "tv"):
        records = [r for r in inventories if r.get("media_type") == kind]
        path = root / "metadata" / f"{kind}_metadata.yml"
        if not records:
            continue
        try:
            source = path.read_bytes()
        except FileNotFoundError:
            continue
        snapshot = (True, hashlib.sha256(source).hexdigest())
        cached = (unchanged_documents or {}).get(path)
        if cached and cached[0] == snapshot:
            document = cached[1]
        else:
            document = yaml.safe_load(source) or {}
        validate_metadata_document(document)
        entries = document.get("metadata") or {}
        catalogue_changed = kind not in state["owned"] or kind not in state["deferred"]
        owned = state["owned"].setdefault(kind, {})
        pending = state["deferred"].setdefault(kind, {})
        for name, claim in config.get("_kometa_generated_definitions", {}).get(kind, {}).items():
            if name in entries and entries[name].get("match") == claim["match"] and owned.get(name) != claim:
                owned[name] = copy.deepcopy(claim)
                catalogue_changed = True
        # Reconciliation only adds/removes whole titles. Never edit the parsed
        # entries in place or compare two mutable views to decide whether to write.
        restore = {}
        already_restored = set()
        defer = {}

        def target(match, kind=kind):
            edition = match.get("edition")
            if isinstance(edition, (dict, list)):
                edition = (yaml.safe_dump(edition, sort_keys=True),)
            return (_identity(match, kind), edition, bool(match.get("blank_edition")))

        global_index = InventoryIndex(records)
        grouped = {}
        for record in records:
            grouped.setdefault(record.get("scope"), []).append(record)
        scoped_indexes = {key: InventoryIndex(group) for key, group in grouped.items()}
        current_matches = {
            target(v.get("match") or {}) for v in entries.values() if isinstance(v, dict)
        }
        for name, entry in pending.items():
            match = entry.get("match") or {}
            if name in entries:
                # A restart can occur after the YAML replacement and before catalogue
                # compaction. Retire only an exact copy with a confirmed owner.
                claim = owned.get(name, {})
                scope = claim.get("scope")
                if (claim.get("match") == match and scope in scoped_indexes
                        and scope not in config.get("_held_inventory_scopes", ())
                        and scoped_indexes[scope].present(match, kind) is True
                        and _restored_entry(entry) == entries[name]):
                    already_restored.add(name)
                continue
            if target(match) in current_matches:
                continue  # Never overwrite a fresh/manual alias.
            if global_index.present(match, kind) is True:
                restore[name] = _restored_entry(entry)
                identity = _identity(match, kind)
                matches = global_index.matches[identity]
                libraries = {r.get("library_name") for r in matches}
                scopes = {r.get("scope") for r in matches}
                owned[name] = {
                    "match": copy.deepcopy(match),
                    "library": next(iter(libraries)) if len(libraries) == 1 else None,
                    "scope": next(iter(scopes)) if len(scopes) == 1 else None,
                }
                catalogue_changed = True
                result["restored"] += 1
                result["actions"].append(f"Restored {kind} definition: {name}")
        for name, claim in list(owned.items()):
            match = claim["match"]
            scope = claim.get("scope")
            index = scoped_indexes.get(scope) if scope else None
            if name not in entries:
                continue
            if entries[name].get("match") != match:
                result["protected"] += 1
                continue
            held = scope in config.get("_held_inventory_scopes", ())
            present = index.present(match, kind) if index and not held else None
            if present is False:
                defer[name] = copy.deepcopy(entries[name])
                result["deferred"] += 1
                result["actions"].append(f"Deferred absent {kind} definition: {name}")
            elif present is None:
                result["protected"] += 1
        # Durable preservation precedes YAML removal; restoration precedes prune.
        pending.update(defer)
        if catalogue_changed or defer:
            atomic_write_json(state_path, state, backup=True)
        active = entries
        if restore or defer:
            active = {name: entry for name, entry in entries.items() if name not in defer}
            active.update(restore)
            document["metadata"] = active
            output = config.get("output", {})
            write_kometa_metadata(
                path,
                document,
                library_type=kind,
                backup_count=max(1, output.get("backup_count", 3)),
                expected_snapshot=snapshot,
            )
        if "_readback_documents" in config:
            config["_readback_documents"][kind] = active
        if restore or already_restored:
            for name in already_restored.union(restore):
                del pending[name]
            atomic_write_json(state_path, state, backup=True)
    result["status"] = "ok"
    result["actions"] = result["actions"][:50]
    return result
