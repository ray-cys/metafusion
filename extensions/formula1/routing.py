"""Resolve the opt-in sports section before core library-name filtering."""

import json
import os
import sqlite3
from contextlib import closing

from extensions.formula1.championship_cleanup import section_identity
from extensions.formula1.config import Formula1ConfigError, load_formula1_config


def read_binding(path):
    if not path.is_file():
        return None, []
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "library_binding" in tables:
            row = db.execute("SELECT scope, names FROM library_binding WHERE id=1").fetchone()
            if row:
                return row[0], json.loads(row[1])
        if "championship_outputs" in tables:
            scopes = [r[0] for r in db.execute("SELECT DISTINCT scope FROM championship_outputs")]
            if len(scopes) == 1:
                return scopes[0], []
            if scopes:
                return "ambiguous", []
    return None, []


def select_sports_library(config, sections, selected, base_dir):
    extension = load_formula1_config(config, base_dir, dry_run=True)
    name = (os.environ.get("FORMULA1_LIBRARY") or extension["library"]["name"]).strip()
    previous, names = read_binding(extension["paths"]["database"])
    pin = extension["library"].get("plex_identity")
    if pin is not None and not (
        isinstance(pin, list)
        and len(pin) == 2
        and all(isinstance(v, str) and v.strip() for v in pin)
    ):
        raise Formula1ConfigError(
            "library.plex_identity requires [server_machine_id, library_uuid]"
        )
    scope = json.dumps(pin) if pin else previous
    matches = (
        [s for s in sections if section_identity([s]) == scope]
        if scope
        else [s for s in sections if s.title.casefold() == name.casefold()]
    )
    config.pop("_formula1_route", None)
    if not matches and not scope:
        return selected
    if len(matches) != 1:
        raise Formula1ConfigError(
            "Formula 1 library identity is missing or ambiguous. Verify Plex availability, "
            "then explicitly set library.plex_identity only for an intentional rebind."
        )
    section = matches[0]
    if not section_identity([section]) or str(section.type).lower() not in {"show", "tv"}:
        raise Formula1ConfigError(
            "Formula 1 routing requires a Plex TV library with server and library UUIDs"
        )
    aliases = {s.casefold() for s in [name, *names]}
    reused = aliases & {s.title.casefold() for s in sections if s is not section}
    if (
        reused.intersection(value.casefold() for value in selected)
        and section.title not in selected
    ):
        raise Formula1ConfigError(
            f"A historical Formula 1 library name is in use again. Select {section.title!r} explicitly."
        )
    config["_formula1_route"] = {
        "title": section.title,
        "scope": section_identity([section]),
        "previous_names": names,
        "configured": name,
        "rebind": bool(previous and previous != scope),
    }
    return list(
        dict.fromkeys(
            section.title if value.casefold() in aliases - reused else value for value in selected
        )
    )


def remember_library(state, scope, title, route, logger):
    if not scope:
        return
    previous = route.get("previous_names", [])
    aliases = list(dict.fromkeys([*previous, route.get("configured", title), title]))
    # Keep the last observed display name last even when a prior name is reused.
    aliases = [n for n in aliases if n != title] + [title]
    with state.connection as db:
        db.execute(
            """INSERT INTO library_binding VALUES (1, ?, ?)
                      ON CONFLICT(id) DO UPDATE SET scope=excluded.scope, names=excluded.names
                      WHERE scope != excluded.scope OR names != excluded.names""",
            (scope, json.dumps(aliases)),
        )
    last_title = previous[-1] if previous else route.get("configured", title)
    if last_title != title:
        logger.info(
            "[Routing] Formula 1 library renamed | Previous: %s | Current: %s", last_title, title
        )
