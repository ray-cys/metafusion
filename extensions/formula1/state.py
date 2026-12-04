"""Private SQLite state for the Formula 1 extension."""

import json
import logging
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from helper.migration_snapshot import migration_snapshot

SCHEMA_VERSION = 2
FILE_MODE = 0o664

EPISODE_CHECK_PROVIDER = "local_episode_artwork"
EPISODE_CHECK_TTL_HOURS = 168
_CACHE_UPSERT = """INSERT INTO provider_cache(provider, cache_key, payload, fetched_at, expires_at)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(provider, cache_key) DO UPDATE SET
                     payload=excluded.payload, fetched_at=excluded.fetched_at,
                     expires_at=excluded.expires_at"""


def verification_artwork_key(item):
    return f"{item.get('child_key') or ''}/{item['asset_type']}"


def utc_now():
    return datetime.now(timezone.utc)


class Formula1StateError(RuntimeError):
    """Raised when Formula 1 state cannot be initialized safely."""


class Formula1State:
    """Small extension-owned store; no table is shared with MetaFusion core."""

    def __init__(self, path):
        memory = str(path) == ":memory:"
        self.path = Path(path)
        self._episode_checks = {}
        self.episode_checksum_reuses = 0
        if not memory:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        existed = False if memory else self.path.exists()
        try:
            self.connection = sqlite3.connect(str(path), timeout=10)
        except (OSError, sqlite3.Error) as error:
            raise Formula1StateError(
                f"Unable to initialize Formula 1 state: {self.path}"
            ) from error
        try:
            self.connection.row_factory = sqlite3.Row
            self.connection.execute("PRAGMA busy_timeout = 10000")
            self.connection.execute("PRAGMA journal_mode = WAL")
            if existed and self.connection.execute("SELECT 1 FROM sqlite_master WHERE name='schema_info'").fetchone():
                previous = self.connection.execute("SELECT version FROM schema_info").fetchone()
                if previous and previous[0] == 1:
                    migration_snapshot(self.connection, self.path, 1, "SELECT version FROM schema_info")
            self._initialize()
        except Formula1StateError:
            self.connection.close()
            raise
        except (OSError, sqlite3.Error) as error:
            self.connection.close()
            raise Formula1StateError(
                f"Unable to initialize Formula 1 state: {self.path}"
            ) from error
        if not existed and not memory:
            os.chmod(self.path, FILE_MODE)

    def _initialize(self):
        with self.connection:
            self.connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS inventory_acceptance(scope TEXT PRIMARY KEY, token TEXT);
                CREATE TABLE IF NOT EXISTS schema_info (
                    version INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS provider_cache (
                    provider TEXT NOT NULL,
                    cache_key TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    fetched_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    PRIMARY KEY (provider, cache_key)
                );
                CREATE TABLE IF NOT EXISTS item_bindings (
                    logical_key TEXT PRIMARY KEY,
                    plex_rating_key TEXT,
                    media_path TEXT NOT NULL,
                    title TEXT NOT NULL,
                    naming_profile TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS artwork_state (
                    logical_key TEXT PRIMARY KEY,
                    destination TEXT NOT NULL,
                    fingerprint TEXT NOT NULL,
                    checksum TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS run_history (
                    run_id TEXT PRIMARY KEY,
                    started_at TEXT NOT NULL,
                    finished_at TEXT,
                    status TEXT NOT NULL,
                    summary TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS cleanup_candidates (
                    logical_key TEXT PRIMARY KEY,
                    payload TEXT NOT NULL,
                    first_missing_at TEXT NOT NULL,
                    missing_scans INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS cleanup_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    logical_key TEXT NOT NULL,
                    action TEXT NOT NULL,
                    details TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS show_rotation_state (
                    logical_key TEXT PRIMARY KEY,
                    season_year INTEGER NOT NULL,
                    trigger_round INTEGER NOT NULL,
                    constructor_id TEXT NOT NULL,
                    source TEXT NOT NULL,
                    poster_destination TEXT NOT NULL,
                    poster_checksum TEXT NOT NULL,
                    background_destination TEXT NOT NULL,
                    background_checksum TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS show_rotation_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    logical_key TEXT NOT NULL,
                    season_year INTEGER NOT NULL,
                    trigger_round INTEGER NOT NULL,
                    constructor_id TEXT NOT NULL,
                    source TEXT NOT NULL,
                    poster_destination TEXT NOT NULL,
                    background_destination TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    UNIQUE(logical_key, trigger_round, source)
                );
                CREATE TABLE IF NOT EXISTS library_binding (
                    id INTEGER PRIMARY KEY CHECK(id=1), scope TEXT NOT NULL, names TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS championship_outputs (
                    year INTEGER PRIMARY KEY, scope TEXT NOT NULL, rating_key TEXT NOT NULL,
                    metadata_dir TEXT NOT NULL, yaml_digest TEXT, missing_since TEXT, missing_scans INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS show_bindings (
                    season_year INTEGER PRIMARY KEY,
                    plex_rating_key TEXT NOT NULL,
                    title TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS event_identity_bindings (
                    season_year INTEGER NOT NULL,
                    round_number INTEGER NOT NULL,
                    alias TEXT NOT NULL,
                    scheduled_identity TEXT NOT NULL,
                    confidence REAL NOT NULL,
                    reason TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (season_year, round_number, alias)
                );
                CREATE TABLE IF NOT EXISTS episode_round_sources (
                    season_year INTEGER NOT NULL,
                    round_number INTEGER NOT NULL,
                    constructor_id TEXT NOT NULL,
                    source TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (season_year, round_number)
                );
                CREATE TABLE IF NOT EXISTS artwork_upgrade_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL,
                    policy_version INTEGER NOT NULL,
                    scope TEXT NOT NULL,
                    season_year INTEGER NOT NULL,
                    round_number INTEGER NOT NULL,
                    lane TEXT NOT NULL,
                    status TEXT NOT NULL,
                    old_provider TEXT,
                    new_provider TEXT,
                    old_source TEXT,
                    new_source TEXT,
                    details TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_artwork_upgrade_history_run
                    ON artwork_upgrade_history(run_id, id);
                CREATE TABLE IF NOT EXISTS application_verification_queue (
                    season_year INTEGER PRIMARY KEY,
                    plex_rating_key TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    due_at TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                """
            )
            row = self.connection.execute("SELECT version FROM schema_info LIMIT 1").fetchone()
            if row is None:
                self.connection.execute(
                    "INSERT INTO schema_info(version) VALUES (?)", (SCHEMA_VERSION,)
                )
            elif int(row["version"]) == 1:
                self.connection.execute("UPDATE schema_info SET version=?", (SCHEMA_VERSION,))
            elif int(row["version"]) != SCHEMA_VERSION:
                raise Formula1StateError(
                    f"Unsupported Formula 1 state schema {row['version']}; expected {SCHEMA_VERSION}"
                )

    def load_preview(self, path):
        """Copy existing state into the in-memory dry run without migrating the live file."""
        if Path(path).is_file():
            source = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
            try:
                source.backup(self.connection)
            finally:
                source.close()
            self._initialize()

    def close(self):
        if self._episode_checks:
            try:
                with self.connection:
                    self.connection.executemany(_CACHE_UPSERT, (
                        (EPISODE_CHECK_PROVIDER, key, json.dumps(payload), checked.isoformat(),
                         (checked + timedelta(hours=EPISODE_CHECK_TTL_HOURS)).isoformat())
                        for key, (checked, payload) in self._episode_checks.items()
                    ))
            except sqlite3.Error:
                logging.getLogger(__name__).warning("[Formula 1] Episode artwork checksum cache could not be saved")
        self.connection.close()

    def episode_checksum_proof(self, logical_key):
        in_run = self._episode_checks.get(logical_key)
        if in_run:
            return in_run[1]
        try:
            return self.cache_get(EPISODE_CHECK_PROVIDER, logical_key)
        except (sqlite3.Error, ValueError):
            return None

    def remember_episode_checksum(self, logical_key, proof):
        self._episode_checks[logical_key] = (utc_now(), proof)

    def cache_get(self, provider, key, *, allow_expired=False, now=None):
        row = self.connection.execute(
            "SELECT payload, expires_at FROM provider_cache WHERE provider=? AND cache_key=?",
            (provider, key),
        ).fetchone()
        if row is None:
            return None
        current = now or utc_now()
        expires = datetime.fromisoformat(row["expires_at"])
        if expires < current and not allow_expired:
            return None
        return json.loads(row["payload"])

    def cache_put(self, provider, key, payload, ttl_hours, *, now=None):
        current = now or utc_now()
        expires = current + timedelta(hours=float(ttl_hours))
        with self.connection:
            self.connection.execute(
                _CACHE_UPSERT,
                (
                    provider,
                    key,
                    json.dumps(payload, sort_keys=True),
                    current.isoformat(),
                    expires.isoformat(),
                ),
            )

    def bindings(self):
        rows = self.connection.execute(
            "SELECT * FROM item_bindings ORDER BY logical_key"
        ).fetchall()
        return {row["logical_key"]: dict(row) for row in rows}

    def bind(self, logical_key, rating_key, path, title, profile, *, now=None):
        current = (now or utc_now()).isoformat()
        with self.connection:
            self.connection.execute(
                """INSERT INTO item_bindings(
                       logical_key, plex_rating_key, media_path, title, naming_profile, updated_at
                   ) VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(logical_key) DO UPDATE SET
                     plex_rating_key=excluded.plex_rating_key,
                     media_path=excluded.media_path,
                     title=excluded.title,
                     naming_profile=excluded.naming_profile,
                     updated_at=excluded.updated_at""",
                (logical_key, rating_key, str(path), title, profile, current),
            )

    def artwork(self, logical_key):
        row = self.connection.execute(
            "SELECT * FROM artwork_state WHERE logical_key=?", (logical_key,)
        ).fetchone()
        return dict(row) if row is not None else None

    def save_artwork(self, logical_key, destination, fingerprint, checksum, *, now=None):
        current = (now or utc_now()).isoformat()
        with self.connection:
            self.connection.execute(
                """INSERT INTO artwork_state(
                       logical_key, destination, fingerprint, checksum, updated_at
                   ) VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(logical_key) DO UPDATE SET
                     destination=excluded.destination, fingerprint=excluded.fingerprint,
                     checksum=excluded.checksum, updated_at=excluded.updated_at""",
                (logical_key, str(destination), fingerprint, checksum, current),
            )

    def remove_artwork(self, logical_key):
        self._episode_checks.pop(logical_key, None)
        with self.connection:
            self.connection.execute("DELETE FROM artwork_state WHERE logical_key=?", (logical_key,))
            self.connection.execute("DELETE FROM provider_cache WHERE provider=? AND cache_key=?",
                                    (EPISODE_CHECK_PROVIDER, logical_key))

    def show_rotation(self, logical_key):
        row = self.connection.execute(
            "SELECT * FROM show_rotation_state WHERE logical_key=?", (logical_key,)
        ).fetchone()
        if row is None:
            return None
        value = dict(row)
        value["source"] = json.loads(value["source"])
        return value

    def save_show_rotation(
        self,
        logical_key,
        season_year,
        trigger_round,
        constructor_id,
        source,
        poster_destination,
        poster_checksum,
        background_destination,
        background_checksum,
        *,
        now=None,
    ):
        current = (now or utc_now()).isoformat()
        source_json = json.dumps(source, sort_keys=True)
        with self.connection:
            self.connection.execute(
                """INSERT INTO show_rotation_state(
                       logical_key, season_year, trigger_round, constructor_id, source,
                       poster_destination, poster_checksum, background_destination,
                       background_checksum, updated_at
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(logical_key) DO UPDATE SET
                     season_year=excluded.season_year,
                     trigger_round=excluded.trigger_round,
                     constructor_id=excluded.constructor_id,
                     source=excluded.source,
                     poster_destination=excluded.poster_destination,
                     poster_checksum=excluded.poster_checksum,
                     background_destination=excluded.background_destination,
                     background_checksum=excluded.background_checksum,
                     updated_at=excluded.updated_at""",
                (
                    logical_key,
                    int(season_year),
                    int(trigger_round),
                    constructor_id,
                    source_json,
                    str(poster_destination),
                    poster_checksum,
                    str(background_destination),
                    background_checksum,
                    current,
                ),
            )
            history_exists = self.connection.execute(
                """SELECT 1 FROM show_rotation_history
                   WHERE logical_key=? AND trigger_round=? AND constructor_id=? LIMIT 1""",
                (logical_key, int(trigger_round), constructor_id),
            ).fetchone()
            if history_exists is None:
                self.connection.execute(
                    """INSERT INTO show_rotation_history(
                           logical_key, season_year, trigger_round, constructor_id, source,
                           poster_destination, background_destination, created_at
                       ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        logical_key,
                        int(season_year),
                        int(trigger_round),
                        constructor_id,
                        source_json,
                        str(poster_destination),
                        str(background_destination),
                        current,
                    ),
                )
            else:
                self.connection.execute(
                    """UPDATE show_rotation_history
                       SET source=?, poster_destination=?, background_destination=?
                       WHERE logical_key=? AND trigger_round=? AND constructor_id=?""",
                    (
                        source_json,
                        str(poster_destination),
                        str(background_destination),
                        logical_key,
                        int(trigger_round),
                        constructor_id,
                    ),
                )

    def show_rotation_history(self):
        rows = self.connection.execute(
            "SELECT * FROM show_rotation_history ORDER BY season_year, trigger_round, id"
        ).fetchall()
        values = []
        for row in rows:
            value = dict(row)
            value["source"] = json.loads(value["source"])
            values.append(value)
        return values

    def remove_show_rotation_history(self, history_id):
        with self.connection:
            self.connection.execute(
                "DELETE FROM show_rotation_history WHERE id=?", (int(history_id),)
            )

    def show_binding(self, season_year):
        row = self.connection.execute(
            "SELECT * FROM show_bindings WHERE season_year=?", (int(season_year),)
        ).fetchone()
        return dict(row) if row is not None else None

    def bind_show(self, season_year, rating_key, title, *, now=None):
        current = (now or utc_now()).isoformat()
        with self.connection:
            self.connection.execute(
                """INSERT INTO show_bindings(season_year, plex_rating_key, title, updated_at)
                   VALUES (?, ?, ?, ?)
                   ON CONFLICT(season_year) DO UPDATE SET
                     plex_rating_key=excluded.plex_rating_key,
                     title=excluded.title,
                     updated_at=excluded.updated_at""",
                (int(season_year), str(rating_key), str(title), current),
            )

    def event_identity(self, season_year, round_number, alias):
        row = self.connection.execute(
            """SELECT * FROM event_identity_bindings
               WHERE season_year=? AND round_number=? AND alias=?""",
            (int(season_year), int(round_number), str(alias)),
        ).fetchone()
        return dict(row) if row is not None else None

    def bind_event_identity(
        self,
        season_year,
        round_number,
        alias,
        scheduled_identity,
        confidence,
        reason,
        *,
        now=None,
    ):
        current = (now or utc_now()).isoformat()
        with self.connection:
            self.connection.execute(
                """INSERT INTO event_identity_bindings(
                       season_year, round_number, alias, scheduled_identity,
                       confidence, reason, updated_at
                   ) VALUES (?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(season_year, round_number, alias) DO UPDATE SET
                     scheduled_identity=excluded.scheduled_identity,
                     confidence=excluded.confidence,
                     reason=excluded.reason,
                     updated_at=excluded.updated_at""",
                (
                    int(season_year),
                    int(round_number),
                    str(alias),
                    str(scheduled_identity),
                    float(confidence),
                    str(reason),
                    current,
                ),
            )

    def episode_round_source(self, season_year, round_number):
        row = self.connection.execute(
            """SELECT * FROM episode_round_sources
               WHERE season_year=? AND round_number=?""",
            (int(season_year), int(round_number)),
        ).fetchone()
        if row is None:
            return None
        value = dict(row)
        value["source"] = json.loads(value["source"])
        return value

    def episode_round_sources(self):
        rows = self.connection.execute(
            """SELECT * FROM episode_round_sources
               ORDER BY season_year, round_number"""
        ).fetchall()
        values = []
        for row in rows:
            value = dict(row)
            value["source"] = json.loads(value["source"])
            values.append(value)
        return values

    def save_episode_round_source(
        self, season_year, round_number, constructor_id, source, *, now=None
    ):
        current = (now or utc_now()).isoformat()
        with self.connection:
            self.connection.execute(
                """INSERT INTO episode_round_sources(
                       season_year, round_number, constructor_id, source, updated_at
                   ) VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(season_year, round_number) DO UPDATE SET
                     constructor_id=excluded.constructor_id,
                     source=excluded.source,
                     updated_at=excluded.updated_at""",
                (
                    int(season_year),
                    int(round_number),
                    str(constructor_id),
                    json.dumps(source, sort_keys=True),
                    current,
                ),
            )

    def record_artwork_upgrade(
        self,
        run_id,
        policy_version,
        scope,
        season_year,
        round_number,
        lane,
        status,
        *,
        old_provider=None,
        new_provider=None,
        old_source=None,
        new_source=None,
        details=None,
        now=None,
    ):
        current = (now or utc_now()).isoformat()
        with self.connection:
            self.connection.execute(
                """INSERT INTO artwork_upgrade_history(
                       run_id, policy_version, scope, season_year, round_number,
                       lane, status, old_provider, new_provider, old_source,
                       new_source, details, created_at
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    str(run_id),
                    int(policy_version),
                    str(scope),
                    int(season_year),
                    int(round_number),
                    str(lane),
                    str(status),
                    None if old_provider is None else str(old_provider),
                    None if new_provider is None else str(new_provider),
                    None if old_source is None else str(old_source),
                    None if new_source is None else str(new_source),
                    json.dumps(details or {}, sort_keys=True),
                    current,
                ),
            )

    def artwork_upgrade_history(self, *, run_id=None):
        query = "SELECT * FROM artwork_upgrade_history"
        parameters: tuple = ()
        if run_id is not None:
            query += " WHERE run_id=?"
            parameters = (str(run_id),)
        query += " ORDER BY id"
        rows = self.connection.execute(query, parameters).fetchall()
        values = []
        for row in rows:
            value = dict(row)
            value["details"] = json.loads(value["details"])
            values.append(value)
        return values

    def queue_application_verification(
        self, season_year, rating_key, payload, delay_hours, *, now=None
    ):
        current = now or utc_now()
        due_at = current + timedelta(hours=float(delay_hours))
        previous = self.connection.execute(
            "SELECT plex_rating_key, payload, due_at FROM application_verification_queue WHERE season_year=?",
            (int(season_year),),
        ).fetchone()
        fresh = [dict(item, due_at=due_at.isoformat()) for item in payload.get("artwork", [])]
        payload = {**payload, "artwork": fresh, "metadata_due": due_at.isoformat()}
        if previous and previous["plex_rating_key"] == str(rating_key):
            pending = json.loads(previous["payload"])
            identities = {verification_artwork_key(item) for item in fresh}
            payload["artwork"] = fresh + [
                {**item, "due_at": item.get("due_at", previous["due_at"])}
                for item in pending.get("artwork", [])
                if verification_artwork_key(item) not in identities
            ]
            payload["unmatched_keys"] = sorted(set(pending.get("unmatched_keys", [])) - identities)
            due_at = min(due_at, datetime.fromisoformat(previous["due_at"]))
        with self.connection:
            self.connection.execute(
                """INSERT INTO application_verification_queue(
                       season_year, plex_rating_key, payload, due_at, created_at
                   ) VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(season_year) DO UPDATE SET
                     plex_rating_key=excluded.plex_rating_key,
                     payload=excluded.payload,
                     due_at=excluded.due_at,
                     created_at=excluded.created_at""",
                (
                    int(season_year),
                    str(rating_key),
                    json.dumps(payload, sort_keys=True),
                    due_at.isoformat(),
                    current.isoformat(),
                ),
            )

    def due_application_verifications(self, *, now=None):
        current = (now or utc_now()).isoformat()
        rows = self.connection.execute(
            "SELECT * FROM application_verification_queue WHERE due_at<=? ORDER BY season_year",
            (current,),
        ).fetchall()
        values = []
        for row in rows:
            value = dict(row)
            value["payload"] = json.loads(value["payload"])
            values.append(value)
        return values

    def save_application_verification_progress(self, season_year, payload, due_at):
        with self.connection:
            self.connection.execute(
                "UPDATE application_verification_queue SET payload=?, due_at=? WHERE season_year=?",
                (json.dumps(payload, sort_keys=True), due_at, int(season_year)),
            )

    def complete_application_verification(self, season_year):
        with self.connection:
            self.connection.execute(
                "DELETE FROM application_verification_queue WHERE season_year=?",
                (int(season_year),),
            )

    def start_run(self, run_id, *, now=None):
        started = (now or utc_now()).isoformat()
        with self.connection:
            self.connection.execute(
                "INSERT INTO run_history VALUES (?, ?, NULL, 'running', '{}')",
                (run_id, started),
            )

    def finish_run(self, run_id, status, summary, *, now=None):
        finished = (now or utc_now()).isoformat()
        with self.connection:
            self.connection.execute(
                "UPDATE run_history SET finished_at=?, status=?, summary=? WHERE run_id=?",
                (finished, status, json.dumps(summary, sort_keys=True), run_id),
            )

    def reconcile_bindings(
        self, current_keys, *, cleanup, confirmation_scans, grace_hours, now=None
    ):
        """Return managed stale records eligible for explicit extension cleanup."""
        current = now or utc_now()
        existing = self.bindings()
        stale = []
        with self.connection:
            for logical_key in current_keys:
                self.connection.execute(
                    "DELETE FROM cleanup_candidates WHERE logical_key=?", (logical_key,)
                )
            for logical_key, binding in existing.items():
                if logical_key in current_keys:
                    continue
                row = self.connection.execute(
                    "SELECT * FROM cleanup_candidates WHERE logical_key=?", (logical_key,)
                ).fetchone()
                if row is None:
                    self.connection.execute(
                        "INSERT INTO cleanup_candidates VALUES (?, ?, ?, 1)",
                        (logical_key, json.dumps(binding, sort_keys=True), current.isoformat()),
                    )
                    scans, first_missing = 1, current
                else:
                    scans = int(row["missing_scans"]) + 1
                    first_missing = datetime.fromisoformat(row["first_missing_at"])
                    self.connection.execute(
                        "UPDATE cleanup_candidates SET missing_scans=? WHERE logical_key=?",
                        (scans, logical_key),
                    )
                if (
                    cleanup
                    and scans >= int(confirmation_scans)
                    and current - first_missing >= timedelta(hours=float(grace_hours))
                ):
                    stale.append(binding)
        return stale

    def remove_binding(self, logical_key, details, *, now=None):
        current = (now or utc_now()).isoformat()
        with self.connection:
            self.connection.execute("DELETE FROM item_bindings WHERE logical_key=?", (logical_key,))
            self.connection.execute("DELETE FROM artwork_state WHERE logical_key=?", (logical_key,))
            self.connection.execute(
                "DELETE FROM cleanup_candidates WHERE logical_key=?", (logical_key,)
            )
            self.connection.execute(
                "INSERT INTO cleanup_history(logical_key, action, details, created_at) VALUES (?, 'automatic', ?, ?)",
                (logical_key, json.dumps(details, sort_keys=True), current),
            )
