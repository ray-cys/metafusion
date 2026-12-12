import datetime

import pytest

from helper import cache, diagnostics
from helper import logging as logs
from helper.io import sha256_file
from helper.state_db import MediaStateStore, StateDatabaseError


def test_child_deltas_restart_and_atomic_retry(tmp_path):
    store = MediaStateStore(tmp_path / "db")
    connection = store._connection
    entry = {"media_type": "tv", "seasons": {str(i): {"season_path": str(tmp_path / str(i))} for i in range(30)}}
    store["show"] = entry
    store.flush()
    before = connection.total_changes
    store["show"] = {**entry, "plex_updated_at": "today"}
    store.flush()
    assert connection.total_changes - before == 1  # parent only
    updated = store["show"]
    updated["seasons"]["5"]["summary"] = "one edit"
    store["show"] = updated
    before = connection.total_changes
    metrics = {}
    store.flush(metrics=metrics)
    assert connection.total_changes - before == 1  # one season only
    assert metrics == {"rows_changed": 1, "ownership_paths_resolved": 30}
    updated["seasons"].pop("2")
    updated["seasons"]["6"]["season_path"] = str(tmp_path / "replacement")
    store["show"] = updated
    connection.execute("CREATE TEMP TRIGGER fail BEFORE UPDATE ON asset_ownership BEGIN SELECT RAISE(ABORT,'stop'); END")
    with pytest.raises(StateDatabaseError):
        store.flush()
    assert len(store._database_entry("show")["seasons"]) == 30
    connection.execute("DROP TRIGGER fail")
    store.flush()
    store.close()
    reopened = MediaStateStore(tmp_path / "db")
    assert reopened["show"] == updated
    assert reopened.destination_claimed(tmp_path / "replacement")
    assert not reopened.destination_claimed(tmp_path / "2")
    reopened.close()


def test_claim_index_pending_deletion_and_uncertain_read(tmp_path, monkeypatch):
    store = MediaStateStore(tmp_path / "db")
    path = tmp_path / "poster"
    store["a"] = {"poster_path": str(path)}
    assert store.destination_claimed(path)
    store.flush()
    query_plan = store._connection.execute(
        "EXPLAIN QUERY PLAN SELECT cache_key FROM asset_ownership WHERE destination=?", (str(path),)
    ).fetchone()[3]
    assert "asset_ownership_destination" in query_plan
    assert store.destination_claimed(path)
    del store["a"]
    assert not store.destination_claimed(path)
    store["b"] = {"seasons": {"1": {"season_path": str(path)}}}
    assert store.destination_claimed(path)
    store.flush()
    store._connection.execute("DROP TABLE asset_ownership")
    assert store.destination_claimed(path) is None
    assert diagnostics._destination_claimed(store, path)
    store.close()
    empty = MediaStateStore(tmp_path / "absent", writable=False)
    assert not empty.destination_claimed(path)


def test_history_preserves_links_out_of_scope_and_replaced_files(tmp_path, monkeypatch):
    assets = tmp_path / "assets"
    assets.mkdir()
    old, new = assets / "old", assets / "new"
    old.write_bytes(b"old")
    new.write_bytes(b"new")
    old_sum, new_sum = sha256_file(old), sha256_file(new)
    link = assets / "link"
    link.symlink_to(old)
    entry = {}
    cache._record_destination_change(entry, "poster", link, new, "now", previous_checksum=old_sum)
    event = entry["destination_history"][0]
    assert event["previous_destination"] == str(link)
    def reconcile(previous, installed):
        return diagnostics._reconcile_managed_destination(
            {**event, "previous_destination": str(previous), "new_destination": str(installed)},
            {"settings": {"path": str(tmp_path)}}, new_sum)
    assert reconcile(link, new)[0] == "preserved" and link.is_symlink() and old.exists()
    assert reconcile(old, link)[0] == "preserved"
    assert reconcile(old, tmp_path / "outside")[0] == "preserved"
    directory = assets / "round"
    directory.mkdir()
    alias = assets / "alias"
    alias.symlink_to(directory, target_is_directory=True)
    (directory / "old").write_bytes(b"old")
    assert reconcile(alias / "old", new)[0] == "preserved"
    def swap(path):
        digest = sha256_file(path)
        if path == old:
            replacement = assets / "other"
            replacement.write_bytes(b"manual")
            replacement.replace(old)
        return digest
    monkeypatch.setattr(diagnostics, "sha256_file", swap)
    assert reconcile(old, new)[0] == "preserved"
    assert old.read_bytes() == b"manual"


def test_directory_sizes_sample_daily_and_after_quarantine(tmp_path, monkeypatch):
    class Clock(datetime.datetime):
        day_offset = 0

        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 1 + cls.day_offset, tzinfo=datetime.timezone.utc)

    monkeypatch.setattr(logs.datetime, "datetime", Clock)
    monkeypatch.setattr(logs, "BASE_CONFIG_DIR", tmp_path)
    monkeypatch.setattr(logs, "LOGS_DIR", tmp_path / "logs")
    monkeypatch.setattr(logs, "_directory_sample", None)
    reports = tmp_path / "reports"
    reports.mkdir()
    measured, sizes = logs._diagnostic_storage_sample()
    (reports / "new").write_bytes(b"report")
    assert logs._diagnostic_storage_sample() == (measured, sizes)
    Clock.day_offset = 1
    assert logs._diagnostic_storage_sample()[1]["Reports"] == 6
    cleanup = tmp_path / "quarantine/cleanup"
    cleanup.mkdir(parents=True)
    item = cleanup / "poster"
    item.write_bytes(b"123")
    assert logs._diagnostic_storage_sample()[1]["Quarantine"] == 3
    item.unlink()
    assert logs._diagnostic_storage_sample()[1]["Quarantine"] == 0
    original = type(cleanup).stat
    def denied(path, **kwargs):
        if path == cleanup:
            raise PermissionError
        return original(path, **kwargs)
    monkeypatch.setattr(type(cleanup), "stat", denied)
    assert logs._diagnostic_storage_sample()[1]["Reports"] == 6
