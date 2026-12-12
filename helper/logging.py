import datetime
import logging
import os
import platform
import re
import shutil
import stat
import sys
import textwrap
import time
import unicodedata
from collections import Counter
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from pathlib import Path
from typing import Any

import psutil
import requests

from helper.provider_credentials import fanart_project_api_key
from helper.storage import storage_pressure_threshold

BASE_CONFIG_DIR = Path(os.environ.get("CONFIG_DIR", "/config"))
LOGS_DIR = BASE_CONFIG_DIR / "logs"
RUN_LOG_PREFIX = "metafusion-"
RUN_LOG_SUFFIX = ".log"
MIN_PYTHON = (3, 10)
MIN_CPU_CORES = 4
MIN_RAM_GB = 4


_run_notices: ContextVar[dict | None] = ContextVar("run_notices", default=None)
_item_notices: ContextVar[dict | None] = ContextVar("item_notices", default=None)


def begin_run_notices():
    return _run_notices.set({"items": {}, "providers": Counter(), "reported": False})


def finish_run_notices(token, logger):
    try:
        if (run := _run_notices.get()) is not None and not run["reported"]:
            report_run_notices(logger)
    finally:
        _run_notices.reset(token)


@contextmanager
def capture_item_notices(notices=None):
    if notices is None:
        notices = {}
    token = _item_notices.set(notices)
    try:
        yield notices
    finally:
        _item_notices.reset(token)


def add_item_notice(level, cause, *lines):
    notices = _item_notices.get()
    if notices is None:
        return False
    key = (level, cause, lines)
    notices[key] = notices.get(key, 0) + 1
    return True


def record_item_notices(identity, categories):
    run = _run_notices.get()
    if run is None:
        return
    for key in categories:
        group = run["items"].setdefault(key, {"count": 0, "examples": []})
        group["count"] += 1
        if len(group["examples"]) < 3 and identity not in group["examples"]:
            group["examples"].append(identity)


def item_notice_lines(notices, level):
    for (severity, _cause, lines), count in notices.items():
        if severity == level:
            suffix = f" ({count} occurrences)" if count > 1 else ""
            yield f"  {lines[0]}{suffix}"
            yield from (f"    {line}" for line in lines[1:])


def report_run_notices(logger):
    run = _run_notices.get()
    if run is None:
        return False
    for level, heading in (("error", "Errors"), ("warning", "Warnings")):
        rows = []
        matching = ((cause, data) for (severity, cause), data in run["items"].items() if severity == level)
        for cause, data in sorted(matching):
            rows.append(f"{cause}: {data['count']} item(s)")
            rows.extend(f"  {name}" for name in data["examples"])
        if rows:
            log_block(logger, "Summary", f"── {heading} by cause ──", rows)
    if run["providers"]:
        log_block(logger, "Summary", "── Provider notices ──", (
            f"{provider} · {cause}: {count} occurrence(s)"
            for (provider, cause), count in sorted(run["providers"].items())
        ))
    run["reported"] = True
    return bool(run["items"] or run["providers"])


def _provider_notice(logger, provider, event, level, message, status=None):
    run = _run_notices.get()
    if run is None or level not in {"warning", "error"}:
        getattr(logger, level)(message)
        return
    event_name = event.split("_", 1)[-1]
    cause = "HTTP " + str(status) if status is not None else log_code_label(event_name)
    key = (provider, cause)
    run["providers"][key] += 1
    if run["providers"][key] == 1:
        log_block(logger, "Provider notices", provider, (cause, "Repeats are counted in the run summary"), level=level)
    logger.debug(message)


class SizeRotatingFileHandler(logging.FileHandler):
    """Split an unusually large run log without crossing run boundaries."""

    def __init__(self, filename, max_bytes, backup_count, encoding="utf-8"):
        self.max_bytes = max(0, int(max_bytes))
        self.backup_count = max(1, int(backup_count))
        super().__init__(filename, encoding=encoding)

    def shouldRollover(self, record):
        if not self.max_bytes:
            return False
        message_bytes = len(
            (self.format(record) + "\n").encode(self.encoding or "utf-8")
        )
        try:
            current_bytes = os.path.getsize(self.baseFilename)
        except OSError:
            current_bytes = 0
        return current_bytes + message_bytes > self.max_bytes

    def doRollover(self):
        if self.stream:
            self.stream.close()
            self.stream = None
        source = Path(self.baseFilename)
        if source.exists() and source.stat().st_size:
            suffix = datetime.datetime.now().astimezone().strftime(
                "%Y-%m-%d_%H-%M-%S"
            )
            destination = source.with_name(f"{source.name}.{suffix}")
            sequence = 1
            while destination.exists():
                destination = source.with_name(
                    f"{source.name}.{suffix}.{sequence:03d}"
                )
                sequence += 1
            os.replace(source, destination)
        backups = sorted(
            source.parent.glob(f"{source.name}.*"),
            key=lambda path: path.stat().st_mtime,
            reverse=True,
        )
        for expired in backups[self.backup_count :]:
            with suppress(OSError):
                expired.unlink()
        self.stream = self._open()

    def emit(self, record):
        try:
            if self.shouldRollover(record):
                self.doRollover()
        except OSError:
            self.handleError(record)
        super().emit(record)


def _run_log_path(logs_dir, now=None):
    started_at = now or datetime.datetime.now().astimezone()
    timestamp = started_at.strftime("%Y-%m-%d_%H-%M-%S_%f")
    return Path(logs_dir) / f"{RUN_LOG_PREFIX}{timestamp}{RUN_LOG_SUFFIX}"


def _run_log_files(logs_dir):
    pattern = re.compile(
        rf"^{re.escape(RUN_LOG_PREFIX)}\d{{4}}-\d{{2}}-\d{{2}}_"
        rf"\d{{2}}-\d{{2}}-\d{{2}}_\d{{6}}{re.escape(RUN_LOG_SUFFIX)}$"
    )
    return sorted(
        (
            path
            for path in Path(logs_dir).glob(f"{RUN_LOG_PREFIX}*{RUN_LOG_SUFFIX}")
            if pattern.fullmatch(path.name)
        ),
        key=lambda path: path.name,
        reverse=True,
    )


def retain_run_logs(logs_dir, retention):
    """Keep the newest completed/current run groups and all of their size parts."""
    keep = max(1, int(retention))
    expired_logs = _run_log_files(logs_dir)[keep:]
    for log_file in expired_logs:
        for path in (log_file, *log_file.parent.glob(f"{log_file.name}.*")):
            with suppress(OSError):
                path.unlink()
    return len(expired_logs)


def redact_secrets(value, *secrets):
    redacted = str(value)
    for secret in secrets:
        if secret:
            redacted = redacted.replace(str(secret), "***")
    return redacted


def _format_event_message(template, values, logger, namespace):
    try:
        return template.format(**values)
    except (AttributeError, IndexError, KeyError, TypeError, ValueError) as error:
        logger.debug("[%s] Unable to format log event: %s", namespace, error)
        return template


def format_fields(*fields):
    """Format human-readable log fields consistently as ``Label: value``."""
    rendered = []
    for label, value in fields:
        if isinstance(value, bool):
            value = "Enabled" if value else "Disabled"
        elif value is None or value == "":
            value = "None"
        rendered.append(f"{str(label).strip()}: {value}")
    return " | ".join(rendered)


_LOG_CODE_LABELS = {
    "tmdb": "TMDb",
    "plex": "Plex",
    "fanart": "Fanart.tv",
    "item": "Library item",
    "nested": "Child operations",
    "healthy_window": "Recent requests were healthy",
    "never_checked": "Never checked",
    "previously_verified": "Verified on an earlier run",
    "policy_protected": "Protected by policy",
    "source_missing": "Missing at source",
    "not_applicable": "Not applicable",
    "ok": "Completed",
    "new_rating_key": "New Plex item",
    "missing_plex_update_marker": "Plex update time unavailable",
    "plex_updated_at_changed": "Plex item changed",
    "tmdb_change_detected": "TMDb change detected",
    "tmdb_periodic_verification": "Periodic TMDb metadata verification",
    "episode_gap_retry_due": "Verified episode gap due for retry",
    "tmdb_scoped_change": "TMDb change type confirmed",
    "tv_child_inventory_baseline": "First season and episode inventory",
    "tv_child_inventory_changed": "Season or episode inventory changed",
    "managed_poster_missing": "Managed poster missing",
    "season": "Season poster",
    "repair_only_season": "Repair missing season posters only",
}


def log_code_label(code):
    """Render a controlled status or reason for people reading plain-text logs."""
    value = str(code)
    return _LOG_CODE_LABELS.get(value, value[:1].upper() + value[1:].replace("_", " "))


def format_log_counts(counts):
    return ", ".join(f"{log_code_label(code)}: {count:,}" for code, count in sorted(counts.items())) or "None"


def log_section(logger, component, title):
    """Emit a lightweight divider that remains readable in plain Docker logs."""
    line = f"[{component}] ── {title} ──"
    if logger:
        logger.info(line)
    else:
        print(line)
    return line


class SecretRedactionFilter(logging.Filter):
    def __init__(self, secrets):
        super().__init__()
        self.secrets = tuple(secret for secret in secrets if secret)

    def filter(self, record):
        record.msg = redact_secrets(record.getMessage(), *self.secrets)
        record.args = ()
        return True


def _display_width(text):
    return sum(0 if unicodedata.combining(char) else 2 if unicodedata.east_asian_width(char) in {"W", "F"} else 1
               for char in text)


def _wrap_log_text(text, width):
    for line in textwrap.wrap(text, width=width):
        offset = used = 0
        for index, char in enumerate(line):
            size = _display_width(char)
            if used + size > width:
                yield line[offset:index]
                offset, used = index, 0
            used += size
        yield line[offset:]



