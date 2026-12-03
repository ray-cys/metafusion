import json
from pathlib import Path

import pytest

from tools import refresh_runtime_dependencies as maintenance


def _advisory(name="aiohttp", version="3.14.3", fixes=None):
    return {
        "name": name, "version": version,
        "vulns": [{"fix_versions": fixes if fixes is not None else ["3.14.4"]}],
    }


def test_security_repairs_require_every_advisory_to_have_a_stable_compatible_fix():
    dependency = _advisory(fixes=["4.0.0", "3.14.4rc1", "invalid", "3.14.4"])
    dependency["vulns"].append({"fix_versions": ["3.14.5"]})
    assert maintenance.security_repairs({"dependencies": [dependency]}) == {"aiohttp": "3.14.5"}
    assert maintenance.security_repairs({"dependencies": [{"name": "safe", "vulns": []}]}) == {}
    for fixes in ([], ["4.0.0"], ["3.14.3"]):
        with pytest.raises(ValueError, match="manual review"):
            maintenance.security_repairs({"dependencies": [_advisory(fixes=fixes)]})
    with pytest.raises(ValueError, match="invalid dependency"):
        maintenance.security_repairs({"dependencies": [_advisory(name="bad;command")]})


def test_repairs_preserve_other_pins_and_cover_indirect_requirements():
    document = "aiohttp==3.14.3\nplexapi==4.18.2\nurllib3>=2.7.0,<3\n"
    result = maintenance.repair_requirements(document, {
        "aiohttp": "3.14.5", "urllib3": "2.8.0", "multidict": "6.9.1"
    })
    assert "aiohttp==3.14.5" in result and "plexapi==4.18.2" in result
    assert "urllib3>=2.8.0,<3" in result and "multidict>=6.9.1,<7" in result
    assert maintenance.repair_requirements(result, {}) == result


def test_base_refresh_cannot_change_the_supported_python_or_accept_partial_digests():
    document = "FROM python:3.13-slim-bookworm@sha256:" + "a" * 64 + "\nCOPY . /app\n"
    updated = maintenance.repair_base_image(document, "sha256:" + "b" * 64)
    assert updated.endswith("\nCOPY . /app\n") and "b" * 64 in updated
    with pytest.raises(ValueError, match="full sha256"):
        maintenance.repair_base_image(document, "sha256:short")
    with pytest.raises(ValueError, match="supported Python"):
        maintenance.repair_base_image("FROM python:3.14", "sha256:" + "b" * 64)


