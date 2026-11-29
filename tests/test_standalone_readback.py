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

    assert probe("metadata") == ["metadata:episode:1:2", "metadata:item"]
    assert probe("metadata:episode:1:2") == "confirmed"
    assert probe("metadata:episode:1:3") == "unverifiable"
    assert probe("metadata:item") == "confirmed"
    entry["genre"] = ["Action"]
    assert probe("metadata:item") == "different"
    entry["title"] = "Renamed"
    assert probe("metadata:item") == "different"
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


def test_global_budget_restart_and_backoff(tmp_path, monkeypatch):
    store = {}
    monkeypatch.setattr(
        follow, "load_application_record", lambda key: copy.deepcopy(store.get(key))
    )
    monkeypatch.setattr(
        follow,
        "save_application_record",
        lambda key, value: store.update({key: copy.deepcopy(value)}),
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
    assert all(
        e["due"] == clock[0] + 2 * follow.HOUR
        for e in next(
            v for k, v in store.items() if json.loads(k.split(":", 1)[1])[1] == "A"
        ).values()
    )
    inspect.return_value = "confirmed"
    run()
    assert inspect.await_count == 8 and not next(
        v for k, v in store.items() if json.loads(k.split(":", 1)[1])[1] == "B"
    )
    clock[0] += 2 * follow.HOUR
    config["_findings_guard"] = {"A": {"status": "held"}}
    run()
    assert inspect.await_count == 8
    config["_findings_guard"] = {}
    inventories["A"].pop()
    run()
    assert inspect.await_count == 11
    config["_findings_inventory"] = {("s", "A"): set()}
    clock[0] += follow.HOUR
    inspect.return_value = ["metadata:item"]
    run()
    inspect.side_effect = TimeoutError()
    run()
    assert config["_native_observations"][-1][-1]["observed"] == "unverifiable"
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
    monkeypatch.setattr(
        follow, "time", SimpleNamespace(time_ns=lambda: clock[0], monotonic=monotonic)
    )
    monkeypatch.setattr(follow, "load_application_record", lambda key: 1 / 0)
    run()
