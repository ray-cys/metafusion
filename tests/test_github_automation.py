from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = REPO_ROOT / ".github" / "workflows"


def _load_script(name):
    path = REPO_ROOT / ".github" / "scripts" / name
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _workflow(name):
    payload = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
    assert isinstance(payload, dict)
    return payload


def test_dependency_review_is_pinned_and_scoped_to_runtime_risk():
    text = (WORKFLOWS / "dependency-review.yml").read_text(encoding="utf-8")
    assert "actions/dependency-review-action@a1d282b36b6f3519aa1f3fc636f609c47dddb294" in text
    assert "fail-on-severity: high" in text
    assert "fail-on-scopes: runtime" in text
    assert "retry-on-snapshot-warnings: true" in text
    assert "pull_request:" in text
    assert 'branches: ["main", "develop"]' in text


def test_repository_integrity_pins_actions_and_verifies_actionlint():
    text = (WORKFLOWS / "repository-integrity.yml").read_text(encoding="utf-8")
    assert "actionlint_1.7.12_linux_amd64.tar.gz" in text
    assert "8aca8db96f1b94770f1b0d72b6dddcb1ebb8123cb3712530b08cc387b349a3d8" in text
    assert "-shellcheck shellcheck" in text
    for owner in (
        "actions/checkout",
        "actions/setup-python",
        "zizmorcore/zizmor-action",
        "hadolint/hadolint-action",
        "DavidAnson/markdownlint-cli2-action",
        "lycheeverse/lychee-action",
    ):
        match = re.search(rf"uses: {re.escape(owner)}@([0-9a-f]+)", text)
        assert match and len(match.group(1)) == 40
    assert "advanced-security: false" in text
    assert "--offline" in text
    assert "github.event_name == 'schedule'" in text


def test_provider_canary_and_recovery_workflows_are_scheduled_read_only():
    provider_text = (WORKFLOWS / "provider-canary.yml").read_text(encoding="utf-8")
    recovery_text = (WORKFLOWS / "recovery-drill.yml").read_text(encoding="utf-8")
    assert 'cron: "47 19 * * *"' in provider_text
    assert "TMDB_CANARY_API_KEY: ${{ secrets.TMDB_CANARY_API_KEY }}" in provider_text
    assert "ref: develop" in provider_text
    assert "contents: read" in provider_text
    assert "packages: write" not in provider_text
    assert 'cron: "37 20 * * 4"' in recovery_text
    assert "state_recovery_drill.py" in recovery_text
    assert "test_temporary_plex_disconnect_retries_without_duplicate_mutation" in recovery_text
    assert "contents: read" in recovery_text
    assert "packages: write" not in recovery_text


def test_provider_canary_redacts_keys_and_supports_unconfigured_tmdb(monkeypatch, tmp_path):
    canary = _load_script("provider_canary.py")
    output = tmp_path / "canary.json"
    monkeypatch.setenv("TMDB_CANARY_API_KEY", "tmdb-secret")
    monkeypatch.setattr(canary, "fanart_project_api_key", lambda: "fanart-secret")
    monkeypatch.setattr(
        canary,
        "run_tmdb",
        lambda key: [{"provider": "TMDb", "check": "sample", "status": 200}],
    )
    monkeypatch.setattr(
        canary,
        "run_fanart",
        lambda key: [{"provider": "Fanart.tv", "check": "sample", "status": 200}],
    )
    monkeypatch.setattr(
        canary,
        "run_formula1",
        lambda: [{"provider": "Jolpica", "check": "sample", "status": 200}],
    )
    assert canary.main(["--output", str(output)]) == 0
    rendered = output.read_text(encoding="utf-8")
    assert "tmdb-secret" not in rendered
    assert "fanart-secret" not in rendered
    assert json.loads(rendered)["status"] == "passed"

    monkeypatch.delenv("TMDB_CANARY_API_KEY")
    assert canary.main(["--output", str(output), "--require-tmdb"]) == 1
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["providers"][0]["status"] == "not_configured"


def test_provider_canary_validates_formula1_provider_surface(monkeypatch):
    canary = _load_script("provider_canary.py")
    year = canary.datetime.now(canary.timezone.utc).year

    def fake_json(provider, _path, **_kwargs):
        if provider.startswith("Jolpica"):
            return (
                200,
                {
                    "MRData": {
                        "RaceTable": {
                            "Races": [
                                {
                                    "round": "1",
                                    "raceName": "Example Grand Prix",
                                    "Circuit": {"circuitId": "example"},
                                }
                            ]
                        }
                    }
                },
                {},
                0.01,
            )
        return 200, {"query": {"pages": [{"imageinfo": [{"url": "https://upload.wikimedia.org/example.jpg", "mime": "image/jpeg"}]}]}}, {}, 0.01

    def fake_request(provider, _path, **_kwargs):
        if provider == "Formula1.com calendar":
            return 200, f'<a href="/en/racing/{year}/example">Race</a>'.encode(), {}, 0.01
        if provider == "F1 circuit manifest":
            return 200, b'[{"name":"example-1.svg"}]', {}, 0.01
        return 200, b'<svg xmlns="http://www.w3.org/2000/svg"><path d="M0 0"/></svg>', {
            "Content-Type": "image/svg+xml"
        }, 0.01

    monkeypatch.setattr(canary, "_request_json", fake_json)
    monkeypatch.setattr(canary, "_request", fake_request)
    checks = canary.run_formula1()
    assert [check["provider"] for check in checks] == [
        "Jolpica",
        "Formula1.com",
        "f1-circuits-svg",
        "Wikimedia Commons",
    ]


