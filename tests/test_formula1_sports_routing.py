import asyncio
import json
import logging
import sqlite3
from types import SimpleNamespace

import pytest

from extensions.formula1.config import Formula1ConfigError
from extensions.formula1.inventory import classify_show, discover_formula1_inventory
from extensions.formula1.routing import read_binding, remember_library, select_sports_library
from extensions.formula1.runner import partition_formula1_sections
from extensions.formula1.state import Formula1State
from helper.plex import connect_plex_library

LOG = logging.getLogger("sports-test")


def section(title, uuid="123", kind="show"):
    return SimpleNamespace(
        title=title, uuid=uuid, type=kind, _server=SimpleNamespace(machineIdentifier="server")
    )


def test_real_selection_rename_recreation_and_explicit_rebind(monkeypatch, tmp_path, caplog):
    monkeypatch.setenv("FORMULA1_ENABLED", "true")
    monkeypatch.setattr("helper.config.BASE_CONFIG_DIR", tmp_path)
    cfg = {"plex_libraries": ["Formula 1", "Movies"]}
    sport, movie = section("Formula 1"), section("Movies", "movies", "movie")
    plex = SimpleNamespace(library=SimpleNamespace(sections=lambda: [movie, sport]))

    def select():
        found, names, _ = connect_plex_library(cfg, plex=plex)
        regular, f1 = partition_formula1_sections(found, cfg)
        assert regular == [movie] and f1 == [sport]
        assert names == [sport.title, "Movies"]

    select()
    path = tmp_path / "formula1/cache/formula1.sqlite3"
    state = Formula1State(path)

    def remember():
        route = cfg["_formula1_route"]
        remember_library(state, route["scope"], sport.title, route, LOG)

    with caplog.at_level(logging.INFO):
        remember()
        sport.title = "Sports"
        select()
        remember()
        select()
        remember()
    assert caplog.text.count("Formula 1 library renamed") == 1
    assert read_binding(path) == (json.dumps(["server", "123"]), ["Formula 1", "Sports"])
    reused = section("Formula 1", "other-id")
    with pytest.raises(Formula1ConfigError, match="historical"):
        select_sports_library(cfg, [sport, reused], ["Formula 1"], tmp_path)
    assert select_sports_library(cfg, [sport, reused], ["Formula 1", "Sports"], tmp_path) == [
        "Formula 1",
        "Sports",
    ]
    sport.uuid = "new"
    with pytest.raises(Formula1ConfigError, match="intentional rebind"):
        select()
    (tmp_path / "formula1/formula1.yml").write_text(
        'library:\n  plex_identity: ["server", "new"]\n'
    )
    select()
    assert cfg["_formula1_route"]["rebind"]
    remember()
    select()
    assert not cfg["_formula1_route"]["rebind"]
    state.close()


def test_recover_legacy_unique_owner_and_reject_conflicts(tmp_path):
    path = tmp_path / "formula1/cache/formula1.sqlite3"
    path.parent.mkdir(parents=True)
    db = sqlite3.connect(path)
    assert read_binding(path) == (None, [])
    cfg = {}
    with db:
        db.execute("CREATE TABLE championship_outputs(scope TEXT)")
        db.execute("INSERT INTO championship_outputs VALUES (?)", (json.dumps(["server", "123"]),))
    assert select_sports_library(cfg, [section("Sports")], ["Formula 1"], tmp_path) == ["Sports"]
    with db:
        db.execute("INSERT INTO championship_outputs VALUES ('conflicting')")
    with pytest.raises(Formula1ConfigError, match="ambiguous"):
        select_sports_library(cfg, [section("Sports")], [], tmp_path)
    db.close()


def test_missing_and_invalid_bootstrap(tmp_path):
    cfg = {}
    assert select_sports_library(cfg, [], ["Movies"], tmp_path) == ["Movies"]
    with pytest.raises(Formula1ConfigError, match="TV library"):
        select_sports_library(cfg, [section("Formula 1", kind="movie")], [], tmp_path)
    (tmp_path / "formula1").mkdir()
    (tmp_path / "formula1/formula1.yml").write_text("library:\n  plex_identity: wrong\n")
    with pytest.raises(Formula1ConfigError, match="requires"):
        select_sports_library(cfg, [], [], tmp_path)


@pytest.mark.parametrize(
    ("title", "folders", "expected"),
    [
        ("F1 2027", [], ("championship", 2027)),
        ("2027 FIA Formula One World Championship", [], ("championship", 2027)),
        ("2027 Championship", ["/sport/Formula 1 (2027)"], ("championship", 2027)),
        ("2027 Championship", [], ("ambiguous", 2027)),
        ("Championship", [], ("ambiguous", None)),
        ("MotoGP 2027", [], ("other", None)),
        ("WEC 2027", ["/sport/F1 2027"], ("ambiguous", 2027)),
        ("F1 2027", ["/sport/F1 2026"], ("ambiguous", None)),
        ("F1 2027", ["/sport/MotoGP 2027"], ("ambiguous", 2027)),
        ("F1: Drive to Survive (2027)", [], ("ambiguous", 2027)),
    ],
)
def test_championship_evidence(title, folders, expected):
    assert classify_show(SimpleNamespace(title=title, locations=folders)) == expected


