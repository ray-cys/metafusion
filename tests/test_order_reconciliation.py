import asyncio
import hashlib
from types import SimpleNamespace as Obj
from xml.etree import ElementTree

from helper import episode_identity as ep
from helper import findings, plex
from helper.asset_registry import AssetDestinationRegistry
from helper.incremental import child_inventory_fingerprint
from helper.kometa_application_verification import audio_language_warnings
from helper.movie_rebinding import movie_rebind_context


def test_anthology_uses_episode_identity_and_refuses_ambiguous_sources():
    scores = {(4, 1): {"tmdb_id": "401"}, (4, 2): {"title": "Deux", "date": "2026-01-02"}}
    meta = {
        "plex_tmdb_ids": ["1", "2", "3"],
        "episode_evidence": scores,
        "seasons_episodes": {1: [1], 4: [1, 2]},
    }
    mapping = {"seasons": {1: {"tmdb_id": "1", "season_number": 1}}}
    data = {
        "2": {
            "episodes": [
                {"episode_number": 1, "id": 401},
                {"episode_number": 2, "name": "Deux", "air_date": "2026-01-02"},
            ]
        },
        "3": {"episodes": [{"episode_number": 1, "id": 501}]},
    }

    async def fetch(identifier):
        return data[identifier]

    def resolve():
        return asyncio.run(ep.anthology_sources(meta, mapping, fetch))

    assert ep.episode_target(resolve(), {}, "1", 4, 2) == ("2", 1, 2)
    assert ep.episode_target(resolve(), {(1, 1): (5, 6)}, "1", 1, 1) == ("1", 5, 6)
    assert ep.episode_target(resolve(), {}, "1", 0, 2) is None
    data["3"]["episodes"].append({"episode_number": 1, "id": 502})
    assert 4 not in resolve()["seasons"]
    data["3"] = data["2"]
    assert 4 not in resolve()["seasons"]
    data["3"] = {}
    assert 4 not in resolve()["seasons"]
    assert ep.episode_evidence({}, None) == "missing"
    assert (
        ep.episode_evidence({"title": "localized", "date": "2026-01-02"}, data["2"]["episodes"][1])
        == "date"
    )
    assert (
        ep.episode_evidence({"title": "other", "date": "2026-01-03"}, data["2"]["episodes"][1])
        == "conflict"
    )
    assert ep.episode_evidence({"title": "localized"}, data["2"]["episodes"][1]) == "number"


def test_plex_order_is_inherited_and_tracked():
    show = Obj(
        type="show",
        leafCount=1,
        _data=ElementTree.fromstring(
            '<Video><Preferences><Setting id="showOrdering" value="tvdbAiring"/></Preferences></Video>'
        ),
    )
    first = child_inventory_fingerprint(show)
    assert plex.show_ordering(show) == "tvdbAiring"
    show._data.find(".//Setting").set("value", "")
    assert plex.show_ordering(show) is None and child_inventory_fingerprint(show) != first
    assert (
        asyncio.run(
            plex.read_library_order(
                Obj(settings=lambda: [Obj(id="showOrdering", value="tmdbAiring")])
            )
        )
        == "tmdbAiring"
    )


def test_verified_movie_rebinding_moves_claim_without_touching_file(tmp_path):
    old_key, new_key = "movie:plex:76076", "movie:plex:76087"
    scope = {"server_id": "plex", "library_uuid": "movies", "library_name": "Movies"}
    record = {
        "rating_key": "76087",
        "tmdb_id": "99",
        "media_type": "movie",
        "movie_dir": "/media/Street Fighter",
    }
    config = {"settings": {"mode": "kometa", "path": str(tmp_path)}}
    context = movie_rebind_context(config, scope, {"Movies": [record]})
    destination = tmp_path / "assets/movie/Street Fighter/poster.jpg"
    destination.parent.mkdir(parents=True)
    destination.write_bytes(b"manual")
    digest = hashlib.sha256(b"original").hexdigest()
    old = {
        **scope,
        "rating_key": "76076",
        "media_type": "movie",
        "tmdb_id": "99",
        "poster_path": str(destination),
        "poster_checksum": digest,
    }
    store = {old_key: old}
    registry = AssetDestinationRegistry(
        [
            {
                "cache_key": old_key,
                "media_type": "movie",
                "tmdb_id": "99",
                "asset_type": "poster",
                "destination": str(destination),
                "checksum": digest,
            }
        ]
    )

    def rebind():
        return registry.rebind_departed_movie(context, store, destination, new_key, "poster", "99")

    assert not registry.rebind_departed_movie({}, store, destination, new_key, "poster", "99")
    assert not rebind()
    destination.write_bytes(b"original")
    context["destinations"][str(destination)].append(record)
    assert not rebind()
    context["destinations"][str(destination)].pop()
    store[new_key] = {"server_id": "different"}
    assert not rebind()
    del store[new_key]
    registry.reconcile_departed_movies(context, store)
    assert not rebind()
    assert "poster_path" not in store[old_key] and store[new_key]["poster_checksum"] == digest
    assert destination.read_bytes() == b"original"


