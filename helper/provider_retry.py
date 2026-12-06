"""Bounded provider retries stored alongside the existing findings state."""

import hashlib
import json
import sqlite3
import time
from datetime import datetime, timezone

from helper.episode_identity import EPISODE_DETAIL_JOB_LIMIT, EPISODE_DETAIL_SHOW_LIMIT
from helper.incremental import normalize_plex_updated_at
from helper.metadata_provenance import value_fingerprint
from helper.state_db import (
    StateDatabaseError,
    load_provider_retry_records,
    save_provider_retry_changes,
)

_ARTWORK_COOLDOWN = 3600
_QUEUE_RETENTION = 90 * 86400
_POLICY_RECHECK = 86400


def plex_recovery_policy(config):
    return value_fingerprint((config.get("settings", {}).get("mode"), config.get("plex_metadata", {})))


def episode_binding(evidence):
    return {field: str(evidence[field]) for field in ("rating_key", "tmdb_id", "media_key", "episode_order") if evidence.get(field)}


def changed_binding(previous, current):
    return any(current.get(field) is not None and current[field] != value for field, value in previous.items())


def held_episode_output(row, evidence):
    hold = row.get("policy_hold")
    if hold and hold["binding"] == episode_binding(evidence):
        return hold["proof"]
    return None


def episode_overview_retry_after(episode, gaps):
    """Wait for the announced premiere when the only missing field is its overview."""
    if gaps != ("overview",):
        return None
    try:
        return datetime.fromisoformat(episode["air_date"]).replace(tzinfo=timezone.utc).timestamp()
    except (KeyError, TypeError, ValueError):
        return None