def test_maintenance_updates_both_hash_locks_and_constrains_development(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    Path("requirements.in").write_text("aiohttp==3.14.3\n", encoding="utf-8")
    Path("Dockerfile").write_text(
        "FROM python:3.13-slim-bookworm@sha256:" + "a" * 64 + "\n", encoding="utf-8"
    )
    audit = tmp_path / "audit.json"
    audit.write_text(json.dumps({"dependencies": [_advisory()]}), encoding="utf-8")
    calls = []
    monkeypatch.setattr(maintenance.subprocess, "run", lambda args, **kw: calls.append((args, kw)))
    assert maintenance.main(["--audit", str(audit), "--base-image-digest", "sha256:" + "b" * 64]) == 0
    assert "aiohttp==3.14.4" in Path("requirements.in").read_text()
    assert len(calls) == 2 and all(call[1]["check"] for call in calls)
    assert "--upgrade-package" in calls[0][0]
    assert calls[0][0][calls[0][0].index("--python-version") + 1] == "3.11"
    assert calls[1][0][-4:] == ["-c", "requirements.txt", "-o", "requirements-dev.txt"]


def test_major_only_fix_produces_actionable_summary_without_partial_repairs(
    tmp_path, monkeypatch, capsys,
):
    monkeypatch.chdir(tmp_path)
    Path("requirements.in").write_text("pillow==12.3.0\n", encoding="utf-8")
    audit = tmp_path / "audit.json"
    audit.write_text(json.dumps({"dependencies": [
        _advisory(name="certifi", version="2026.7.22", fixes=["2026.10.19"]),
        _advisory(name="pillow", version="12.3.0", fixes=["13.0.0"]),
    ]}), encoding="utf-8")
    summary = tmp_path / "summary.md"
    summary.write_text("Existing summary\n", encoding="utf-8")
    calls = []
    monkeypatch.setattr(maintenance.subprocess, "run", lambda *args, **kw: calls.append(args))
    arguments = ["--audit", str(audit), "--base-image-digest", "sha256:" + "b" * 64]
    for extra in (["--github-summary", str(summary)], []):
        with pytest.raises(SystemExit) as error:
            maintenance.main([*arguments, *extra])
        assert error.value.code == 1
    message = summary.read_text()
    assert message.startswith("Existing summary\n")
    assert "pillow" in message and "13.0.0" in message and "No repairs were applied" in message
    assert "requires review" in capsys.readouterr().err
    assert not calls and Path("requirements.in").read_text() == "pillow==12.3.0\n"


def test_daily_repair_requires_complete_qualification_before_protected_merge():
    root = Path(__file__).resolve().parents[1]
    text = (root / ".github/workflows/dependency-maintenance.yml").read_text()
    assert "BASE_BRANCH: develop" in text and "matrix.branch" not in text and 'cron: "17 16 * * *"' in text
    assert text.index("dispatched-run.sh") < text.index("gh pr merge")
    assert "--match-head-commit" in text
    assert "workflow_run:" not in text
    assert "github.workflow_sha" in text
    assert "--admin" not in text and "gh pr review" not in text
    assert '2100 "${REPAIR_SHA}"' in text and '2100 "${merged_sha}"' in text
    assert "--force-with-lease" in text
    assert "refs/tags" not in text
    assert '--github-summary "${GITHUB_STEP_SUMMARY}"' in text
    assert 'name: maintenance-develop-audit' in text
    assert "if: always()" in text


def test_supported_python_floor_is_consistent_across_tools_and_qualification():
    root = Path(__file__).resolve().parents[1]
    project = (root / "pyproject.toml").read_text()
    assert 'target-version = "py311"' in project
    assert 'python_version = "3.11"' in project
    for workflow in ("docker-latest.yml", "nightly-branch-reliability.yml"):
        assert 'python-version: ["3.11", "3.13"]' in (
            root / ".github/workflows" / workflow
        ).read_text()


def test_only_mature_stable_same_minor_patches_are_selected(monkeypatch):
    from datetime import datetime, timezone
    from types import SimpleNamespace

    old = {"upload_time_iso_8601": "2026-11-01T00:00:00Z", "yanked": False}
    recent = {**old, "upload_time_iso_8601": "2026-11-28T00:00:00Z"}
    releases = {"1.2.0": [old], "1.2.1": [old], "1.2.2": [old, recent],
                "1.2.3": [{**old, "yanked": True}], "2.0.0": [old], "1.3.0": [old],
                "1.2.4rc1": [old], "1.2.5": []}
    monkeypatch.setattr(maintenance.requests, "get", lambda url, timeout: SimpleNamespace(
        raise_for_status=lambda: None, json=lambda: {"releases": releases}))
    now = datetime(2026, 11, 29, tzinfo=timezone.utc)
    assert maintenance.routine_patch("somepkg==1.2.0\n", now) == {"somepkg": "1.2.1"}
    assert maintenance.routine_patch("somepkg==1.2.1\n", now) == {}


@pytest.mark.parametrize("result", ["patch", "unrelated", "incompatible"])
def test_automatic_patch_rebuilds_both_locks_or_defers(tmp_path, monkeypatch, result):
    import subprocess

    monkeypatch.chdir(tmp_path)
    for path in ("requirements.in", "requirements.txt", "requirements-dev.txt"):
        Path(path).write_text("pillow==13.0.0\n")
    digest = "sha256:" + "a" * 64
    Path("Dockerfile").write_text(f"FROM python:3.13-slim-bookworm@{digest}\n")
    Path("audit.json").write_text('{"dependencies":[]}')
    monkeypatch.setattr(maintenance, "routine_patch", lambda *a: {"pillow":"13.0.1"})
    calls = []
    def compile_lock(args, **kwargs):
        calls.append(args)
        if result == "incompatible":
            raise subprocess.CalledProcessError(1, args, stderr="No solution found")
        Path(args[-1]).write_text("pillow==13.0.1\n" + ("extra==2.0.0\n" if result == "unrelated" else ""))
    monkeypatch.setattr(maintenance.subprocess, "run", compile_lock)
    assert maintenance.main(["--routine-patches", "--audit", "audit.json", "--base-image-digest", digest,
                             "--github-summary", "summary.md"]) == 0
    expected = "13.0.1" if result == "patch" else "13.0.0"
    for path in ("requirements.in", "requirements.txt", "requirements-dev.txt"):
        assert Path(path).read_text() == f"pillow=={expected}\n"
    if result == "patch":
        assert len(calls) == 2 and "-c" in calls[1]
    else:
        assert "compatibility PR" in Path("summary.md").read_text()


def test_dependency_automation_only_targets_develop():
    import yaml
    root = Path(__file__).resolve().parents[1]
    config = yaml.safe_load((root / ".github/dependabot.yml").read_text())
    assert all(update.get("target-branch") == "develop" for update in config["updates"])
    assert all(update["open-pull-requests-limit"] == 0 for update in config["updates"])
    workflow = yaml.safe_load((root / ".github/workflows/dependency-maintenance.yml").read_text())
    steps = workflow["jobs"]["repair"]["steps"]
    assert steps[0]["with"]["ref"] == "develop"
    assert {step["env"]["BASE_BRANCH"] for step in steps if "BASE_BRANCH" in step.get("env", {})} == {"develop"}


@pytest.mark.parametrize(("case", "accepted"), [
    ("policy", True), ("action", False), ("fork", False), ("stale", False),
    ("missing-soak", False), ("failed-build", False), ("qualified", True),
])
def test_production_promotion_checks_the_exact_tested_commit(case, accepted):
    import os
    import subprocess

    import yaml

    workflow = yaml.safe_load(Path(".github/workflows/docker-latest.yml").read_text())
    step = next(step for step in workflow["jobs"]["test"]["steps"]
                if step["name"].startswith("Require tested major"))
    repo = "ray-cys/metafusion"
    sha = "a" * 40
    pr = {
        "head": {"repo": {"full_name": "fork" if case == "fork" else repo},
                 "ref": "develop", "sha": "old" if case == "stale" else sha},
        "base": {"ref": "main"}, "author_association": "OWNER",
        "body": "" if case in ("action", "missing-soak") else f"Major release soak-tested: {sha}\r\n",
    }
    run = {"head_repository": {"full_name": repo}, "head_sha": sha, "head_branch": "develop",
           "event": "push", "conclusion": "success"}
    simulate = """
    git() {
        if [[ "$2" == "--quiet" ]]; then [[ "$CASE" == policy || "$CASE" == action ]]; return; fi
        if [[ "$CASE" == action ]]; then echo '+        uses: actions/checkout@new'; fi
    }
    gh() {
        if [[ "$2" == */pulls/* ]]; then printf '%s' "$PR_DATA"; else printf '%s' "$RUN_DATA"; fi
    }
    """
    result = subprocess.run(["bash", "-c", simulate + step["run"]], capture_output=True, env={
        **os.environ, "PR_NUMBER": "1", "HEAD_SHA": sha, "GITHUB_REPOSITORY": repo,
        "CASE": case, "PR_DATA": json.dumps(pr),
        "RUN_DATA": json.dumps({"workflow_runs": [] if case == "failed-build" else [run]}),
    })
    assert (result.returncode == 0) == accepted, result.stderr