def test_forgotten_owner_recovery_requires_fresh_inventory(tmp_path):
    destination = str(tmp_path / "poster.jpg")
    gap = {
        "category": "ownership_collision",
        "server_id": "plex",
        "library_uuid": "movies",
        "library": "Movies",
        "rating_key": "76087",
        "media_type": "movie",
        "tmdb_id": "99",
        "asset_type": "poster",
        "destination": destination,
        "conflicting_owner": "movie:plex:76076",
    }

    def publish(config):
        return findings.publish_findings(config, True, path=tmp_path / "db", base_dir=tmp_path)

    assert publish({"_artwork_gaps": [gap]})["new"] == 1
    scope = ("plex", "movies")
    config = {
        "_findings_inventory": {scope: {"76087", "76076"}},
        "_verified_movie_destinations": {scope: {destination: [gap]}},
    }
    assert publish(config)["resolved"] == 0
    config["_findings_inventory"][scope].remove("76076")
    assert publish(config)["resolved"] == 1


def test_language_warning_recognizes_only_explicit_preference_errors(tmp_path):
    config = {"settings": {"path": str(tmp_path)}}
    assert audio_language_warnings(config) == {}
    log = tmp_path / "logs/meta.log"
    log.parent.mkdir()
    log.write_text(
        "audio_language zh Not Found rating key: 74765\nother Not Found rating key: 12345"
    )
    assert audio_language_warnings(config) == {"74765": "zh"}


def test_plex_inventory_requests_preferences(monkeypatch):
    import metafusion
    from helper.config import config_for_library

    class Section:
        title = "TV"
        type = "show"
        key = 4
        totalSize = 1

        def settings(self):
            return [Obj(id="showOrdering", value="tmdbAiring")]

        def all(self, **kwargs):
            raise AssertionError("use the paged preference request")

        def fetchItems(self, url, **kwargs):
            assert "includePreferences=1" in url and kwargs["maxresults"] == 1
            return [] if kwargs["container_start"] else [Obj(ratingKey=1)]

    section = Section()
    monkeypatch.setattr(plex, "ShowSection", Section)
    assert asyncio.run(plex.load_plex_library_inventory(section))[0].ratingKey == 1
    orders = asyncio.run(metafusion.library_orders([section]))
    assert (
        config_for_library({"_library_orders": orders}, "TV")["plex"]["_library_order"]
        == "tmdbAiring"
    )
    assert (
        plex.show_ordering(Obj(_data=ElementTree.fromstring('<Video showOrdering="tvdbDvd"/>')))
        == "tvdbDvd"
    )


def test_verified_group_requires_corroboration_for_tmdb_exception():
    group = {"episodes": {(1, 1): {"id": 1}, (1, 2): {"id": 8}}}
    meta = {"episode_ordering": "tmdbAiring", "episode_evidence": {}}
    assert ep.verified_group(meta, group, {(1, 2)}) is None
    meta["episode_evidence"][(1, 2)] = {"tmdb_id": "2"}
    assert ep.verified_group(meta, group, {(1, 2)}) is None
    meta["episode_evidence"][(1, 2)] = {"tmdb_id": "8"}
    assert ep.verified_group(meta, group, {(1, 2)})["episodes"] == {(1, 2): {"id": 8}}


