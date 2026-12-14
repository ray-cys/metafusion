import json
from pathlib import Path
from unittest.mock import Mock

import pytest

import metafusion
from helper import bulk_output, quarantine, state_db
from helper.io import sha256_file
from helper.output_management import OutputManagementError


def _args(*args):
    return metafusion.parse_cli_args(list(args))


@pytest.mark.parametrize(("args", "libraries", "expected"), [
    (["--all-libraries"], [], "require --bulk"),
    (["--bulk", "--output-action", "forget"], [], "requires preview"),
    (["--bulk", "--output-action", "preview", "--output-type", "poster"], [], "either"),
    (["--bulk", "--output-action", "remove", "--output-type", "poster", "--all-libraries"], [], "output-plan"),
    (["--bulk", "--output-action", "preview", "--output-type", "poster", "--all-libraries", "--season-number", "1"], [], "season-number"),
    (["--bulk", "--output-action", "preview", "--output-type", "metadata", "--library", "Movies"], ["Movies"], "bulk metadata"),
    (["--bulk", "--output-action", "preview", "--output-type", "poster", "--all-libraries", "--media-type", "movie"], [], "reserved"),
])
def test_bulk_options_are_explicit_and_unambiguous(args, libraries, expected):
    assert expected in bulk_output.validate_bulk_options(_args(*args), libraries)


def test_bulk_accepts_explicit_movie_metadata_scope():
    args = _args("--output-action", "preview", "--bulk", "--output-type", "metadata",
                 "--all-libraries", "--media-type", "movie")
    assert bulk_output.validate_bulk_options(args, []) is None


@pytest.fixture
def bulk_runtime(tmp_path, monkeypatch):
    monkeypatch.setattr(state_db, "STATE_DATABASE", tmp_path / "state.sqlite3")
    monkeypatch.setattr(bulk_output, "BASE_CONFIG_DIR", tmp_path)
    monkeypatch.setattr(quarantine, "BASE_CONFIG_DIR", tmp_path)
    monkeypatch.setattr(metafusion, "BASE_CONFIG_DIR", tmp_path)
    root = tmp_path / "kometa"
    root.mkdir()
    config = {"settings": {"mode": "kometa", "path": str(root)}, "output": {"report_format": "both"}}
    return root, config


def test_bulk_background_cli_rechecks_token_and_quarantines_only_matching_claims(bulk_runtime, monkeypatch, capsys):
    root, config = bulk_runtime
    files = {}
    for key, name in (("owned", "fanart.jpg"), ("shared", "fanart.jpg"), ("odd", "movie.mkv"),
                      ("edited", "fanart.jpg"), ("poster", "poster.jpg")):
        path = root / "assets" / key / name
        path.parent.mkdir(parents=True)
        path.write_bytes(key.encode())
        files[key] = path

    owners = {name: {"cache_key": name, "library_name": "Movies", "rating_key": name} for name in files}
    claims = [{"cache_key": name, "destination": str(path), "asset_type": "background",
               "season_number": "", "checksum": sha256_file(path)} for name, path in files.items()]
    claims[-1]["asset_type"] = "poster"
    claims.append({**claims[1], "cache_key": "other library"})
    files["edited"].write_bytes(b"manual edit")
    monkeypatch.setattr(bulk_output, "find_media_state", lambda **kw: list(owners.values()))
    monkeypatch.setattr(bulk_output, "load_asset_ownership", lambda: claims)
    scope = ["--bulk", "--output-type", "background", "--library", "Movies"]
    preview = _args("--output-action", "preview", *scope)
    assert metafusion._handle_operator_command(preview, config) == 0
    token = capsys.readouterr().out.split("Preview token: ")[1].strip()

    claim = claims[0]
    files["owned"].write_bytes(b"edited after approval")
    remove = _args("--output-action", "remove", *scope, "--output-plan", token)
    with pytest.raises(OutputManagementError, match="fresh preview"):
        metafusion._handle_operator_command(remove, config)

    files["owned"].write_bytes(b"new managed")
    claim["checksum"] = sha256_file(files["owned"])
    assert metafusion._handle_operator_command(preview, config) == 0
    token = capsys.readouterr().out.split("Preview token: ")[1].strip()
    assert metafusion._handle_operator_command(_args("--output-action", "remove", *scope, "--output-plan", token), config) == 0
    assert {name for name, path in files.items() if not path.exists()} == {"owned"}
    (row,) = state_db.load_cleanup_quarantine()
    assert Path(row["quarantine_path"]).read_bytes() == b"new managed"
    history = state_db.load_cleanup_history()
    assert history[0]["source"] == "manual"
    reports = list((root.parent / "reports").glob("bulk-output-management-*.json"))
    assert any(row.get("history_id") for report in reports for row in json.loads(report.read_text())["data"]["entries"])