class BoxedLogFormatter(logging.Formatter):
    """Display one atomic log record with a consistent width in both handlers."""

    width = 100

    def format(self, record):
        rendered = super().format(record)
        message = record.getMessage()
        heading, separator, body = message.partition("\n")
        framed = separator or "── " in heading or record.levelno >= logging.WARNING or len(heading) > self.width
        if not framed:
            return rendered

        prefix, _, title = heading.partition("] ")
        if not title:
            title, prefix = heading, ""
        else:
            prefix += "]"
        title = title.removeprefix("── ").removesuffix(" ──")
        if not separator:
            title, *details = title.split(" | ")
            body = "\n".join(details)
        interior = self.width - 2
        border = "|" + "=" * interior + "|"
        prefix_line = f"{self.formatTime(record)} - {record.levelname} - {prefix}".rstrip()
        rows = [prefix_line, border]
        for line in list(_wrap_log_text(title, interior - 2)) or [""]:
            gap = interior - _display_width(line)
            rows.append("|" + " " * (gap // 2) + line + " " * (gap - gap // 2) + "|")
        rows.append(border)
        for line in body.splitlines():
            if not line.strip():
                rows.append("|" + " " * interior + "|")
                continue
            indentation = min(len(line) - len(line.lstrip()), 12)
            for part in _wrap_log_text(line.strip(), interior - 2 - indentation):
                padding = interior - 2 - indentation - _display_width(part)
                rows.append("| " + " " * indentation + part + " " * padding + " |")
        if body:
            rows.append(border)
        if record.exc_text or record.stack_info:
            rows.extend(rendered[len(rendered.split(message, 1)[0]) + len(message):].splitlines())
        return "\n".join(rows)


def _log_formatter():
    return BoxedLogFormatter("%(asctime)s - %(levelname)s - %(message)s")


def _secret_filter(config):
    return SecretRedactionFilter(
        (
            config.get("plex", {}).get("token"),
            config.get("tmdb", {}).get("api_key"),
            fanart_project_api_key(),
        )
    )


def get_setup_logging(config):
    log_level_str = config["settings"].get("log_level", "INFO").upper()
    log_level = getattr(logging, log_level_str, logging.INFO)

    logger = logging.getLogger()
    logger.setLevel(log_level)

    if logger.hasHandlers():
        for handler in list(logger.handlers):
            logger.removeHandler(handler)
            handler.close()
    formatter = _log_formatter()

    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setFormatter(formatter)
    console_handler.setLevel(log_level)
    console_handler.addFilter(_secret_filter(config))
    logger.addHandler(console_handler)
    return logger


def begin_run_file_logging(config, logger, *, logs_dir=None, now=None):
    """Attach one persistent file for the lifetime of a single non-dry-run job."""
    if config.get("settings", {}).get("dry_run", False):
        config.pop("_run_log_path", None)
        return None
    directory = Path(logs_dir or LOGS_DIR)
    directory.mkdir(parents=True, exist_ok=True)
    log_file = _run_log_path(directory, now=now)
    settings = config.get("settings", {})
    handler = SizeRotatingFileHandler(
        log_file,
        max_bytes=max(
            0,
            int(float(settings.get("log_max_mb", 10)) * 1024 * 1024),
        ),
        backup_count=settings.get("log_backup_count", 14),
        encoding="utf-8",
    )
    handler.setFormatter(_log_formatter())
    handler.setLevel(logger.level)
    handler.addFilter(_secret_filter(config))
    logger.addHandler(handler)
    config["_run_log_path"] = str(log_file)
    retain_run_logs(directory, settings.get("log_backup_count", 14))
    logger.info("[Logging] Run log started | %s", format_fields(("Path", log_file)))
    return handler


def finish_run_file_logging(config, logger, handler):
    """Flush, close, detach, and retain a completed per-run log file."""
    if handler is None:
        return None
    log_file = Path(handler.baseFilename)
    try:
        logger.info("[Logging] Run log saved | %s", format_fields(("Path", log_file)))
    finally:
        logger.removeHandler(handler)
        handler.flush()
        handler.close()
    retain_run_logs(
        log_file.parent,
        config.get("settings", {}).get("log_backup_count", 14),
    )
    return log_file

def get_meta_banner(logger=None):
    return log_section(logger, "Startup", "M E T A F U S I O N")

def check_sys_requirements(logger, config, check_network=True):
    os_info = f"{platform.system()} {platform.release()}"
    py_version = sys.version_info
    cpu_cores = os.cpu_count()
    mem = psutil.virtual_memory()
    total_gb = mem.total / (1024 ** 3)
    used_gb = mem.used / (1024 ** 3)
    free_gb = mem.available / (1024 ** 3)
    cpu_percent = psutil.cpu_percent(interval=None)

    log_section(logger, "System", "Runtime environment")
    logger.info(
        "[System] Runtime | %s",
        format_fields(
            ("OS", os_info),
            ("Python", platform.python_version()),
            ("CPU cores", cpu_cores if cpu_cores is not None else "unknown"),
            ("CPU usage", f"{cpu_percent:.1f}%"),
            ("RAM total", f"{total_gb:.2f} GB"),
            ("RAM used", f"{used_gb:.2f} GB"),
            ("RAM free", f"{free_gb:.2f} GB"),
        ),
    )
    if py_version < MIN_PYTHON:
        logger.error(
            "[System] Runtime validation failed | Requirement: Python %d.%d+ | "
            "Detected: %s",
            MIN_PYTHON[0],
            MIN_PYTHON[1],
            platform.python_version(),
        )
        raise RuntimeError(f"Python {MIN_PYTHON[0]}.{MIN_PYTHON[1]}+ is required")

    if cpu_cores is not None and cpu_cores < MIN_CPU_CORES:
        logger.warning(
            "[System] Resource recommendation | CPU cores: %d | Recommended: %d+",
            cpu_cores,
            MIN_CPU_CORES,
        )

    if total_gb < MIN_RAM_GB:
        logger.warning(
            "[System] Resource recommendation | RAM total: %.2f GB | Recommended: %d GB+",
            total_gb,
            MIN_RAM_GB,
        )

    if not check_network:
        return True

    plex_url = config.get('plex', {}).get('url')
    plex_token = config.get('plex', {}).get('token')
    internal_up = False
    invalid_plex_tokens = {"PLEX_TOKEN", "YOUR_PLEX_TOKEN"}
    if plex_url and plex_token and plex_token not in invalid_plex_tokens:
        try:
            resp = requests.get(
                plex_url,
                headers={"X-Plex-Token": plex_token},
                timeout=2,
            )
            internal_up = resp.status_code in (200, 401)
            if internal_up:
                logger.info("[Connection] Plex validation | Status: Up")
            else:
                logger.warning(
                    "[Connection] Plex validation | Status: Down | HTTP status: %s",
                    resp.status_code,
                )
        except Exception as e:
            safe_error = redact_secrets(e, plex_token)
            logger.warning(
                "[Connection] Plex validation | Status: Down | Error: %s",
                safe_error,
            )
    else:
        logger.error(
            "[Connection] Plex validation | Status: Invalid | "
            "Reason: URL or token is not configured"
        )

    tmdb_api_key = config.get('tmdb', {}).get('api_key')
    tmdb_up = False
    invalid_tmdb_keys = {"TMDB_API_KEY", "YOUR_TMDB_API_KEY"}
    if tmdb_api_key and tmdb_api_key not in invalid_tmdb_keys:
        try:
            resp = requests.get(
                "https://api.themoviedb.org/3/configuration",
                params={"api_key": tmdb_api_key},
                timeout=3,
            )
            tmdb_up = resp.status_code == 200
            if tmdb_up:
                logger.info("[Connection] TMDb validation | Status: Up")
            else:
                logger.warning(
                    "[Connection] TMDb validation | Status: Down | HTTP status: %s",
                    resp.status_code,
                )
        except Exception as e:
            safe_error = redact_secrets(e, tmdb_api_key)
            logger.warning(
                "[Connection] TMDb validation | Status: Down | Error: %s",
                safe_error,
            )
    else:
        logger.error(
            "[Connection] TMDb validation | Status: Invalid | "
            "Reason: API key is not configured"
        )

    if not internal_up or not tmdb_up:
        logger.warning(
            "[System] One or more external services are unavailable; "
            "the run will continue and normal request retries will apply."
        )
    return internal_up and tmdb_up

def log_main_event(event, logger=None, **kwargs):
    logger = kwargs.get("logger") or logging.getLogger()
    messages = {
        "main_started": "[Startup] Run | Started at: {start_time}",
        "main_force_run": "[Startup] Forced run | Started at: {start_time}",
        "main_processing_disabled": "[MetaFusion] Processing is set to False. Exiting without changes.",
        "main_no_libraries": "[MetaFusion] No libraries scheduled for processing.",
        "main_unhandled_exception": "[MetaFusion] Unhandled exception: {error}",
        "main_scheduled_run": "[MetaFusion] Scheduled run at {run_time}",
        "main_invalid_schedule_time": "[MetaFusion] Invalid schedule time '{run_time}': {error}",
        "main_shutdown_requested": "[MetaFusion] Shutdown requested; stopping safely.",
        "main_job_already_running": "[MetaFusion] Job skipped: {error}",
    }
    levels = {
        "main_started": "info",
        "main_force_run": "info",
        "main_processing_disabled": "info",
        "main_no_libraries": "info",
        "main_unhandled_exception": "error",
        "main_scheduled_run": "info",
        "main_invalid_schedule_time": "error",
        "main_shutdown_requested": "warning",
        "main_job_already_running": "warning",
    }
    msg = messages.get(event, "[MetaFusion] Unknown event")
    msg = _format_event_message(msg, kwargs, logger, "MetaFusion")
    level = levels.get(event, "info")
    if event == "main_scheduled_run":
        print(msg)
        return
    getattr(logger, level)(msg)

def log_config_event(event, logger=None, **kwargs):
    logger = kwargs.get("logger") or logging.getLogger()
    messages = {
        "invalid_env_var": "[Configuration] Invalid environment variable for {key}: '{value}'. Using default: {default}",
        "feature_disabled": "[Configuration] {feature} is DISABLED and will not be processed.",
        "feature_enabled": "[Configuration] {feature} is ENABLED and will be processed.",
        "feature_profile": "[Configuration] Run profile | Mode: {mode} | Metadata: {metadata} | Plex metadata: {plex_metadata} | Poster: {poster} | Season posters: {season} | Background: {background} | Cleanup: {cleanup} | Dashboard: {dashboard} | Dry run: {dry_run}",
        "unknown_feature": "[Configuration] Unknown configuration settings: {feature}",
        "unknown_key": "[Configuration] Unknown configuration key: {key}",
        "yaml_not_found": "[Configuration] YAML initialized | File: {config_file} | Source: packaged template",
        "yaml_missing": "[Configuration] YAML initialization failed | File: {config_file} | Reason: packaged template unavailable",
        "yaml_parse_error": "[Configuration] YAML validation failed | File: {config_file} | Startup: blocked",
        "config_missing": "[Configuration] YAML source | File: {config_file} | Status: not present",
        "config_loaded": "[Configuration] YAML loaded | File: {config_file}",
        "config_source": "[Configuration] Source | File: {config_file} | Selection: {selection} | YAML values: {yaml_values} | Environment overrides: {environment_overrides} | Secret-file overrides: {secret_file_overrides} | CLI overrides: {cli_overrides}",
    }
    levels = {
        "invalid_env_var": "error",
        "feature_disabled": "debug",
        "feature_enabled": "debug",
        "feature_profile": "info",
        "unknown_feature": "warning",
        "unknown_key": "warning",
        "yaml_not_found": "info",
        "yaml_missing": "error",
        "yaml_parse_error": "error",
        "config_missing": "debug",
        "config_loaded": "debug",
        "config_source": "info",
    }
    msg = messages.get(event, "[Config] Unknown event")
    msg = _format_event_message(msg, kwargs, logger, "Configuration")
    level = levels.get(event, "info")
    getattr(logger, level)(msg)

def log_cache_event(event, logger=None, **kwargs):
    logger = kwargs.get("logger") or logging.getLogger()
    messages = {
        "cache_loaded": "[Cache] Loaded {count} entries from {cache_file}",
        "cache_empty": "[Cache] No cache file found at {cache_file}, starting with empty cache.",
        "cache_load_failed": "[Cache] Failed to load {cache_file}: {error}. Starting with an empty cache.",
        "cache_saved": "[Cache] Saved {count} entries to {cache_file}",
        "cache_flush_metrics": "[Performance] Media state flush | Duration: {elapsed:.3f}s | SQLite rows changed: {rows} | Ownership paths resolved: {paths}",
        "cache_updated": "[Cache] Updated cache for key '{cache_key}' ({media_type}): {title} ({year})",
    }
    levels = {
        "cache_loaded": "debug",
        "cache_empty": "debug",
        "cache_load_failed": "error",
        "cache_saved": "debug",
        "cache_flush_metrics": "info",
        "cache_updated": "debug",
    }
    msg = messages.get(event, "[Cache] Unknown event")
    msg = _format_event_message(msg, kwargs, logger, "Cache")
    level = levels.get(event, "info")
    getattr(logger, level)(msg)

_PLEX_ITEM_CAUSES = {
    "plex_failed_extract_item_id": "Plex item ID unavailable",
    "plex_failed_extract_library_type": "Plex library type unavailable",
    "plex_failed_extract_ids": "Plex external IDs unavailable",
    "plex_failed_extract_movie_path": "Plex movie path unavailable",
    "plex_failed_extract_show_path": "Plex show path unavailable",
    "plex_failed_extract_seasons": "Plex season inventory incomplete",
    "plex_failed_extract_seasons_episodes": "Plex episode inventory incomplete",
    "plex_critical_metadata_missing": "Plex metadata fields missing",
}


def log_plex_event(event, logger=None, **kwargs):
    logger = kwargs.get("logger") or logging.getLogger()
    messages = {
        "plex_connected": "[Connection] Plex | Connected | Server version: {version}",
        "plex_connect_failed": "[Connection] Plex | Attempt failed | Attempt: {attempt}/{retries} | Error: {error}",
        "plex_libraries_retrieved_failed": "[Inventory] Plex libraries | Retrieval failed | Attempt: {attempt}/{retries} | Error: {error}",
        "plex_detected_and_skipped_libraries": "[Inventory] Plex libraries | Available: {detected} | Selected: {selected} | Skipped: {skipped} | Selection: {selection}",
        "plex_no_libraries_found": "[Inventory] Plex libraries | No processable libraries found",
        "plex_failed_extract_item_id": "[Plex] Failed to extract item ID for {title} ({year}): {error}",
        "plex_failed_extract_library_type": "[Plex] Failed to extract library type for {library_name}: {error}",
        "plex_failed_extract_ids": "[Plex] Failed to extract TMDb, IMDb, TVDb IDs for {title} ({year}): {error}",
        "plex_missing_ids": "[Plex] Missing IDs for {title} ({year}): {missing_ids}. Extracted: {found_ids}",
        "plex_failed_extract_movie_path": "[Plex] Failed to extract movie path for {title} ({year}): {error}",
        "plex_failed_extract_show_path": "[Plex] Failed to extract show path for {title} ({year}): {error}",
        "plex_failed_extract_seasons": "[Plex] Failed to extract explicit season inventory for {title} ({year}); episode-derived inventory will be used: {error}",
        "plex_failed_extract_seasons_episodes": "[Plex] Failed to extract seasons/episodes for {title} ({year}): {error}",
        "plex_operation_failed": "[Plex] {description} failed (attempt {attempt}/{retries}): {error}",
        "plex_circuit_open": "[Plex] {description} skipped while the provider circuit cools down ({retry_after:.1f}s remaining).",
        "plex_critical_metadata_missing": "[Plex] Critical metadata missing for item [ratingKey: {item_key}]: {missing_critical}. Extracted: {result}",
        "plex_path_sample_library_failed": "[Plex] Unable to sample paths from library {library_name}: {error}",
        "plex_path_sample_item_failed": "[Plex] Unable to sample a media path for {title}: {error}",
        "plex_inventory_paged": "[Plex] Inventory {library_name}: {items} items across {pages} page(s) (page size {page_size}).",
    }
    levels = {
        "plex_connected": "info",
        "plex_connect_failed": "warning",
        "plex_libraries_retrieved_failed": "warning",
        "plex_detected_and_skipped_libraries": "info",
        "plex_no_libraries_found": "warning",
        "plex_failed_extract_item_id": "warning",
        "plex_failed_extract_library_type": "warning",
        "plex_failed_extract_ids": "warning",
        "plex_missing_ids": "debug",
        "plex_failed_extract_movie_path": "warning",
        "plex_failed_extract_show_path": "warning",
        "plex_failed_extract_seasons": "warning",
        "plex_failed_extract_seasons_episodes": "warning",
        "plex_operation_failed": "warning",
        "plex_circuit_open": "warning",
        "plex_critical_metadata_missing": "warning",
        "plex_path_sample_library_failed": "warning",
        "plex_path_sample_item_failed": "warning",
        "plex_inventory_paged": "debug",
    }
    msg = messages.get(event, "[Plex] Unknown event")
    msg = _format_event_message(msg, kwargs, logger, "Plex")
    level = levels.get(event, "info")
    if event in {"plex_operation_failed", "plex_circuit_open", "plex_connect_failed", "plex_libraries_retrieved_failed"}:
        _provider_notice(logger, "Plex", event, level, msg)
    elif _run_notices.get() is not None and (cause := _PLEX_ITEM_CAUSES.get(event)):
        detail = kwargs.get("missing_critical") or kwargs.get("error")
        rows = (cause, f"Detail: {detail}")
        if not add_item_notice(level, cause, *rows):
            item = kwargs.get("result") or {}
            title = kwargs.get("title") or item.get("title") or kwargs.get("library_name")
            if title:
                identity = str(title)
            else:
                identity = f"Plex rating key: {kwargs.get('item_key', 'unknown')}"
            record_item_notices(identity, {(level, cause)})
            grouped = ("Warnings", f"  {cause}", f"    Detail: {detail}")
            log_block(logger, "Plex inventory", identity, grouped, level=level)
        logger.debug(msg)
    else:
        getattr(logger, level)(msg)

def log_tmdb_event(event, logger=None, **kwargs):
    logger = kwargs.get("logger") or logging.getLogger()
    messages = {
        "tmdb_no_api_key": "[TMDb] No API key found in config: {tmdb_config}",
        "tmdb_cache_hit": "[TMDb] Returning cached response for {url} params: {params}",
        "tmdb_negative_cache_hit": "[TMDb] Skipping recently missing resource {url}; cached HTTP 404 is still valid.",
        "tmdb_negative_cached": "[TMDb] Cached HTTP 404 for {url} for {ttl_hours:g} hour(s).",
        "tmdb_request_coalesced": "[TMDb] Reusing the in-flight request for {url}.",
        "tmdb_circuit_open": "[TMDb] Provider circuit is open; preserving existing data and retrying after the cooldown ({retry_after:.1f}s remaining).",
        "tmdb_request": "[TMDb] Requesting {url} with params: {query} (Attempt {attempt}/{retries})",
        "tmdb_success": "[TMDb] Successful response for {url} (Attempt {attempt})",
        "tmdb_rate_limited": "[TMDb] Rate limited (HTTP 429). Sleeping {retry_after}s before retry... Params: {query}",
        "tmdb_non_200": "[TMDb] Non-200 response {status} for {url} params: {query} body: {body}",
        "tmdb_response_too_large": "[TMDb] Response rejected for {url} params {query}: {error}",
        "tmdb_request_failed": "[TMDb] Attempt {attempt}: Request failed for URL {url} with params {query}: {error}",
        "tmdb_retrying": "[TMDb] Retrying in {sleep_time}s... (Attempt {next_attempt}/{retries})",
        "tmdb_failed": "[TMDb] Failed after {retries} attempts for {url} with params {query}",
        "tmdb_cache_removals": "[Cache] Provider: TMDb | Expired entries removed: {expired} | Evictions: {evictions}",
        "tmdb_cache_stats": "[Cache] Provider: TMDb | Entries: {entries} | Compressed: {stored_mib:.1f} MiB | Disk: {disk_mib:.1f} MiB | Hits: {hits} | Misses: {misses} | Evictions: {evictions} | Recoveries: {recoveries} | Access timestamp rows written: {touch_rows_written}",
        "tmdb_cache_degraded": "[Cache] Provider: TMDb | Status: Degraded | Fallback: Memory | Error: {error}",
    }
    levels = {
        "tmdb_no_api_key": "error",
        "tmdb_cache_hit": "debug",
        "tmdb_negative_cache_hit": "debug",
        "tmdb_negative_cached": "debug",
        "tmdb_request_coalesced": "debug",
        "tmdb_circuit_open": "debug",
        "tmdb_request": "debug",
        "tmdb_success": "debug",
        "tmdb_rate_limited": "warning",
        "tmdb_non_200": "warning",
        "tmdb_response_too_large": "error",
        "tmdb_request_failed": "warning",
        "tmdb_retrying": "debug",
        "tmdb_failed": "error",
        "tmdb_cache_stats": "debug",
        "tmdb_cache_degraded": "warning",
    }
    msg = messages.get(event, "[TMDb] Unknown event")
    msg = _format_event_message(msg, kwargs, logger, "TMDb")
    level = levels.get(event, "info")
    _provider_notice(logger, "TMDb", event, level, msg, kwargs.get("status") if event == "tmdb_non_200" else None)


def log_fanart_event(event, logger=None, **kwargs):
    """Log value-safe Fanart.tv provider events without exposing credentials."""
    logger = kwargs.get("logger") or logging.getLogger()
    messages = {
        "fanart_disabled": "[Fanart.tv] Artwork fallback is unavailable because the bundled project credential is missing.",
        "fanart_cache_hit": "[Fanart.tv] Returning cached artwork response for {resource_type}:{resource_id}.",
        "fanart_negative_cache_hit": "[Fanart.tv] Skipping recently missing artwork for {resource_type}:{resource_id}; cached HTTP 404 is still valid.",
        "fanart_request_coalesced": "[Fanart.tv] Reusing the in-flight request for {resource_type}:{resource_id}.",
        "fanart_request": "[Fanart.tv] Requesting artwork for {resource_type}:{resource_id} (attempt {attempt}/{retries}).",
        "fanart_success": "[Fanart.tv] Artwork response received for {resource_type}:{resource_id}.",
        "fanart_not_found": "[Fanart.tv] No artwork resource exists for {resource_type}:{resource_id}.",
        "fanart_authorization_failed": "[Fanart.tv] Project authentication failed; disabling Fanart.tv fallback for this run.",
        "fanart_rate_limited": "[Fanart.tv] Rate limited; retrying after {retry_after}s.",
        "fanart_circuit_open": "[Fanart.tv] Provider circuit is open; continuing to Plex/best-available fallback ({retry_after:.1f}s remaining).",
        "fanart_response_too_large": "[Fanart.tv] Rejected oversized response for {resource_type}:{resource_id}.",
        "fanart_invalid_response": "[Fanart.tv] Rejected malformed response for {resource_type}:{resource_id}: {error}",
        "fanart_request_failed": "[Fanart.tv] Request failed for {resource_type}:{resource_id} on attempt {attempt}/{retries}: {error}",
        "fanart_retrying": "[Fanart.tv] Retrying in {sleep_time}s (attempt {next_attempt}/{retries}).",
        "fanart_failed": "[Fanart.tv] Provider unavailable after {retries} attempts for {resource_type}:{resource_id}; continuing fallback.",
        "fanart_cache_stats": "[Cache] Provider: Fanart.tv | Entries: {entries} | Compressed: {stored_mib:.1f} MiB | Disk: {disk_mib:.1f} MiB | Hits: {hits} | Misses: {misses} | Evictions: {evictions} | Recoveries: {recoveries} | Access timestamp rows written: {touch_rows_written}",
        "fanart_cache_degraded": "[Cache] Provider: Fanart.tv | Status: Degraded | Fallback: Memory | Error: {error}",
    }
    levels = {
        "fanart_disabled": "debug",
        "fanart_cache_hit": "debug",
        "fanart_negative_cache_hit": "debug",
        "fanart_request_coalesced": "debug",
        "fanart_request": "debug",
        "fanart_success": "debug",
        "fanart_not_found": "debug",
        "fanart_authorization_failed": "warning",
        "fanart_rate_limited": "warning",
        "fanart_circuit_open": "warning",
        "fanart_response_too_large": "warning",
        "fanart_invalid_response": "warning",
        "fanart_request_failed": "warning",
        "fanart_retrying": "debug",
        "fanart_failed": "warning",
        "fanart_cache_stats": "debug",
        "fanart_cache_degraded": "warning",
    }
    msg = _format_event_message(
        messages.get(event, "[Fanart.tv] Unknown event"),
        kwargs,
        logger,
        "Fanart.tv",
    )
    _provider_notice(logger, "Fanart.tv", event, levels.get(event, "info"), msg)
        
def log_processing_event(event, logger=None, **kwargs):
    logger = kwargs.get("logger") or logging.getLogger()
    messages = {
        "processing_no_item": "[Processing] No item found. Skipping...",
        "processing_unsupported_type": "[Processing] Unsupported library type for {full_title}. Skipping...",
        "processing_library_finished": "[Processing] {library_name} | Finished item processing | Checked: {checked} | Metadata created: {created} | Updated: {updated} | Partial: {partial} | Metadata failures: {failed}",
        "processing_library_items": "[Inventory] {library_name} | Available: {library_items} | Selected: {total_items} | Scan: {scan_mode}",
        "processing_failed_parse_yaml": "[Metadata] Kometa YAML | Failed to parse | Destination: {output_path} | Error: {error}",
        "processing_metadata_saved": "[Metadata] {library_name} | Saved Kometa YAML | Destination: {output_path} | Changed items: {changed_items} | Normalized entries: {normalized_entries}",
        "processing_cache_saved": "[Processing] Cache files saved.",
        "processing_failed_write_metadata": "[Metadata] {library_name} | Failed to write Kometa YAML | Destination: {output_path} | Error: {error}",
        "processing_metadata_dry_run": "[Dry Run] [Metadata] {library_name} | Evaluated Kometa YAML | No file written",
        "processing_episode_policy_hold": "[Recovery] {library_name} | {full_title} | {episode} | Plex metadata held by policy | Reasons: {reasons}",
        "processing_failed_library": "[Processing] Failed to process library '{library_name}': {error}",
        "processing_selection_reason": "[Processing] Selected {title} (rating key {rating_key}) from {library_name} | Cause: {causes} | Work: {work}",
        "processing_selection_summary": "[Processing] Selection summary for {library_name} | Selected: {selected} | Unchanged/not due: {skipped} | Causes: {causes}",
        "processing_ambiguous_editions": "[Processing] Unsafe duplicate editions in '{library_name}': {description}",
        "processing_ambiguous_editions_allowed": "[Processing] Ambiguous editions allowed in '{library_name}': {description}",
    }
    levels = {
        "processing_no_item": "warning",
        "processing_unsupported_type": "warning",
        "processing_library_finished": "info",
        "processing_library_items": "info",
        "processing_failed_parse_yaml": "error",
        "processing_metadata_saved": "info",
        "processing_cache_saved": "debug",
        "processing_failed_write_metadata": "error",
        "processing_metadata_dry_run": "info",
        "processing_failed_library": "error",
        "processing_selection_reason": "info",
        "processing_selection_summary": "info",
        "processing_ambiguous_editions": "error",
        "processing_ambiguous_editions_allowed": "warning",
    }
    msg = messages.get(event, "[Processing] Unknown event")
    msg = _format_event_message(msg, kwargs, logger, "Processing")
    level = levels.get(event, "info")
    getattr(logger, level)(msg)

def log_builder_event(event, logger=None, **kwargs):
    logger = kwargs.get("logger") or logging.getLogger()
    kwargs.setdefault("provider", "TMDb")
    messages = {
        "builder_missing_tmdb_and_imdb_id": "[Identity] {media_type} | {full_title} | Missing required external ID | Expected: TMDb or IMDb",
        "builder_missing_tvdb_id_and_tmdb_id": "[Identity] {media_type} | {full_title} | Missing required external ID | Expected: TVDb or TMDb",
        "builder_missing_tvdb_id_and_imdb_id": "[Identity] {media_type} | {full_title} | Kometa metadata skipped | No TVDb or IMDb match ID | Enabled artwork checks continue",
        "builder_no_tmdb_id": "[Identity] {media_type} | {full_title} | TMDb identity unresolved | Action: Skipped",
        "builder_invalid_tmdb_id": "[Identity] {media_type} | {full_title} | TMDb resource unavailable | Action: Skipped",
        "builder_tmdb_id_recovered": "[Identity] {media_type} | {full_title} | Recovered stale TMDb identity | Old: {old_id} | New: {new_id}",
        "builder_tmdb_identity_mismatch": "[Identity] {media_type} | {full_title} | Rejected TMDb identity | Reason: {reason}",
        "builder_tmdb_identity_warning": "[Identity] {media_type} | {full_title} | Identity requires review | Reason: {reason}",
        "builder_tmdb_identity_alias": "[Identity] {media_type} | {full_title} | Accepted alias | Reason: {reason}",
        "builder_no_tmdb_season_data": "[Metadata] {media_type} | {full_title} | Season {season_number} unavailable from TMDb | Existing values preserved",
        "builder_episode_group_fallback": "[Mapping] {media_type} | {full_title} | Applied alternate episode ordering | TMDb group: {group_id}",
        "builder_split_series_mapping": "[Mapping] {media_type} | {full_title} | Applied cross-provider season mapping | Plex seasons: {seasons}",
        "builder_split_series_show_preserved": "[Mapping] {media_type} | {full_title} | Preserved top-level metadata and artwork | Season and episode updates remain enabled",
        "builder_episode_overrides": "[Mapping] {media_type} | {full_title} | Applied episode-number overrides | Count: {count}",
        "builder_episode_metadata_pending": "[Metadata] {media_type} | {full_title} | Episode metadata pending from TMDb | Count: {count} | Episodes: {episodes} | Existing values preserved",
        "builder_episode_rows_conflicting": "[Mapping] {media_type} | {full_title} | Conflicting TMDb episode records | Count: {count} | Episodes: {episodes} | Existing values preserved",
        "builder_episode_order_unresolved": "[Mapping] {media_type} | {full_title} | Episode mapping unresolved | Count: {count} | Episodes: {episodes} | Existing values preserved",
        "builder_metadata_diagnostics": "[Metadata] {media_type} | {full_title} | Diagnostics: {diagnostics}",
        "builder_no_metadata_changes": "[Metadata] Kometa | {media_type} | {full_title} | Unchanged | Field coverage: {percent}% | Missing fields: {incomplete_percent}%",
        "build_metadata_changed": "[Metadata] Kometa | {media_type} | {full_title} | Prepared update | Field coverage: {percent}% | TMDb ID: {tmdb_id} | Changes: {changes}",
        "builder_no_existing_metadata": "[Metadata] Kometa | {media_type} | {full_title} | Prepared new entry | TMDb ID: {tmdb_id}",
        "builder_plex_candidate_ready": "[Metadata] Plex | {full_title} | Prepared TMDb candidate | Field coverage: {percent}% | Missing fields: {incomplete_percent}%",
        "builder_dry_run_metadata": "[Dry Run] [Metadata] {media_type} | {full_title} | Would evaluate metadata",
        "builder_metadata_cached": "[Cache] {media_type} | {full_title} | Updated metadata state | Key: {cache_key}",
        "builder_dry_run_asset": "[Dry Run] [Artwork] {media_type} | {full_title} | Would evaluate {asset_type}",
        "builder_dry_run_asset_selected": "[Dry Run] [Artwork] {media_type} | {full_title} | Selected {asset_type} | Source: {provider} | {source_path}",
        "builder_artwork_language_fallback": "[Artwork] {media_type} | {full_title} | Selected unrestricted-language {asset_type} | Source: {provider} | Language: {language}",
        "builder_reusing_shared_asset": "[Artwork] {media_type} | {full_title} | Reused shared {asset_type} | Source: {provider} | Destination: {destination}",
        "builder_asset_ownership_adopted": "[Artwork] {media_type} | {full_title} | Adopted existing {asset_type} | Source: {provider} | Exact source matched without rewriting",
        "builder_artwork_source_cooldown": "[Artwork] {media_type} | {full_title} | Kept local {asset_type} while its replacement source is on cooldown",
        "builder_preserving_existing_asset": "[Artwork] {media_type} | {full_title} | Preserved {asset_type} | Destination: {destination} | Reason: {reason}",
        "builder_asset_destination_collision": "[Artwork] {media_type} | {full_title} | Refused {asset_type} destination collision | Destination: {destination} | Owner: {owner}",
        "builder_no_asset_path": "[Artwork] {media_type} | {full_title} | Missing {asset_type} destination | Detail: {extra}",
        "builder_no_suitable_asset": "[Artwork] {media_type} | {full_title} | Missing {asset_type} | No provider candidate was available{extra}",
        "builder_downloading_asset": "[Artwork] {media_type} | {full_title} | Downloaded {asset_type} | Source: {provider} | Size: {filesize}",
        "builder_asset_download_failed": "[Artwork] {media_type} | {full_title} | Failed {asset_type} | Source: {provider} | HTTP: {status} | {error}",
        "builder_asset_upgraded": "[Artwork] {media_type} | {full_title} | Upgraded {asset_type} | Source: {provider} | Size: {filesize} | {reason}",
        "builder_force_upgrade_stale": "[Artwork] {media_type} | {full_title} | Stale {asset_type} selected for upgrade | Size: {filesize} | Last upgrade: {last_upgraded} | Age days: {stale_days}",
        "builder_already_up_to_date": "[Artwork] {media_type} | {full_title} | Unchanged {asset_type} | Size: {filesize}",
        "builder_no_upgrade_needed": "[Artwork] {media_type} | {full_title} | Unchanged {asset_type} | Size: {filesize}",
        "builder_quality_guard_rejected": "[Artwork] {media_type} | {full_title} | Preserved {asset_type} | Candidate score: {new_quality_score} | Existing score: {existing_quality_score} | Quality delta: {quality_delta}",
        "builder_tmdb_canonical_pending": "[Artwork] {media_type} | {full_title} | Preserved {asset_type} | TMDb canonical change awaiting confirmation | Observations: {canonical_observations}/2",
        "builder_stale_candidate_downgrade": "[Artwork] {media_type} | {full_title} | Preserved higher-quality {asset_type} | Reason: Replacement candidate scored lower",
        "builder_no_image_for_compare": "[Artwork] {media_type} | {full_title} | Image comparison unavailable | Detail: {extra}",
        "builder_error_image_compare": "[Artwork] {media_type} | {full_title} | Image comparison failed | Detail: {extra} | Error: {error}",
        "builder_dry_run_asset_season": "[Dry Run] [Artwork] {media_type} | {full_title} | Would evaluate Season {season_number} {asset_type}",
        "builder_no_asset_path_season": "[Artwork] {media_type} | {full_title} | Missing Season {season_number} poster destination",
        "builder_no_season_details": "[Artwork] {media_type} | {full_title} | Season {season_number} details unavailable",
        "builder_no_suitable_asset_season": "[Artwork] {media_type} | {full_title} Season {season_number} | Missing {asset_type} | No provider candidate was available",
        "builder_downloading_asset_season": "[Artwork] {media_type} | {full_title} Season {season_number} | Downloaded {asset_type} | Source: {provider} | Size: {filesize}",
        "builder_asset_download_failed_season": "[Artwork] {media_type} | {full_title} Season {season_number} | Failed {asset_type} | Source: {provider} | HTTP: {status} | {error}",
        "builder_asset_upgraded_season": "[Artwork] {media_type} | {full_title} Season {season_number} | Upgraded {asset_type} | Source: {provider} | Size: {filesize} | {reason}",
        "builder_force_upgrade_stale_season": "[Artwork] {media_type} | {full_title} | Season {season_number} poster selected for stale upgrade | Size: {filesize} | Last upgrade: {last_upgraded} | Age days: {stale_days}",
        "builder_already_up_to_date_season": "[Artwork] {media_type} | {full_title} | Unchanged Season {season_number} {asset_type} | Size: {filesize}",
        "builder_no_upgrade_needed_season": "[Artwork] {media_type} | {full_title} | Unchanged Season {season_number} {asset_type} | Size: {filesize}",
        "builder_quality_guard_rejected_season": "[Artwork] {media_type} | {full_title} | Preserved Season {season_number} {asset_type} | Candidate score: {new_quality_score} | Existing score: {existing_quality_score} | Quality delta: {quality_delta}",
        "builder_tmdb_canonical_pending_season": "[Artwork] {media_type} | {full_title} | Preserved Season {season_number} {asset_type} | TMDb canonical change awaiting confirmation | Observations: {canonical_observations}/2",
        "builder_stale_candidate_downgrade_season": "[Artwork] {media_type} | {full_title} | Preserved higher-quality Season {season_number} {asset_type} | Reason: Replacement candidate scored lower",
        "builder_no_image_for_compare_season": "[Artwork] {media_type} | {full_title} | Season {season_number} image comparison unavailable",
        "builder_error_image_compare_season": "[Artwork] {media_type} | {full_title} | Season {season_number} image comparison failed | Error: {error}",
    }
    levels = {
        "builder_missing_tmdb_and_imdb_id": "warning",
        "builder_missing_tvdb_id_and_tmdb_id": "warning",
        "builder_missing_tvdb_id_and_imdb_id": "warning",
        "builder_no_tmdb_id": "warning",
        "builder_invalid_tmdb_id": "warning",
        "builder_tmdb_id_recovered": "warning",
        "builder_tmdb_identity_mismatch": "error",
        "builder_tmdb_identity_warning": "warning",
        "builder_tmdb_identity_alias": "debug",
        "builder_no_tmdb_season_data": "warning",
        "builder_episode_group_fallback": "debug",
        "builder_split_series_mapping": "debug",
        "builder_split_series_show_preserved": "debug",
        "builder_episode_overrides": "debug",
        "builder_episode_metadata_pending": "debug",
        "builder_episode_rows_conflicting": "debug",
        "builder_episode_order_unresolved": "debug",
        "builder_metadata_diagnostics": "debug",
        "builder_no_metadata_changes": "debug",
        "builder_no_existing_metadata": "debug",
        "build_metadata_changed": "debug",
        "builder_plex_candidate_ready": "debug",
        "builder_dry_run_metadata": "info",
        "builder_metadata_cached": "debug",
        "builder_dry_run_asset": "info",
        "builder_dry_run_asset_selected": "debug",
        "builder_artwork_language_fallback": "debug",
        "builder_reusing_shared_asset": "debug",
        "builder_asset_ownership_adopted": "debug",
        "builder_preserving_existing_asset": "warning",
        "builder_asset_destination_collision": "error",
        "builder_no_asset_path": "error",
        "builder_no_suitable_asset": "debug",
        "builder_downloading_asset": "debug",
        "builder_asset_download_failed": "debug",
        "builder_asset_upgraded": "debug",
        "builder_force_upgrade_stale": "debug",
        "builder_already_up_to_date": "debug",
        "builder_no_upgrade_needed": "debug",
        "builder_quality_guard_rejected": "debug",
        "builder_tmdb_canonical_pending": "debug",
        "builder_stale_candidate_downgrade": "warning",
        "builder_no_image_for_compare": "warning",
        "builder_error_image_compare": "error",
        "builder_dry_run_asset_season": "info",
        "builder_no_asset_path_season": "warning",
        "builder_no_season_details": "debug",
        "builder_no_suitable_asset_season": "debug",
        "builder_downloading_asset_season": "debug",
        "builder_asset_download_failed_season": "debug",
        "builder_asset_upgraded_season": "debug",
        "builder_force_upgrade_stale_season": "debug",
        "builder_already_up_to_date_season": "debug",
        "builder_no_upgrade_needed_season": "debug",
        "builder_quality_guard_rejected_season": "debug",
        "builder_tmdb_canonical_pending_season": "debug",
        "builder_stale_candidate_downgrade_season": "warning",
        "builder_no_image_for_compare_season": "warning",
        "builder_error_image_compare_season": "error",
    }
    if "filesize" in kwargs and isinstance(kwargs["filesize"], (int, float)):
            kwargs["filesize"] = human_readable_size(kwargs["filesize"])
            
    if event == "builder_asset_upgraded":
        status_code = kwargs.get("status_code")
        context = kwargs.get("context", {})
        if status_code == "UPGRADE_VOTES":
            reason = f"Provider score: {context.get('new_votes')} (Cached: {context.get('cached_votes')})"
        elif status_code == "UPGRADE_STRICT":
            reason = f"Provider score: {context.get('new_votes')} (Cached: {context.get('cached_votes')}, Threshold: {context.get('vote_threshold')})"
        elif status_code == "UPGRADE_THRESHOLD":
            reason = f"Provider score: {context.get('new_votes')} (Threshold: {context.get('vote_threshold')})"
        elif status_code == "UPGRADE_RELAXED":
            reason = f"Provider score: {context.get('new_votes')} (Relaxed: {context.get('vote_relaxed')})"
        elif status_code == "UPGRADE_DIMENSIONS":
            reason = f"Candidate dimensions: {context.get('new_width')}x{context.get('new_height')}, Existing: {context.get('existing_width', '?')}x{context.get('existing_height', '?')}"
        elif status_code == "UPGRADE_QUALITY":
            reason = f"Quality score: {context.get('new_quality_score')} (Existing: {context.get('existing_quality_score')}, Delta: {context.get('quality_delta')})"
        elif status_code == "UPGRADE_TMDB_CANONICAL":
            reason = "TMDb canonical change confirmed"
        else:
            reason = ""
        kwargs["reason"] = reason
    if event == "builder_asset_upgraded_season":
        status_code = kwargs.get("status_code")
        context = kwargs.get("context", {})
        if status_code == "UPGRADE_VOTES_SEASON":
            reason = f"Provider score: {context.get('new_votes')} (Cached: {context.get('cached_votes')})"
        elif status_code == "UPGRADE_ZERO_VOTE_SEASON":
            reason = f"(Cached: {context.get('cached_votes')}) Upgrade dimensions {context.get('new_width')}x{context.get('new_height')}"
        elif status_code == "UPGRADE_STRICT_SEASON":
            reason = f"Provider score: {context.get('new_votes')} (Cached: {context.get('cached_votes')}, Threshold: {context.get('vote_threshold')})"
        elif status_code == "UPGRADE_THRESHOLD_SEASON":
            reason = f"Provider score: {context.get('new_votes')} (Threshold: {context.get('vote_threshold')})"
        elif status_code == "UPGRADE_RELAXED_SEASON":
            reason = f"Provider score: {context.get('new_votes')} (Relaxed: {context.get('vote_relaxed')})"
        elif status_code == "UPGRADE_DIMENSIONS_SEASON":
            reason = f"Candidate dimensions: {context.get('new_width')}x{context.get('new_height')}, Existing: {context.get('existing_width', '?')}x{context.get('existing_height', '?')}"
        elif status_code == "UPGRADE_QUALITY_SEASON":
            reason = f"Quality score: {context.get('new_quality_score')} (Existing: {context.get('existing_quality_score')}, Delta: {context.get('quality_delta')})"
        elif status_code == "UPGRADE_TMDB_CANONICAL_SEASON":
            reason = "TMDb canonical change confirmed"
        else:
            reason = ""
        kwargs["reason"] = reason
        
    msg = messages.get(event, "[Builder] Unknown event")
    msg = _format_event_message(msg, kwargs, logger, "Builder")
    level = "debug" if kwargs.get("cached_quality_rejection") else levels.get(event, "info")
    notices = _item_notices.get()
    if notices is not None and level in {"warning", "error"}:
        prefix, _, remainder = msg.partition("] ")
        parts = remainder.split(" | ", 2)
        details = tuple(parts[-1].split(" | "))
        cause = {
            "builder_tmdb_identity_mismatch": "TMDb identity rejected",
            "builder_tmdb_identity_warning": "TMDb identity requires review",
            "builder_tmdb_id_recovered": "Stale TMDb identity recovered",
            "builder_no_tmdb_season_data": "TMDb season unavailable",
            "builder_asset_destination_collision": "Artwork destination collision",
        }.get(event, log_code_label(event.removeprefix("builder_")))
        add_item_notice(level, cause, f"{prefix[1:]} · {details[0]}", *details[1:])
    else:
        getattr(logger, level)(msg)


def log_asset_status(
    status_code, *, media_type, asset_type, full_title, filesize=None, 
    error=None, extra=None, season_number=None, context=None
):
    event_map = {
        "FORCE_UPGRADE_STALE": "builder_force_upgrade_stale",
        "ALREADY_UP_TO_DATE": "builder_already_up_to_date",
        "NO_UPGRADE_NEEDED": "builder_no_upgrade_needed",
        "ARTWORK_SOURCE_COOLDOWN": "builder_artwork_source_cooldown",
        "QUALITY_GUARD_REJECTED": "builder_quality_guard_rejected",
        "TMDB_CANONICAL_CHANGE_PENDING": "builder_tmdb_canonical_pending",
        "STALE_CANDIDATE_DOWNGRADE": "builder_stale_candidate_downgrade",
        "NO_IMAGE_FOR_COMPARE": "builder_no_image_for_compare",
        "ERROR_IMAGE_COMPARE": "builder_error_image_compare",
        "FORCE_UPGRADE_STALE_SEASON": "builder_force_upgrade_stale_season",
        "ALREADY_UP_TO_DATE_SEASON": "builder_already_up_to_date_season",
        "NO_UPGRADE_NEEDED_SEASON": "builder_no_upgrade_needed_season",
        "QUALITY_GUARD_REJECTED_SEASON": "builder_quality_guard_rejected_season",
        "TMDB_CANONICAL_CHANGE_PENDING_SEASON": "builder_tmdb_canonical_pending_season",
        "STALE_CANDIDATE_DOWNGRADE_SEASON": "builder_stale_candidate_downgrade_season",
        "NO_IMAGE_FOR_COMPARE_SEASON": "builder_no_image_for_compare_season",
        "ERROR_IMAGE_COMPARE_SEASON": "builder_error_image_compare_season",
    }
    event = event_map.get(status_code)
    if not event:
        return
    kwargs = {
        "media_type": media_type,
        "asset_type": asset_type,
        "full_title": full_title,
    }
    if filesize is not None:
        kwargs["filesize"] = filesize
    if error is not None:
        kwargs["error"] = error
    if extra is not None:
        kwargs["extra"] = extra
    if status_code.startswith("QUALITY_GUARD_REJECTED"):
        comparison = context or {}
        kwargs.update(
            new_quality_score=comparison.get("new_quality_score", "?"),
            existing_quality_score=comparison.get("existing_quality_score", "?"),
            quality_delta=comparison.get("quality_delta", "?"),
        )
    if status_code.startswith("TMDB_CANONICAL_CHANGE_PENDING"):
        kwargs["canonical_observations"] = (context or {}).get(
            "canonical_observations", 0
        )
    if season_number is not None:
        kwargs["season_number"] = season_number
    if (context or {}).get("cached_quality_rejection"):
        kwargs["cached_quality_rejection"] = True
    log_builder_event(event, **kwargs)


def _metadata_change_details(changes, *, limit=5):
    """Summarize nested metadata diff paths without exposing metadata values."""
    paths = [str(change) for change in (changes or []) if str(change).strip()]
    labels = []
    for path in paths:
        tokens = [
            token
            for token in re.findall(r"\['([^']+)'\]", path)
            if not token.lstrip("-").isdigit()
        ]
        if not tokens:
            label = path
        elif tokens[0] == "seasons" and "episodes" in tokens:
            label = f"episode {tokens[-1]}"
        elif tokens[0] == "seasons" and len(tokens) > 1:
            label = f"season {tokens[-1]}"
        else:
            label = ".".join(tokens)
        if label not in labels:
            labels.append(label)
    visible = labels[: max(1, int(limit))]
    if len(labels) > len(visible):
        visible.append(f"+{len(labels) - len(visible)} more")
    return format_fields(
        ("Changed fields", ", ".join(visible) or "Unknown"),
        ("Field changes", len(paths)),
    )


def log_block(logger, component, title, lines, *, level="info"):
    """Emit an indivisible section with indented, searchable continuation lines."""
    message = f"[{component}] {title}"
    message += "".join(f"\n    {line}" for row in lines for line in row.split("\n"))
    getattr(logger, level)(message)


def log_item_outcomes(
    library_name,
    full_title,
    stats,
    feature_flags,
    *,
    logger=None,
    rating_key=None,
    work=None,
    notices=None,
):
    """Render one completion block, with action-specific visibility."""
    logger = logger or logging.getLogger()
    feature_flags = feature_flags or {}
    stats = stats or {}
    threshold = getattr(logger, "getEffectiveLevel", lambda: logging.DEBUG)()
    debug = threshold <= logging.DEBUG
    levels = {"debug": logging.DEBUG, "info": logging.INFO, "warning": logging.WARNING, "error": logging.ERROR}
    rows: dict[str, list[str]] = {level: [] for level in levels}
    categories = set()

    def add(level, label, details):
        if levels[level] >= threshold:
            rows[level].append(f"{label}  {details}")

    attempt_status_labels = {
        "no_candidates": "no candidates",
        "no_candidate": "no explicit season thumb",
        "reserve": "below requirements",
        "selected": "selected",
        "selected_best_available": "selected as best available",
        "selected_missing_only_relaxed": "selected by missing-only relaxation",
    }

    def describe_attempts(attempts):
        return ", ".join(
            f"{attempt.get('provider', 'Unknown')}: "
            f"{attempt_status_labels.get(attempt.get('status'), log_code_label(attempt.get('status') or 'unknown'))}"
            for attempt in attempts
        )

    def emit(
        component,
        subject,
        action,
        source,
        target,
        detail=None,
        level=None,
    ):
        if action is None:
            return
        label = subject.capitalize() if subject else component
        if action == "not_due":
            add("debug", label, "Not scheduled")
            return
        outcome = {
            "downloaded": "Created" if component == "Metadata" else "Downloaded",
            "upgraded": "Updated" if component == "Metadata" else "Upgraded",
            "adopted": "Adopted",
            "skipped": "Unchanged",
            "preserved": "Preserved",
            "policy_preserved": "Policy preserved",
            "policy_missing": "Policy-preserved missing",
            "missing": "Missing",
            "failed": "Failed",
            "deferred": "Deferred",
            "partial": "Partial update",
        }.get(action, log_code_label(action))
        level = level or {
            "failed": "error", "missing": "warning", "policy_missing": "warning",
            "deferred": "warning", "partial": "warning", "skipped": "debug",
            "preserved": "debug", "policy_preserved": "debug",
        }.get(action, "info")
        provider = f" · {source} → {target}" if source != "None" else f" · Destination: {target}"
        if level in {"warning", "error"}:
            reason = (stats.get("metadata_failure_reason") or "").split(": ", 1)[0]
            if not subject and reason in {
                "Episode mapping unresolved", "Conflicting TMDb episode records",
                "Plex metadata API failures", "TMDb details unavailable",
            }:
                categories.add((level, reason))
            else:
                categories.add((level, f"{label} · {outcome}"))
        add(level, label, outcome + provider)
        for line in detail or ():
            add(level, "  ", line)

    metadata_action = stats.get("metadata_action")
    if metadata_action == "not_due":
        add("debug", "Metadata", "Not scheduled")
    else:
        mode = "Plex" if feature_flags.get("plex_metadata", False) else "Kometa YAML"
        coverage_value = None
        try:
            coverage_value = float(stats.get("percent"))
            completeness = f"{coverage_value:g}%"
        except (TypeError, ValueError):
            completeness = "unknown"
        details = [f"Field coverage: {completeness}"]
        try:
            missing = f"{float(stats.get('incomplete_percent')):g}%"
        except (TypeError, ValueError):
            missing = "unknown"
        details.append(f"Missing fields: {missing}")
        if stats.get("metadata_episodes_held"):
            details.append(f"Episodes held: {stats['metadata_episodes_held']}")
            details.append(f"Episodes updated: {stats.get('metadata_episodes_updated', 0)}")
        if stats.get("metadata_recovery_only"):
            details = [value for value in details if not value.endswith(": unknown")]
            details.append("Scope: Queued episode recovery")
        if stats.get("metadata_failure_reason"):
            details[0:0] = [
                f"Reason: {reason}" for reason in stats["metadata_failure_reason"].split(" | ")
            ]
        if (
            metadata_action == "upgraded"
            and not feature_flags.get("plex_metadata", False)
        ):
            details[0:0] = _metadata_change_details(stats.get("metadata_changes")).split(" | ")
        if feature_flags.get("plex_metadata", False):
            details.append(f"API batches: {int(stats.get('plex_metadata_writes', 0))}")
        coverage_transition = stats.get("metadata_coverage_transition")
        previous_coverage = stats.get("metadata_previous_percent")
        if (
            coverage_transition in {"improved", "regressed", "new_episodes", "lower_source_coverage"}
            and previous_coverage is not None
            and coverage_value is not None
        ):
            try:
                details.append(
                    "Coverage change: "
                    f"{float(previous_coverage):g}% → {float(coverage_value):g}%"
                )
            except (TypeError, ValueError):
                pass
        elif coverage_transition == "first_incomplete":
            details.append("Status: First incomplete observation")
        metadata_level = None
        if metadata_action != "failed":
            if coverage_transition == "regressed":
                metadata_level = "warning"
                details.append("Status: Field coverage regressed")
                lost_fields = (stats.get("kometa_coverage_delta") or {}).get("lost_fields", 0)
                if lost_fields:
                    details.append(f"Previously populated fields removed: {lost_fields}")
            elif coverage_transition == "new_episodes":
                count = stats["kometa_coverage_delta"]["new_episodes"]
                details.append(f"Status: New episodes added with incomplete coverage ({count})")
            elif coverage_transition == "lower_source_coverage":
                details.append("Status: Lower source coverage, existing output retained")
            elif metadata_action == "skipped" and coverage_transition in {
                "improved",
                "first_incomplete",
            }:
                metadata_level = "info"
        emit(
            "Metadata",
            None,
            metadata_action,
            "TMDb",
            mode,
            details,
            level=metadata_level,
        )

    providers = stats.get("artwork_providers") or {}
    artwork_target = (
        "Plex local media"
        if feature_flags.get("mode") == "plex"
        else "Kometa assets"
    )

    def provider_label(provider_value, action):
        provider_key = str(provider_value or "")
        known = {
            "tmdb": "TMDb",
            "fanart": "Fanart.tv",
            "plex": "Plex",
        }.get(provider_key)
        if known:
            return known
        if action in {"skipped", "preserved", "policy_preserved"}:
            return "Existing"
        return "None"

    for asset, action_key in (
        ("poster", "poster_action"),
        ("background", "background_action"),
    ):
        action = stats.get(action_key)
        provider = provider_label(providers.get(asset), action)
        stage = str(
            (stats.get("artwork_selection_stages") or {}).get(asset) or ""
        )
        detail = {
            "missing_only_relaxed": "Selection: Automatic missing-only relaxation",
            "missing_only_download_failover": (
                "Selection: Missing-only download failover"
            ),
        }.get(stage)
        attempts = (stats.get("artwork_provider_attempts") or {}).get(asset)
        extra = [detail] if detail else []
        if attempts and (debug or action in {"missing", "deferred", "failed"} or provider in {"Fanart.tv", "Plex"}):
            extra.append("Provider attempts: " + describe_attempts(attempts))
        emit("Artwork", asset, action, provider, artwork_target, extra)

    season_actions = stats.get("season_poster_actions") or {}
    if season_actions:
        action_counts: dict[str, int] = {}
        action_seasons: dict[str, list[object]] = {}
        provider_counts: dict[str, int] = {}
        changed_by_provider: dict[str, list[object]] = {}
        season_providers = stats.get("season_artwork_providers") or {}
        for season_number, action in season_actions.items():
            action_counts[action] = action_counts.get(action, 0) + 1
            action_seasons.setdefault(action, []).append(season_number)
            if action == "not_due":
                continue
            provider_value = season_providers.get(season_number)
            if provider_value is None:
                provider_value = season_providers.get(str(season_number))
            label = provider_label(provider_value, action)
            provider_counts[label] = provider_counts.get(label, 0) + 1
            if action in {"downloaded", "upgraded", "adopted"} and label != "None":
                changed_by_provider.setdefault(label, []).append(season_number)
        if debug or set(action_counts) != {"not_due"}:
            action_labels = {
                "downloaded": "Downloaded",
                "upgraded": "Upgraded",
                "adopted": "Adopted",
                "skipped": "Unchanged",
                "not_due": "Not due",
                "preserved": "Preserved",
                "policy_preserved": "Policy preserved",
                "policy_missing": "Policy-preserved missing",
                "missing": "Missing",
                "failed": "Failed",
                "deferred": "Deferred",
            }

            def format_season_label(value):
                if value is None:
                    return "unknown"
                try:
                    return f"S{int(value):02d}"
                except (TypeError, ValueError):
                    return str(value)

            def season_sort_key(value):
                if value is None:
                    return (-1, "")
                try:
                    return (0, int(value))
                except (TypeError, ValueError):
                    return (1, str(value))

            def season_references(seasons, *, limit=8):
                values = sorted(seasons, key=season_sort_key)
                labels = [format_season_label(value) for value in values[:limit]]
                if len(values) > limit:
                    labels.append(f"+{len(values) - limit} more")
                return ", ".join(labels)

            traced_actions = {
                "downloaded",
                "upgraded",
                "adopted",
                "preserved",
                "policy_missing",
                "missing",
                "deferred",
                "failed",
            }
            action_order = (
                "downloaded",
                "upgraded",
                "adopted",
                "skipped",
                "not_due",
                "preserved",
                "policy_preserved",
                "policy_missing",
                "missing",
                "deferred",
                "failed",
            )
            action_detail = [
                f"{action_labels.get(name, name.title())}: "
                + (f"{action_counts[name]} [{season_references(action_seasons[name])}]" if name in traced_actions else str(action_counts[name]))
                for name in action_order if name in action_counts
            ]
            missing_details = []
            season_attempts = stats.get("season_artwork_attempts") or {}
            for season_number, action in sorted(
                season_actions.items(),
                key=lambda value: season_sort_key(value[0]),
            ):
                if action != "missing":
                    continue
                attempts = season_attempts.get(season_number)
                if attempts is None:
                    attempts = season_attempts.get(str(season_number), [])
                attempt_text = describe_attempts(attempts)
                missing_details.append(
                    f"{format_season_label(season_number)} "
                    f"({attempt_text or 'provider attempts unavailable'})"
                )
            quiet_actions = set(action_counts).issubset(
                {"skipped", "not_due", "preserved", "policy_preserved"}
            )
            season_stages = stats.get("season_artwork_selection_stages") or {}
            relaxed_count = sum(
                (
                    season_stages.get(number)
                    if season_stages.get(number) is not None
                    else season_stages.get(str(number))
                )
                == "missing_only_relaxed"
                for number in season_actions
            )
            if relaxed_count:
                action_detail.append(f"Automatic relaxation: {relaxed_count}")
            failover_count = sum(
                (
                    season_stages.get(number)
                    if season_stages.get(number) is not None
                    else season_stages.get(str(number))
                )
                == "missing_only_download_failover"
                for number in season_actions
            )
            if failover_count:
                action_detail.append(f"Download failover: {failover_count}")
            level = (
                "error" if action_counts.get("failed")
                else "warning" if {"missing", "policy_missing", "deferred"} & action_counts.keys()
                else "debug" if quiet_actions else "info"
            )
            for action in {"missing", "policy_missing", "deferred", "failed"} & action_counts.keys():
                categories.add(("error" if action == "failed" else "warning", f"Season posters · {action_labels[action]}"))
            add(level, "Season posters", f"Destination: {artwork_target}")
            for detail in action_detail:
                add(level, "  ", detail)
            if provider_counts:
                add(level, "  ", "Sources: " + ", ".join(f"{label} ({count})" for label, count in sorted(provider_counts.items())))
            for source, seasons in sorted(changed_by_provider.items()):
                add(level, "  ", f"{source} supplied: {season_references(seasons)}")
            for detail in missing_details:
                add(level, "  ", f"Missing seasons: {detail}")
            if debug:
                for season_number in sorted(season_actions, key=season_sort_key):
                    attempts = season_attempts.get(season_number) or season_attempts.get(str(season_number))
                    if attempts and season_actions[season_number] != "missing":
                        add("debug", "  ", f"{format_season_label(season_number)} provider attempts: {describe_attempts(attempts)}")

    file_counts = stats.get("artwork_file_counts") or {}
    if file_counts.get("absent") or file_counts.get("unreadable"):
        categories.add(("warning", "Artwork destinations could not be verified"))
        add("warning", "Artwork destinations", "Some expected files could not be verified")
        for key in ("expected", "present", "absent", "unreadable"):
            add("warning", "  ", f"{key.capitalize()}: {file_counts.get(key, 0)}")
    if debug:
        if work:
            add("debug", "Work reason", work)
        for asset in stats.get("storage_files", ()):
            add("debug", "Local file", f"{asset['path']} ({human_readable_size(asset['bytes'])})")
    notices = notices or {}
    categories.update((level, cause) for level, cause, _ in notices)
    identity = f"{library_name} · {full_title}"
    if rating_key is not None:
        identity += f" · Plex rating key: {rating_key}"
    record_item_notices(identity, categories)
    ordered = []
    severity = "debug"
    for level in ("debug", "info", "warning", "error"):
        if levels[level] < threshold:
            continue
        extra = list(item_notice_lines(notices, level))
        if rows[level] or extra:
            severity = level
            if level in {"warning", "error"}:
                ordered.append("Warnings" if level == "warning" else "Errors")
                ordered.extend("  " + row for row in (*rows[level], *extra))
            else:
                ordered.extend(rows[level])
    if ordered:
        log_block(logger, "Item", identity, ordered, level=severity)


def log_artwork_gap_snapshot(logger, snapshot, report_path):
    """Log durable artwork-gap visibility without repeating every open item."""
    snapshot = snapshot or {}
    summary = snapshot.get("summary") or {}
    artwork_open = int(summary.get("artwork_open") or 0)
    message = (
        "[Diagnostics] Artwork gaps | "
        f"Current run: {int(summary.get('artwork_current_run') or 0)} | "
        f"Carried forward: {int(summary.get('artwork_carried_forward') or 0)} | "
        f"Open: {artwork_open} | "
        f"Not due: {int(summary.get('artwork_not_due') or 0)} | "
        f"Resolved history: {int(summary.get('artwork_resolved') or 0)} | "
        f"Report: {report_path}"
    )
    (logger.warning if artwork_open else logger.info)(message)
    for library, values in (snapshot.get("libraries") or {}).items():
        library_open = int(values.get("open") or 0)
        level = logger.warning if library_open else logger.info
        level(
            "[Artwork] %s | Persistent gaps | Open: %d | Current run: %d | "
            "Carried forward: %d | Not due: %d",
            library,
            library_open,
            int(values.get("current_run") or 0),
            int(values.get("carried_forward") or 0),
            int(values.get("not_due") or 0),
        )


def log_cleanup_event(event, logger=None, **kwargs):
    logger = kwargs.get("logger") or logger or logging.getLogger()
    messages = {
        "cleanup_start": "[Cleanup] Reconciliation | Starting | Mode: {mode} | Scope: {scope}",
        "cleanup_error": "[Cleanup] Reconciliation | Skipped | Reason: Plex inventory was unavailable",
        "cleanup_unsafe_scope": "[Cleanup] Reconciliation | Skipped | Reason: No fully scanned library type was available",
        "cleanup_incomplete_episode_inventory": "[Cleanup] TV inventory | Skipped | Reason: Season/episode inventory was incomplete | Titles: {titles}",
        "cleanup_skipped_run_scope": "[Cleanup] Reconciliation | Skipped | Reason: {reason}",
        "cleanup_failed_cache": "[Cleanup] State | Failed cache reconciliation | Error: {error}",
        "cleanup_removed_cache_entry": "[Cleanup] State | {key} | Removed cache entry | Reason: Not present in complete Plex inventory",
        "cleanup_removed_orphaned_season_cache": "[Cleanup] State | {show} ({year}) Season {season} | Removed season cache entry | Reason: Not present in complete Plex inventory",
        "cleanup_skipped_plex_mode": "[Cleanup] Plex mode | State-only reconciliation | Kometa YAML and artwork are preserved",
        "cleanup_skipping_nonpreferred": "[Cleanup] Kometa YAML | {filename} | Preserved file | Reason: Outside managed cleanup filenames",
        "cleanup_removed_orphans": "[Cleanup] Kometa YAML | {filename} | Removed {orphans_in_file} title entries | Reason: Not present in complete Plex inventory",
        "cleanup_removed_orphaned_season_yaml": "[Cleanup] Kometa YAML | {show} ({year}) Season {season} | Removed season entry | Reason: Not present in complete Plex inventory",
        "cleanup_removed_orphaned_episode_yaml": "[Cleanup] Kometa YAML | {show} ({year}) S{season}E{episode} | Removed episode entry | Reason: Not present in complete Plex inventory",
        "cleanup_failed_remove_metadata": "[Cleanup] Kometa YAML | {filename} | Failed cleanup | Error: {error}",
        "cleanup_skipping_valid_asset": "[Cleanup] Artwork | {path} | Preserved {description} | Reason: Not an eligible managed orphan",
        "cleanup_preserving_modified_asset": "[Cleanup] Artwork | {path} | Preserved {description} | Reason: {reason}",
        "cleanup_removing_asset": "[Cleanup] Artwork | {path} | Quarantined {description} | Reason: Not present in complete Plex inventory",
        "cleanup_quarantine_purged": "[Cleanup] Quarantine | Purged expired artwork | Records: {count}",
        "cleanup_quarantine_purge_deferred": "[Cleanup] Quarantine | Expired purge deferred | Error: {error}",
        "cleanup_removing_empty_dir": "[Cleanup] Artwork | {parent} | Removed empty managed directory",
        "cleanup_failed_remove_asset": "[Cleanup] Artwork | {path} | Failed to remove {description} | Error: {error}",
        "cleanup_consolidated_removed": "[Cleanup] {summary}",
        "cleanup_dry_run": "[Cleanup] Preview | {path} | Would remove {description} | Reason: Not present in complete Plex inventory",
        "cleanup_dry_run_artwork": "[Cleanup] Preview | {path} | Would quarantine {description} | Reason: Not present in complete Plex inventory",
    }
    levels = {
        "cleanup_start": "info",
        "cleanup_error": "error",
        "cleanup_unsafe_scope": "warning",
        "cleanup_incomplete_episode_inventory": "warning",
        "cleanup_skipped_run_scope": "info",
        "cleanup_failed_cache": "error",
        "cleanup_removed_cache_entry": "debug",
        "cleanup_removed_orphaned_season_cache": "debug",
        "cleanup_skipped_plex_mode": "info",
        "cleanup_skipping_nonpreferred": "debug",
        "cleanup_removed_orphans": "debug",
        "cleanup_removed_orphaned_season_yaml": "debug",
        "cleanup_removed_orphaned_episode_yaml": "debug",
        "cleanup_failed_remove_metadata": "error",
        "cleanup_skipping_valid_asset": "debug",
        "cleanup_preserving_modified_asset": "warning",
        "cleanup_removing_asset": "debug",
        "cleanup_quarantine_purged": "info",
        "cleanup_quarantine_purge_deferred": "warning",
        "cleanup_removing_empty_dir": "debug",
        "cleanup_failed_remove_asset": "warning",
        "cleanup_consolidated_removed": "info",
        "cleanup_dry_run": "info",
        "cleanup_dry_run_artwork": "info",
    }
    
    if event == "cleanup_consolidated_removed" and "removed_summary" in kwargs:
        summary_lines = []
        for (title, year), types in kwargs["removed_summary"].items():
            removed_parts = []
            if types.get("cache"):
                removed_parts.append("cache entry")
            if types.get("yaml"):
                removed_parts.append("Kometa YAML entry")
            actions = []
            if removed_parts:
                actions.append(f"Removed {', '.join(removed_parts)}")
            quarantined = []
            for asset_type in types.get("asset", []):
                quarantined.append(f"managed {asset_type}")
            if quarantined:
                actions.append(f"Quarantined {', '.join(quarantined)}")
            if actions:
                summary_lines.append(
                    f"Inventory | {title} ({year}) | {'; '.join(actions)} "
                    "| Reason: Not present in complete Plex inventory"
                )
        kwargs["summary"] = "\n[Cleanup] ".join(summary_lines)
    
    msg = messages.get(event, "[Cleanup] Unknown event")
    msg = _format_event_message(msg, kwargs, logger, "Cleanup")
    level = levels.get(event, "info")
    if event == "cleanup_consolidated_removed" and "removed_summary" in kwargs:
        for line in msg.splitlines():
            getattr(logger, level)(line)
    else:
        getattr(logger, level)(msg)

def metadata_action_summary(library_summary, feature_flags):
    """Return a mode-specific summary of metadata mutations."""
    feature_flags = feature_flags or {}
    library_summary = library_summary or {}
    if feature_flags.get("plex_metadata", False):
        return (
            "Metadata result | Target: Plex | Changed: "
            f"{library_summary.get('meta_upgraded', 0)} | "
            f"API batches: {library_summary.get('plex_metadata_writes', 0)} | "
            f"Unchanged: {library_summary.get('meta_skipped', 0)} | "
            f"Failed: {library_summary.get('meta_failed', 0)}"
        )
    if feature_flags.get("metadata_basic", False) or feature_flags.get(
        "metadata_enhanced", False
    ):
        return (
            "Metadata result | Target: Kometa YAML | Created: "
            f"{library_summary.get('meta_downloaded', 0)} | "
            f"Updated: {library_summary.get('meta_upgraded', 0)} | "
            f"Unchanged: {library_summary.get('meta_skipped', 0)} | "
            f"Failed: {library_summary.get('meta_failed', 0)}"
        )
    return None


def metadata_schedule_line(library_summary):
    """Return reconciled title-level scheduling for metadata work."""
    return (
        "Metadata schedule | Destinations: "
        f"{library_summary.get('metadata_schedule_destinations', 0)} | "
        f"Due: {library_summary.get('metadata_schedule_due', 0)} | "
        f"Required: {library_summary.get('metadata_schedule_required', 0)} | "
        f"Forced: {library_summary.get('metadata_schedule_forced', 0)} | "
        f"Not due: {library_summary.get('metadata_schedule_not_due', 0)}"
    )


def metadata_coverage_line(library_summary):
    """Return field-coverage outcomes without treating incompleteness as a write."""
    library_summary = library_summary or {}
    complete = int(library_summary.get("metadata_complete", 0) or 0)
    incomplete = int(library_summary.get("metadata_incomplete", 0) or 0)
    evaluated = complete + incomplete
    complete_percent = round(complete * 100 / evaluated, 1) if evaluated else 100.0
    incomplete_percent = round(incomplete * 100 / evaluated, 1) if evaluated else 0.0
    return (
        "Metadata coverage | Evaluated: "
        f"{evaluated} | Meets threshold: {complete} ({complete_percent:g}%) | "
        f"Below threshold: {incomplete} ({incomplete_percent:g}%) | "
        "Improved: "
        f"{int(library_summary.get('metadata_coverage_improved', 0) or 0)} | "
        "Regressed: "
        f"{int(library_summary.get('metadata_coverage_regressed', 0) or 0)} | "
        "First incomplete: "
        f"{int(library_summary.get('metadata_coverage_first_incomplete', 0) or 0)}"
    )


def schedule_reconciliation_warning(library_summary, prefix, scope, label):
    """Return a warning when exclusive schedule states do not reconcile."""
    destinations = int(
        library_summary.get(f"{prefix}_schedule_destinations", 0) or 0
    )
    accounted = sum(
        int(library_summary.get(f"{prefix}_schedule_{state}", 0) or 0)
        for state in ("due", "required", "forced", "not_due")
    )
    if destinations == accounted:
        return None
    return "[Diagnostics] Schedule reconciliation | " + format_fields(
        ("Status", "Mismatch"),
        ("Scope", scope),
        ("Lane", label),
        ("Destinations", destinations),
        ("Accounted", accounted),
        ("Difference", destinations - accounted),
    )


def artwork_schedule_line(library_summary, prefix, label):
    """Return reconciled cadence accounting for one artwork destination type."""
    line = (
        f"{label} schedule | Destinations: "
        f"{library_summary.get(f'{prefix}_schedule_destinations', 0)} | "
        f"Due: {library_summary.get(f'{prefix}_schedule_due', 0)} | "
        f"Required: {library_summary.get(f'{prefix}_schedule_required', 0)} | "
        f"Forced: {library_summary.get(f'{prefix}_schedule_forced', 0)} | "
        f"Not due: {library_summary.get(f'{prefix}_schedule_not_due', 0)}"
    )
    if prefix == "season_poster":
        line += (
            " | Season inventories unavailable: "
            f"{library_summary.get('season_poster_schedule_inventory_unknown', 0)}"
        )
    return line


def artwork_result_line(library_summary, prefix, label, *, policy=False):
    """Return run outcomes for artwork destinations that reached processing."""
    outcome_keys = (
        "downloaded",
        "upgraded",
        "adopted",
        "skipped",
        "preserved",
        "missing",
        "deferred",
        "failed",
    )
    evaluated = sum(
        int(library_summary.get(f"{prefix}_{suffix}", 0) or 0)
        for suffix in outcome_keys
    )
    if policy:
        evaluated += int(
            library_summary.get(f"{prefix}_policy_preserved", 0) or 0
        )
        evaluated += int(library_summary.get(f"{prefix}_policy_missing", 0) or 0)
    text = (
        f"{label} result | Evaluated: {evaluated} | "
        f"Downloaded: {library_summary.get(f'{prefix}_downloaded', 0)} | "
        f"Upgraded: {library_summary.get(f'{prefix}_upgraded', 0)} | "
        f"Adopted: {library_summary.get(f'{prefix}_adopted', 0)} | "
        f"Unchanged: {library_summary.get(f'{prefix}_skipped', 0)} | "
        f"Preserved: {library_summary.get(f'{prefix}_preserved', 0)} | "
        f"Missing: {library_summary.get(f'{prefix}_missing', 0)}"
    )
    if policy:
        text += (
            f" | Policy preserved: "
            f"{library_summary.get(f'{prefix}_policy_preserved', 0)}"
            f" | Policy missing: "
            f"{library_summary.get(f'{prefix}_policy_missing', 0)}"
        )
    return (
        f"{text} | Deferred: {library_summary.get(f'{prefix}_deferred', 0)} | "
        f"Failed: {library_summary.get(f'{prefix}_failed', 0)}"
    )


def plex_progress_item_interval(total_items):
    """Return the built-in top-level item interval for Plex progress logs."""
    total_items = max(0, int(total_items))
    if total_items <= 100:
        return max(5, (total_items + 9) // 10)
    if total_items <= 1000:
        return max(25, (total_items + 19) // 20)
    return max(100, (total_items + 19) // 20)


class PlexMetadataProgress:
    """Rate-limited INFO progress for a library's selected items."""

    def __init__(
        self,
        library_name,
        total_items,
        *,
        logger=None,
        clock=None,
        minimum_seconds=30,
        heartbeat_seconds=60,
        direct_plex=True,
    ):
        self.direct_plex = direct_plex
        self.library_name = str(library_name)
        self.total_items = max(0, int(total_items))
        self.logger = logger or logging.getLogger()
        self.clock = clock or time.monotonic
        self.minimum_seconds = max(0, float(minimum_seconds))
        self.heartbeat_seconds = max(
            self.minimum_seconds, float(heartbeat_seconds)
        )
        self.item_interval = plex_progress_item_interval(self.total_items)
        self.last_logged_at = None
        self.last_logged_completed = 0

    def _emit(self, completed, changed, api_batches, unchanged, failed, now):
        percent = (
            round((completed / self.total_items) * 100, 1)
            if self.total_items
            else 100.0
        )
        if self.direct_plex:
            self.logger.info(
                "[Metadata] Plex progress | %s | Checked: %d/%d (%.1f%%) | "
                "Changed: %d | API batches: %d | Unchanged: %d | Failed: %d",
                self.library_name, completed, self.total_items, percent,
                changed, api_batches, unchanged, failed,
            )
        else:
            self.logger.info(
                "[Processing] %s | Progress | Checked: %d/%d (%.1f%%)",
                self.library_name, completed, self.total_items, percent,
            )
        self.last_logged_at = now
        self.last_logged_completed = completed

    def start(self):
        if not self.total_items or self.last_logged_at is not None:
            return False
        if self.direct_plex:
            self._emit(0, 0, 0, 0, 0, self.clock())
        else:
            self.last_logged_at = self.clock()
        return True

    def update(
        self,
        completed,
        *,
        changed,
        api_batches,
        unchanged,
        failed,
        force=False,
    ):
        if not self.total_items:
            return False
        if self.last_logged_at is None:
            self.start()
        assert self.last_logged_at is not None
        completed = min(self.total_items, max(0, int(completed)))
        now = self.clock()
        elapsed = now - self.last_logged_at
        item_due = (
            completed - self.last_logged_completed >= self.item_interval
        )
        time_due = elapsed >= self.heartbeat_seconds
        if not force and not (
            time_due or (item_due and elapsed >= self.minimum_seconds)
        ):
            return False
        self._emit(
            completed,
            int(changed),
            int(api_batches),
            int(unchanged),
            int(failed),
            now,
        )
        return True


def _file_group_bytes(paths):
    total = 0
    for path in paths:
        try:
            info = path.stat()
            if stat.S_ISREG(info.st_mode):
                total += info.st_size
        except OSError:
            continue
    return total


def _runtime_storage_bytes():
    cache_dir = BASE_CONFIG_DIR / "cache"
    databases = {
        "State DB": cache_dir / "meta_db.sqlite3",
        "TMDb cache": cache_dir / "tmdb_cache.sqlite3",
        "Fanart.tv cache": cache_dir / "fanart_cache.sqlite3",
    }
    result = {}
    for label, path in databases.items():
        result[label] = _file_group_bytes(
            [path, Path(f"{path}-wal"), Path(f"{path}-shm")]
        )
    return result


_directory_sample = None


def _diagnostic_storage_sample():
    global _directory_sample
    now = datetime.datetime.now().astimezone()
    quarantine = BASE_CONFIG_DIR / "quarantine"
    quarantine_stamp: tuple[int, int, int, int] | str | None
    try:
        info = (quarantine / "cleanup").stat()
        quarantine_stamp = (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns)
    except FileNotFoundError:
        quarantine_stamp = None
    except OSError:
        quarantine_stamp = "unreadable"
    key = (BASE_CONFIG_DIR, LOGS_DIR, now.date(), quarantine_stamp)
    if _directory_sample is None or _directory_sample[0] != key:
        sizes = {
            "Logs": _file_group_bytes(LOGS_DIR.glob("*")),
            "Reports": _file_group_bytes((BASE_CONFIG_DIR / "reports").glob("*")),
            "Quarantine": _file_group_bytes(quarantine.rglob("*")),
        }
        _directory_sample = (key, now, sizes)
    return _directory_sample[1], _directory_sample[2]


def _nearest_existing_path(path):
    candidate = Path(path)
    return candidate if candidate.exists() else None


def _storage_mounts(config):
    mode = str(config.get("settings", {}).get("mode", "kometa")).lower()
    candidates: list[tuple[str, Path | str]] = [("Config", BASE_CONFIG_DIR)]
    if mode == "kometa":
        candidates.append(("Kometa output", config.get("settings", {}).get("path", ".")))
    else:
        for index, mapping in enumerate(config.get("plex", {}).get("path_mappings", []), 1):
            _source, separator, destination = str(mapping).partition("=>")
            if separator and destination.strip():
                candidates.append((f"Plex media {index}", destination.strip()))
    mounts: dict[int, dict[str, Any]] = {}
    for label, raw_path in candidates:
        path = _nearest_existing_path(raw_path)
        if path is None:
            continue
        try:
            device = path.stat().st_dev
            usage = shutil.disk_usage(path)
        except OSError:
            continue
        record = mounts.setdefault(
            device,
            {"labels": [], "path": str(path), "usage": usage},
        )
        record["labels"].append(label)
    return list(mounts.values())


def _summary_table(headers, rows):
    widths = [max(len(value) for value in column) for column in zip(headers, *rows, strict=True)]
    for row in [headers, *rows]:
        yield "  ".join([row[0].ljust(widths[0]), *(
            cell.rjust(width) for cell, width in zip(row[1:], widths[1:], strict=True)
        )])


def _local_slot(value):
    try:
        return datetime.datetime.fromisoformat(str(value)).astimezone().strftime("%d %b %H:%M %Z")
    except ValueError:
        return str(value)


def log_final_summary(
    logger, elapsed_time, metadata_summaries, library_filesize, cleanup_result, cleanup_title_orphans,
    selected_libraries, libraries, config, feature_flags=None
):
    def box_line(text, _width=None):
        return [f"[Summary] {text}"]

    box_width = None
    lines = []
    attention = []
    metadata_rows: list[tuple] = []
    artwork_rows: list[tuple] = []
    library_artwork: dict[str, Counter] = {}
    storage_rows = []
    storage_warnings = []
    reconciliation_warnings: list[str] = []
    log_section(logger, "Summary", "Final run summary")
    minutes, seconds = divmod(int(elapsed_time), 60)
    run_date = datetime.datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")
    lines.extend(
        box_line(
            f"Run | Completed at: {run_date} | Duration: {minutes}m {seconds}s | "
            f"Mode: {str(config.get('settings', {}).get('mode', 'kometa')).title()}"
        )
    )
    if config.get("_readback_summary"):
        lines.extend(box_line(config["_readback_summary"]))
    for name, reason, last, due, scheduled, cleanup in config.get("_scan_summary", []):
        lines.extend(box_line(f"Scan | {name} | Reason: {reason} | Last full: {last} | "
                              f"Routine full due: {due} | Next eligible slot: {scheduled} | Cleanup: {cleanup}"))
    processed_libraries = [
        lib["title"] for lib in libraries if lib["title"] in selected_libraries
    ]
    configured_libraries = config.get("plex_libraries", [])
    auto_discovery = any(
        str(value).strip().casefold() == "auto" for value in configured_libraries
    )
    scope = "Plex automatic discovery" if auto_discovery else "Explicit library selection"
    lines.extend(box_line(f"Scope | Selection: {scope}"))
    lines.extend(box_line(
        f"Scope | Libraries: {', '.join(processed_libraries) if processed_libraries else 'None'} "
        f"| Library count: {len(processed_libraries)}",
    ))

    summaries = [
        summary for summary in metadata_summaries.values() if isinstance(summary, dict)
    ]
    artwork_enabled = bool(
        feature_flags
        and any(
            feature_flags.get(name, False)
            for name in ("poster", "background", "season")
        )
    )
    metadata_enabled = bool(
        feature_flags
        and any(
            feature_flags.get(name, False)
            for name in ("metadata_basic", "metadata_enhanced", "plex_metadata")
        )
    )
    overall: Counter[str] = Counter()
    providers: Counter[str] = Counter()
    current_providers: Counter[str] = Counter()
    for summary in summaries:
        for key, value in (summary.get("library_summary") or {}).items():
            if key == "artwork_provider_writes":
                providers.update(value or {})
            elif key == "artwork_current_providers":
                current_providers.update(value or {})
            elif isinstance(value, (int, float)):
                overall[key] += int(value)
    total_titles = sum(int(summary.get("total_items", 0)) for summary in summaries)
    artwork_written = sum(
        overall[key]
        for key in (
            "poster_downloaded", "poster_upgraded",
            "background_downloaded", "background_upgraded",
            "season_poster_downloaded", "season_poster_upgraded",
        )
    )
    artwork_adopted = sum(
        overall[key]
        for key in (
            "poster_adopted", "background_adopted", "season_poster_adopted"
        )
    )
    artwork_unchanged = sum(
        overall[key]
        for key in (
            "poster_skipped", "background_skipped", "season_poster_skipped"
        )
    )
    artwork_preserved = sum(
        overall[key]
        for key in ("poster_preserved", "background_preserved", "season_poster_preserved")
    )
    artwork_policy_preserved = sum(
        overall[key]
        for key in ("poster_policy_preserved", "background_policy_preserved")
    )
    artwork_policy_missing = sum(
        overall[key]
        for key in ("poster_policy_missing", "background_policy_missing")
    )
    artwork_missing = sum(
        overall[key]
        for key in ("poster_missing", "background_missing", "season_poster_missing")
    )
    artwork_failed = sum(
        overall[key]
        for key in ("poster_failed", "background_failed", "season_poster_failed")
    )
    artwork_deferred = sum(
        overall[key]
        for key in (
            "poster_deferred", "background_deferred", "season_poster_deferred"
        )
    )
    artwork_schedule = {
        state: sum(
            overall[f"{prefix}_schedule_{state}"]
            for prefix in ("poster", "background", "season_poster")
        )
        for state in ("destinations", "due", "required", "forced", "not_due")
    }
    artwork_evaluated = sum(
        overall[f"{prefix}_{suffix}"]
        for prefix in ("poster", "background", "season_poster")
        for suffix in (
            "downloaded",
            "upgraded",
            "adopted",
            "skipped",
            "preserved",
            "missing",
            "deferred",
            "failed",
        )
    ) + artwork_policy_preserved + artwork_policy_missing
    lines.extend(box_line(f"Overall | Titles processed: {total_titles}", box_width))
    if metadata_enabled:
        lines.extend(box_line(metadata_schedule_line(overall), box_width))
        overall_metadata_summary = metadata_action_summary(overall, feature_flags)
        if overall_metadata_summary:
            lines.extend(box_line(overall_metadata_summary, box_width))
        lines.extend(box_line(metadata_coverage_line(overall), box_width))
    lines.extend(box_line(
        f"Artwork schedule | Destinations: {artwork_schedule['destinations']} | "
        f"Due: {artwork_schedule['due']} | "
        f"Required: {artwork_schedule['required']} | "
        f"Forced: {artwork_schedule['forced']} | "
        f"Not due: {artwork_schedule['not_due']} | "
        "Season inventories unavailable: "
        f"{overall['season_poster_schedule_inventory_unknown']}",
        box_width,
    ))
    lines.extend(box_line(
        f"Artwork result | Evaluated: {artwork_evaluated} | "
        f"Written: {artwork_written} | Adopted: {artwork_adopted} | "
        f"Unchanged: {artwork_unchanged} | "
        f"Preserved: {artwork_preserved} | Missing this run: {artwork_missing} | "
        f"Policy preserved: {artwork_policy_preserved} | "
        f"Policy missing: {artwork_policy_missing} | "
        f"Deferred: {artwork_deferred} | Failed: {artwork_failed} | "
        f"Automatic relaxation: {overall['artwork_automatic_relaxed']} | "
        f"Download failover: {overall['artwork_download_failover']}",
        box_width,
    ))
    if providers:
        labels = {"tmdb": "TMDb", "fanart": "Fanart.tv", "plex": "Plex"}
        provider_text = ", ".join(
            f"{labels.get(name, name.title())}: {count}"
            for name, count in sorted(providers.items())
        )
        lines.extend(box_line(
            f"Artwork write sources | {provider_text}",
            box_width,
        ))
    if artwork_enabled:
        storage_scopes = {
            str((summary.get("library_summary") or {}).get("storage_scope") or "processed items")
            for summary in summaries
        }
        reconciliation_scope = (
            "full inventory" if storage_scopes == {"full inventory"} else "processed items"
        )
        lines.extend(box_line(
            f"Artwork files | Scope: {reconciliation_scope} | Evaluated destinations: "
            f"{overall['artwork_file_expected']} | Present: "
            f"{overall['artwork_file_present']} | Absent: "
            f"{overall['artwork_file_absent']} | Unreadable: {overall['artwork_file_unreadable']}",
            box_width,
        ))
    if artwork_enabled and current_providers:
        labels = {
            "tmdb": "TMDb",
            "fanart": "Fanart.tv",
            "plex": "Plex",
            "existing": "Existing/manual",
            "unknown": "Unknown",
        }
        provider_text = ", ".join(
            f"{labels.get(name, name.title())}: {count}"
            for name, count in sorted(current_providers.items())
        )
        lines.extend(box_line(
            f"Artwork current sources | {provider_text}",
            box_width,
        ))

    for lib, summary in metadata_summaries.items():
        if summary is None:
            continue
        libsum = summary.get("library_summary", {})
        asset_size = int(
            libsum.get("artwork_bytes", library_filesize.get(lib, 0)) or 0
        )
        library_type = (summary.get("library_type", "") or "unknown").strip().lower()
        if library_type not in ("movie", "tv", "show"):
            if "movie" in lib.lower():
                library_type = "movie"
            elif "tv" in lib.lower() or "show" in lib.lower():
                library_type = "tv"
            else:
                library_type = "unknown"
                
        if metadata_enabled:
            count = Counter(libsum)
            incomplete = count["metadata_incomplete"]
            assessed = count["metadata_complete"] + incomplete
            selected = summary["total_items"]
            outcomes = tuple(count[key] for key in (
                "meta_downloaded", "meta_upgraded", "meta_skipped", "meta_partial",
                "meta_failed", "meta_deferred", "meta_not_scheduled",
            ))
            difference = selected - sum(outcomes)
            metadata_rows.append((lib, selected, *outcomes, max(0, difference), incomplete, assessed))
            if difference:
                attention.append(f"{lib} | Metadata outcome difference: {difference:+d}")
            if count["metadata_episodes_held"]:
                attention.append(
                    f"{lib} | Episode conflicts | Titles partially processed: {count['meta_partial']} | "
                    f"Episodes held: {count['metadata_episodes_held']} | "
                    f"Episodes updated: {count['metadata_episodes_updated']}"
                )
                attention.extend(f"  {title} | {reason}" for title, reason in libsum.get("metadata_partial_examples", []))
            if count["meta_failed"]:
                attention.append(f"{lib} | Metadata failed: {count['meta_failed']}")
                attention.extend(f"  {title} | {reason}" for title, reason in libsum.get("metadata_failure_examples", []))
        for flag, prefix, label in (("poster", "poster", "posters"), ("background", "background", "backgrounds"),
                                    ("season", "season_poster", "season posters")):
            if not (feature_flags or {}).get(flag) or (flag == "season" and library_type not in ("tv", "show")):
                continue
            scheduled_count = libsum.get(prefix + "_schedule_destinations", 0)
            evaluated = sum(libsum.get(prefix + "_" + key, 0) for key in (
                "downloaded", "upgraded", "adopted", "skipped", "preserved", "missing",
                "deferred", "failed", "policy_preserved", "policy_missing"))
            file_counts = libsum.get("file_counts_by_type", {})
            checked = file_counts.get(flag + "_checked", 0)
            present = file_counts.get(flag + "_present", 0)
            lane = f"{lib} / {label}"
            unreadable = file_counts.get(flag + "_unreadable", 0)
            absent = checked - present - unreadable
            planned = libsum.get(prefix + "_schedule_planned", 0)
            estimated = libsum.get(prefix + "_schedule_planned_unverified", 0)
            deferred = libsum.get(prefix + "_deferred", 0)
            unknown = libsum.get(prefix + "_schedule_inventory_unknown", 0)
            artwork_rows.append((lane, scheduled_count, planned, max(0, scheduled_count - planned), evaluated, deferred, checked, present, absent, unreadable, unknown))
            library_artwork.setdefault(lib, Counter()).update({
                "written": libsum.get(prefix + "_downloaded", 0) + libsum.get(prefix + "_upgraded", 0),
                "checked": checked, "present": present, "absent": absent, "failed": libsum.get(prefix + "_failed", 0),
            })
            if checked > present or libsum.get(prefix + "_failed"):
                attention.append(f"{lane} | Absent: {absent:,} | Unreadable: {unreadable:,} | Failed: {libsum.get(prefix + '_failed', 0):,}")
            if planned - estimated > evaluated:
                missing_outcomes = planned - estimated - evaluated
                attention.append(f"{lane} | Planned outcomes missing: {missing_outcomes:,} | Planned: {planned:,} | Evaluated: {evaluated:,}")
        season_count = summary.get("season_count")
        episode_count = summary.get("episode_count")
        summary_line = (
            f"Library: {lib} | Inventory | Titles: {summary['total_items']}"
            + (
                f" | Seasons: {season_count or 0} | Episodes: {episode_count or 0}"
                if library_type in ("tv", "show") and (season_count is not None or episode_count is not None)
                else ""
            )
        )
        lines.extend(box_line(summary_line, box_width))
        library_items = summary.get("library_items", summary["total_items"])
        incremental_skipped = libsum.get("incremental_skipped", 0)
        if incremental_skipped:
            lines.extend(
                box_line(
                    f"Library: {lib} | Incremental | Library items: {library_items} | "
                    f"Processed: {summary['total_items']} | Not selected: {incremental_skipped}",
                    box_width,
                )
            )
        if metadata_enabled:
            warning = schedule_reconciliation_warning(
                libsum, "metadata", lib, "Metadata"
            )
            reconciliation_warnings.extend(filter(None, (warning,)))
            lines.extend(box_line(
                f"Library: {lib} | {metadata_schedule_line(libsum)}", box_width
            ))
        metadata_summary = metadata_action_summary(libsum, feature_flags)
        if metadata_summary:
            lines.extend(box_line(f"Library: {lib} | {metadata_summary}", box_width))
        if summary.get("percent_complete") is not None:
            lines.extend(box_line(
                f"Library: {lib} | {metadata_coverage_line(libsum)}",
                box_width,
            ))

        if feature_flags and feature_flags.get("poster", False) and library_type in ("movie", "tv", "show"):
            warning = schedule_reconciliation_warning(
                libsum, "poster", lib, "Series poster" if library_type in ("tv", "show") else "Poster"
            )
            reconciliation_warnings.extend(filter(None, (warning,)))
            poster_label = (
                "Series poster" if library_type in ("tv", "show") else "Poster"
            )
            lines.extend(box_line(
                f"Library: {lib} | "
                f"{artwork_schedule_line(libsum, 'poster', poster_label)}",
                box_width,
            ))
            lines.extend(box_line(
                f"Library: {lib} | "
                f"{artwork_result_line(libsum, 'poster', poster_label, policy=True)}",
                box_width,
            ))

        if feature_flags and feature_flags.get("background", False) and library_type in ("movie", "tv", "show"):
            warning = schedule_reconciliation_warning(
                libsum, "background", lib, "Background"
            )
            reconciliation_warnings.extend(filter(None, (warning,)))
            lines.extend(box_line(
                f"Library: {lib} | "
                f"{artwork_schedule_line(libsum, 'background', 'Background')}",
                box_width,
            ))
            lines.extend(box_line(
                f"Library: {lib} | "
                f"{artwork_result_line(libsum, 'background', 'Background', policy=True)}",
                box_width,
            ))

        if (
            feature_flags and feature_flags.get("season", False)
            and library_type in ("tv", "show")
        ):
            warning = schedule_reconciliation_warning(
                libsum, "season_poster", lib, "Season poster"
            )
            reconciliation_warnings.extend(filter(None, (warning,)))
            lines.extend(box_line(
                f"Library: {lib} | "
                f"{artwork_schedule_line(libsum, 'season_poster', 'Season poster')}",
                box_width,
            ))
            lines.extend(box_line(
                f"Library: {lib} | "
                f"{artwork_result_line(libsum, 'season_poster', 'Season poster')}",
                box_width,
            ))

        library_providers = libsum.get("artwork_provider_writes") or {}
        if library_providers:
            labels = {"tmdb": "TMDb", "fanart": "Fanart.tv", "plex": "Plex"}
            provider_text = ", ".join(
                f"{labels.get(name, name.title())}: {count}"
                for name, count in sorted(library_providers.items())
            )
            lines.extend(box_line(
                f"Library: {lib} | Artwork write sources | {provider_text}",
                box_width,
            ))

        if artwork_enabled:
            lines.extend(box_line(
                f"Library: {lib} | Artwork files | Scope: "
                f"{libsum.get('storage_scope', 'processed items')} | "
                f"Evaluated destinations: {libsum.get('artwork_file_expected', 0)} | "
                f"Present: {libsum.get('artwork_file_present', 0)} | "
                f"Absent: {libsum.get('artwork_file_absent', 0)} | Unreadable: {libsum.get('artwork_file_unreadable', 0)}",
                box_width,
            ))
        library_current_providers = libsum.get("artwork_current_providers") or {}
        if artwork_enabled and library_current_providers:
            labels = {
                "tmdb": "TMDb",
                "fanart": "Fanart.tv",
                "plex": "Plex",
                "existing": "Existing/manual",
                "unknown": "Unknown",
            }
            provider_text = ", ".join(
                f"{labels.get(name, name.title())}: {count}"
                for name, count in sorted(library_current_providers.items())
            )
            lines.extend(box_line(
                f"Library: {lib} | Artwork current sources | {provider_text}",
                box_width,
            ))

        poster_bytes = int(libsum.get("poster_bytes", 0) or 0)
        background_bytes = int(libsum.get("background_bytes", 0) or 0)
        season_bytes = int(libsum.get("season_poster_bytes", 0) or 0)
        metadata_bytes = int(libsum.get("metadata_bytes", 0) or 0)
        storage_scope = str(libsum.get("storage_scope") or "processed items")
        mode = str(config.get("settings", {}).get("mode", "kometa")).lower()
        if mode == "kometa":
            metadata_storage = f"Metadata YAML: {human_readable_size(metadata_bytes)}"
            accounted = asset_size + metadata_bytes
        else:
            metadata_storage = "Plex metadata: Server-managed (not measurable)"
            accounted = asset_size
        storage_rows.append(f"{lib} | Artwork: {human_readable_size(asset_size)} | {metadata_storage} | {storage_scope}")
        lines.extend(
            box_line(
                f"Library: {lib} | Storage | Scope: {storage_scope} | "
                f"Artwork: {human_readable_size(asset_size)} | "
                f"Posters: {human_readable_size(poster_bytes)} | "
                f"Backgrounds: {human_readable_size(background_bytes)} | "
                f"Season posters: {human_readable_size(season_bytes)} | "
                f"{metadata_storage} | Accounted total: {human_readable_size(accounted)}"
            )
        )

    measured_at, directory_sizes = _diagnostic_storage_sample()
    sample_label = f"Logs/reports/quarantine measured: {measured_at:%Y-%m-%d %H:%M %z}"
    runtime_storage = {**_runtime_storage_bytes(), **directory_sizes}
    lines.extend(
        box_line(
            "Runtime storage | "
            + " | ".join(
                f"{label}: {human_readable_size(size)}"
                for label, size in runtime_storage.items()
            )
            + f" | Total: {human_readable_size(sum(runtime_storage.values()))} | {sample_label}"
        )
    )
    for mount in _storage_mounts(config):
        usage = mount["usage"]
        _configured_mb, effective_threshold = storage_pressure_threshold(
            config, usage
        )
        free_percent = (usage.free / usage.total * 100) if usage.total else 0.0
        lines.extend(
            box_line(
                f"Filesystem: {'+'.join(mount['labels'])} | Path: {mount['path']} | "
                f"Used: {human_readable_size(usage.used)} | "
                f"Free: {human_readable_size(usage.free)} | "
                f"Capacity: {human_readable_size(usage.total)} | "
                f"Free percentage: {free_percent:.1f}%"
            )
        )
        storage_rows.append(f"{'+'.join(mount['labels'])} | Free: {human_readable_size(usage.free)} ({free_percent:.1f}%)")
        if usage.free < effective_threshold:
            storage_warnings.append(
                (
                    "+".join(mount["labels"]),
                    human_readable_size(usage.free),
                    human_readable_size(effective_threshold),
                )
            )

    for kind, description in config.get("_cleanup_scopes", {}).items():
        pending = getattr(cleanup_result, "pending_by_type", {}).get(kind, 0)
        lines.extend(box_line(f"Cleanup scope | {kind.upper()} | {description} | Pending records: {pending}", box_width))
    if getattr(cleanup_result, "ownership_deferred", 0):
        lines.extend(box_line(f"Cleanup ownership retained | Disabled artwork: {cleanup_result.ownership_deferred}", box_width))

    if cleanup_result is not None and getattr(cleanup_result, "failed_reason", None):
        cleanup_mode = str(getattr(cleanup_result, "mode", "unknown")).title()
        lines.extend(
            box_line(
                f"Cleanup | Status: Failed | Mode: {cleanup_mode} | "
                f"Reason: {cleanup_result.failed_reason}",
                box_width,
            )
        )
        lines.extend(
            box_line(
                "Cleanup confirmed before failure | "
                f"Titles: {cleanup_result.titles} | "
                f"Seasons: {cleanup_result.seasons} | "
                f"Episodes: {cleanup_result.episodes} | "
                f"Pending confirmation: {getattr(cleanup_result, 'candidates_pending', 0)} | "
                    f"Live candidates cancelled: {cleanup_result.live_candidates_cancelled}",
                box_width,
            )
        )
        lines.extend(
            box_line(
                f"Cleanup records | Cache: {cleanup_result.cache_entries} | "
                f"Kometa YAML: {cleanup_result.yaml_entries}",
                box_width,
            )
        )
        lines.extend(
            box_line(
                f"Cleanup artwork | Quarantined: {cleanup_result.assets} | "
                f"Preserved: {cleanup_result.assets_preserved} | "
                f"Unchanged: {cleanup_result.assets_skipped}",
                box_width,
            )
        )
        lines.extend(
            box_line(
                f"Cleanup failures | Total: {cleanup_result.failures}",
                box_width,
            )
        )
    elif cleanup_result is not None and getattr(cleanup_result, "skipped_reason", None):
        lines.extend(
            box_line(
                f"Cleanup | Status: Skipped | Reason: {cleanup_result.skipped_reason}",
                box_width,
            )
        )
    elif feature_flags and feature_flags.get("cleanup", False):
        if hasattr(cleanup_result, "titles"):
            action = "Would remove" if cleanup_result.dry_run else "Removed"
            artwork_action = (
                "Would quarantine" if cleanup_result.dry_run else "Quarantined"
            )
            status = "Preview" if cleanup_result.dry_run else "Completed"
            cleanup_mode = str(getattr(cleanup_result, "mode", "unknown")).title()
            scope = (
                (
                    "State and checksum-proven managed artwork"
                    if config.get("cleanup", {}).get(
                        "plex_remove_managed_artwork", False
                    )
                    else "State only; Kometa YAML and artwork preserved"
                )
                if cleanup_mode.lower() == "plex"
                else "Generated Kometa output and state"
            )
            lines.extend(
                box_line(
                    f"Cleanup | Status: {status} | Mode: {cleanup_mode} | Scope: {scope}",
                    box_width,
                )
            )
            lines.extend(
                box_line(
                    f"Cleanup stale inventory | Titles: {cleanup_result.titles} | "
                    f"Seasons: {cleanup_result.seasons} | "
                    f"Episodes: {cleanup_result.episodes} | "
                    f"Pending: {getattr(cleanup_result, 'candidates_pending', 0)} | "
                    f"Awaiting another scan: {getattr(cleanup_result, 'pending_confirmations', 0)} | "
                    f"Within grace period: {getattr(cleanup_result, 'pending_grace', 0)} | "
                    f"Live candidates cancelled: {getattr(cleanup_result, 'live_candidates_cancelled', 0)}",
                    box_width,
                )
            )
            lines.extend(
                box_line(
                    f"Cleanup records | Action: {action} | Cache: "
                    f"{cleanup_result.cache_entries} | Kometa YAML: "
                    f"{cleanup_result.yaml_entries}",
                    box_width,
                )
            )
            lines.extend(
                box_line(
                    f"Cleanup artwork | Action: {artwork_action} | Assets: {cleanup_result.assets} | "
                    f"Preserved: {cleanup_result.assets_preserved} | "
                    f"Unchanged: {cleanup_result.assets_skipped}",
                    box_width,
                )
            )
            lines.extend(
                box_line(
                    f"Cleanup failures | Total: {cleanup_result.failures}",
                    box_width,
                )
            )
        else:
            lines.extend(
                box_line(f"Cleanup | Titles removed: {cleanup_result or 0}", box_width)
            )
    if config["settings"].get("dry_run", False):
        lines.extend(box_line("Dry run | Completed | Files written: 0", box_width))
    if readback_attention := config.get("_readback_attention"):
        attention.append(readback_attention)
    cleanup_failed = bool(getattr(cleanup_result, "failures", 0))
    run_notices = _run_notices.get()
    has_notices = bool(run_notices and (run_notices["items"] or run_notices["providers"]))
    needs_review = bool(attention or storage_warnings or reconciliation_warnings) or cleanup_failed or has_notices
    outcome = "Completed with items to review" if needs_review else "Completed"
    if config.get("_summary_run_failed"):
        outcome = "Failed"
    brief = [
        f"Run | {outcome} | Duration: {minutes}m {seconds}s | Mode: {str(config.get('settings', {}).get('mode', 'kometa')).title()}",
        f"{scope} | Libraries: {', '.join(processed_libraries) or 'None'}",
    ]
    for line in brief:
        logger.info(f"[Summary] {line}")
    if attention:
        log_block(logger, "Summary", "── Needs attention ──", attention)
    report_run_notices(logger)
    for library, timings in config.get("_library_timings", {}).items():
        timing_rows = _summary_table(("Activity", "Run time"), [
            (stage, f"{seconds:.2f}s") for stage, seconds in timings.items()
        ])
        log_block(logger, "Summary", f"── {library} Summary ──", timing_rows)
    if metadata_rows:
        if len(metadata_rows) > 1:
            metadata_rows.append(("Total", *map(sum, zip(*(row[1:] for row in metadata_rows), strict=True))))
        rows = [(name, *(f"{n:,}" for n in numbers), f"{below:,} ({100 * below / max(1, assessed):.1f}%)")
                for name, *numbers, below, assessed in metadata_rows]
        target = "Plex" if feature_flags.get("plex_metadata") else "Kometa YAML"
        log_block(logger, "Summary", f"── Metadata · {target} ──", [
            *_summary_table(("Library", "Selected", "Created", "Updated", "Unchanged", "Partial", "Failed"),
                            [row[:7] for row in rows]),
            "",
            *_summary_table(("Library", "Deferred", "Not scheduled", "No outcome", "Below threshold"),
                            [(row[0], *row[7:]) for row in rows]),
        ])
    if artwork_rows:
        if len(artwork_rows) > 1:
            artwork_rows.append(("Total", *map(sum, zip(*(row[1:] for row in artwork_rows), strict=True))))
        lines.extend(box_line("Artwork planning"))
        lines.extend(
            f"[Summary] {row}" for row in _summary_table(
                ("Library / artwork", "In inventory", "Planned", "Not planned", "Evaluated", "Deferred", "Checked", "Present", "Absent", "Unreadable", "Unknown shows"),
                [(name, *(f"{n:,}" for n in numbers)) for name, *numbers in artwork_rows],
            )
        )
        written_label = "Would write" if config["settings"].get("dry_run", False) else "Written"
        artwork_labels = (written_label, "Checked", "Present", "Absent", "Failed")
        table = _summary_table(("Library", *artwork_labels), [
            (name, *(f"{counts[key]:,}" for key in ("written", "checked", "present", "absent", "failed")))
            for name, counts in library_artwork.items()
        ])
        changes = [f"{written_label}: {artwork_written:,}", f"Unchanged: {artwork_unchanged:,}", f"Failed: {artwork_failed:,}"]
        changes.extend(f"{label}: {value:,}" for label, value in (
            ("Adopted", artwork_adopted), ("Preserved", artwork_preserved), ("Policy preserved", artwork_policy_preserved),
            ("Missing", artwork_missing), ("Policy missing", artwork_policy_missing), ("Deferred", artwork_deferred),
            ("Automatic relaxation", overall["artwork_automatic_relaxed"]), ("Download failover", overall["artwork_download_failover"])) if value)
        log_block(logger, "Summary", "── Artwork · This run ──", [
            *table, "Outcomes", *(f"  {change}" for change in changes),
            *(line.removeprefix("[Summary] ") for line in lines if line.startswith((
                "[Summary] Artwork current sources", "[Summary] Artwork write sources",
            ))),
        ])
    cleanup_lines = [
        line.removeprefix("[Summary] ") for line in lines if line.startswith(("[Summary] Cleanup", "[Summary] Dry run"))
    ]
    if cleanup_lines:
        log_block(logger, "Summary", "── Cleanup ──", (
            f"{heading}\n    " + "\n    ".join(details) if details else heading
            for heading, *details in (line.split(" | ") for line in cleanup_lines)
        ))
    if config.get("_scan_summary"):
        log_section(logger, "Summary", "Scan schedule")
    for name, reason, _last, _due, scheduled, _cleanup in config.get("_scan_summary", []):
        logger.info(f"[Summary] Scan | {name} | Reason: {reason} | Next eligible slot: {_local_slot(scheduled)}")
    if readback := config.get("_readback_summary"):
        log_block(logger, "Summary", "── Plex verification ──", readback.removeprefix("Plex readback | ").split(" | "))
    log_block(logger, "Summary", "── Storage ──", [
        *storage_rows, f"Runtime: {human_readable_size(sum(runtime_storage.values()))} | {sample_label}",
    ])
    for line in lines:
        logger.debug(line)
    for filesystem, free, required in storage_warnings:
        logger.warning(
            "[Storage] Low free space | Filesystem: %s | Free: %s | Required: %s",
            filesystem,
            free,
            required,
        )
    for warning in reconciliation_warnings:
        logger.warning(warning)
            
def human_readable_size(size, decimal_places=2):
    for unit in ['bytes', 'KB', 'MB', 'GB', 'TB']:
        if size < 1024.0 or unit == 'TB':
            return f"{size:.{decimal_places}f} {unit}"
        size /= 1024.0