def test_anthology_output_and_diagnosis_share_episode_identity(monkeypatch, tmp_path):
    from test_phase26_builder_matrix import _config, _flags, _patch_identity, _show_meta

    from helper import mapping_diagnostics as diag
    from modules import builder

    _patch_identity(monkeypatch)
    meta = _show_meta(
        plex_tmdb_ids=["200", "201", "202"],
        seasons_episodes={1: [1], 4: [1], 5: [1]},
        plex_seasons=[1, 4, 5],
        episode_evidence={(4, 1): {"tmdb_id": "402"}},
    )

    async def get_meta(*args, **kwargs):
        return meta

    async def fetch(config, endpoint, **kwargs):
        identifier = endpoint.split("/")[1]
        return {
            "name": "Installment",
            "episodes": [
                {
                    "name": "Round " + identifier,
                    "episode_number": 1,
                    "id": {"200": 10, "201": 402, "202": 11}[identifier],
                }
            ],
        }

    monkeypatch.setattr(diag, "get_plex_metadata", get_meta)
    monkeypatch.setattr(diag, "tmdb_api_request", fetch)
    monkeypatch.setattr(builder, "tmdb_api_request", fetch)
    for mode in ["kometa", "plex"]:
        config = _config(tmp_path, mode=mode)
        config["tmdb"]["split_series_mappings"] = {
            "tmdb:200": {"seasons": {1: {"tmdb_id": "200", "season_number": 1}}}
        }
        result = asyncio.run(
            builder._build_tv(
                config,
                {"metadata": {}},
                feature_flags=_flags(
                    metadata_basic=True, poster=False, background=False, season=False, dry_run=True
                ),
                meta=meta,
                session=object(),
            )
        )
        assert result["seasons"][4]["episodes"][1]["title"] == "Round 201"
        assert 5 not in result["seasons"]
        diagnosis = asyncio.run(diag.diagnose_mapping(Obj(), config))
        assert diagnosis["missing_standard"] == ["S05E01"]
        report = diag.write_mapping_diagnosis_report([diagnosis], base_dir=tmp_path)
        assert "S04E01 -> TMDb ('201', 1, 1) (id)" in report.read_text()


def test_language_warning_visible_in_text_report(tmp_path):
    from helper.kometa_application_verification import write_kometa_application_report

    path = write_kometa_application_report(
        [{"rating_key": "11", "kometa_audio_language_warning": "zh"}], [], base_dir=tmp_path
    )
    assert "Plex item exists" in path.read_text()


def test_scheduled_order_also_applies_to_preloaded_items(monkeypatch):
    meta = {"library_type": "tv", "episode_ordering": None}
    monkeypatch.setitem(plex._plex_cache, "22", meta)
    item = Obj(type="show", ratingKey="22")
    result = asyncio.run(
        plex.get_plex_metadata(item, _plex_config={"_library_order": "tmdbAiring"})
    )
    assert result["episode_ordering"] == "tmdbAiring"


def test_plex_context_and_duplicate_movies(tmp_path):
    cfg = {"settings": {"mode": "plex"}}
    movie = {"media_type": "movie", "rating_key": "1", "movie_dir": str(tmp_path), "tmdb_id": "10"}
    duplicate = {**movie, "rating_key": "2"}
    scope = {"library_name": "A"}
    context = movie_rebind_context(cfg, scope, {"A": [movie], "B": [duplicate]})
    assert len(context["destinations"][str(tmp_path / "poster.jpg")]) == 2
    registry = AssetDestinationRegistry()
    registry.reconcile_departed_movies(context, {})
    assert not movie_rebind_context(cfg, scope, {"A": [{**movie, "movie_dir": None}]})[
        "destinations"
    ]


def test_group_diagnosis_displays_verified_source(monkeypatch, tmp_path):
    from helper import mapping_diagnostics as diag

    async def meta(*args, **kwargs):
        return {"library_type": "tv", "tmdb_id": "24", "seasons_episodes": {3: [5]}}

    async def empty(*args, **kwargs):
        return {}

    async def group(*args, **kwargs):
        return {"group_id": "g", "episodes": {(3, 5): {"season_number": 1, "episode_number": 7}}}

    monkeypatch.setattr(diag, "get_plex_metadata", meta)
    monkeypatch.setattr(diag, "tmdb_api_request", empty)
    monkeypatch.setattr(diag, "resolve_episode_group_mapping", group)
    result = asyncio.run(diag.diagnose_mapping(Obj(), {}))
    assert result["episode_sources"] == [
        {"plex": "S03E05", "tmdb": ("24", 1, 7), "evidence": "episode_group"}
    ]


