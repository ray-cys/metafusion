import logging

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


def test_provider_retry_persistence_and_artwork_cooldown():
    stored = {}
    retry = ProviderRetryState({}, now=1000)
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
    retry.save(stored.__setitem__, logging.getLogger(__name__))
    snapshot = next(iter(stored.values()))
    assert "token=example" not in str(snapshot)
    assert snapshot["episodes"][keys[0]]["due"] == 2800
    assert ProviderRetryState.load(stored.get, logging.getLogger(__name__)).artwork.rows == {}
    changed = ProviderRetryState(snapshot, now=4601)
    assert changed.artwork.status("tmdb", "/gone?token=example") is None
    changed.save(stored.__setitem__, logging.getLogger(__name__))
    assert next(iter(stored.values()))["artwork"] == {}
    ProviderRetryState({}).save(
        lambda *_args: (_ for _ in ()).throw(AssertionError("unexpected write")), logging.getLogger(__name__)
    )


def test_corrupt_retry_state_is_optional(caplog):
    def unreadable(_key):
        raise OSError("storage unavailable")

    retry = ProviderRetryState.load(unreadable, logging.getLogger(__name__))
    assert retry.episodes.rows == {}
    assert "Unable to read provider retry state" in caplog.text
    retry.artwork.remember("tmdb", "/gone", 404)
    retry.save(lambda key, _record: unreadable(key), logging.getLogger(__name__))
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
