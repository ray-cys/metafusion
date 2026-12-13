import threading
import time
from collections import Counter
from contextlib import contextmanager
from contextvars import ContextVar

from helper.logging import format_fields, log_block, log_section

_current_tracker = ContextVar("metafusion_performance_tracker", default=None)


class PerformanceTracker:
    """In-process, value-safe performance counters for one MetaFusion job."""

    def __init__(self, clock=None):
        self._clock = clock or time.monotonic
        self._started = self._clock()
        self._lock = threading.Lock()
        self._counters = Counter()
        self._durations = Counter()
        self._slow_items = []

    def increment(self, name, amount=1):
        with self._lock:
            self._counters[str(name)] += amount

    def add_duration(self, name, seconds):
        with self._lock:
            self._durations[str(name)] += max(0.0, float(seconds))

    @contextmanager
    def tmdb_detail_attempt(self, kind, episode_gap_only=False, refresh_reason=None):
        started = self._clock()
        try:
            yield
        finally:
            elapsed = self._clock() - started
            if kind:
                self.increment(f"tmdb_detail_{kind}_attempts")
                self.add_duration(f"tmdb_detail_{kind}", elapsed)
                if episode_gap_only:
                    self.increment(f"episode_gap_only_{kind}_attempts")
                    self.add_duration(f"episode_gap_only_{kind}", elapsed)
            if refresh_reason:
                self.add_duration("tmdb_refresh_reason_" + refresh_reason, elapsed)
                self.increment("tmdb_refresh_attempts_" + refresh_reason)

    def record_episode_gap_item(self, episode_gap_only, seconds):
        if episode_gap_only:
            self.increment("episode_gap_only_shows")
            self.add_duration("episode_gap_only_shows", seconds)

    def record_item(self, library, rating_key, seconds):
        duration = max(0.0, float(seconds))
        with self._lock:
            self._counters["items"] += 1
            self._slow_items.append(
                (duration, str(library or "Unknown"), str(rating_key or "unknown"))
            )
            self._slow_items = sorted(self._slow_items, reverse=True)[:5]

    def snapshot(self):
        with self._lock:
            counters = dict(self._counters)
            durations = dict(self._durations)
            slow_items = list(self._slow_items)
        elapsed = max(0.0, self._clock() - self._started)
        hits = int(counters.get("tmdb_cache_hits", 0))
        misses = int(counters.get("tmdb_cache_misses", 0))
        reused = int(counters.get("tmdb_refresh_reused", 0))
        regular_hits = max(0, hits - reused)
        lookups = regular_hits + misses
        return {
            "elapsed_seconds": elapsed,
            "items_per_minute": (
                float(counters.get("items", 0)) * 60.0 / elapsed if elapsed else 0.0
            ),
            "tmdb_cache_hit_percent": regular_hits * 100.0 / lookups if lookups else 0.0,
            "tmdb_regular_cache_hits": regular_hits,
            "counters": counters,
            "durations": durations,
            "slow_items": slow_items,
        }


def tracker_for(config):
    tracker = config.get("_performance_tracker") if isinstance(config, dict) else None
    if isinstance(tracker, PerformanceTracker):
        return tracker
    current = _current_tracker.get()
    return current if isinstance(current, PerformanceTracker) else None


def begin_performance_tracking(tracker=None):
    return _current_tracker.set(tracker or PerformanceTracker())


def reset_performance_tracking(token):
    _current_tracker.reset(token)


