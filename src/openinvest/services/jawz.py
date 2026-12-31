"""Read public Jawz macro badges and separately timestamp the current health report."""
from __future__ import annotations

import json
from datetime import UTC, date, datetime, time, timedelta
from typing import Annotated
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from pydantic import AfterValidator, BaseModel, ConfigDict, Field

from openinvest.services.market_cache import MarketCache


ENDPOINT = "https://jawz.ai/api/mcp"
_MAX_RESPONSE_BYTES = 1024 * 1024
_MAX_CLOCK_SKEW = timedelta(minutes=5)
_CACHE_REVISION = "validated-v4"  # Earlier snapshots could silently discard duplicate JSON fields.


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # urllib would drain the redirect body without a size limit before following it.
        fp.close()
        raise HTTPError(req.full_url, code, "Jawz redirect refused", headers, None)


def _day(value: str) -> str:
    if date.fromisoformat(value).isoformat() != value:
        raise ValueError("expected YYYY-MM-DD")
    return value


def _timestamp(value: str) -> str:
    if value[10:11] != "T" or datetime.fromisoformat(value).tzinfo is None:
        raise ValueError("expected timestamp with UTC offset")
    return value


_Day = Annotated[str, AfterValidator(_day)]
_Timestamp = Annotated[str, Field(max_length=64), AfterValidator(_timestamp)]
_Label = Annotated[str, Field(max_length=256, pattern=r"^[^\s\p{Cc}][^\p{Cc}\p{Zl}\p{Zp}]*$")]
_Note = Annotated[str, Field(max_length=4096, pattern=r"\S")]


class _Record(BaseModel):
    # Keep only the fields used by the public snapshot. Ignore provider extensions.
    model_config = ConfigDict(strict=True, extra="ignore", hide_input_in_errors=True)


class _Badge(_Record):
    value: _Label
    held_since: _Day | None
    held_since_is_floor: bool


class _Input(_Record):
    status: _Label
    cadence: _Label


class _Row(_Record):
    key: _Label
    point_in_time: bool | None = None
    data: _Input


class _Block(_Record):
    key: _Label
    badge: _Badge
    rows: list[_Row] = Field(min_length=1, max_length=256)


class _Dashboard(_Record):
    as_of: _Day
    as_of_requested: _Day | None = None
    generated_at: _Timestamp
    algorithm_version: _Label
    compute_version: _Label
    rules_note: _Note | None = None
    pending_blocks: list = Field(max_length=0)
    blocks: list[_Block] = Field(min_length=1, max_length=64)


class _Collector(_Record):
    status: _Label
    last_refresh: _Timestamp | None


class _Source(_Record):
    source_id: _Label
    last_updated: _Day | _Timestamp | None
    latest_observation: _Day | None
    expected_cadence: _Label
    status: _Label | None = None


class _Health(_Record):
    as_of: _Day
    collector: _Collector
    sources: list[_Source] = Field(max_length=512)
    curated_sources: list[_Source] = Field(max_length=512)
    any_stale: bool
    any_unavailable: bool
    scope_note: _Note

    def check_retrieval_time(self, retrieved_at: datetime) -> None:
        # Health describes the current fetch, even for a historical dashboard.
        today = retrieved_at.date()
        latest = retrieved_at + _MAX_CLOCK_SKEW

        def check(field: str, value: str | None) -> None:
            if value is None:
                return
            if len(value) == 10:  # Validated YYYY-MM-DD, without a clock or offset.
                if date.fromisoformat(value) > today:
                    raise ValueError(f"Jawz {field} is after the health retrieval date")
            elif datetime.fromisoformat(value) > latest:
                raise ValueError(f"Jawz {field} is later than health retrieval plus clock skew")

        check("health.as_of", self.as_of)
        check("collector.last_refresh", self.collector.last_refresh)
        for source in self.sources + self.curated_sources:
            check("last_updated", source.last_updated)
            check("latest_observation", source.latest_observation)


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Jawz duplicate JSON field")
    return result