def test_bulk_metadata_keeps_an_exact_restorable_copy(bulk_runtime):
    root, config = bulk_runtime
    folder = root / "metadata"
    folder.mkdir()
    movie = folder / "movie_metadata.yml"
    movie.symlink_to("elsewhere.yml")
    _, absent = bulk_output.plan_bulk_output(config, "metadata", [], ["tv"], None)
    tv = folder / "tv_metadata.yml"
    original = b"# manually curated\nmetadata: {}\n"
    tv.write_bytes(original)
    plan, token = bulk_output.plan_bulk_output(config, "metadata", [], ["movie", "tv"], None)
    assert token != absent and plan["entries"][0]["status"] == "protected"
    with pytest.raises(OutputManagementError, match="acknowledge"):
        bulk_output.apply_bulk_output(config, plan, token, token, acknowledge_metadata_loss=False)
    config["settings"]["dry_run"] = True
    with pytest.raises(OutputManagementError, match="dry-run"):
        bulk_output.apply_bulk_output(config, plan, token, token, acknowledge_metadata_loss=True)
    config["settings"]["dry_run"] = False
    bulk_output.apply_bulk_output(config, plan, token, token, acknowledge_metadata_loss=True)
    assert not tv.exists()
    assert quarantine.restore_quarantined_asset(config, plan["entries"][1]["history_id"])["status"] == "restored"
    assert tv.read_bytes() == original
    config["settings"]["mode"] = "plex"
    with pytest.raises(OutputManagementError, match="Kometa mode"):
        bulk_output.plan_bulk_output(config, "metadata", [], ["movie"], None)


def test_bulk_quarantine_handles_output_changing_during_copy(bulk_runtime, monkeypatch):
    root, config = bulk_runtime
    folder = root / "metadata"
    folder.mkdir()
    path = folder / "movie_metadata.yml"
    path.write_bytes(b"original")
    plan, token = bulk_output.plan_bulk_output(config, "metadata", [], ["movie"], None)
    copy_verified = quarantine._copy_verified

    def change_file(source, destination, checksum):
        copy_verified(source, destination, checksum)
        source.with_suffix(".new").write_bytes(b"replacement")
        source.with_suffix(".new").replace(source)

    monkeypatch.setattr(quarantine, "_copy_verified", change_file)
    bulk_output.apply_bulk_output(config, plan, token, token, acknowledge_metadata_loss=True)
    assert plan["entries"][0]["status"] == "failed"
    assert "changed while" in plan["entries"][0]["reason"]
    assert path.read_bytes() == b"replacement"
    assert not state_db.load_cleanup_quarantine()


def test_bulk_large_scope_is_rejected_instead_of_truncated(monkeypatch, bulk_runtime):
    class Huge(list):
        def __len__(self):
            return 1_000_000

    monkeypatch.setattr(bulk_output, "find_media_state", Mock(return_value=Huge()))
    with pytest.raises(OutputManagementError, match="scope is too large"):
        bulk_output.plan_bulk_output(bulk_runtime[1], "season", [], [], 0)


def test_bulk_season_scope_can_select_only_specials_in_plex_mode(bulk_runtime, monkeypatch):
    root, config = bulk_runtime
    config["settings"]["mode"] = "plex"
    directory = root.parent / "media"
    directory.mkdir()
    config["plex"] = {"path_mappings": [f"/plex=>{directory}"]}
    claim = {"cache_key": "tv:one", "asset_type": "season"}
    records = []
    for number, filename in [(0, "season-specials-poster.jpg"), (1, "Season01.jpg")]:
        path = directory / filename
        path.write_bytes(filename.encode())
        records.append({**claim, "destination": str(path), "checksum": sha256_file(path), "season_number": str(number)})
    monkeypatch.setattr(bulk_output, "find_media_state", lambda **kw: [{"cache_key": "tv:one"}])
    monkeypatch.setattr(bulk_output, "load_asset_ownership", lambda: records)
    plan, _ = bulk_output.plan_bulk_output(config, "season", ["TV"], [], 0)
    (entry,) = plan["entries"]
    assert entry["season_number"] == 0 and entry["status"] == "eligible"


def test_main_rejects_bulk_remove_without_a_preview_token(capsys):
    args = ["--output-action", "remove", "--bulk", "--output-type", "poster", "--all-libraries"]
    assert metafusion.main(args) == 2
    assert "--output-plan" in capsys.readouterr().err


def test_bulk_refuses_a_symlinked_metadata_directory(bulk_runtime):
    root, config = bulk_runtime
    outside = root.parent / "outside"
    outside.mkdir()
    (root / "metadata").symlink_to(outside, target_is_directory=True)
    with pytest.raises(OutputManagementError, match="regular Kometa metadata directory"):
        bulk_output.plan_bulk_output(config, "metadata", [], ["tv"], None)