def test_tmdb_canary_distinguishes_valid_missing_id_from_invalid_input(monkeypatch):
    canary = _load_script("provider_canary.py")

    def response(_provider, path, **kwargs):
        if path.endswith("/configuration"):
            return 200, {"images": {"secure_base_url": "https://image.tmdb.org/t/p/"}}, {}, 0
        if kwargs.get("expected") == (404,):
            assert path.endswith("/movie/2147483647")
            return 404, {"status_code": 34}, {}, 0
        kind, identifier = path.rsplit("/", 2)[-2:]
        return 200, {"id": int(identifier), "title" if kind == "movie" else "name": "Title",
                     "images": {"posters": [{"file_path": "/sample.jpg"}]}}, {}, 0

    monkeypatch.setattr(canary, "_request_json", response)
    monkeypatch.setattr(canary, "_request_image", lambda _url: (10, "image/jpeg", 0))
    assert any(row["check"] == "controlled-not-found" for row in canary.run_tmdb("fake-key"))


@pytest.mark.parametrize("search_error", [False, True])
def test_commons_canary_falls_back_and_reports_search_result(monkeypatch, tmp_path, search_error):
    canary = _load_script("provider_canary.py")

    def response(_provider, _url, *, query):
        if "generator" in query:
            if search_error:
                return 200, {"error": {
                    "code": "cirrussearch-backend-error", "info": "untrusted upstream detail",
                }}, {}, 0
            return 200, {"batchcomplete": True}, {}, 0
        assert query["titles"] == canary.COMMONS_REFERENCE
        return 200, {"query": {"pages": [{"imageinfo": [
            {"url": "https://upload.wikimedia.org/example.jpg", "mime": "image/jpeg"},
        ]}]}}, {}, 0

    monkeypatch.setattr(canary, "_request_json", response)
    check = canary.check_commons(2026)
    assert check["check"] == "reference-image"
    assert check["current_season_empty"] is not search_error
    expected = "cirrussearch-backend-error" if search_error else "returned no results"
    assert expected in check["search_warning"]
    summary = tmp_path / "summary.md"
    canary._write_summary(summary, {
        "status": "passed",
        "providers": [{"provider": "Formula 1 extension", "status": "passed", "checks": [check]}],
    })
    contents = summary.read_text()
    assert expected in contents
    assert "Reference-image check passed" in contents
    assert "untrusted upstream detail" not in contents


def test_commons_canary_fails_when_search_and_reference_are_unusable(monkeypatch):
    canary = _load_script("provider_canary.py")

    def response(_provider, _url, *, query):
        if "generator" in query:
            return 200, {"error": {"code": "cirrussearch-backend-error"}}, {}, 0
        return 200, {"query": {"pages": [{"imageinfo": [
            {"url": "https://example.org/example.jpg", "mime": "image/jpeg"},
        ]}]}}, {}, 0

    monkeypatch.setattr(canary, "_request_json", response)
    with pytest.raises(canary.CanaryError, match=r"cirrussearch-backend-error.*reference image.*no usable"):
        canary.check_commons(2026)


def test_live_canary_bootstraps_without_any_site_packages():
    result = subprocess.run(
        [sys.executable, "-S", str(REPO_ROOT / ".github/scripts/provider_canary.py"), "--help"],
        capture_output=True, text=True, timeout=20, check=True,
    )
    assert "--require-tmdb" in result.stdout


def test_state_recovery_drill_restores_and_survives_interruption(tmp_path):
    drill = _load_script("state_recovery_drill.py")
    output = tmp_path / "drill.json"
    report = drill.run_drill(output)
    assert report["status"] == "passed"
    assert report["source_counts"] == report["restored_counts"]
    assert report["restored_database"]["quick_check"] == "ok"
    assert report["bundle"]["secrets_redacted"] is True
    assert report["interrupted_writer"]["committed_items"] >= 1
    assert json.loads(output.read_text(encoding="utf-8"))["status"] == "passed"


