"""Bounded provider retries stored alongside the existing findings state."""

import hashlib
import json
import sqlite3
import time

from helper.episode_identity import EPISODE_DETAIL_JOB_LIMIT, EPISODE_DETAIL_SHOW_LIMIT
from helper.state_db import StateDatabaseError

_STATE_KEY = "provider_retry_windows"
_ARTWORK_COOLDOWN = 3600
_QUEUE_RETENTION = 90 * 86400


class EpisodeRecoveryQueue:
    def __init__(self, rows, now):
        self.now = now
        self.rows = {
            key: dict(row) for key, row in rows.items()
            if row["queued"] + _QUEUE_RETENTION > now
        }
        self.reserved = {}
        self.ratings = {}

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
                if row["due"] > self.now:
                    row["due"] = self.now
                    row["empty_checks"] = 0
                    woken += 1
        return woken

    @staticmethod
    def key(item, slot):
        return json.dumps((item, slot), separators=(",", ":"))

    def conflict(self, item, slot):
        key = self.key(item, slot)
        row = self.rows.get(key)
        return key if row and row.get("kind") == "conflict" else None

    def observe(self, item, slot, signature, gaps, *, source=None, target=None, direct=False, kind="fields", language=None):
        key = self.key(item, slot)
        row = self.rows.get(key)
        if not row or row["signature"] != signature:
            self.rows[key] = {
                "item": list(item), "signature": signature, "queued": self.now,
                "attempted": row["attempted"] if row else 0, "due": 0, "empty_checks": 0,
                "provider_revision": row.get("provider_revision", 0) if row and row.get("source") == list(source or ()) else 0,
            }
        row = self.rows[key]
        if source:
            row["source"] = list(source)
        if target:
            row["slot"] = list(slot)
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
            delay = min(7 * 86400, 6 * 3600 * 2 ** (row["empty_checks"] - 1))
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
    def __init__(self, saved, now=None):
        self.saved = saved
        stamp = time.time() if now is None else now
        self.episodes = EpisodeRecoveryQueue(saved.get("episodes", {}), stamp)
        self.artwork = ArtworkCooldown(saved.get("artwork", {}), stamp)

    @classmethod
    def load(cls, load_record, logger):
        try:
            return cls(load_record(_STATE_KEY) or {})
        except (StateDatabaseError, sqlite3.Error, OSError, AttributeError, KeyError, TypeError, ValueError) as error:
            logger.warning("[Recovery] Unable to read provider retry state | %s", error)
            return cls({})

    def checkpoint(self, receipts, save_record):
        """Persist newly staged rows before touching either metadata output."""
        baseline = self.saved.get("episodes", {})
        unpersisted = {}
        for key, signature in receipts:
            row = self.episodes.rows.get(key)
            if row and row["signature"] == signature and baseline.get(key, {}).get("signature") != signature:
                unpersisted[key] = row.copy()
        if unpersisted:
            record = {**self.saved, "episodes": baseline | unpersisted}
            save_record(_STATE_KEY, record)
            self.saved = record

    def save(self, save_record, logger):
        snapshot = {"episodes": self.episodes.snapshot(), "artwork": self.artwork.snapshot()}
        if snapshot != self.saved and (any(snapshot.values()) or self.saved):
            try:
                save_record(_STATE_KEY, snapshot)
            except (StateDatabaseError, sqlite3.Error, OSError) as error:
                logger.warning("[Recovery] Unable to save provider retry state | %s", error)
