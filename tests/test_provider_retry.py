import logging

from helper import provider_retry, state_db
from helper.episode_identity import EPISODE_DETAIL_JOB_LIMIT
from helper.provider_retry import ProviderRetryState


def test_episode_gap_rotation_prioritizes_waiting_shows_and_backs_off_empty_fields():
    initial = ProviderRetryState({}, now=100_000)
    queue = initial.episodes
    items = [("server", "library" + str(i % 2), str(i)) for i in range(30)]
    keys = [queue.observe(item, (1, 1), "verified", ("overview",)) for item in items]
    queue.reserve(items)
    first = set(queue.reserved)
    assert len(first) == EPISODE_DETAIL_JOB_LIMIT
    novel = queue.observe(items[0], (1, 2), "new", ("overview",))
    assert not queue.claim(novel, EPISODE_DETAIL_JOB_LIMIT, 2)
    for offset, key in enumerate(queue.reserved.copy()):
        assert queue.claim(key, EPISODE_DETAIL_JOB_LIMIT - offset, 2)
        queue.finish(key, recovered=False, confirmed=True)
    saved = queue.snapshot()
    assert min(saved[key]["due"] for key in first) == 121_600
    retry = ProviderRetryState({"episodes": saved}, now=100_100).episodes
    retry.reserve(items)
    assert all(key in retry.reserved for key in set(keys) - first)
    assert not retry.claim(next(iter(first)), 24, 2)

    key = next(iter(first))
    slot = saved[key]["item"]
    assert retry.observe(tuple(slot), (1, 1), "changed Plex identity", ("overview",)) == key
    assert retry.claim(key, 24, 2) and retry.retrying(key)
    retry.finish(key, recovered=False, confirmed=False)
    assert retry.rows[key]["due"] == 101_900
    retry.finish(key, recovered=True, confirmed=True)
    assert key not in retry.rows


def test_provider_retry_persistence_and_artwork_cooldown(tmp_path):
    path = tmp_path / "retry.sqlite3"
    logger = logging.getLogger(__name__)
    retry = ProviderRetryState({}, now=1000, path=path)
    queue = retry.episodes
    item = ("server", "library", "1")
    keys = [queue.observe(item, (1, n), "verified", ("overview",)) for n in (1, 2, 3)]
    queue.observe(("server", "excluded", "2"), (1, 1), "verified", ("overview",))
    queue.reserve([item])
    assert set(queue.reserved) == set(keys[:2])
    assert not queue.claim(keys[2], 24, 2)
    queue.finish(keys[2], recovered=False, confirmed=True)

    for status in (422, 429, 503, None):
        retry.artwork.remember("tmdb", "/uncertain", status)
    retry.artwork.remember("tmdb", "/gone?token=example", 410)
    assert retry.artwork.status("tmdb", "/gone?token=example") == 410
    assert retry.artwork.status("fanart", "/gone?token=example") is None
    assert retry.artwork.status("tmdb", "/uncertain") is None
    retry.save(logger)
    snapshot = state_db.load_provider_retry_records(path=path)
    assert "token=example" not in str(snapshot)
    assert snapshot["episodes"][keys[0]]["due"] == 2800
    assert ProviderRetryState.load(logger, path=path).artwork.rows == {}
    changed = ProviderRetryState(snapshot, now=4601, path=path)
    assert changed.artwork.status("tmdb", "/gone?token=example") is None
    changed.save(logger)
    assert state_db.load_provider_retry_records(path=path)["artwork"] == {}
    unused = tmp_path / "unused.sqlite3"
    ProviderRetryState({}, path=unused).save(logger)
    assert not unused.exists()


def test_corrupt_retry_state_is_optional(caplog, monkeypatch):
    def unreadable(*_args, **_kwargs):
        raise OSError("storage unavailable")

    monkeypatch.setattr(provider_retry, "load_provider_retry_records", unreadable)
    monkeypatch.setattr(provider_retry, "save_provider_retry_changes", unreadable)
    retry = ProviderRetryState.load(logging.getLogger(__name__))
    assert retry.episodes.rows == {}
    assert "Unable to read provider retry state" in caplog.text
    retry.artwork.remember("tmdb", "/gone", 404)
    retry.save(logging.getLogger(__name__))
    assert "Unable to save provider retry state" in caplog.text