def test_circuit_canary_discovers_mirror_assets_and_reports_original_failure(monkeypatch):
    canary = _load_script("provider_canary.py")
    calls = []

    def request(provider, path, **_kwargs):
        calls.append(path)
        if "julesr0y" in path:
            raise canary.CanaryError("original circuit repository returned HTTP 404")
        if provider == "F1 circuit manifest":
            return 200, b'[{"name":"future-2.svg"},{"name":"../unsafe.svg"}]', {}, 0.01
        return 200, b'<svg><path d="M0 0 L1 1"/></svg>', {}, 0.02

    monkeypatch.setattr(canary, "_request", request)
    check = canary.check_circuit_source()
    assert check["fallback_used"] and check["repository"] == "f1db/f1-circuits-svg"
    assert check["asset"] == "future-2.svg" and "404" in check["source_warnings"][0]
    assert all("unsafe" not in path for path in calls)


def test_circuit_canary_fails_when_every_source_is_invalid(monkeypatch):
    import pytest

    canary = _load_script("provider_canary.py")
    for body in (b"invalid JSON", b"{}", b"[]", b'[{"name":"sample.svg"}]'):
        monkeypatch.setattr(canary, "_request", lambda *_a, _body=body, **_kw: (200, _body, {}, 0.01))
        with pytest.raises(canary.CanaryError, match="all circuit sources failed"):
            canary.check_circuit_source()


def test_published_architectures_run_operational_acceptance():
    text = (WORKFLOWS / "docker-latest.yml").read_text(encoding="utf-8")
    section = text.split("Exercise published AMD64 and ARM64 operational CLI", 1)[1]
    assert "for platform in linux/amd64 linux/arm64" in section
    for command in (
        "--doctor",
        "--support-report",
        "--sqlite-maintenance check --sqlite-target state",
        "--state-report --include-state-items",
        "--recovery-bundle",
        "--verify-recovery",
    ):
        assert command in section
    assert 'test ! -e "${config_dir}/config.yml"' in section


def test_maintenance_pr_creation_requires_explicit_manual_dispatch():
    import yaml

    workflows = {
        "dependency-maintenance.yml": "repair",
        "provider-compatibility.yml": "provider-compatibility",
    }
    guard = "github.event_name == 'workflow_dispatch' && inputs.publish_pr"
    for filename, job in workflows.items():
        workflow = yaml.safe_load((WORKFLOWS / filename).read_text(encoding="utf-8"))
        events = workflow[True]  # PyYAML parses the unquoted Actions 'on' key as a boolean.
        assert events["schedule"]
        publish = events["workflow_dispatch"]["inputs"]["publish_pr"]
        assert publish["type"] == "boolean" and publish["default"] is False
        steps = workflow["jobs"][job]["steps"]
        branch_steps = [step for step in steps if "git push " in step.get("run", "")]
        assert branch_steps
        for step in branch_steps:
            assert step["if"].startswith(guard + " && ")
            assert "gh pr create " in step["run"]


def test_release_documentation_explains_operational_automation():
    docs = (REPO_ROOT / "docs" / "release-testing.md").read_text(encoding="utf-8")
    for phrase in (
        "Dependency review",
        "Repository integrity",
        "TMDB_CANARY_API_KEY",
        "Live provider canary",
        "State and recovery drill",
        "AMD64 and ARM64",
    ):
        assert phrase in docs


def test_canary_github_quota_and_token_scope(monkeypatch):
    from io import BytesIO
    from urllib.error import HTTPError

    import pytest

    canary = _load_script("provider_canary.py")
    monkeypatch.setenv("GITHUB_TOKEN", "test-only")
    monkeypatch.setattr(canary.time, "time", lambda: 100)
    sleeps = []
    calls = []
    monkeypatch.setattr(canary.time, "sleep", sleeps.append)

    def reject(request, timeout):
        calls.append(request)
        raise HTTPError(request.full_url, 403, "Forbidden", headers, BytesIO())

    monkeypatch.setattr(canary, "urlopen", reject)
    for headers, expected_delays in [
        ({"Retry-After": "3"}, [3, 3]),
        ({"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "105"}, [6, 6]),
        ({"Retry-After": "900"}, []),
        ({}, []),
    ]:
        calls.clear()
        sleeps.clear()
        with pytest.raises(canary.CanaryError, match="403") as exc:
            canary.check_circuit_source()
        assert sleeps == expected_delays
        assert len(calls) == (len(sleeps) + 1 if headers else 2)
        assert isinstance(exc.value, canary.GitHubThrottled) == bool(headers)
        assert all(req.get_header("Authorization") == "Bearer test-only" for req in calls)
        assert all("Authorization" not in req.headers for req in calls)

    with pytest.raises(canary.CanaryError):
        canary._request("SVG", "https://raw.githubusercontent.com/example/circuit.svg")
    assert calls[-1].get_header("Authorization") is None
