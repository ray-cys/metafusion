"""Durable performance history and schedule-capacity guidance."""

from __future__ import annotations

import math
import statistics
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from itertools import pairwise
from pathlib import Path

from helper.config import BASE_CONFIG_DIR
from helper.reporting import retain_diagnostic_reports, write_diagnostic_report
from helper.state_db import JOB_HISTORY_LIMIT, recent_job_runs


def _duration(record):
    metrics = record.get("metrics") or {}
    if metrics.get("elapsed_seconds") is not None:
        return max(0.0, float(metrics["elapsed_seconds"]))
    try:
        started = datetime.fromisoformat(str(record["started_at"]).replace("Z", "+00:00"))
        finished = datetime.fromisoformat(str(record["finished_at"]).replace("Z", "+00:00"))
        return max(0.0, (finished - started).total_seconds())
    except (KeyError, TypeError, ValueError):
        return 0.0


def _percentile(values, percentile):
    ordered = sorted(float(value) for value in values)
    if not ordered:
        return 0.0
    index = max(0, min(len(ordered) - 1, math.ceil(len(ordered) * percentile) - 1))
    return ordered[index]


def _schedule_spacing(run_times):
    minutes = []
    for value in run_times or []:
        try:
            hour, minute = (int(part) for part in str(value).split(":"))
        except (TypeError, ValueError):
            continue
        minutes.append(hour * 60 + minute)
    minutes = sorted(set(minutes))
    if not minutes:
        return None
    if len(minutes) == 1:
        return 24 * 60
    gaps = [right - left for left, right in pairwise(minutes)]
    gaps.append(24 * 60 - minutes[-1] + minutes[0])
    return min(gaps)


def _daily_trends(runs, now):
    grouped = defaultdict(list)
    oldest_day = now.date() - timedelta(days=13)
    for record in runs:
        try:
            finished = datetime.fromisoformat(record["finished_at"])
            day = finished.astimezone(now.tzinfo).date()
        except (KeyError, TypeError, ValueError):
            continue
        if oldest_day <= day <= now.date():
            grouped[day].append(record)
    trends = []
    for day, records in sorted(grouped.items()):
        metrics = [record.get("metrics") or {} for record in records]
        durations = [_duration(record) for record in records if _duration(record) > 0]
        traffic = [m["counters"].get("tmdb_requests", 0)
                   for m in metrics if isinstance(m.get("counters"), dict)]
        artwork = [m["artwork_writes"] for m in metrics if m.get("artwork_writes") is not None]
        lag = [minutes for m in metrics
               if (minutes := (m.get("plex_readback") or {}).get("oldest_pending_minutes")) is not None]
        trends.append({
            "date": day.isoformat(), "runs": len(records),
            "successful": sum(record.get("status") == "success" for record in records),
            "median_seconds": round(statistics.median(durations), 3) if durations else None,
            "p95_seconds": round(_percentile(durations, 0.95), 3) if durations else None,
            "tmdb_requests": sum(traffic) if traffic else None,
            "artwork_writes": sum(artwork) if artwork else None,
            "max_readback_age_minutes": max(lag, default=None),
            "samples": {"tmdb_requests": len(traffic), "artwork_writes": len(artwork), "readback": len(lag)},
        })
    return trends


def _comparison_scope(row):
    data = row.get("metrics") or {}
    return (
        data.get("output_mode") or row.get("mode"),
        bool(data.get("dry_run")), bool(data.get("targeted")),
        sorted(data.get("successful_full_scan_libraries") or ()),
        sorted(row.get("library_results") or ()),
    )


def _scheduled_slot_comparisons(runs, now):
    latest = {}
    baselines = {}
    for record in reversed(runs):
        metrics = record.get("metrics") or {}
        trigger = metrics.get("run_trigger") or {}
        commit = (metrics.get("build") or {}).get("commit")
        slot = trigger.get("slot")
        if (record.get("status") != "success" or trigger.get("kind") != "scheduled"
                or not slot or not commit or commit == "unknown"):
            continue
        try:
            started = datetime.fromisoformat(record["started_at"])
        except (KeyError, TypeError, ValueError):
            continue
        day = started.astimezone(now.tzinfo).date()
        if slot not in latest:
            latest[slot] = (record, day, commit)
        else:
            current, current_day, current_commit = latest[slot]
            if (slot not in baselines and day < current_day and commit == current_commit
                    and _comparison_scope(record) == _comparison_scope(current)):
                baselines[slot] = record

    def sample(run, commit):
        counters = run["metrics"].get("counters")
        requests = counters.get("tmdb_requests", 0) if counters is not None else None
        byte_keys = ("tmdb_response_json_bytes", "tmdb_response_artwork_bytes")
        measured_bytes = (
            sum(counters.get(key, 0) for key in byte_keys)
            if counters is not None and (requests == 0 or any(key in counters for key in byte_keys)) else None
        )
        return {
            "started_at": run["started_at"],
            "commit": commit,
            "runtime_seconds": round(_duration(run), 3),
            "tmdb_requests": requests,
            "tmdb_response_bytes": measured_bytes,
        }

    result = []
    for slot, (record, _day, commit) in sorted(latest.items()):
        current = sample(record, commit)
        previous = sample(baselines[slot], commit) if slot in baselines else None
        result.append({
            "slot": slot, "latest": current, "previous": previous,
            "delta": {key: round(current[key] - previous[key], 3)
                      for key in ("runtime_seconds", "tmdb_requests", "tmdb_response_bytes")
                      if previous is not None and current[key] is not None and previous[key] is not None},
        })
    return result