def test_claim_presence_alone_does_not_close_collision(tmp_path):
    shared = {"library": "Movies", "rating_key": "1", "asset_type": "poster", "media_type": "movie"}
    for config in [
        {"_artwork_gaps": [{**shared, "category": "ownership_collision"}]},
        {"_adoption_audit_records": [{**shared, "status": "filesystem_verified"}]},
    ]:
        result = findings.publish_findings(config, True, path=tmp_path / "db", base_dir=tmp_path)
    assert result["resolved"] == 0


def test_reviewed_episode_requires_all_evidence():
    from helper.provider_mappings import reviewed_episode_bindings, validate_provider_mapping_config

    review = {"rating_key": "12", "tmdb_id": "9", "plex_tmdb_id": "10", "title": "Leopards",
              "air_date": "2025-07-11"}
    rule = {"season": 1, "episode": 4, "review": review}
    config = {"tmdb": {"episode_overrides": {"tmdb:20": {"S01E04": rule}}}}
    pair = (1, 4)
    reviews = reviewed_episode_bindings(config, tmdb_id=20)
    local = {"rating_key": "12", "tmdb_id": "10", "title": "Leopards", "date": "2025-07-11"}
    source = {4: {"id": 9, "name": "Leopards", "air_date": "2025-07-11"}}
    def decide():
        return ep.slot_evidence({"episode_evidence": {pair: local}}, pair, source, 4, {}, reviews)
    assert not validate_provider_mapping_config(config["tmdb"])
    assert decide() == "reviewed"
    show = Obj(type="show", guids=[], leafCount=4)
    first = child_inventory_fingerprint(show, config=config, identity={"tmdb_id": "20"})
    review["rating_key"] = "13"
    assert child_inventory_fingerprint(show, config=config, identity={"tmdb_id": "20"}) != first
    assert decide() == "conflict"
    review["rating_key"] = "12"
    local["tmdb_id"] = "9"
    assert decide() == "id"
    local["tmdb_id"] = "999"
    assert decide() == "conflict"
    source.clear()
    assert decide() == "conflict"
    del review["title"]
    assert validate_provider_mapping_config(config["tmdb"])


def test_split_broadcast_preserves_local_metadata_and_reports_reason(monkeypatch, tmp_path):
    from test_phase26_builder_matrix import _config, _flags, _patch_identity, _show_meta

    from helper import mapping_diagnostics as diag
    from modules import builder

    _patch_identity(monkeypatch)
    first = {"title": "Free Falling; She's Gone", "date": "2011-09-22", "tmdb_id": "1"}
    second = {"title": "She's Gone", "date": "2011-09-22"}
    one = {"name": first["title"], "id": 1, "air_date": first["date"], "episode_number": 1}
    three = {"name": "Take the Lead", "id": 3, "episode_number": 3}
    meta = _show_meta(seasons_episodes={1: [1, 2, 3]}, plex_seasons=[1],
                      episode_evidence={(1, 1): first, (1, 2): second})

    async def get_meta(*args, **kwargs):
        return meta

    async def fetch(*args, **kwargs):
        return {"episodes": [one, three]}

    monkeypatch.setattr(builder, "tmdb_api_request", fetch)
    monkeypatch.setattr(diag, "tmdb_api_request", fetch)
    monkeypatch.setattr(diag, "get_plex_metadata", get_meta)
    cfg = _config(tmp_path)
    flags = _flags(metadata_basic=True, season=False, poster=False, background=False, dry_run=True)
    existing = {"metadata": {"Example Show (2020)": {"seasons": {1: {"episodes": {
        2: {"title": "My separate second part"}
    }}}}}}
    output = {"metadata": {}}
    asyncio.run(builder._build_tv(cfg, output, feature_flags=flags, existing_yaml_data=existing,
                                  meta=meta, session=object()))
    assert output["metadata"]["Example Show (2020)"]["seasons"][1]["episodes"][2]["title"] == "My separate second part"
    assert any(row[2:4] == ("split_preserved", True) for row in cfg["_native_observations"])
    diagnosis = asyncio.run(diag.diagnose_mapping(Obj(), cfg))
    assert diagnosis["status"] == "split_broadcast"
    group = {"episodes": {(1, 2): {"id": 99}, (1, 4): {"id": 4}}}
    assert ep.verified_group(meta, group, {(1, 4)}, {(1, 2)})["episodes"] == {(1, 4): {"id": 4}}
    def decide():
        return ep.slot_evidence(meta, (1, 2), {1: one, 3: three}, 2, {}, {})
    second["tmdb_id"] = "3"
    assert decide() == "conflict"
    second["tmdb_id"] = "999"
    second["title"] = "Unrelated"
    assert decide() == "missing"
    one["name"] = first["title"] = "The Other Side of This Life"
    second["title"] = one["name"] + " (2)"
    assert decide() == "split_preserved"
    first["tmdb_id"] = "999"
    assert decide() == "missing"
    second["date"] = "2011-09-23"
    assert decide() == "missing"


