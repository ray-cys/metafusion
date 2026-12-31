import json
from datetime import date, datetime, timezone
from types import SimpleNamespace

import pytest

from tools import audit_runtime_dependencies as audit


def _report(*, name="pillow", version="13.0.0", advisory="CVE-2026-137940", fixes=()):
    return {"dependencies": [
        {"name": name, "version": version, "vulns": [
            {"id": advisory, "fix_versions": list(fixes)},
        ]},
    ], "fixes": []}


@pytest.mark.parametrize(("day", "changes", "reviewed"), [
    (date(2027, 1, 31), {}, True),
    (date(2027, 1, 31), {"advisory": "GHSA-rr9w-vmjp-9cg9"}, True),
    (date(2027, 1, 31), {"version": "13.0.1"}, False),
    (date(2027, 1, 31), {"name": "different-package"}, False),
    (date(2027, 1, 31), {"advisory": "CVE-2026-00000"}, False),
    (date(2027, 1, 31), {"fixes": ("13.1.0",)}, False),
    (date(2027, 2, 1), {}, False),
])
def test_review_has_exact_scope_and_expires(day, changes, reviewed):
    report = _report(**changes)
    filtered, accepted = audit.apply_review(report, day)
    assert accepted is reviewed
    assert bool(filtered["dependencies"][0]["vulns"]) is not reviewed
    assert report["dependencies"][0]["vulns"]


@pytest.mark.parametrize(("returncode", "mode", "extra_finding", "expected"), [
    (1, "check", False, 0),
    (1, "check", True, 1),
    (1, "repair", True, 0),
    (2, "repair", False, 1),
])
def test_audit_preserves_raw_evidence_and_passes_new_findings_to_repair(
    tmp_path, monkeypatch, capsys, returncode, mode, extra_finding, expected,
):
    report = _report()
    if extra_finding:
        report["dependencies"][0]["vulns"].append({"id": "OTHER", "fix_versions": ["13.1.0"]})
    monkeypatch.setattr(audit, "datetime", SimpleNamespace(
        now=lambda _tz: datetime(2026, 12, 31, tzinfo=timezone.utc),
    ))
    def scan(command, **_kwargs):
        assert "--strict" in command and "--require-hashes" in command
        return SimpleNamespace(returncode=returncode, stdout=json.dumps(report))
    monkeypatch.setattr(audit.subprocess, "run", scan)
    raw, repairs, summary = (tmp_path / name for name in ("raw.json", "repairs.json", "summary.md"))
    argv = ["--output", str(raw), "--github-summary", str(summary)]
    if mode == "repair":
        argv.extend(["--repair-output", str(repairs)])
    if expected:
        with pytest.raises(SystemExit) as error:
            audit.main(argv)
        assert error.value.code == expected
    else:
        assert audit.main(argv) == expected

    assert json.loads(raw.read_text()) == report
    if returncode != 1:
        assert "exited unexpectedly" in capsys.readouterr().err
        assert not repairs.exists()
    else:
        assert "CVE-2026-137940" in summary.read_text()
        if mode == "repair":
            assert json.loads(repairs.read_text())["dependencies"][0]["vulns"] == [
                {"id": "OTHER", "fix_versions": ["13.1.0"]},
            ]


@pytest.mark.parametrize("report", [{}, {"dependencies": []}, {"dependencies": [
    {"name": "anything", "skip_reason": "incomplete scan"},
]}])
def test_audit_rejects_missing_or_skipped_results(report):
    with pytest.raises(ValueError, match="pip-audit"):
        audit.apply_review(report, date(2026, 12, 31))
