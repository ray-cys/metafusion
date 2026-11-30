"""Evidence for incomplete provider lookups and targeted TMDb section repair."""

SECTION_LISTS = {
    "images": ("posters", "backdrops"),
    "credits": ("crew",),
    "release_dates": ("results",),
    "content_ratings": ("results",),
}


def outcome(config, key, value=None):
    outcomes = config.setdefault("_lookup_outcomes", {})
    if value:
        outcomes[key] = value
    else:
        outcomes.pop(key, None)


def valid_section(name, value, endpoint):
    if not isinstance(value, dict):
        return False
    if name == "external_ids":
        return any(k.endswith("_id") for k in value)
    required = SECTION_LISTS[name]
    if name == "images" and "/season/" in endpoint:
        required = ("posters",)
    return all(
        isinstance(value.get(key), list) and all(isinstance(row, dict) for row in value[key])
        for key in required
    )


async def repair_sections(config, endpoint, data, previous, params, session, request):
    if not isinstance(data, dict):
        return data, True
    result = dict(data)
    complete = True
    for name in (params or {}).get("append_to_response", "").split(","):
        if name not in SECTION_LISTS and name != "external_ids":
            continue
        route = f"{endpoint}/{name}"
        if valid_section(name, result.get(name), endpoint):
            outcome(config, route)
            continue
        query = {k: v for k, v in params.items() if k != "append_to_response"}
        recovered = await request(
            config, route, params=query, session=session, retries=1, cache=False, section_repair=True
        )
        if valid_section(name, recovered, endpoint):
            result[name] = recovered
            continue
        complete = False
        outcome(config, route, "provider_unavailable")
        result.pop(name, None)
        if (
            data.get("id") is not None
            and isinstance(previous, dict)
            and previous.get("id") == data.get("id")
            and valid_section(name, previous.get(name), endpoint)
        ):
            result[name] = previous[name]
    return result, complete
