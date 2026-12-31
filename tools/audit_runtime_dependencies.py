"""Audit locked runtime dependencies and report the reviewed Pillow advisory."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from datetime import date, datetime, timezone
from pathlib import Path

PILLOW_ADVISORY_IDS = {"CVE-2026-137940", "GHSA-rr9w-vmjp-9cg9"}
PILLOW_REVIEW_EXPIRES = date(2027, 2, 1)
PILLOW_REVIEW = (
    "Pillow 13.0.0: CVE-2026-137940 is open with no fix listed by pip-audit. "
    "MetaFusion does not call the affected ImageMath operations. "
    f"This review expires {PILLOW_REVIEW_EXPIRES.isoformat()} UTC or ends sooner "
    "if the scanner lists a fix. The raw audit retains the finding."
)


def apply_review(report, today):
    """Keep all findings except the exact, time-limited reviewed advisory."""
    dependencies = report.get("dependencies") if isinstance(report, dict) else None
    if not isinstance(dependencies, list) or not dependencies:
        raise ValueError("pip-audit returned no dependency results")
    reviewed = False
    remaining = []
    for dependency in dependencies:
        if not isinstance(dependency, dict) or "skip_reason" in dependency:
            raise ValueError("pip-audit skipped a runtime dependency or returned an invalid entry")
        name = dependency.get("name")
        version = dependency.get("version")
        vulnerabilities = dependency.get("vulns")
        if not isinstance(name, str) or not isinstance(version, str) or not isinstance(vulnerabilities, list):
            raise TypeError("pip-audit returned an invalid dependency result")
        unreviewed = []
        for finding in vulnerabilities:
            if not (
                isinstance(finding, dict) and isinstance(finding.get("id"), str)
                and isinstance(finding.get("fix_versions"), list)
            ):
                raise TypeError("pip-audit returned an invalid advisory")
            if (
                name.lower() == "pillow" and version == "13.0.0"
                and finding["id"] in PILLOW_ADVISORY_IDS and not finding["fix_versions"]
                and today < PILLOW_REVIEW_EXPIRES
            ):
                reviewed = True
            else:
                unreviewed.append(finding)
        remaining.append({**dependency, "vulns": unreviewed})
    return {**report, "dependencies": remaining}, reviewed


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--repair-output", type=Path)
    parser.add_argument("--github-summary", type=Path)
    args = parser.parse_args(argv)
    result = subprocess.run(
        [sys.executable, "-m", "pip_audit", "-r", "requirements.txt", "--require-hashes",
         "--disable-pip", "--no-deps", "--strict", "--format", "json"],
        check=False, stdout=subprocess.PIPE, text=True,
    )
    args.output.write_text(result.stdout, encoding="utf-8")
    try:
        report = json.loads(result.stdout)
        filtered, reviewed = apply_review(report, datetime.now(timezone.utc).date())
        has_findings = any(row["vulns"] for row in report["dependencies"])
        if result.returncode != int(has_findings):
            raise ValueError(f"pip-audit exited unexpectedly ({result.returncode})")
    except (ValueError, TypeError) as error:
        parser.exit(1, f"Runtime dependency audit failed: {error}\n")

    if reviewed:
        print(PILLOW_REVIEW)
        if args.github_summary:
            with args.github_summary.open("a", encoding="utf-8") as summary:
                summary.write(f"\n### Reviewed runtime advisory\n\n{PILLOW_REVIEW}\n")
    if args.repair_output:
        args.repair_output.write_text(json.dumps(filtered) + "\n", encoding="utf-8")
        return 0

    failures = [
        f"{row['name']} {row['version']}: {finding['id']}"
        for row in filtered["dependencies"] for finding in row["vulns"]
    ]
    if failures:
        parser.exit(1, "Runtime dependency advisories require action:\n" + "\n".join(failures) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