def test_season_schedule_limits_cache_to_verified_inventory():
    from helper.incremental import _season_destination_records

    cached = {"seasons": {"1": {"season_last_checked": "old"}, "8": {"season_last_checked": "new"}}}
    item = Obj(seasonCount=2)
    assert _season_destination_records(item, cached, [8]) == ([cached["seasons"]["8"]], False)
    assert _season_destination_records(item, cached, []) == ([], False)
    assert len(_season_destination_records(item, cached)[0]) == 2


def test_reciprocal_swap_needs_two_independent_slot_matches(monkeypatch, tmp_path):
    from test_phase26_builder_matrix import _config, _flags, _patch_identity, _show_meta

    from helper import mapping_diagnostics as diag
    from modules import builder

    _patch_identity(monkeypatch)
    source = {i: {"id": 30 + i, "episode_number": i, "name": title, "air_date": "2025-07-11"}
              for i, title in [(4, "Leopards"), (5, "Gorillas")]}
    local = {(1, i): {"tmdb_id": str(39 - i), "title": row["name"], "date": row["air_date"]}
             for i, row in source.items()}
    meta = _show_meta(plex_seasons=[1], seasons_episodes={1: [4, 5]}, child_inventory_complete=True,
                      episode_evidence=local, episode_ordering="tmdbAiring")

    async def read(*args, **kwargs):
        return meta

    async def fetch(*args, **kwargs):
        return {"episodes": list(source.values())}

    monkeypatch.setattr(builder, "tmdb_api_request", fetch)
    monkeypatch.setattr(diag, "tmdb_api_request", fetch)
    monkeypatch.setattr(diag, "get_plex_metadata", read)
    for mode in ("kometa", "plex"):
        config = _config(tmp_path, mode=mode)
        result = asyncio.run(builder._build_tv(
            config, {"metadata": {}}, feature_flags=_flags(metadata_basic=True, season=False,
            poster=False, background=False, dry_run=True), meta=meta, session=object()))
        assert [result["seasons"][1]["episodes"][i]["title"] for i in (4, 5)] == ["Leopards", "Gorillas"]
        diagnosis = asyncio.run(diag.diagnose_mapping(Obj(), config))
        assert [e["evidence"] for e in diagnosis["episode_sources"]] == ["reciprocal_id_swap"] * 2

    def swaps(**changes):
        return ep.reciprocal_episode_ids({**meta, **changes}, 1, source, {}, None)

    assert swaps() == {4, 5}
    assert not swaps(episode_ordering="tvdbAiring")
    assert not swaps(child_inventory_complete=False)
    assert not swaps(seasons_episodes={1: [4, 4, 5]})
    assert not ep.reciprocal_episode_ids(meta, 1, source, {(1, 5): (1, 7)}, None)
    for field, changed in [("date", ""), ("title", "Wrong"), ("tmdb_id", "999")]:
        assert not swaps(episode_evidence={**local, (1, 5): {**local[1, 5], field: changed}})
    source[5]["name"] = local[1, 5]["title"] = "Episode 5"
    assert not swaps()
    source[5]["name"] = local[1, 5]["title"] = "Leopards"
    assert not swaps()


def test_numbered_episode_index_keeps_identical_rows_and_blocks_conflicting_rows():
    first = {"episode_number": 1, "id": 10, "name": "First"}
    second = {"episode_number": 2, "id": 20, "name": "Second"}
    ambiguous = [second, {**second, "name": "Conflicting name"}, {"episode_number": 2, "id": "bad"}]
    episodes = [first, dict(first), *ambiguous]
    for rows in (episodes, list(reversed(episodes))):
        assert ep.numbered_episode_rows({"episodes": rows}) == ({1: first}, {2: ["20", "unknown"]})
    assert ep.numbered_episode_rows({"episodes": None}) == ({}, {})


