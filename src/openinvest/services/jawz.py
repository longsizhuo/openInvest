"""Read public Jawz macro badges and separately timestamp the current health report."""
from __future__ import annotations

import json
from datetime import UTC, date, datetime, time, timedelta
from urllib.request import Request, urlopen

from openinvest.services.market_cache import MarketCache


ENDPOINT = "https://jawz.ai/api/mcp"


def _read(tool: str, arguments: dict) -> tuple[dict, str]:
    request = Request(
        ENDPOINT,
        data=json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": tool, "arguments": arguments},
        }).encode(),
        headers={"Content-Type": "application/json", "Accept": "application/json"},
    )
    with urlopen(request, timeout=35) as response:
        packet = json.load(response)
        retrieved_at = datetime.now(UTC).isoformat()
    if "error" in packet:
        raise ValueError(f"Jawz {tool}: {packet['error']}")
    result = packet["result"]
    if result.get("isError"):
        detail = " ".join(item["text"] for item in result["content"] if item["type"] == "text")
        raise ValueError(f"Jawz {tool}: {detail}")
    return result["structuredContent"], retrieved_at


def read_macro_context(as_of: str) -> dict:
    """Cache the dashboard and the separately timestamped health observed with it."""
    day = date.fromisoformat(as_of)
    if day.isoformat() != as_of or day > datetime.now(UTC).date():
        raise ValueError("Jawz as_of must be YYYY-MM-DD, no later than today UTC")

    cache = MarketCache()
    with cache.fill_lock("jawz", as_of):
        now = datetime.now(UTC)
        cached = cache.get("jawz", as_of, at=now)
        if cached is not None:
            return cached
        result, dated = _load_macro_context(as_of, day, now.date())
        stored = datetime.now(UTC)
        # A snapshot served as live today cannot prove point-in-time coverage tomorrow.
        ttl = None if dated else datetime.combine(day + timedelta(days=1), time.min, UTC) - stored
        if ttl is None or ttl > timedelta(0):
            cache.put("jawz", as_of, result, ttl=ttl, at=stored)
        return result


def _load_macro_context(as_of: str, day: date, today: date) -> tuple[dict, bool]:
    dashboard, retrieved_at = _read("get_dashboard", {"as_of": as_of})
    if dashboard["as_of"] != as_of:
        raise ValueError(f"Jawz returned dashboard for {dashboard['as_of']}, requested {as_of}")
    if dashboard["pending_blocks"]:
        raise ValueError(f"Incomplete Jawz dashboard: {dashboard['pending_blocks']}")

    dated = day < today or "as_of_requested" in dashboard
    cards = []
    excluded = []
    for block in dashboard["blocks"]:
        rows = block["rows"]
        if not rows:
            raise ValueError(f"Jawz {block['key']} has no inputs")
        if dated and any(row.get("point_in_time") is not True for row in rows):
            excluded.append(block["key"])
            continue
        badge = block["badge"]
        if badge["held_since"] and date.fromisoformat(badge["held_since"]) > day:
            raise ValueError(f"Jawz {block['key']} held_since is after {as_of}")
        cards.append({
            "key": block["key"], "value": badge["value"],
            "held_since": badge["held_since"], "held_since_is_floor": badge["held_since_is_floor"],
            "inputs": [
                {"key": row["key"], "status": row["data"]["status"], "cadence": row["data"]["cadence"]}
                for row in rows
            ],
        })
    if not cards:
        raise ValueError(f"No usable Jawz macro badges for {as_of}")

    macro = {
        "source": f"https://jawz.ai/dashboard?as_of={as_of}",
        "as_of": as_of, "cadence": "daily", "generated_at": dashboard["generated_at"],
        "retrieved_at_utc": retrieved_at, "algorithm_version": dashboard["algorithm_version"],
        "compute_version": dashboard["compute_version"], "cards": cards,
        "excluded_non_pit_cards": excluded,
    }
    if dated:
        # Jawz includes the original daily snapshot time here when it is on file.
        macro["rules_note"] = dashboard["rules_note"]

    health, health_retrieved_at = _read("get_data_health", {})
    return {
        "dashboard": macro,
        "data_health": {
            "as_of": health["as_of"], "retrieved_at_utc": health_retrieved_at,
            "collector": health["collector"], "sources": health["sources"],
            "curated_sources": health["curated_sources"],
            "any_stale": health["any_stale"], "any_unavailable": health["any_unavailable"],
            "scope_note": health["scope_note"],
        },
    }, dated
