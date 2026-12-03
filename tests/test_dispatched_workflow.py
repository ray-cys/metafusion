import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / ".github/scripts/dispatched-run.sh"


@pytest.mark.parametrize(
    ("scenario", "returncode", "message", "polls"),
    [
        ("healthy", 0, "completed with success", 2),
        ("transient", 0, "completed with success", 3),
        ("failed", 1, "completed with failure", 1),
        ("wrong_sha", 2, "run identity did not match", 1),
        ("unavailable", 2, "repeated temporary errors", 8),
        ("bad_dispatch", 2, "did not return a valid run ID", 0),
    ],
)
def test_dispatch_uses_exact_run_and_reports_distinct_results(tmp_path, scenario, returncode, message, polls):
    gh = tmp_path / "gh"
    gh.write_text(
        """#!/usr/bin/env bash
set -euo pipefail
printf '%s\n' "$*" >>"$COMMANDS"
if [[ "$*" == *' -X POST '* ]]; then
    [[ "$SCENARIO" != bad_dispatch ]] && echo 123
    exit 0
fi
[[ "$*" == *'/actions/runs/123 '* ]]
count=$(grep -c '/actions/runs/123 ' "$COMMANDS")
if [[ "$SCENARIO" == unavailable || ( "$SCENARIO" == transient && "$count" -le 2 ) ]]; then
    echo "gh: API error (HTTP 404)" >&2
    exit 1
fi
sha=expected status=completed conclusion=success
[[ "$SCENARIO" != wrong_sha ]] || sha=unexpected
[[ "$SCENARIO" != failed ]] || conclusion=failure
if [[ "$SCENARIO" == healthy && "$count" == 1 ]]; then
    status=in_progress
    conclusion=-
fi
printf '123\tdevelop\t%s\tworkflow_dispatch\t%s\t%s\n' "$sha" "$status" "$conclusion"
"""
    )
    for name, command in (("timeout", 'shift; exec "$@"'), ("sleep", "exit 0")):
        executable = tmp_path / name
        executable.write_text(f"#!/bin/sh\n{command}\n")
        executable.chmod(0o755)
    gh.chmod(0o755)
    summary = tmp_path / "summary"
    commands = tmp_path / "commands"
    result = subprocess.run(
        ["bash", str(SCRIPT), "nightly-branch-reliability.yml", "develop", "120", "expected"],
        env={
            **os.environ,
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "GITHUB_REPOSITORY": "example/project",
            "GITHUB_STEP_SUMMARY": str(summary),
            "COMMANDS": str(commands),
            "SCENARIO": scenario,
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    assert result.returncode == returncode, result.stderr
    assert message in summary.read_text()
    assert result.stdout == ("123\n" if returncode == 0 else "")
    calls = commands.read_text()
    assert calls.count("-X POST") == 1
    assert calls.count("/actions/runs/123 ") == polls