def _read(tool: str, arguments: dict) -> tuple[dict, str]:
    request = Request(
        ENDPOINT,
        data=json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": tool, "arguments": arguments},
        }).encode(),
        headers={"Content-Type": "application/json", "Accept": "application/json"},
    )
    with build_opener(_NoRedirect).open(request, timeout=35) as response:
        body = response.read(_MAX_RESPONSE_BYTES + 1)
        retrieved_at = datetime.now(UTC).isoformat()
    if len(body) > _MAX_RESPONSE_BYTES:
        raise ValueError(f"Jawz {tool}: response too large")
    packet = json.loads(body, object_pairs_hook=_unique_object)
    if (not isinstance(packet, dict) or packet.get("jsonrpc") != "2.0"
            or type(packet.get("id")) is not int or packet["id"] != 1 or "error" in packet):
        raise ValueError(f"Jawz {tool}: invalid JSON-RPC response")
    result = packet.get("result")
    if (not isinstance(result, dict) or result.get("isError", False) is not False
            or not isinstance(result.get("structuredContent"), dict)):
        raise ValueError(f"Jawz {tool}: missing or failed tool result")
    return result["structuredContent"], retrieved_at


def read_macro_context(as_of: str) -> dict:
    """Cache the dashboard and the separately timestamped health observed with it."""
    day = date.fromisoformat(as_of)
    if day.isoformat() != as_of or day > datetime.now(UTC).date():
        raise ValueError("Jawz as_of must be YYYY-MM-DD, no later than today UTC")

    cache = MarketCache()
    with cache.fill_lock("jawz", as_of):
        now = datetime.now(UTC)
        cached = cache.get("jawz", as_of, revision=_CACHE_REVISION, at=now)
        if cached is not None:
            return cached
        result, dated = _load_macro_context(as_of, day, now.date())
        stored = datetime.now(UTC)
        # A snapshot served as live today cannot prove point-in-time coverage tomorrow.
        ttl = None if dated else datetime.combine(day + timedelta(days=1), time.min, UTC) - stored
        if ttl is None or ttl > timedelta(0):
            cache.put("jawz", as_of, result, revision=_CACHE_REVISION, ttl=ttl, at=stored)
        return result


def _load_macro_context(as_of: str, day: date, today: date) -> tuple[dict, bool]:
    raw, retrieved_at = _read("get_dashboard", {"as_of": as_of})
    dashboard = _Dashboard.model_validate(raw)
    if dashboard.as_of != as_of or ("as_of_requested" in raw and dashboard.as_of_requested != as_of):
        raise ValueError(f"Jawz dashboard date does not match {as_of}")
    # Historical dashboards can be regenerated long after as_of.
    if datetime.fromisoformat(dashboard.generated_at) > datetime.fromisoformat(retrieved_at) + _MAX_CLOCK_SKEW:
        raise ValueError("Jawz generated_at is later than dashboard retrieval plus clock skew")

    dated = day < today or dashboard.as_of_requested is not None
    cards = []
    excluded = []
    if len({block.key for block in dashboard.blocks}) != len(dashboard.blocks):
        raise ValueError("Jawz duplicate block key")
    for block in dashboard.blocks:
        if len({row.key for row in block.rows}) != len(block.rows):
            raise ValueError("Jawz duplicate input key within a block")
        if dated and any(row.point_in_time is not True for row in block.rows):
            excluded.append(block.key)
            continue
        badge = block.badge
        if badge.held_since and date.fromisoformat(badge.held_since) > day:
            raise ValueError(f"Jawz {block.key} held_since is after {as_of}")
        cards.append({
            "key": block.key, **badge.model_dump(),
            "inputs": [{"key": row.key, **row.data.model_dump()} for row in block.rows],
        })
    if not cards:
        raise ValueError(f"No usable Jawz macro badges for {as_of}")

    macro = {
        "source": f"https://jawz.ai/dashboard?as_of={as_of}",
        "as_of": as_of, "cadence": "daily", "generated_at": dashboard.generated_at,
        "retrieved_at_utc": retrieved_at, "algorithm_version": dashboard.algorithm_version,
        "compute_version": dashboard.compute_version, "cards": cards,
        "excluded_non_pit_cards": excluded,
    }
    if dated:
        # Jawz includes the original daily snapshot time here when it is on file.
        if not dashboard.rules_note:
            raise ValueError("Missing Jawz rules_note for dated dashboard")
        macro["rules_note"] = dashboard.rules_note

    raw_health, health_retrieved_at = _read("get_data_health", {})
    health = _Health.model_validate(raw_health)
    health.check_retrieval_time(datetime.fromisoformat(health_retrieved_at))
    return {
        "dashboard": macro,
        "data_health": {**health.model_dump(exclude_unset=True), "retrieved_at_utc": health_retrieved_at},
    }, dated
