"""Bounded retries for previously owned posters found missing on disk."""

import json
import stat
import time
from pathlib import Path

from helper.state_db import _connect

BATCH_SIZE = 8


def file_state(path):
    try:
        info = Path(path).lstat()
    except FileNotFoundError:
        return "missing"
    except OSError:
        return "deferred"
    if stat.S_ISREG(info.st_mode):
        return "verified" if info.st_size else "empty"
    return "deferred"


def queue_key(scope):
    return "managed_poster_repairs:" + json.dumps(scope)


def read_queue(db, scope):
    row = db.execute(
        "SELECT state_value FROM application_state WHERE state_key=?", (queue_key(scope),)
    ).fetchone()
    return json.loads(row[0]) if row else {}


def due_repairs(scope, *, path=None):
    """Only schedule outputs still owned by this item at the recorded destination."""
    db = _connect(path, writable=False)
    if db is None:
        return {}
    try:
        pending = read_queue(db, scope)
        batch = {}
        for entry in sorted(pending.values(), key=lambda e: (e["due"], e["rating"], e["output"])):
            if entry["due"] > time.time():
                break
            rating, output = entry["rating"], entry["output"]
            parts = output.split()
            owner = db.execute(
                "SELECT 1 FROM media_state m JOIN asset_ownership a USING(cache_key) WHERE "
                "m.server_id=? AND m.library_uuid=? AND m.rating_key=? AND a.destination=? "
                "AND a.asset_type=? AND a.season_number=?",
                (
                    *scope[1:],
                    rating,
                    entry["path"],
                    parts[0],
                    parts[1] if parts[0] == "season" else "",
                ),
            ).fetchone()
            if owner:
                batch.setdefault(rating, {})[output] = entry["path"]
                if sum(map(len, batch.values())) >= BATCH_SIZE:
                    break
        return batch
    finally:
        db.close()


def repair_paths(config, meta, work, get_path):
    """Recheck the current routing and vacancy before enabling repair-only work."""
    targets = config.get("_managed_repairs", {}).get(str(meta.get("ratingKey")), {})
    enabled = set()
    for output, recorded in targets.items():
        parts = output.split()
        lane = parts[0]
        if "repair_only_" + lane in work:
            number = int(parts[1]) if lane == "season" else None
            path = get_path(config, meta, asset_type=lane, season_number=number)
            if path and str(path) == recorded and file_state(path) == "missing":
                enabled.add(output)
    return enabled