class EpisodeRecoveryQueue:
    def __init__(self, rows, now):
        self.now = now
        self.rows = {
            key: dict(row) for key, row in rows.items()
            if row["queued"] + _QUEUE_RETENTION > now
        }
        self.reserved = {}
        self.ratings = {}
        self.inventory = {}

    def reserve(self, active):
        """Give older eligible gaps priority across all libraries in the run."""
        if not self.rows:
            return
        active = set(active)
        counts = {}
        candidates = sorted(self.rows.items(), key=lambda pair: (pair[1]["attempted"], pair[1]["queued"], pair[0]))
        for key, row in candidates:
            item = tuple(row["item"])
            if item not in active or row["due"] > self.now:
                continue
            if counts.get(item, 0) >= EPISODE_DETAIL_SHOW_LIMIT:
                continue
            self.reserved[key] = item
            counts[item] = counts.get(item, 0) + 1
            self.ratings.setdefault(item[:2], set()).add(item[2])
            if len(self.reserved) == EPISODE_DETAIL_JOB_LIMIT:
                break

    def wake(self, events):
        """Replay-safe wake-up from explicitly identified TMDb season or episode events."""
        if not events:
            return 0
        woken = 0
        for row in self.rows.values():
            source = row.get("source")
            if not isinstance(source, list) or len(source) != 3:
                continue
            show, season, episode = source
            identifiers = [episode]
            if row.get("kind") == "conflict":
                identifiers.extend(identifier for identifier in row.get("conflicting_ids", ()) if identifier.isascii() and identifier.isdecimal())
            stamp = max(
                events.get((show, season, None), 0),
                *(events.get((show, season, identifier), 0) for identifier in identifiers),
                *(events.get((show, None, identifier), 0) for identifier in identifiers if identifier is not None),
            )
            if max(row["attempted"], row.get("provider_revision", 0)) < stamp <= self.now:
                row["provider_revision"] = stamp
                row.pop("policy_hold", None)
                if row["due"] > self.now:
                    row["due"] = self.now
                    row["empty_checks"] = 0
                    woken += 1
        return woken

    def wake_plex_holds(self, policies, updates):
        for row in self.rows.values():
            hold = row.get("policy_hold")
            if not hold:
                continue
            item = tuple(row["item"])
            policy = policies.get(item[:2])
            updated = normalize_plex_updated_at(updates.get(item))
            if (policy is not None and hold["policy"] != policy) or (updated and updated != hold.get("show_updated_at")):
                row["due"] = self.now

    def hold_output(self, receipt, proof, reasons, policy, evidence, updated_at=None):
        key, signature = receipt
        row = self.rows.get(key)
        binding = episode_binding(evidence)
        if row and row["signature"] == signature and binding.get("rating_key"):
            previous = row.get("policy_hold", {})
            row["policy_hold"] = {
                "proof": proof, "reasons": reasons, "policy": policy, "binding": binding,
                "show_updated_at": normalize_plex_updated_at(updated_at),
            }
            row["binding"] = binding
            row["due"] = self.now + _POLICY_RECHECK
            return previous.get("reasons") != reasons
        return False

    def note_inventory(self, scope, items, expected_counts):
        queued = {tuple(row["item"])[2] for row in self.rows.values() if tuple(row["item"][:2]) == scope}
        self.inventory[scope] = {
            str(meta["ratingKey"]): (meta["seasons_episodes"], meta.get("episode_evidence") or {})
            for meta in items
            if meta.get("child_inventory_complete") and meta.get("seasons_episodes") is not None
            and str(meta.get("ratingKey")) in queued
            and self._complete_episode_count(meta["seasons_episodes"], expected_counts.get(str(meta["ratingKey"])))
        }

    @staticmethod
    def _complete_episode_count(seasons, expected):
        return expected is None or sum(len(numbers) for numbers in seasons.values()) == expected

    def retire(self, trusted_inventory, logger=None):
        retired = 0
        for key, row in list(self.rows.items()):
            server, library, show = row["item"]
            scope = server, library
            ratings = trusted_inventory.get(scope)
            if ratings is None:
                continue
            if show in ratings:
                inventory = self.inventory.get(scope, {}).get(show)
                slot = tuple(row.get("slot") or json.loads(key)[1])
                if inventory is None or not self._obsolete_episode(row, slot, inventory):
                    continue
            self.finish(key, recovered=True, confirmed=True)
            retired += 1
        if retired and logger:
            logger.info("[Recovery] Retired %d episode retries after verified Plex inventory", retired)
        return retired

    @staticmethod
    def _obsolete_episode(row, slot, inventory):
        seasons, evidence = inventory
        season, episode = slot
        matches = list(seasons.get(season, ())).count(episode)
        return matches == 0 or (matches == 1 and changed_binding(
            row.get("binding", {}), episode_binding(evidence.get(slot, {})),
        ))

    @staticmethod
    def key(item, slot):
        return json.dumps((item, slot), separators=(",", ":"))

    def conflict(self, item, slot):
        key = self.key(item, slot)
        row = self.rows.get(key)
        return key if row and row.get("kind") == "conflict" and not row.get("policy_hold") else None

    def observe(self, item, slot, signature, gaps, *, source=None, target=None, direct=False, kind="fields", language=None, evidence=None, not_before=None):
        key = self.key(item, slot)
        row = self.rows.get(key)
        if not row or row["signature"] != signature:
            self.rows[key] = {
                "item": list(item), "signature": signature, "queued": self.now,
                "attempted": row["attempted"] if row else 0, "due": not_before or 0, "empty_checks": 0,
                "provider_revision": row.get("provider_revision", 0) if row and row.get("source") == list(source or ()) else 0,
            }
        row = self.rows[key]
        if source:
            row["source"] = list(source)
        binding = episode_binding(evidence or {})
        if binding:
            row["binding"] = binding
        row["slot"] = list(slot)
        if target:
            row["target"] = list(target)
            row["kind"] = kind
            row["direct"] = direct
            row["fields"] = list(gaps) if kind == "fields" else []
            row["language"] = language
        return key

    def receipt(self, key):
        """Leave the row recoverable until the caller confirms its output."""
        self.finish(key, recovered=False, confirmed=False)
        return key, self.rows[key]["signature"]

    def acknowledge(self, receipts):
        for key, signature in receipts:
            row = self.rows.get(key)
            if row and row["signature"] == signature:
                self.finish(key, recovered=True, confirmed=True)

    def selected(self, item):
        return [(key, self.rows[key]) for key, owner in self.reserved.items() if owner == item]

    def claim(self, key, remaining, show_remaining):
        row = self.rows[key]
        if row["due"] > self.now or not remaining:
            return False
        if key not in self.reserved:
            item = tuple(row["item"])
            if remaining <= len(self.reserved) or show_remaining <= sum(
                reserved == item for reserved in self.reserved.values()
            ):
                return False
        self.reserved.pop(key, None)
        return True

    def retrying(self, key):
        return bool(self.rows[key]["attempted"])

    def finish(self, key, *, recovered, confirmed):
        self.reserved.pop(key, None)
        if recovered:
            self.rows.pop(key, None)
            return
        row = self.rows[key]
        row["attempted"] = self.now
        if confirmed:
            row["empty_checks"] = min(6, row["empty_checks"] + 1)
            first_delay = 86400 if row.get("catalogue_gap") else 6 * 3600
            delay = min(7 * 86400, first_delay * 2 ** (row["empty_checks"] - 1))
        else:
            delay = 1800
        row["due"] = self.now + delay

    def snapshot(self):
        # A stale reservation must yield a turn even when a changed inventory
        # or a policy exception prevents us from revisiting the original slot.
        for key in self.reserved.keys() & self.rows.keys():
            row = self.rows[key]
            row["attempted"] = self.now
            row["due"] = max(row["due"], self.now + 1800)
        oldest = sorted(self.rows, key=lambda key: (self.rows[key]["attempted"], self.rows[key]["queued"], key))
        return {key: self.rows[key] for key in oldest[:10000]}


