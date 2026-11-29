#!/usr/bin/env python3
"""Prepare bounded security repairs; CI and protected PR merging qualify them."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
from packaging.version import InvalidVersion, Version

PACKAGE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
BASE_IMAGE = re.compile(r"(?m)^FROM python:3\.13-slim-bookworm@sha256:[0-9a-f]{64}$")


def security_repairs(report):
    """Require a stable same-major fix for every advisory before preparing repairs."""
    dependencies = report["dependencies"]
    repairs = {}
    for dependency in dependencies:
        vulnerabilities = dependency.get("vulns", [])
        if not vulnerabilities:
            continue
        name = str(dependency["name"]).lower().replace("_", "-")
        if not PACKAGE.fullmatch(name):
            raise ValueError("audit contains an invalid dependency name")
        current = Version(dependency["version"])
        fixes = []
        for vulnerability in vulnerabilities:
            candidates = []
            for raw in vulnerability.get("fix_versions", []):
                try:
                    version = Version(raw)
                except InvalidVersion:
                    continue
                if (
                    version.major == current.major and version > current
                    and not version.is_prerelease and not version.is_devrelease
                ):
                    candidates.append(version)
            if not candidates:
                published = ", ".join(map(str, vulnerability.get("fix_versions", []))) or "none"
                raise ValueError(
                    f"{name}: no stable same-major fix; manual review required "
                    f"(installed {current}; published fixes: {published})"
                )
            fixes.append(min(candidates))
        repairs[name] = str(max(fixes))
    return repairs


def routine_patch(document, now):
    """Choose one direct runtime patch per qualification, with a seven-day release cooldown."""
    cutoff = now - timedelta(days=7)
    pins = re.findall(r"(?m)^([A-Za-z0-9_.-]+)==(\d+\.\d+\.\d+)$", document)
    # Rotate the starting point so an incompatible patch cannot starve another package.
    start = now.toordinal() % max(1, len(pins))
    for name, installed in pins[start:] + pins[:start]:
        current = Version(installed)
        response = requests.get(f"https://pypi.org/pypi/{name}/json", timeout=20)
        response.raise_for_status()
        candidates = []
        for raw, files in response.json()["releases"].items():
            if not re.fullmatch(r"\d+\.\d+\.\d+", raw):
                continue
            version = Version(raw)
            if version.release[:2] != current.release[:2] or version <= current:
                continue
            if files and not any(file["yanked"] for file in files) and all(
                datetime.fromisoformat(file["upload_time_iso_8601"].replace("Z", "+00:00")) <= cutoff
                for file in files
            ):
                candidates.append(version)
        if candidates:
            return {name: str(max(candidates))}
    return {}


def other_locked_packages(document, patch):
    # Preserve environment markers as well as versions for universal lockfiles.
    return {
        line.rstrip(" \\") for line in document.splitlines()
        if re.match(r"^[A-Za-z0-9_.-]+==", line) and line.split("==", 1)[0] not in patch
    }


def repair_requirements(document, repairs):
    for name, version in sorted(repairs.items()):
        pin = re.compile(rf"(?im)^{re.escape(name)}==[^\s;]+[ \t]*$")
        floor = re.compile(rf"(?im)^{re.escape(name)}>=[^\n]+$")
        if pin.search(document):
            document = pin.sub(f"{name}=={version}", document)
        elif floor.search(document):
            document = floor.sub(f"{name}>={version},<{Version(version).major + 1}", document)
        else:
            document = document.rstrip() + f"\n{name}>={version},<{Version(version).major + 1}\n"
    return document


def repair_base_image(document, digest):
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        raise ValueError("base image requires a full sha256 digest")
    if len(BASE_IMAGE.findall(document)) != 1:
        raise ValueError("Dockerfile must retain the supported Python 3.13 Bookworm base")
    return BASE_IMAGE.sub(f"FROM python:3.13-slim-bookworm@{digest}", document)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--audit", type=Path, required=True)
    parser.add_argument("--base-image-digest", required=True)
    parser.add_argument("--github-summary", type=Path)
    parser.add_argument("--routine-patches", action="store_true")
    args = parser.parse_args(argv)
    try:
        repairs = security_repairs(json.loads(args.audit.read_text(encoding="utf-8")))
    except ValueError as error:
        if args.github_summary:
            with args.github_summary.open("a", encoding="utf-8") as summary:
                summary.write(
                    "## Dependency maintenance requires review\n\n"
                    f"{error}\n\n"
                    "No repairs were applied. Review upstream compatibility and Python "
                    "support before upgrading; security checks have not been bypassed. "
                    "The full audit is retained in the workflow artifacts.\n"
                )
        parser.exit(1, f"Dependency maintenance requires review: {error}\n")
    requirements = Path("requirements.in")
    dockerfile = Path("Dockerfile")
    original = requirements.read_text(encoding="utf-8")
    base = dockerfile.read_text(encoding="utf-8")
    updated_dockerfile = repair_base_image(base, args.base_image_digest)
    patch = {}
    if args.routine_patches and not repairs and updated_dockerfile == base:
        patch = routine_patch(original, datetime.now(timezone.utc))
    locks = {p: p.read_text(encoding="utf-8") for p in map(Path, ("requirements.txt", "requirements-dev.txt"))} if patch else {}
    upgrades_needed = repairs or patch
    updated_requirements = repair_requirements(original, upgrades_needed)
    if not upgrades_needed:
        if updated_dockerfile != base:
            dockerfile.write_text(updated_dockerfile, encoding="utf-8")
        return 0
    requirements.write_text(updated_requirements, encoding="utf-8")
    dockerfile.write_text(updated_dockerfile, encoding="utf-8")
    common = [
        sys.executable, "-m", "uv", "pip", "compile", "--universal",
        "--python-version", "3.11", "--generate-hashes", "--quiet",
    ]
    upgrades = [argument for name in sorted(upgrades_needed) for argument in ("--upgrade-package", name)]
    message = ""
    try:
        for arguments in ([*upgrades, "requirements.in", "-o", "requirements.txt"],
                          ["requirements-dev.in", "-c", "requirements.txt", "-o", "requirements-dev.txt"]):
            subprocess.run([*common, *arguments], check=True, stderr=subprocess.PIPE, text=True)
    except subprocess.CalledProcessError as error:
        if not patch or "No solution found" not in (error.stderr or ""):
            print(error.stderr or error, file=sys.stderr)
            raise
        message = f"Routine patch {patch} needs a compatibility PR: no compatible lock set."
    if any(other_locked_packages(before, patch) != other_locked_packages(path.read_text(), patch)
           for path, before in locks.items()):
        message = f"Routine patch {patch} changes other locked packages. Review as a compatibility PR."
    if message:
        requirements.write_text(original, encoding="utf-8")
        for path, before in locks.items():
            path.write_text(before, encoding="utf-8")
        print(message)
        if args.github_summary:
            with args.github_summary.open("a", encoding="utf-8") as summary:
                summary.write(message + "\n")
        return 0
    print(json.dumps({"security_repairs": repairs, "routine_patch": patch, "base_image_digest": args.base_image_digest}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