def _run_comparison(runs):
    if not runs:
        return None
    latest = runs[-1]
    previous = next((
        row for row in reversed(runs[:-1])
        if row.get("status") == "success" and _comparison_scope(row) == _comparison_scope(latest)
    ), None)
    comparison = {}
    for label, record in (("latest", latest), ("previous", previous)):
        if record is None:
            comparison[label] = None
            continue
        data = record.get("metrics") or {}
        counters = data.get("counters") or {}
        library_counts = record.get("library_results") or {}
        changes = {
            "runtime_seconds": _duration(record),
            "tmdb_requests": counters.get("tmdb_requests", 0) if "counters" in data else None,
            "artwork_writes": data.get("artwork_writes"),
            "metadata_updates": data.get("metadata_updates"),
            "kometa_yaml_writes": data.get("kometa_yaml_writes"),
            "plex_metadata_batches": data.get("plex_metadata_batches"),
        }
        comparison[label] = {
            "started_at": record.get("started_at"), "status": record.get("status"),
            "trigger": data.get("run_trigger") or {"kind": "unknown"},
            "measures": changes,
            "tmdb_request_causes": {key.removeprefix("tmdb_http_"): value for key, value in counters.items()
                                   if key.startswith("tmdb_http_")},
            "tmdb_change_recheck": data.get("tmdb_change_recheck") or {},
            "findings": data.get("finding_changes"),
            "libraries": library_counts,
        }
    if comparison["previous"] is not None:
        current = comparison["latest"]["measures"]
        baseline = comparison["previous"]["measures"]
        comparison["delta"] = {
            name: round(value - baseline[name], 3)
            for name, value in current.items() if value is not None and baseline[name] is not None
        }
    return comparison


def _comparison_lines(comparison):
    if comparison is None:
        return []
    lines = ["", "Latest run compared with the last successful run of the same scope"]
    for key in ("latest", "previous"):
        row = comparison[key]
        if row is None:
            lines.append("Previous: No comparable successful run is retained")
            continue
        trigger = row["trigger"]
        lines.append(f"{key.title()}: {row['started_at']} | {row['status']} | Trigger: {trigger['kind'].replace('_', ' ')}")
        if slot := trigger.get("slot"):
            lines.append(f"  Scheduled slot: {slot}")
        for name, value in row["measures"].items():
            lines.append(f"  {name.replace('_', ' ').capitalize()}: {value if value is not None else 'Unavailable'}")
        for cause, count in sorted(row["tmdb_request_causes"].items()):
            lines.append(f"    {cause.replace('_', ' ').capitalize()}: {count}")
        if recheck := row["tmdb_change_recheck"]:
            lines.append(f"  TMDb detail probes: {recheck.get('detail_probes', 0)} | Closed pages reused: {recheck.get('closed_pages_reused', 0)}")
            for outcome, count in sorted(recheck.get("probe_outcomes", {}).items()):
                lines.append(f"    {outcome.replace('_', ' ').capitalize()}: {count}")
        if findings := row["findings"]:
            lines.append("  Findings")
            lines.extend(f"    {name.replace('_', ' ').capitalize()}: {count}" for name, count in findings.items())
    if delta := comparison.get("delta"):
        lines.append("Change from previous")
        lines.extend(f"  {name.replace('_', ' ').capitalize()}: {change:+g}" for name, change in delta.items())
    return lines


def analyze_run_history(config, *, limit=JOB_HISTORY_LIMIT, now=None):
    runs = recent_job_runs(limit=limit)
    durations = [_duration(record) for record in runs if _duration(record) > 0]
    successful = [record for record in runs if record.get("status") == "success"]
    failed = [record for record in runs if record.get("status") != "success"]
    throughput = [
        float((record.get("metrics") or {}).get("items_per_minute") or 0.0)
        for record in successful
    ]
    throughput = [value for value in throughput if value > 0]
    median_seconds = statistics.median(durations) if durations else 0.0
    p95_seconds = _percentile(durations, 0.95)
    median_throughput = statistics.median(throughput) if throughput else 0.0
    spacing_minutes = _schedule_spacing(
        config.get("settings", {}).get("run_times", [])
    )
    advice = []
    if not runs:
        advice.append("No durable jobs are available yet; run MetaFusion before assessing capacity.")
    if failed:
        advice.append(
            f"{len(failed)} of {len(runs)} retained jobs failed; review the unresolved-work and retry reports."
        )
    if spacing_minutes and p95_seconds >= spacing_minutes * 60 * 0.8:
        advice.append(
            "The 95th-percentile run duration uses at least 80% of the shortest schedule interval; increase spacing."
        )
    elif spacing_minutes and p95_seconds:
        advice.append(
            "Retained run duration fits within the shortest configured schedule interval."
        )
    if len(throughput) >= 3 and throughput[-1] < median_throughput * 0.7:
        advice.append(
            "The latest successful throughput is more than 30% below the retained median; inspect provider waits and slow items."
        )
    if runs and not advice:
        advice.append("No schedule-capacity or retained-run regression warning was detected.")
    current = now or datetime.now().astimezone()
    return {
        "summary": {
            "retained_runs": len(runs),
            "successful_runs": len(successful),
            "failed_runs": len(failed),
            "median_seconds": round(median_seconds, 3),
            "p95_seconds": round(p95_seconds, 3),
            "median_items_per_minute": round(median_throughput, 3),
            "shortest_schedule_interval_minutes": spacing_minutes,
        },
        "advice": advice,
        "runs": runs,
        "comparison": _run_comparison(runs),
        "daily_trends": _daily_trends(runs, current),
        "scheduled_slot_comparisons": _scheduled_slot_comparisons(runs, current),
    }