class ArtworkCooldown:
    def __init__(self, rows, now):
        self.now = now
        self.rows = {key: dict(row) for key, row in rows.items() if row["expires"] > now}

    @staticmethod
    def _key(provider, path):
        return hashlib.sha256(f"{provider}\0{path}".encode()).hexdigest()

    def status(self, provider, path):
        result = self.rows.get(self._key(provider, path))
        return result["status"] if result and result["expires"] > self.now else None

    def remember(self, provider, path, status):
        if path and status in {404, 410}:
            self.rows[self._key(provider, path)] = {
                "status": status, "expires": self.now + _ARTWORK_COOLDOWN,
            }

    def snapshot(self):
        newest = sorted(self.rows, key=lambda key: self.rows[key]["expires"], reverse=True)
        return {key: self.rows[key] for key in newest[:2048]}


class ProviderRetryState:
    def __init__(self, saved, now=None, *, path=None):
        self.saved = saved
        self.path = path
        stamp = time.time() if now is None else now
        self.episodes = EpisodeRecoveryQueue(saved.get("episodes", {}), stamp)
        self.artwork = ArtworkCooldown(saved.get("artwork", {}), stamp)

    @classmethod
    def load(cls, logger, *, path=None, writable=True):
        try:
            return cls(load_provider_retry_records(path=path, writable=writable), path=path)
        except (StateDatabaseError, sqlite3.Error, OSError, AttributeError, KeyError, TypeError, ValueError) as error:
            logger.warning("[Recovery] Unable to read provider retry state | %s", error)
            return cls({}, path=path)

    def checkpoint(self, receipts):
        """Persist newly staged rows before touching either metadata output."""
        baseline = self.saved.setdefault("episodes", {})
        unpersisted = {}
        for key, signature in receipts:
            row = self.episodes.rows.get(key)
            if row and row["signature"] == signature and baseline.get(key, {}).get("signature") != signature:
                unpersisted[key] = row.copy()
        if unpersisted:
            save_provider_retry_changes(unpersisted, path=self.path)
            baseline.update(unpersisted)

    def save(self, logger):
        episodes = self.episodes.snapshot()
        baseline = self.saved.get("episodes", {})
        changed = {key: row for key, row in episodes.items() if baseline.get(key) != row}
        removed = baseline.keys() - episodes.keys()
        artwork = self.artwork.snapshot()
        if artwork == self.saved.get("artwork", {}):
            artwork = None
        if changed or removed or artwork is not None:
            try:
                save_provider_retry_changes(changed, removed, artwork, path=self.path)
            except (StateDatabaseError, sqlite3.Error, OSError) as error:
                logger.warning("[Recovery] Unable to save provider retry state | %s", error)