def test_mixed_inventory_never_opens_other_or_ambiguous_shows(caplog):
    sport = section("Sports")
    shows = [
        SimpleNamespace(title=title, ratingKey=str(i))
        for i, title in enumerate(
            ["F1 2031", "WEC 2031", "2032 Championship", "F1 2033", "F1 2033"]
        )
    ]
    shows[0].seasons = lambda: []
    sport.all = lambda: shows
    cfg = {"formula1": {"cleanup": {"enabled": True}}}
    with caplog.at_level(logging.INFO):
        result = asyncio.run(discover_formula1_inventory(sport, cfg, LOG))
    assert result.years_present == {2031, 2032, 2033}
    assert result.ambiguous_years == {2032, 2033}
    assert (
        "F1 championships: 1 | Other sports left untouched: 1 | Ambiguous shows: 3" in caplog.text
    )
    sport.totalSize = len(shows) + 1
    with pytest.raises(RuntimeError, match="cleanup held"):
        asyncio.run(discover_formula1_inventory(sport, cfg, LOG))


def test_alias_reused_by_another_sport_is_excluded():
    from extensions.formula1.inventory import Formula1Show
    from extensions.formula1.metadata import _title_aliases

    show = Formula1Show(2030, "Formula 1 (2030)", "42", library_titles=frozenset({"championship"}))
    aliases = _title_aliases(show, ["Championship", "F1 2030"])
    assert "Championship" not in aliases and "F1 2030" in aliases


def test_ambiguous_year_holds_previously_owned_output(tmp_path):
    from test_formula1_extension import Episode, Season, Show

    from extensions.formula1.runner import run_formula1_extension

    sport = section("Sports")
    media = tmp_path / "S01E01 - Australian GP - Race.mkv"
    sport.all = lambda: [
        Show("F1 2024", [Season(1, [Episode(1, media)])]),
        Show("2024 Championship", [], key="ambiguous"),
    ]
    core = {"settings": {"mode": "kometa", "path": str(tmp_path / "kometa")}}
    summary = asyncio.run(
        run_formula1_extension([sport], core, None, LOG, base_config_dir=tmp_path)
    )
    assert (
        summary["shows"] == 0
        and summary["metadata_updated"] == 0
        and summary["cleanup_removed"] == 0
    )


def test_explicit_f1_label_can_use_plex_year_and_unscoped_run_does_not_bind():
    assert classify_show(SimpleNamespace(title="Formula One", year=2027)) == ("championship", 2027)
    assert classify_show(SimpleNamespace(title="WEC", year=2027)) == ("other", None)
    assert classify_show(
        SimpleNamespace(title="2027 Championship", locations=["/sports/F1 2026"])
    ) == ("ambiguous", None)
    remember_library(None, None, "Sports", {}, LOG)


def test_regular_tv_cleanup_reserves_sports_library(monkeypatch, tmp_path):
    from test_phase26_orchestration_matrix import _config, _patch_runtime, _Section

    import metafusion

    monkeypatch.setattr("helper.state_db.STATE_DATABASE", tmp_path / "meta_db")
    sports, tv = _Section("Sports", "show"), _Section("Shows", "show")
    libs = [{"title": s.title, "type": "show", "uuid": s.uuid} for s in [sports, tv]]
    _patch_runtime(monkeypatch, [sports, tv], ["Sports", "Shows"], libs)
    monkeypatch.setattr(
        metafusion, "partition_formula1_sections", lambda *a, **kw: ([tv], [sports])
    )

    async def extension(*args, **kwargs):
        return {}

    sampled = []

    async def canary(sections, *args, **kwargs):
        sampled.extend(sections)
        return None, None

    monkeypatch.setattr(metafusion, "run_upgrade_canary", canary)

    async def process(**kw):
        assert kw["library_section"] is tv

    async def protect(plex, available, scanned, complete, config):
        assert available == libs and complete == set()
        assert [s["library_name"] for s in scanned] == ["Shows"]
        return {"tv": object()}, {"tv": "Library-owned outputs only"}

    async def cleanup(**kw):
        assert kw["config"]["_quarantine_owners"] == {("server", tv.uuid)}
        return metafusion.CleanupResult()

    monkeypatch.setattr(metafusion, "run_formula1_extension", extension)
    monkeypatch.setattr(metafusion, "process_library", process)
    monkeypatch.setattr(metafusion, "cleanup_scopes", protect)
    monkeypatch.setattr(metafusion, "cleanup_title_orphans", cleanup)
    tracker = metafusion.PerformanceTracker()
    monkeypatch.setattr(metafusion, "tracker_for", lambda _config: tracker)
    asyncio.run(metafusion.metafusion_main(_config(tmp_path, full_scan=True), LOG))
    assert sampled == [tv]
    assert "formula1_processing" in tracker.snapshot()["durations"]


def test_core_quarantine_skips_sports_owner(monkeypatch, tmp_path):
    from helper import quarantine

    monkeypatch.setattr(
        quarantine,
        "load_cleanup_quarantine",
        lambda **kwargs: [{"server_id": "s", "library_uuid": "sports"}],
    )
    assert (
        quarantine.purge_expired_quarantine(
            {"_quarantine_owners": {("s", "tv")}}, base_dir=tmp_path
        )
        == []
    )