def test_mapping_diagnosis_retains_conflict_alongside_group_fallback(monkeypatch, tmp_path):
    from helper import mapping_diagnostics as diag

    inventory = {1: [1, 2]}

    async def meta(*_args, **_kwargs):
        return {"library_type": "tv", "tmdb_id": "24", "seasons_episodes": inventory}

    async def season(*_args, **_kwargs):
        return {"episodes": [
            {"episode_number": 1, "id": 20}, {"episode_number": 1, "id": 21},
        ]}

    async def group(*_args, **_kwargs):
        return {"group_id": "g", "episodes": {
            (1, 1): {"id": 20, "season_number": 1, "episode_number": 1},
            (1, 2): {"id": 22, "season_number": 1, "episode_number": 2},
        }}

    monkeypatch.setattr(diag, "get_plex_metadata", meta)
    monkeypatch.setattr(diag, "tmdb_api_request", season)
    monkeypatch.setattr(diag, "resolve_episode_group_mapping", group)
    result = asyncio.run(diag.diagnose_mapping(Obj(), {}))
    assert result["status"] == "unresolved"
    assert result["missing_standard"] == ["S01E01"]
    assert result["episode_sources"][0] == {
        "plex": "S01E01", "tmdb": ("24", 1, 1), "evidence": "tmdb_slot_conflict",
        "tmdb_episode_ids": ["20", "21"],
    }
    assert result["episode_sources"][1]["evidence"] == "episode_group"
    report = diag.write_mapping_diagnosis_report([result], base_dir=tmp_path)
    assert "conflicting episode IDs: 20, 21" in report.read_text()
    inventory[1] = [1]
    result = asyncio.run(diag.diagnose_mapping(Obj(), {}))
    assert result["missing_standard"] == ["S01E01"]
    assert "episode_group_id" not in result


def test_episode_identity_cannot_be_shared_across_numbered_slots():
    rows = [{"id": 10, "episode_number": 1}, {"id": "10", "episode_number": 2}]
    assert ep.numbered_episode_rows({"episodes": rows}) == ({}, {1: ["10"], 2: ["10"]})
    group = {"episodes": {(1, 1): rows[0], (2, 1): rows[1]}}
    assert ep.verified_group({}, group, set()) is None
    assert ep.verified_group({}, group, set(), preserved={(2, 1)})["episodes"] == {(1, 1): rows[0]}


def test_layout_evidence_uses_only_loaded_plex_parts():
    assert not ep.plex_episode_layout_evidence(Obj(), "tmdbAiring")
    part = Obj(file="/library/Series.S01E02-E03.Double.Finale.[1080p].mkv")
    episode = Obj(media=[Obj(parts=[part, Obj()])], duration=5100000)
    proof = ep.plex_episode_layout_evidence(episode, "tmdbAiring")
    assert proof["file_episode_title"] == "double finale"
    assert proof["duration_ms"] == 5100000
    assert proof["media_key"] == hashlib.sha256(part.file.encode()).hexdigest()
    xml = ElementTree.fromstring(
        f'<Video duration="5100000"><Media><Part file="{part.file}"/><Part/></Media></Video>'
    )
    assert ep.plex_episode_layout_evidence(Obj(_data=xml), "tmdbAiring") == proof
    xml.attrib.pop("duration")
    assert ep.plex_episode_layout_evidence(Obj(_data=xml), "tmdbAiring")["duration_ms"] is None
    part.file = "/library/unnamed.mkv"
    assert ep.plex_episode_layout_evidence(episode, "tmdbAiring")["file_episode_title"] == ""
    episode.media[0].parts.append(Obj(file="/library/another.mkv"))
    assert not ep.plex_episode_layout_evidence(episode, "tmdbAiring")


