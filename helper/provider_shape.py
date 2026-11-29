"""Recognize repeated field loss on independent live provider responses."""

import re


def observe(config, provider, field, identity, missing):
    signals = config.get("_provider_shapes")
    if signals is None:
        return
    counts = signals.setdefault((provider, field), {"missing": set(), "healthy": set()})
    samples = counts["missing" if missing else "healthy"]
    if len(samples) < 3:
        samples.add(str(identity))


def publish_shapes(config):
    for (provider, field), counts in config.get("_provider_shapes", {}).items():
        missing = len(counts["missing"])
        if missing == 3 or (not missing and len(counts["healthy"]) == 3):
            config["_native_observations"].append(
                (
                    {"component": "provider", "title": provider},
                    f"response_shape/{field}",
                    "field_missing" if missing else "healthy",
                    not missing,
                    {"field": field, "samples": sorted(counts["missing"] or counts["healthy"])},
                )
            )


def protect_tmdb(config, endpoint, data, previous):
    match = re.fullmatch(r"(movie|tv)/(\d+)(?:/season/(\d+))?", endpoint.strip("/"))
    if not match or not isinstance(data, dict) or "_provider_shapes" not in config:
        return data, True
    previous = (
        previous if isinstance(previous, dict) and previous.get("id") == data.get("id") else {}
    )
    fields = (
        ("episodes",)
        if match[3]
        else (
            ("name", "seasons", "overview") if match[1] == "tv" else ("title", "overview", "genres")
        )
    )
    result = data.copy()
    keep = True
    for field in fields:
        # Empty optional values are valid. A missing key is a different response contract.
        before = previous.get(field)
        after = data.get(field)
        lost = field not in data or (
            field in {"episodes", "seasons"}
            and isinstance(before, list)
            and bool(before)
            and (
                not isinstance(after, list)
                or not after
                or (len(before) >= 4 and len(after) * 2 <= len(before))
            )
        )
        observe(config, "TMDb", field, endpoint, bool(lost))
        if lost:
            keep = False
            if field in previous:
                result[field] = previous[field]
    return result, keep