def test_tmdb_wake_is_scoped_and_replay_safe():
    item = ("server", "library", "1")
    start = ProviderRetryState({}, now=1000).episodes
    keys = [
        start.observe(item, (1, n), "verified", ("overview",), source=("100", season, str(400 + n)))
        for n, season in ((1, "501"), (2, "502"), (3, "502"))
    ]
    old = start.observe(item, (1, 4), "verified", ("overview",))
    for key in [*keys, old]:
        start.finish(key, recovered=False, confirmed=True)
    retry = ProviderRetryState({"episodes": start.snapshot()}, now=2000).episodes
    assert retry.wake({}) == 0
    already_due = retry.observe(item, (2, 1), "verified", ("overview",), source=("100", "600", "999"))
    assert retry.wake({("100", "600", None): 1400}) == 0
    assert retry.rows[already_due]["provider_revision"] == 1400
    retry.finish(already_due, recovered=True, confirmed=True)
    assert retry.wake({("100", "501", "402"): 1500}) == 0
    assert retry.wake({("100", "501", "401"): 2400}) == 0
    assert retry.wake({("100", "501", None): 1500, ("100", None, "402"): 1700}) == 2
    retry.reserve([item])
    assert set(retry.reserved) == set(keys[:2])
    assert retry.claim(keys[0], 24, 2)
    retry.finish(keys[0], recovered=False, confirmed=True)
    assert retry.wake({("100", "501", None): 1500}) == 0
    assert retry.rows[keys[0]]["provider_revision"] == 1500
    assert retry.rows[keys[2]]["due"] > retry.now
    assert retry.rows[old]["due"] > retry.now


def test_conflict_queue_wakes_on_only_matching_competing_episode_id():
    retry = ProviderRetryState({}, now=1000).episodes
    item = ("server", "library", "item")
    key = retry.observe(item, (1, 1), "conflict", ("identity",), source=("100", "10", None),
                        kind="conflict", target=(1, 1))
    retry.rows[key]["conflicting_ids"] = ["20", "unknown", "21"]
    retry.finish(key, recovered=False, confirmed=True)
    restored = ProviderRetryState({"episodes": retry.snapshot()}, now=2000).episodes
    assert restored.wake({("200", None, "21"): 1500, ("100", "11", "20"): 1500}) == 0
    assert restored.wake({("100", None, "unknown"): 1500}) == 0
    assert restored.wake({("100", None, "21"): 1500}) == 1
    assert restored.wake({("100", None, "21"): 1500}) == 0