def test_layout_guard_combined_parts_and_realignment():
    source = {n: {"id": n + 100, "name": title, "runtime": runtime, "air_date": "2020-01-01"}
              for n, title, runtime in [(1, "She's Leaving Home", 84), (2, "Time Stops", 43),
                                         (3, "You're My Home", 43), (4, "Aligned", 43)]}
    local = {(1, n): {"file_episode_title": title, "tmdb_id": str(n + 100), "duration_ms": 2580000,
                     "media_key": f"file-{n}", "date": "2020-01-01"}
             for n, title in [(1, "shes leaving home 1"), (2, "shes leaving home 2"),
                               (3, "time stops"), (4, "aligned"), (5, "unknown")]}
    meta = {"episode_ordering": "tmdbAiring", "child_inventory_complete": True,
            "seasons_episodes": {1: [1, 2, 3, 4, 5]}, "episode_evidence": local}
    holds = ep.episode_layout_holds(meta, 1, source)
    assert {n: row["layout"] for n, row in holds.items()} == {
        1: "combined_episode_parts", 2: "combined_episode_parts", 3: "shifted_after_combined_episode",
    }
    assert not ep.episode_layout_holds(meta, 1, source, reviews={(1, 1): {}})
    local[(1, 2)]["duration_ms"] = None
    assert not ep.episode_layout_holds(meta, 1, source)
    local[(1, 2)]["duration_ms"] = 2580000
    local[(1, 1)]["tmdb_id"] = "999"
    assert not ep.episode_layout_holds(meta, 1, source)
    local[(1, 1)]["tmdb_id"] = "101"
    source[1]["name"] = "Sanctuary; Death and All His Friends"
    local[(1, 1)]["file_episode_title"] = "sanctuary"
    local[(1, 2)]["file_episode_title"] = "death and all his friends"
    assert ep.episode_layout_holds(meta, 1, source)[2]["layout"] == "combined_episode_parts"
    local[(1, 1)]["file_episode_title"] = ""
    local[(1, 5)]["media_key"] = "file-4"
    assert ep.episode_layout_holds(meta, 1, source) == {5: {"layout": "shared_file", "related_episode": 4}}
    source[5] = {"id": 105}
    assert not ep.episode_layout_holds(meta, 1, source)
    meta["child_inventory_complete"] = False
    assert not ep.episode_layout_holds(meta, 1, source)