def log_performance_summary(logger, tracker):
    if tracker is None:
        return
    data = tracker.snapshot()
    counters = data["counters"]
    durations = data["durations"]
    cache_hits = data["tmdb_regular_cache_hits"]
    cache_misses = int(counters.get("tmdb_cache_misses", 0))
    cache_rate = f"{data['tmdb_cache_hit_percent']:.1f}%" if cache_hits + cache_misses else "N/A"
    stages = {
        "Formula 1": durations.get("formula1_processing", 0),
        "Library processing": durations.get("library_processing", 0),
        "TMDb change feed": durations.get("tmdb_change_feed", 0),
        "Plex inventory": durations.get("plex_discovery_inventory", 0) + durations.get("plex_processing_inventory", 0),
        "Metadata provenance": durations.get("metadata_provenance", 0),
    }
    slowest = max(stages, key=stages.__getitem__)
    log_section(logger, "Performance", "Run performance")

    def report(title, fields, *, level="debug"):
        log_block(logger, "Performance", title, fields.split(" | "), level=level)

    report(
        "Run overview",
        format_fields(
            ("Duration", f"{data['elapsed_seconds']:.1f}s"),
            ("Slowest measured stage", f"{slowest} ({stages[slowest]:.1f}s)" if stages[slowest] else "None measured"),
            ("TMDb requests", int(counters.get("tmdb_requests", 0))),
            ("Ordinary cache hit rate", f"{cache_rate} ({cache_hits} hits, {cache_misses} misses)"),
            ("Refreshes reused", int(counters.get("tmdb_refresh_reused", 0))),
            ("TMDb retries", int(counters.get("tmdb_retries", 0))),
            ("TMDb rate limits", int(counters.get("tmdb_rate_limits", 0))),
        ),
        level="info",
    )
    report(
        "Stage timings",
        format_fields(
            ("Total duration", f"{data['elapsed_seconds']:.1f}s"),
            ("Plex discovery inventory", f"{durations.get('plex_discovery_inventory', 0.0):.1f}s"),
            ("Plex processing inventory", f"{durations.get('plex_processing_inventory', 0.0):.1f}s"),
            ("TMDb change feed", f"{durations.get('tmdb_change_feed', 0.0):.1f}s"),
            (
                "Library processing",
                f"{durations.get('library_processing', 0.0):.1f}s",
            ),
            ("Metadata provenance write", f"{durations.get('metadata_provenance', 0.0):.3f}s"),
            ("Items/minute", f"{data['items_per_minute']:.1f}"),
        ),
    )
    report(
        "TMDb requests and cache",
        format_fields(
            ("Requests", int(counters.get("tmdb_requests", 0))),
            ("Ordinary cache hits", data["tmdb_regular_cache_hits"]),
            ("Ordinary cache hit rate", cache_rate),
            ("Ordinary cache misses", int(counters.get("tmdb_cache_misses", 0))),
            ("Forced refreshes", int(counters.get("tmdb_forced_refreshes", 0))),
            ("Refresh lookups avoided", int(counters.get("tmdb_refresh_reused", 0))),
            ("Avoided using prior runs", int(counters.get("tmdb_refresh_reused_across_runs", 0))),
            ("Coalesced", int(counters.get("tmdb_coalesced_waits", 0))),
            ("Retries", int(counters.get("tmdb_retries", 0))),
            ("Rate limits", int(counters.get("tmdb_rate_limits", 0))),
            (
                "Rate-limit wait",
                f"{float(counters.get('tmdb_rate_limit_wait_seconds', 0.0)):.1f}s",
            ),
            (
                "Circuit rejections",
                int(counters.get("tmdb_circuit_rejections", 0)),
            ),
        ),
    )
    report(
        "TMDb detail fetches",
        format_fields(*[
            (
                label,
                f"{durations.get(f'tmdb_detail_{kind}', 0.0):.2f}s across "
                f"{int(counters.get(f'tmdb_detail_{kind}_attempts', 0)):,} attempts",
            )
            for kind, label in (
                ("movie", "Movies"), ("show", "TV shows"),
                ("season", "TV seasons"), ("episode", "TV episodes and groups"),
            )
        ]),
    )
    logger.debug(
        "[Performance] TMDb response bodies | %s",
        format_fields(
            ("Decoded JSON bytes", f"{int(counters.get('tmdb_response_json_bytes', 0)):,}"),
            ("Artwork bytes", f"{int(counters.get('tmdb_response_artwork_bytes', 0)):,}"),
            ("Measured responses", int(counters.get("tmdb_response_bodies_measured", 0))),
            ("Combined cache hits", int(counters.get("tmdb_combined_cache_hits", 0))),
        ),
    )
    http_causes = (
        ("ordinary_miss", "Ordinary cache miss"), ("forced_refresh", "Forced refresh"),
        ("change_feed", "Change-feed pages"), ("change_details", "Change-detail probes"),
        ("artwork", "Artwork"), ("section_repair", "Section repair"),
        ("disabled", "Cache disabled"), ("other", "Other"),
    )
    logger.debug("[Performance] TMDb HTTP attempts | %s", format_fields(
        *((label, int(counters.get("tmdb_http_" + reason, 0))) for reason, label in http_causes),
    ))
    logger.debug("[Performance] TMDb verified season scope | Shows: %d",
                int(counters.get("tmdb_shows_with_scoped_season_refresh", 0)))
    logger.debug("[Performance] TMDb refresh reuse decisions | %s", format_fields(
        ("Reused from earlier runs", int(counters.get("tmdb_refresh_reused_across_runs", 0))),
        ("No recorded refresh", int(counters.get("tmdb_refresh_reuse_no_prior_refresh", 0))),
        ("Outside reuse window", int(counters.get("tmdb_refresh_reuse_outside_reuse_window", 0))),
        ("Newer provider change", int(counters.get("tmdb_refresh_reuse_newer_provider_change", 0))),
        ("UTC rollover without verification", int(counters.get("tmdb_refresh_reuse_rollover_unverified", 0))),
        ("Cached payload unavailable", int(counters.get("tmdb_refresh_reuse_positive_payload_missing", 0))),
    ))
    logger.debug("[Performance] TMDb cache maintenance | %s", format_fields(
        ("Expired rows", int(counters.get("tmdb_cache_expired_rows", 0))),
        ("Evicted rows", int(counters.get("tmdb_cache_evicted_rows", 0))),
        ("Ordinary lookups", data["tmdb_regular_cache_hits"] + int(counters.get("tmdb_cache_misses", 0))),
    ))
    logger.debug(
        "[Performance] TMDb uncached lookups | %s",
        format_fields(*[(label, int(counters.get("tmdb_uncached_" + key, 0)))
                        for key, label in (("artwork", "Artwork"), ("changes", "Change tracking"),
                                           ("section_repair", "Section repairs"), ("disabled", "Cache disabled"),
                                           ("other", "Other"))]),
    )
    logger.debug("[Performance] TMDb movie metadata gaps | %s", format_fields(
        ("Fields absent in verified provider payloads", int(counters.get("tmdb_movie_provider_missing_fields", 0))),
        ("Existing YAML values retained", int(counters.get("tmdb_movie_existing_fields_preserved", 0))),
    ))
    logger.debug(
        "[Performance] TMDb episode recovery | %s",
        format_fields(
            ("Lookups", int(counters.get("tmdb_episode_gap_lookups", 0))),
            ("Fields recovered", int(counters.get("tmdb_episode_fields_recovered", 0))),
        ),
    )
    refresh_causes = (
        ("provider_change", "Provider changes"), ("artwork", "Artwork confirmation"),
        ("premiere", "Season premieres"), ("episode_retry", "Episode retries"),
        ("episode_conflict", "Episode conflicts"), ("explicit", "Other explicit refreshes"),
    )
    if counters.get("tmdb_forced_refreshes"):
        logger.debug("[Performance] TMDb forced refresh triggers | %s", format_fields(
            *((label, int(counters.get("tmdb_refresh_reason_" + name, 0))) for name, label in refresh_causes)
        ))
        for name, label in refresh_causes:
            if attempts := counters.get("tmdb_refresh_attempts_" + name):
                logger.debug("[Performance] TMDb forced refresh cost | %s", format_fields(
                    ("Trigger", label), ("Attempts", attempts),
                    ("Network time", f"{durations.get('tmdb_refresh_reason_' + name, 0):.2f}s"),
                    ("Decoded bytes measured", int(counters.get("tmdb_refresh_bytes_" + name, 0))),
                    ("Bodies measured", int(counters.get("tmdb_refresh_bodies_" + name, 0))),
                ))
    logger.debug(
        "[Performance] Queued episode recovery cost | %s",
        format_fields(
            ("Shows", int(counters.get("episode_gap_only_shows", 0))),
            ("Show processing time", f"{durations.get('episode_gap_only_shows', 0):.2f}s"),
            ("TV season fetches", int(counters.get("episode_gap_only_season_attempts", 0))),
            ("TV season fetch time", f"{durations.get('episode_gap_only_season', 0):.2f}s"),
            ("Episode fetches", int(counters.get("episode_gap_only_episode_attempts", 0))),
            ("Episode fetch time", f"{durations.get('episode_gap_only_episode', 0):.2f}s"),
            ("Gaps woken by TMDb changes", int(counters.get("episode_gaps_woken", 0))),
        ),
    )
    logger.debug(
        "[Performance] Artwork comparisons | %s",
        format_fields(
            ("Compared", int(counters.get("artwork_quality_comparisons", 0))),
            ("Quality rejections", int(counters.get("artwork_quality_rejections", 0))),
            ("Repeat downloads avoided", int(counters.get("artwork_quality_rejections_reused", 0))),
            ("Canonical downloads avoided", int(counters.get("artwork_canonical_downloads_avoided", 0))),
            ("Repeat adoption comparisons avoided", int(counters.get("artwork_adoption_comparisons_avoided", 0))),
            ("Repeat ownership checks avoided", int(counters.get("artwork_ownership_comparisons_avoided", 0))),
            ("Missing URL cooldown hits", int(counters.get("artwork_missing_url_cooldown_hits", 0))),
        ),
    )
    fanart_activity = sum(
        int(counters.get(name, 0))
        for name in (
            "fanart_requests",
            "fanart_cache_hits",
            "fanart_cache_misses",
            "fanart_coalesced_waits",
            "fanart_rate_limits",
            "fanart_circuit_rejections",
        )
    )
    if fanart_activity:
        report(
            "Fanart.tv",
            format_fields(
                ("Requests", int(counters.get("fanart_requests", 0))),
                ("Rate limits", int(counters.get("fanart_rate_limits", 0))),
                ("Circuit rejections", int(counters.get("fanart_circuit_rejections", 0))),
            ),
            level="info",
        )
        logger.debug(
            "[Performance] Provider: Fanart.tv | %s",
            format_fields(
                ("Requests", int(counters.get("fanart_requests", 0))),
                ("Cache hits", int(counters.get("fanart_cache_hits", 0))),
                ("Cache misses", int(counters.get("fanart_cache_misses", 0))),
                ("Coalesced", int(counters.get("fanart_coalesced_waits", 0))),
                ("Rate limits", int(counters.get("fanart_rate_limits", 0))),
                (
                    "Circuit rejections",
                    int(counters.get("fanart_circuit_rejections", 0)),
                ),
            ),
        )
    for seconds, library, rating_key in data["slow_items"]:
        logger.debug(
            "[Performance] Slow item | %s",
            format_fields(
                ("Library", library),
                ("Plex rating key", rating_key),
                ("Duration", f"{seconds:.1f}s"),
            ),
        )