def test_retry_rows_migrate_once_and_checkpoint_only_changed_episode(tmp_path):
    import json
    import sqlite3
    from contextlib import closing

    path = tmp_path / "legacy.sqlite3"
    logger = logging.getLogger(__name__)
    initial = ProviderRetryState({})
    item = ("server", "library", "show")
    one = initial.episodes.observe(item, (1, 1), "one", ("overview",))
    two = initial.episodes.observe(item, (1, 2), "two", ("name",))
    initial.artwork.remember("tmdb", "/missing.jpg", 404)
    legacy = {"episodes": initial.episodes.snapshot(), "artwork": initial.artwork.snapshot()}
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("PRAGMA user_version = 9")
        db.execute("CREATE TABLE application_state(state_key TEXT PRIMARY KEY, state_value TEXT NOT NULL, updated_at TEXT NOT NULL)")
        db.execute("INSERT INTO application_state VALUES (?, ?, ?)", ("provider_retry_windows", json.dumps(legacy), "then"))
    assert state_db.load_provider_retry_records(path=path, writable=False) == legacy
    missing = tmp_path / "absent.sqlite3"
    assert not state_db.load_provider_retry_records(path=missing, writable=False)
    assert not missing.exists()

    state = ProviderRetryState.load(logger, path=path)
    assert state.episodes.rows.keys() == {one, two}
    assert state.artwork.status("tmdb", "/missing.jpg") == 404
    assert state_db.load_application_record("provider_retry_windows", path=path) == {"artwork": legacy["artwork"]}
    assert len(list(tmp_path.glob("legacy.sqlite3.pre-v9-*.bak"))) == 1

    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
            CREATE TABLE observed(retry_key TEXT);
            CREATE TRIGGER retry_updated AFTER UPDATE ON provider_episode_retries
                BEGIN INSERT INTO observed VALUES (new.retry_key); END;
        """)
    state.episodes.observe(item, (1, 2), "newer", ("name",))
    receipt = state.episodes.receipt(two)
    state.checkpoint([receipt])
    state.checkpoint([receipt])
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT retry_key FROM observed").fetchall() == [(two,)]
    state.episodes.acknowledge([receipt])
    state.save(logger)
    assert ProviderRetryState.load(logger, path=path).episodes.rows.keys() == {one}


def test_retirement_requires_trusted_scope_and_complete_child_snapshot():
    queue = ProviderRetryState({}, now=1000).episodes
    main = ("server", "main")
    options = {"evidence": {"rating_key": 10, "tmdb_id": 50}}
    gone = queue.observe((*main, "gone"), (1, 1), "gone", ("name",))
    removed = queue.observe((*main, "show"), (1, 2), "removed", ("name",))
    replaced = queue.observe((*main, "show"), (1, 1), "replaced", ("name",), **options)
    ambiguous = queue.observe((*main, "show"), (1, 3), "duplicate", ("name",), **options)
    partial = queue.observe((*main, "partial"), (1, 2), "partial", ("name",))
    held = queue.observe((*main, "bad-count"), (1, 2), "bad count", ("name",))
    elsewhere = queue.observe(("server", "another", "gone"), (1, 1), "elsewhere", ("name",))
    queue.note_inventory(main, [
        {"ratingKey": "show", "child_inventory_complete": True, "seasons_episodes": {1: [1, 3, 3]},
         "episode_evidence": {(1, 1): {"rating_key": 11}, (1, 3): {"rating_key": 15}}},
        {"ratingKey": "partial", "child_inventory_complete": False, "seasons_episodes": {1: [1]}},
        {"ratingKey": "bad-count", "child_inventory_complete": True, "seasons_episodes": {1: [1]}},
    ], {"show": 3, "bad-count": 2})
    assert queue.retire({}) == 0
    assert queue.retire({main: {"show", "partial", "bad-count"}}, logger=logging.getLogger(__name__)) == 3
    assert not {gone, removed, replaced} & queue.rows.keys()
    assert queue.rows.keys() == {ambiguous, partial, held, elsewhere}


def test_plex_policy_holds_wake_on_policy_show_or_tmdb_change():
    from helper.provider_retry import held_episode_output

    queue = ProviderRetryState({}, now=1000).episodes
    item = ("server", "library", "show")
    mark = {"rating_key": 11, "tmdb_id": 301}
    key = queue.observe(item, (1, 1), "verified", ("overview",), source=("100", "50", "301"),
                        target=(1, 1), evidence=mark)
    receipt = queue.receipt(key)
    fields = {"summary": "Verified"}
    reasons = {"summary": "locked_skipped"}
    assert not queue.hold_output((key, "obsolete"), fields, reasons, "policy", mark)
    updated_at = "2026-01-01T10:00:00+00:00"
    assert queue.hold_output(receipt, fields, reasons, "policy", mark, updated_at)
    assert not queue.hold_output(receipt, fields, reasons, "policy", mark, updated_at)
    assert held_episode_output(queue.rows[key], mark) == fields
    assert held_episode_output(queue.rows[key], {**mark, "rating_key": 12}) is None
    queue.wake_plex_holds({item[:2]: "policy"}, {item: "2026-01-01 10:00:00+00:00"})
    assert queue.rows[key]["due"] > queue.now
    queue.wake_plex_holds({item[:2]: "new policy"}, {})
    assert queue.rows[key]["due"] == queue.now
    queue.hold_output(receipt, fields, reasons, "new policy", mark, updated_at)
    queue.wake_plex_holds({}, {item: "2026-01-01 11:00:00+00:00"})
    assert queue.rows[key]["due"] == queue.now
    queue.hold_output(receipt, fields, reasons, "new policy", mark, updated_at)
    restored = ProviderRetryState({"episodes": queue.snapshot()}, now=2000).episodes
    assert restored.wake({("100", None, "301"): 1500}) == 1
    assert "policy_hold" not in restored.rows[key]
