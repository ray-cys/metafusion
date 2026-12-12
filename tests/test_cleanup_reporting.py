import logging

from helper.logging import log_cleanup_event, log_final_summary
from modules.cleanup import CleanupResult


class CaptureLogger:
    def __init__(self):
        self.lines = []

    def debug(self, message):
        pass

    def info(self, message):
        self.lines.append(message)


def render_summary(result, *, cleanup_enabled=True, dry_run=False, scopes=None):
    logger = CaptureLogger()
    log_final_summary(
        logger,
        1,
        {},
        {},
        result,
        None,
        [],
        [],
        {"settings": {"dry_run": dry_run}, "_cleanup_scopes": scopes or {}},
        {"cleanup": cleanup_enabled},
    )
    return "\n".join(logger.lines)


def test_cleanup_summary_reports_each_removed_scope():
    report = render_summary(
        CleanupResult(
            titles=0,
            seasons=1,
            episodes=3,
            assets=1,
            cache_entries=2,
            yaml_entries=4,
            assets_preserved=5,
            assets_skipped=6,
        )
    )

    assert "Cleanup\n        Status: Completed\n        Mode: Kometa" in report
    assert "Cleanup stale inventory\n        Titles: 0\n        Seasons: 1\n        Episodes: 3" in report
    assert "Cleanup records\n        Action: Removed\n        Cache: 2\n        Kometa YAML: 4" in report
    assert (
        "Cleanup artwork\n        Action: Quarantined\n        Assets: 1\n        Preserved: 5\n        Unchanged: 6"
        in report
    )
    assert "Cleanup failures\n        Total: 0" in report


def test_cleanup_summary_reports_skipped_incremental_run():
    report = render_summary(
        CleanupResult(
            skipped_reason="incremental run; full reconciliation required"
        ),
        cleanup_enabled=False,
    )

    assert (
        "Cleanup\n        Status: Skipped\n        Reason: incremental run; full reconciliation required"
        in report
    )


def test_cleanup_summary_labels_dry_run_counts_as_proposed():
    report = render_summary(
        CleanupResult(
            titles=1,
            seasons=2,
            episodes=3,
            assets=4,
            cache_entries=5,
            yaml_entries=6,
            dry_run=True,
        ),
        dry_run=True,
    )

    assert "Cleanup\n        Status: Preview\n        Mode: Kometa" in report
    assert "Cleanup records\n        Action: Would remove\n        Cache: 5\n        Kometa YAML: 6" in report
    assert "Cleanup artwork\n        Action: Would quarantine\n        Assets: 4" in report


def test_cleanup_summary_labels_plex_state_only_scope():
    report = render_summary(
        CleanupResult(titles=2, cache_entries=2, mode="plex")
    )

    assert "Cleanup\n        Status: Completed\n        Mode: Plex" in report
    assert "Scope: State only; Kometa YAML" in report
    assert "artwork preserved" in report
    assert "Cleanup records\n        Action: Removed\n        Cache: 2\n        Kometa YAML: 0" in report


def test_cleanup_summary_retains_confirmed_results_after_failure():
    report = render_summary(
        CleanupResult(
            titles=1,
            assets=2,
            cache_entries=1,
            yaml_entries=1,
            assets_preserved=3,
            failures=1,
            failed_reason="managed poster could not be removed",
        )
    )

    assert "Cleanup\n        Status: Failed\n        Mode: Kometa" in report
    assert "Cleanup confirmed before failure\n        Titles: 1" in report
    assert "Cleanup records\n        Cache: 1\n        Kometa YAML: 1" in report
    assert "Cleanup artwork\n        Quarantined: 2\n        Preserved: 3" in report
    assert "Cleanup failures\n        Total: 1" in report


def test_cleanup_item_outcome_matches_component_action_format(caplog):
    logger = logging.getLogger("cleanup-item-outcome")

    with caplog.at_level(logging.INFO, logger=logger.name):
        log_cleanup_event(
            "cleanup_consolidated_removed",
            logger=logger,
            removed_summary={
                ("Example", 2024): {
                    "cache": True,
                    "yaml": True,
                    "asset": ["poster"],
                }
            },
        )

    assert (
        "[Cleanup] Inventory | Example (2024) | Removed cache entry, "
        "Kometa YAML entry; Quarantined managed poster | "
        "Reason: Not present in complete Plex inventory"
    ) in caplog.text


def test_final_summary_reports_season_failures_without_other_season_actions():
    logger = CaptureLogger()
    log_final_summary(
        logger,
        1,
        {
            "Shows": {
                "complete": 0,
                "incomplete": 1,
                "total_items": 1,
                "percent_complete": 0,
                "percent_incomplete": 100,
                "library_type": "tv",
                "library_summary": {"season_poster_failed": 1},
            }
        },
        {"Shows": 0},
        None,
        None,
        ["Shows"],
        [{"title": "Shows"}],
        {"settings": {"dry_run": False}},
        {"season": True},
    )

    report = "\n".join(logger.lines)
    assert "Shows / season posters" in report
    assert "Failed: 1" in report
    assert "Planned outcomes missing" not in report
    assert "Failed: 1" in report


def test_scope_and_deferred_ownership_in_final_summary():
    report = render_summary(
        CleanupResult(pending_by_type={"tv": 3}, ownership_deferred=2),
        scopes={"tv": "Library-owned outputs only | Excluded: Formula 1"},
    )
    assert "Excluded: Formula 1\n        Pending records: 3" in report
    assert "Cleanup ownership retained\n        Disabled artwork: 2" in report