def test_layout_holds_protect_output_and_catalogue_gaps_back_off(monkeypatch, tmp_path):
    import copy
    import time

    from test_phase26_builder_matrix import _config, _flags, _patch_identity, _show_meta

    from helper.provider_retry import ProviderRetryState
    from modules import builder

    _patch_identity(monkeypatch)
    gaps = {(1, n): {"rating_key": str(n), "media_key": f"part-{n}", "file_episode_title": title,
                     "duration_ms": 2500000, "date": "2020-01-01", "episode_order": "tmdbAiring"}
            for n, title in [(1, "pilot 1"), (2, "pilot 2"), (3, "elsewhere"), (4, "missing from catalogue")]}
    gaps[(1, 1)]["tmdb_id"] = "101"
    gaps[(1, 2)]["tmdb_id"] = "102"  # The scanner assigned the next title's ID.
    source = [{"id": 101, "episode_number": 1, "name": "Pilot", "runtime": 84},
              {"id": 102, "episode_number": 2, "name": "Elsewhere", "runtime": 42}]

    async def fetch(*args, **kwargs):
        return {"id": 51, "episodes": source}

    monkeypatch.setattr(builder, "tmdb_api_request", fetch)
    meta = _show_meta(seasons_episodes={1: [1, 2, 3, 4]}, plex_seasons=[1],
                      episode_evidence=gaps, episode_ordering="tmdbAiring", child_inventory_complete=True)
    cfg = _config(tmp_path)
    flags = _flags(metadata_basic=True, season=False, poster=False, background=False, dry_run=True)
    cfg["_provider_retry_scope"] = ("server", "library")
    retry = cfg["_provider_retry_state"] = ProviderRetryState({}, now=time.time())
    item = ("server", "library", str(meta["ratingKey"]))
    stale = retry.episodes.observe(item, (1, 2), "old", (), source=("200", "51", None),
                                   target=(1, 2), direct=True, kind="mapping", language="en-US")
    existing = {"metadata": {"Example Show (2020)": {"seasons": {1: {"episodes": {3: {"title": "Existing"}}}}}}}
    output = {"metadata": {}}
    retry.episodes.reserve([item])
    assert asyncio.run(builder._retry_tv_episode_slots(
        cfg, {"metadata": {}}, existing, meta, flags, object(),
    )) is None
    result = asyncio.run(builder._build_tv(cfg, output, feature_flags=flags, existing_yaml_data=existing,
                                           meta=meta, session=object()))
    assert output["metadata"]["Example Show (2020)"]["seasons"][1]["episodes"][3]["title"] == "Existing"
    assert result["metadata_episodes_held"] == 4
    assert stale not in retry.episodes.rows
    assert {row[0]["episode_number"] for row in cfg["_native_observations"] if row[2] == "episode_layout_conflict"} == {1, 2, 3, 4}

    from helper import mapping_diagnostics as diagnosis

    async def read_meta(*args, **kwargs):
        return meta

    monkeypatch.setattr(diagnosis, "get_plex_metadata", read_meta)
    monkeypatch.setattr(diagnosis, "tmdb_api_request", fetch)
    report = asyncio.run(diagnosis.diagnose_mapping(Obj(), cfg))
    assert report["status"] == "episode_layout_conflict"
    assert report["episode_layout_conflicts"]["S01E03"]["layout"] == "shifted_after_combined_episode"
    assert "proposed_configuration" not in report

    original_meta = meta
    meta = copy.deepcopy(meta)
    meta["seasons_episodes"] = {1: [1, 2, 3]}
    meta["episode_evidence"][(1, 2)]["file_episode_title"] = "elsewhere"
    meta["episode_evidence"][(1, 3)].update(title="On Location - Bonus", date=None, media_key="part-2")
    assert ep.local_bonus_episodes(meta, 1, {"episodes": source}, 3, {}) == set()
    bonus_report = asyncio.run(diagnosis.diagnose_mapping(Obj(), cfg))
    assert bonus_report["status"] == "local_bonus_material"
    assert bonus_report["episode_sources"][-1]["evidence"] == "local_bonus_material"
    meta = original_meta

    # On a different library layout the last episode is a true catalogue gap.
    meta = copy.deepcopy(meta)
    meta["seasons_episodes"] = {1: [1, 4]}
    cfg["_native_observations"] = []
    asyncio.run(builder._build_tv(cfg, {"metadata": {}}, feature_flags=flags,
                                  existing_yaml_data=existing, meta=meta, session=object()))
    assert any(row[2] == "awaiting_provider_episode" and row[0]["episode_number"] == 4
               for row in cfg["_native_observations"])
    row = retry.episodes.rows[retry.episodes.key(item, (1, 4))]
    assert row["catalogue_gap"] and row["due"] == retry.episodes.now + 86400
    assert row["binding"]["media_key"] == "part-4"

    # The next eligible retry remains passive and extends its backoff.
    scoped = cfg["_provider_retry_state"] = ProviderRetryState(
        {"episodes": retry.episodes.snapshot()}, now=row["due"],
    )
    scoped.episodes.reserve([item])
    cfg["_native_observations"] = []
    unchanged = asyncio.run(builder._retry_tv_episode_slots(
        cfg, {"metadata": {}}, existing, meta, flags, object(),
    ))
    assert unchanged["metadata_action"] == "skipped"
    assert cfg["_native_observations"][-1][2] == "awaiting_provider_episode"

    # A changed file invalidates the retry binding before any write.
    scoped.episodes.now += 2 * 86400
    scoped.episodes.reserve([item])
    meta["episode_evidence"][(1, 4)]["media_key"] = "replacement"
    assert asyncio.run(builder._retry_tv_episode_slots(
        cfg, {"metadata": {}}, existing, meta, flags, object(),
    )) is None
    meta["episode_evidence"][(1, 4)]["media_key"] = "part-4"
    # A positive episode can be accepted once TMDb and Plex agree.
    meta["episode_evidence"][(1, 4)]["title"] = "Fourth"
    source.append({"id": 104, "episode_number": 4, "name": "Fourth", "air_date": "2020-01-01"})
    output = {"metadata": {}}
    recovered = asyncio.run(builder._retry_tv_episode_slots(cfg, output, existing, meta, flags, object()))
    assert recovered["metadata_action"] == "upgraded"
    assert cfg["_native_observations"][-1][4]["verified_binding"]["media_key"] == "part-4"
    assert output["metadata"]["Example Show (2020)"]["seasons"][1]["episodes"][4]["title"] == "Fourth"
