import asyncio
import copy
import hashlib
import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from helper import application_followup as follow


class Response:
    def __init__(self, body):
        self.body = body
        self.content = self
        self.headers = {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        pass

    def raise_for_status(self):
        pass

    async def iter_chunked(self, _size):
        yield self.body


class Session:
    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def get(self, url, *, headers, allow_redirects):
        assert headers == {"X-Plex-Token": "private"} and not allow_redirects
        path = url.removeprefix("http://plex")
        self.calls.append(path)
        return Response(self.routes[path])


def test_direct_metadata_and_artwork_readback(tmp_path, monkeypatch):
    record = {"rating_key": "1", "title": "Series", "year": 2020, "media_type": "tv"}
    inventories = {"TV": [record]}
    episode = {"summary": "Completed episode"}
    entry = {"title": "Series", "genre": ["Comedy"], "seasons": {1: {"episodes": {2: episode}}}}
    config = {
        "plex": {"url": "http://plex", "token": "private"},
        "_readback_documents": {"tv": {"Series (2020)": entry}},
    }
    session = Session(
        {
            "/library/metadata/1": b'<MediaContainer><Directory title="Series" thumb="/library/poster"><Genre tag="Comedy"/></Directory></MediaContainer>',
            "/library/metadata/1/children": b'<MediaContainer><Directory index="1" ratingKey="2"/></MediaContainer>',
            "/library/metadata/2/children": b'<MediaContainer><Video index="2" ratingKey="3"/></MediaContainer>',
            "/library/metadata/3": b'<MediaContainer><Video summary="Completed episode"/></MediaContainer>',
            "/library/poster": b"art",
        }
    )

    def probe(output):
        return asyncio.run(
            follow.inspect_output(
                config, session, ["s", "l", ""], record, output, inventories, "TV"
            )
        )

    assert probe("metadata") == [
        "metadata:episode:1:2/summary",
        "metadata:item/genre",
        "metadata:item/title",
    ]
    assert probe("metadata:episode:1:2") == ["metadata:episode:1:2/summary"]
    assert probe("metadata:episode:1:2/summary") == "confirmed"
    assert probe("metadata:episode:1:3/summary") == "unverifiable"
    assert probe("metadata:item/title") == "confirmed"
    entry["sort_title"] = "Series"
    assert probe("metadata:item/sort_title") == "confirmed"
    entry["sort_title"] = "Series, The"
    assert probe("metadata:item/sort_title") == "different"
    episode["sort_title"] = "Second"
    session.routes["/library/metadata/3"] = b'<MediaContainer><Video title="Second"/></MediaContainer>'
    assert probe("metadata:episode:1:2/sort_title") == "confirmed"
    session.routes["/library/metadata/3"] = b'<MediaContainer><Video title="Second" titleSort="Custom"/></MediaContainer>'
    assert probe("metadata:episode:1:2/sort_title") == "different"
    entry["genre"] = ["Action"]
    assert probe("metadata:item/title") == "confirmed"
    assert probe("metadata:item/genre") == "different"
    entry["title"] = "Renamed"
    assert probe("metadata:item/title") == "different"
    with pytest.raises(ValueError):
        asyncio.run(follow.plex_node(config, session, "../id", "item"))
    with pytest.raises(ValueError):
        asyncio.run(follow.plex_bytes(config, session, "https://other/image", 10))
    poster = tmp_path / "poster.jpg"
    dest = str(poster)
    monkeypatch.setattr(follow, "find_media_state", lambda **kw: [])
    assert probe(dest) == "unverifiable"
    monkeypatch.setattr(
        follow,
        "find_media_state",
        lambda **kw: [{"cache_key": "k", "server_id": "s", "library_uuid": "l"}],
    )
    claims = []
    monkeypatch.setattr(follow, "load_asset_ownership", lambda keys: claims)
    assert probe(dest) == "unverifiable"
    claim = {"destination": dest, "asset_type": "background", "checksum": "old"}
    claims.append(claim)
    assert probe(dest) == "different"
    claim["asset_type"] = "poster"
    assert probe(dest) == "unverifiable"
    poster.write_bytes(b"art")
    assert probe(dest) == "unverifiable"
    claim["checksum"] = hashlib.sha256(b"art").hexdigest()
    assert probe(dest) == "confirmed"
    session.routes["/library/poster"] = b"resized"
    monkeypatch.setattr(
        follow, "analyze_image_content", lambda *a, **kw: {"perceptual_hash": "0001"}
    )
    assert probe(dest) == "confirmed"
    session.routes["/library/metadata/1"] = b'<MediaContainer><Directory thumb="/library/poster"><Label tag="Overlay"/></Directory></MediaContainer>'
    monkeypatch.setattr(
        follow, "analyze_image_content",
        lambda data, **kw: {"perceptual_hash": "ffff" if data == b"resized" else "0000"},
    )
    monkeypatch.setattr(follow, "overlay_preserves_poster", lambda *a: False)
    assert probe(dest) == "different"
    monkeypatch.setattr(follow, "overlay_preserves_poster", lambda *a: True)
    assert probe(dest) == "confirmed_overlay"
    claim.update(asset_type="season", season_number=2)
    monkeypatch.setattr(follow, "cached_node", AsyncMock(return_value=follow.ElementTree.fromstring(
        '<Directory thumb="/library/poster"><Label tag="Overlay"/></Directory>'
    )))
    assert probe(dest) == "confirmed_overlay"
    assert follow.cached_node.await_args.args[-1] == "season:2"


def test_global_budget_restart_and_backoff(tmp_path, monkeypatch):
    store = {}
    monkeypatch.setattr(follow, "MAX_METADATA_PROBES", follow.MAX_PROBES)
    monkeypatch.setattr(
        follow, "load_application_record", lambda key: copy.deepcopy(store.get(key))
    )
    monkeypatch.setattr(
        follow,
        "save_application_record",
        lambda key, value, related, readback_events: store.update(copy.deepcopy({key: value, **related})),
    )
    clock = [100 * follow.HOUR]
    monkeypatch.setattr(follow.time, "time_ns", lambda: clock[0])
    config = {
        "settings": {"path": str(tmp_path), "mode": "kometa"},
        "_execution": {"targeted": True},
    }
    sections = [
        SimpleNamespace(title=name, uuid=name, _server=SimpleNamespace(machineIdentifier="s"))
        for name in ("A", "B")
    ]
    inventories = {s.title: [{"rating_key": str(i)} for i in range(4)] for s in sections}
    config["_metadata_provenance_records"] = [
        {
            "action": "updated",
            "library_name": name,
            "rating_key": str(i),
            "field_name": "title",
            "child_key": "item",
        }
        for name in inventories
        for i in range(4)
    ]
    config["_artwork_evaluations"] = [
        {"action": "downloaded", "library": "A", "plex_rating_key": "0", "destination": "/poster"}
    ]
    inspect = AsyncMock(return_value="different")
    monkeypatch.setattr(follow, "inspect_output", inspect)

    def run():
        asyncio.run(follow.verify_changed(config, sections, inventories, None, logging.getLogger()))

    run()
    config.update(_execution={}, _metadata_provenance_records=[], _artwork_evaluations=[])
    run()
    assert not inspect.await_count
    clock[0] += follow.HOUR
    run()
    assert inspect.await_count == follow.MAX_PROBES
    assert "Different in Plex: 4" in config["_readback_summary"]
    assert "Due remaining: 5" in config["_readback_summary"]
    inspect.return_value = "confirmed"
    run()
    run()
    assert inspect.await_count == 9
    clock[0] += 2 * follow.HOUR
    config["_findings_guard"] = {"A": {"status": "held"}}
    run()
    assert inspect.await_count == 9
    config["_findings_guard"] = {}
    inventories["A"].pop(0)
    run()
    clock[0] += follow.HOUR
    config["_findings_inventory"] = {("s", "A"): set()}
    run()
    assert config["_native_observations"][-1][2] == "no_longer_in_library"
    key = next(k for k in store if not k.endswith(":history") and json.loads(k.split(":", 1)[1])[1] == "B")
    store[key] = {"0": {"outputs": ["metadata"], "written": clock[0] - 4 * follow.HOUR}}
    inspect.return_value = ["metadata:item/title"]
    run()
    inspect.side_effect = TimeoutError()
    run()
    assert config["_native_observations"][-1][-1]["observed"] == "unverifiable"
    assert "Oldest pending age: 240 min" in config["_readback_summary"]
    config["settings"]["mode"] = "plex"
    run()
    config["settings"].update(mode="kometa", dry_run=True)
    run()
    config["settings"]["dry_run"] = False
    clock[0] += 48 * follow.HOUR
    monotonic = follow.time.monotonic
    # Patch only the module clock, leaving asyncio's own event-loop clock intact.
    ticks = iter([0, follow.BUDGET_SECONDS + 1])
    monkeypatch.setattr(
        follow, "time", SimpleNamespace(time_ns=lambda: clock[0], monotonic=lambda: next(ticks))
    )
    run()
    ticks = iter([0, 0, follow.BUDGET_SECONDS + 1])
    run()
    monkeypatch.setattr(
        follow, "time", SimpleNamespace(time_ns=lambda: clock[0], monotonic=monotonic)
    )
    monkeypatch.setattr(follow, "load_application_record", lambda key: 1 / 0)
    run()


def test_stock_kometa_readback_recovery_and_final_summary(tmp_path, monkeypatch):
    from helper.logging import log_final_summary
    from modules.cleanup import CleanupResult

    path = tmp_path / "poster.jpg"
    path.write_bytes(b"new poster")
    db = tmp_path / "state.db"
    from helper import state_db

    monkeypatch.setattr(
        follow,
        "save_application_record",
        lambda k, v, related, readback_events: state_db.save_application_record(k, v, path=db, related=related, readback_events=readback_events),
    )
    monkeypatch.setattr(
        follow, "load_application_record", lambda k: state_db.load_application_record(k, path=db)
    )
    monkeypatch.setattr(
        follow,
        "find_media_state",
        lambda **kw: [{"cache_key": "claim", "server_id": "s", "library_uuid": "TV"}],
    )
    monkeypatch.setattr(
        follow,
        "load_asset_ownership",
        lambda keys: [
            {
                "destination": str(path),
                "asset_type": "season",
                "season_number": "1",
                "checksum": hashlib.sha256(path.read_bytes()).hexdigest(),
            }
        ],
    )
    sections = [
        SimpleNamespace(title=n, uuid=n, _server=SimpleNamespace(machineIdentifier="s"))
        for n in ("TV", "Movies")
    ]
    inv = {
        n: [{"rating_key": k, "title": n, "year": 2026, "media_type": kind}]
        for n, k, kind in [("TV", "1", "tv"), ("Movies", "4", "movie")]
    }
    config = {
        "settings": {"path": str(tmp_path)},
        "plex": {"url": "http://plex", "token": "private"},
        "_readback_documents": {
            "tv": {"TV (2026)": {"summary": "aired", "studio": "unrelated"}},
            "movie": {
                "Movies (2026)": {"summary": "movie", "tagline": "tag", "studio": "unrelated"}
            },
        },
    }

    def change(name, key, field):
        return {
            "action": "updated",
            "field_name": field,
            "library_name": name,
            "rating_key": key,
            "child_key": "item",
        }

    config["_metadata_provenance_records"] = [
        change("TV", "1", "summary"),
        change("Movies", "4", "summary"),
        change("Movies", "4", "tagline"),
    ]
    config["_artwork_evaluations"] = [
        {"action": "upgraded", "library": "TV", "plex_rating_key": "1", "destination": str(path)}
    ]
    clock = [100 * follow.HOUR]
    monkeypatch.setattr(follow.time, "time_ns", lambda: clock[0])
    session = Session(
        {
            "/library/metadata/1/children": b'<r><s index="1" ratingKey="2"/></r>',
            "/library/metadata/2": b'<r><s thumb="/library/poster"/></r>',
            "/library/poster": b"new poster",
            "/library/metadata/1": b'<r><s summary="old"/></r>',
        }
    )

    from helper.findings import export_findings, publish_findings
    def findings_snapshot():
        publish_findings(config, True, path=db, base_dir=tmp_path)
        report = export_findings("findings", tmp_path / "explicit", path=db)
        return json.loads(report.with_suffix(".json").read_text())["data"]

    def run():
        config["_native_observations"] = []
        asyncio.run(follow.verify_changed(config, sections, inv, session, logging.getLogger()))
        return config["_readback_summary"]

    run()
    from helper import item_explanation as explain

    monkeypatch.setattr(explain, "STATE_DATABASE", db)
    meta = {"server_id": "s", "library_uuid": "TV", "ratingKey": "1"}
    def diagnostic():
        return explain._readback_record(meta, config)

    assert state_db.load_application_pair("q", "h", path=tmp_path / "absent") == ({}, {})
    assert not (tmp_path / "absent").exists()
    assert len(diagnostic()["pending"]) == 2
    assert diagnostic()["history"] == []
    assert explain._readback_record({}, config)["status"] == "scope_unavailable"
    assert explain._readback_record(meta, {"settings": {"mode": "plex"}})["status"] == "not_applicable"
    assert explain._readback_record({**meta, "library_uuid": "Movies"}, config)["status"] == "no_records"
    config.update(_metadata_provenance_records=[], _artwork_evaluations=[])
    clock[0] += follow.HOUR
    summary = run()
    config["_native_observations"] = []  # Process restarted before publishing.
    findings = findings_snapshot()
    observed = findings["run"]["plex_readback"]
    assert len({r["sequence"] for r in observed}) == 4
    assert findings_snapshot()["run"]["plex_readback"] == []
    assert len(observed) == 4
    assert {row["observed"] for row in observed} == {"confirmed", "different", "unverifiable"}
    assert all(row["checked_at"] and row["written_at"] for row in observed)
    assert sum(bool(row["next_eligible_at"]) for row in observed) == 3
    assert len([f for f in findings["open"] if f["operation"].startswith("application/readback/")]) == 3
    pending = diagnostic()["pending"][0]
    assert pending["last_outcome"] == "different" and pending["last_checked_at"]
    assert pending["age_minutes"] == 60
    assert pending["next_eligible_at"] > pending["last_checked_at"]
    report = explain.write_item_explanation_report([{"kometa_readback": diagnostic()}], base_dir=tmp_path)
    assert "Pending metadata:item/summary" in report.read_text()
    assert "confirmed" in report.read_text()
    assert session.calls.count("/library/metadata/4") == 1  # Both fields see the same outage.
    assert "Confirmed: 1 | Different in Plex: 1 | Unverifiable: 2" in summary
    assert "Pending outputs: 3 | Awaiting first check: 0 | Repeated differences: 0 | Oldest pending age: 60 min" in summary
    # Another poster update must not reset the older metadata's retry deadline.
    clock[0] += follow.HOUR * 3 // 2
    config["_artwork_evaluations"] = [
        {"action": "upgraded", "library": "TV", "plex_rating_key": "1", "destination": str(path)}
    ]
    run()
    config["_artwork_evaluations"] = []
    clock[0] += follow.HOUR // 2
    session.routes["/library/metadata/1"] = b'<r><s summary="aired" studio="manual"/></r>'
    session.routes["/library/metadata/4"] = (
        b'<r><m summary="movie" tagline="tag" studio="manual"/></r>'
    )
    session.calls.clear()
    summary = run()
    assert session.calls.count("/library/metadata/4") == 1
    assert "Confirmed: 3 | Different in Plex: 0 | Unverifiable: 0" in summary
    assert "Due remaining: 0 | Pending outputs: 1 | Awaiting first check: 1 | Repeated differences: 0 | Oldest pending age: 30 min" in summary
    findings = findings_snapshot()
    assert not findings["open"]
    assert len(findings["recently_resolved"]) == 3
    assert all(f["recovery_evidence"]["observed"] == "confirmed" for f in findings["recently_resolved"])
    clock[0] += follow.HOUR // 2
    # A missing season node is unverifiable, distinct from a different selected image.
    session.routes["/library/metadata/1/children"] = b"<r/>"
    assert "Unverifiable: 1" in run()
    session.routes["/library/metadata/1/children"] = b'<r><s index="1" ratingKey="2"/></r>'
    clock[0] += 2 * follow.HOUR
    summary = run()
    assert "Confirmed: 1" in summary and "Pending outputs: 0" in summary
    result = diagnostic()
    assert result["pending"] == []
    assert [e["outcome"] for e in result["history"] if e["output"] == str(path)] == [
        "confirmed", "unverifiable", "confirmed"
    ]
    monkeypatch.setattr(follow, "HISTORY_LIMIT", 1)
    config["_artwork_evaluations"] = [
        {"action": "upgraded", "library": "TV", "plex_rating_key": "1", "destination": str(path)}
    ]
    run()
    config["_artwork_evaluations"] = []
    clock[0] += follow.HOUR
    summary = run()
    assert len(diagnostic()["history"]) == 1
    lines = []
    log_final_summary(
        SimpleNamespace(info=lines.append, debug=lambda line: None),
        1,
        {},
        {},
        CleanupResult(),
        None,
        [],
        [],
        config,
        {"cleanup": False},
    )
    block = next(line for line in lines if line.startswith("[Summary] ── Plex verification ──"))
    assert [line.strip() for line in block.splitlines()[1:]] == summary.split(" | ")[1:]


def test_readback_distinguishes_repeated_differences_from_first_checks(monkeypatch, tmp_path, caplog):
    import logging
    from types import SimpleNamespace

    from helper import application_followup as follow
    from helper import state_db

    db = tmp_path / "meta.sqlite3"
    monkeypatch.setattr(follow, "load_application_record", lambda key: state_db.load_application_record(key, path=db))
    monkeypatch.setattr(follow, "save_application_record", lambda key, value, **kwargs: state_db.save_application_record(
        key, value, path=db, **kwargs
    ))
    now = 10 * follow.HOUR
    monkeypatch.setattr(follow.time, "time_ns", lambda: now)
    root = tmp_path / "kometa"
    scope = follow.readback_scope("server", "library", root)
    out = "metadata:item/summary"
    state_db.save_application_record(follow.queue_key(scope), {
        "1": {out: {"written": now - 4 * follow.HOUR, "due": now, "attempts": 1, "last_outcome": "different"}},
        "2": {out: {"written": now, "due": now + follow.HOUR, "attempts": 0}},
    }, path=db)

    async def different(*_args):
        return "different"

    monkeypatch.setattr(follow, "inspect_output", different)
    config = {"settings": {"mode": "kometa", "path": str(root)}}
    section = SimpleNamespace(title="TV", uuid="library", _server=SimpleNamespace(machineIdentifier="server"))
    caplog.set_level(logging.INFO)
    asyncio.run(follow.verify_changed(
        config, [section], {"TV": [{"rating_key": "1"}, {"rating_key": "2"}]}, None, logging.getLogger()
    ))
    assert "Awaiting first check: 1 | Repeated differences: 1" in config["_readback_summary"]
    assert f"Output: {out} | Consecutive differences: 2 | Age: 240 min" in caplog.text


def test_readback_backlog_prioritizes_overdue_retries_and_bounds_artwork(tmp_path, monkeypatch):
    now = 100 * follow.HOUR
    monkeypatch.setattr(follow.time, "time_ns", lambda: now)
    pending = {"1": {
        **{f"/poster-{i}": {"written": 50 * follow.HOUR, "due": 95 * follow.HOUR, "attempts": 0}
           for i in range(follow.MAX_PROBES + 2)},
        **{f"metadata:episode:1:{i}/title": {
            "written": 50 * follow.HOUR, "due": 97 * follow.HOUR, "attempts": 0,
        } for i in range(20)},
        "metadata:item/sort_title": {
            "written": 50 * follow.HOUR, "due": 90 * follow.HOUR, "attempts": 2, "last_checked": 89 * follow.HOUR,
        },
    }}
    monkeypatch.setattr(follow, "load_application_record", lambda key: None if key.endswith(":history") else pending)
    monkeypatch.setattr(follow, "save_application_record", lambda *a, **kw: None)
    inspect = AsyncMock(return_value="confirmed_overlay")
    monkeypatch.setattr(follow, "inspect_output", inspect)
    section = SimpleNamespace(title="TV", uuid="tv", _server=SimpleNamespace(machineIdentifier="s"))
    config = {"settings": {"mode": "kometa", "path": str(tmp_path)}}

    asyncio.run(follow.verify_changed(config, [section], {"TV": [{"rating_key": "1"}]}, None, logging.getLogger()))

    outputs = [call.args[4] for call in inspect.await_args_list]
    assert len(outputs) == 24
    assert sum(output.startswith("/poster-") for output in outputs) == follow.MAX_PROBES - 1
    assert outputs[0] == "metadata:item/sort_title"
    assert "Due outputs at least 24 hours old: 3" in config["_readback_attention"]
    assert config["_native_observations"][0][4]["overlay_match"] is True
    assert config["_readback_metrics"]["due_outputs"] == 3


def test_kometa_overlay_requires_matching_underlying_artwork():
    import io

    from PIL import Image, ImageDraw

    from helper.plex_artwork_verification import has_kometa_overlay, overlay_preserves_poster

    def encode(image):
        data = io.BytesIO()
        image.save(data, format="PNG")
        return data.getvalue()

    source = Image.new("RGB", (120, 180))
    brush = ImageDraw.Draw(source)
    brush.rectangle((0, 0, 60, 180), fill="white")
    overlay = source.copy()
    ImageDraw.Draw(overlay).rectangle((0, 0, 120, 30), fill="red")
    changed = overlay.copy()
    ImageDraw.Draw(changed).rectangle((45, 45, 100, 145), fill="blue")
    assert overlay_preserves_poster(encode(source), encode(overlay))
    assert not overlay_preserves_poster(encode(source), encode(changed))
    assert not overlay_preserves_poster(encode(source), encode(source.resize((140, 180))))
    plain = encode(Image.new("RGB", (120, 180)))
    assert not overlay_preserves_poster(plain, plain)
    assert not has_kometa_overlay(None)
    assert not has_kometa_overlay(follow.ElementTree.fromstring('<Video><Label tag="Overlay Candidate"/></Video>'))
    assert has_kometa_overlay(follow.ElementTree.fromstring('<Video><Label tag="Overlay"/></Video>'))