def write_run_history_report(
    config,
    *,
    advice_only=False,
    base_dir=None,
    retention=10,
):
    generated = datetime.now(timezone.utc)
    analysis = analyze_run_history(config)
    summary = analysis["summary"]
    report_dir = Path(base_dir or BASE_CONFIG_DIR) / "reports"
    stem = "schedule-advice" if advice_only else "run-history"
    report_path = report_dir / f"{stem}-{generated.strftime('%Y%m%d-%H%M%S%f')}.txt"
    lines = [
        "MetaFusion schedule advice" if advice_only else "MetaFusion durable run history",
        f"Generated: {generated.isoformat()}",
        "Source: SQLite job history only; providers and Plex were not contacted.",
        "",
        "Summary",
        f"- retained runs: {summary['retained_runs']}",
        f"- successful: {summary['successful_runs']}",
        f"- failed: {summary['failed_runs']}",
        f"- median duration: {summary['median_seconds']:.1f}s",
        f"- 95th-percentile duration: {summary['p95_seconds']:.1f}s",
        f"- median throughput: {summary['median_items_per_minute']:.1f} items/min",
        "- shortest schedule interval: "
        + (
            f"{summary['shortest_schedule_interval_minutes']} minutes"
            if summary["shortest_schedule_interval_minutes"] is not None
            else "not available"
        ),
        "",
        "Advice",
    ]
    lines.extend(f"- {value}" for value in analysis["advice"])
    if not advice_only:
        lines.extend(_comparison_lines(analysis.get("comparison")))
        lines.extend(("", "Scheduled slots | Previous successful run on the same build and scope"))
        if not analysis["scheduled_slot_comparisons"]:
            lines.append("No scheduled runs with a recorded build are retained.")
        for comparison in analysis["scheduled_slot_comparisons"]:
            latest = comparison["latest"]
            label = f"- {comparison['slot']} | Build: {latest['commit'][:12]}"
            if previous := comparison["previous"]:
                lines.append(f"{label} | Latest: {latest['started_at']} | Previous: {previous['started_at']}")
                for key, name in (("runtime_seconds", "Seconds"), ("tmdb_requests", "TMDb requests"),
                                  ("tmdb_response_bytes", "TMDb response bytes")):
                    if key in comparison["delta"]:
                        lines.append(f"  {name}: {previous[key]} → {latest[key]} ({comparison['delta'][key]:+g})")
            else:
                lines.append(f"{label} | No comparable earlier day is retained")
        lines.extend((
            "", "Daily trends | Last 14 calendar days in container time",
            "Totals use available samples. Fields added by newer builds can have partial daily coverage.",
        ))
        for day in analysis["daily_trends"]:
            fields = [
                ("Median seconds", day["median_seconds"]), ("P95 seconds", day["p95_seconds"]),
                ("TMDb requests", day["tmdb_requests"]), ("Artwork writes", day["artwork_writes"]),
                ("Oldest readback minutes", day["max_readback_age_minutes"]),
            ]
            totals = " | ".join(f"{label}: {value if value is not None else 'Unavailable'}" for label, value in fields)
            lines.append(f"- {day['date']} | Successful: {day['successful']}/{day['runs']} | {totals}")
        lines.extend(("", "Retained jobs"))
        for record in reversed(analysis["runs"]):
            metrics = record.get("metrics") or {}
            lines.append(
                f"- {record.get('finished_at')} | {record.get('status')} | "
                f"duration={_duration(record):.1f}s | "
                f"items/min={float(metrics.get('items_per_minute') or 0.0):.1f} | "
                f"libraries={len(record.get('library_results') or {})}"
            )
    report_path = write_diagnostic_report(
        report_path,
        "\n".join(lines) + "\n",
        report_type=stem.replace("-", "_"),
        data=analysis,
        generated_at=generated,
    )
    retain_diagnostic_reports(report_dir, stem, retention)
    return report_path
