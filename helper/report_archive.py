"""On-demand report snapshots and daily retention for core reports."""

from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from helper.report_retention import RECORDED_REPORTS as RECORDED_REPORTS
from helper.report_retention import trim_reports
from helper.reporting import write_diagnostic_report
from helper.state_db import load_application_record, save_application_record


def record_report(kind, text, data, *, path=None):
    save_application_record(
        "report_snapshot:" + kind,
        {
            "observed_at": datetime.now(timezone.utc).isoformat(),
            "text": text,
            "data": data,
        },
        path=path,
    )


def record_run_selection(libraries, *, mode, commit, success, expected_libraries, extension_libraries=(), path=None):
    """Keep one aggregate of the last run that reached the library planner."""
    if not libraries and not expected_libraries and not extension_libraries:
        return
    totals = {key: sum(counts[key] for counts in libraries.values()) for key in ("available", "eligible", "selected")}
    unplanned = sorted(set(expected_libraries) - set(libraries))
    lines = [
        "MetaFusion run selection",
        f"Mode {mode} | Commit {commit} | Result {'completed' if success else 'incomplete'}",
        f"Total selected {totals['selected']} of {totals['eligible']} eligible across recorded plans",
        "Counts describe decisions made before processing. A title can have multiple triggers and operations.",
    ]
    aggregate = {}
    for label, key in (("Triggers", "causes"), ("Operations", "operations")):
        counts = Counter()
        for library in libraries.values():
            counts.update(library[key])
        aggregate[key] = dict(counts)
        values = ", ".join(f"{reason}={count}" for reason, count in sorted(counts.items()))
        lines.append(f"All libraries {label.lower()} | {values or 'none'}")
    for name, counts in sorted(libraries.items()):
        lines.extend((
            "",
            f"{name} | {counts['scan']} | Selected {counts['selected']} of {counts['eligible']} eligible "
            f"({counts['available']} in library)",
        ))
        for label, key in (("Triggers", "causes"), ("Operations", "operations")):
            values = ", ".join(f"{reason}={count}" for reason, count in sorted(counts[key].items()))
            lines.append(f"  {label} | {values or 'none'}")
    if unplanned:
        lines.append("Libraries without a recorded plan | " + ", ".join(unplanned))
    if extension_libraries:
        lines.append("Libraries routed to the Formula 1 extension | " + ", ".join(extension_libraries))
    record_report("run-selection", "\n".join(lines), {
        "mode": mode, "commit": commit, "success": success, "libraries": libraries,
        "libraries_without_plan": unplanned, "extension_libraries": list(extension_libraries),
        "totals": {**totals, **aggregate},
    }, path=path)


def export_recorded_report(kind, base_dir, *, path=None):
    snapshot = load_application_record("report_snapshot:" + kind, path=path)
    if snapshot is None:
        return None
    now = datetime.now(timezone.utc)
    destination = Path(base_dir) / "reports" / f"{kind}-{now:%Y%m%d-%H%M%S%f}.txt"
    return write_diagnostic_report(
        destination,
        f"Evidence recorded: {snapshot['observed_at']}\n{snapshot['text']}",
        report_type=kind.replace("-", "_"),
        data={**snapshot["data"], "observed_at": snapshot["observed_at"]},
        generated_at=now,
    )


def sweep_reports(base_dir, keep, *, path=None, now=None):
    today = (now or datetime.now(timezone.utc)).date().isoformat()
    if load_application_record("report_sweep", path=path) == {"day": today}:
        return 0
    folder = Path(base_dir) / "reports"
    receipts = load_application_record("findings_audit_receipts", path=path) or {}
    removed = trim_reports(folder, keep, receipts)
    if receipts:
        save_application_record(
            "findings_audit_receipts",
            {k: True for k in receipts if (folder / k).is_file()},
            path=path,
        )
    save_application_record("report_sweep", {"day": today}, path=path)
    return removed
