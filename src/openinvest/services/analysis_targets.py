"""Account-bound membership for event-driven committee analyses."""

from __future__ import annotations

import math

from openinvest.services.symbol_map import find_target_asset


def qualified_holdings(store):
    from openinvest.core.portfolio_manager import MemoryNotInitialized, PortfolioManager
    from openinvest.services.ledger_evidence import account_source_status
    from openinvest.utils.portfolio_summary import holding_source_grade

    try:
        portfolio = PortfolioManager(store=store)
    except MemoryNotInitialized:
        return {}
    evidence = account_source_status(portfolio)
    if evidence.get("status") == "unavailable":
        reason = evidence["reason"]
        if reason == "account_snapshot_changed_requires_refresh":
            return {}
        raise ValueError(f"holding evidence could not be read or verified: {reason}")
    if evidence.get("status") == "simulation_only" or evidence.get("ledger_domain") not in (
        "client_reported",
        "broker_live",
    ):
        return {}
    result = {}
    for row in portfolio.holdings.all():
        symbol, units = row.get("symbol"), row.get("units")
        grade = holding_source_grade(evidence, symbol)
        if (
            symbol
            and not row.get("is_tracking_only")
            and type(units) in (int, float)
            and math.isfinite(units)
            and units > 0
            and grade.get("current_quantity") in ("client_recorded", "client_observed_balance", "broker_recorded")
        ):
            result[symbol] = row, grade
    return result


def eligible_assets(store, strategy):
    assets = list(strategy.get("target_assets") or [])
    if strategy.get("analyze_held_positions") is not True:
        return assets
    tracked = {asset.get("symbol") for asset in assets}
    for symbol, (row, _grade) in qualified_holdings(store).items():
        if symbol not in tracked:
            assets.append(
                {k: row[k] for k in ("symbol", "display_name", "channel", "kind", "cost_currency") if k in row}
            )
    return assets


def committee_target(portfolio, symbol):
    assets = portfolio.strategy.get("target_assets") or []
    if portfolio.strategy.get("analyze_held_positions") is True:
        assets = eligible_assets(portfolio.store, portfolio.strategy)
    return find_target_asset(assets, symbol)


def record_candidates(box, event, observations, *, now, recall_days):
    """Record funnel denominators even when policy, channel or budget prevents a run."""
    from openinvest.core.evidence_eligibility import digest

    cause = str(event["event_id"])
    version = str(
        event.get("_version_id")
        or digest({key: event.get(key) for key in ("stance", "severity", "one_line_claim", "affected_symbols")})
    )
    rows = [
        (
            cause,
            version,
            symbol,
            status,
            event.get("stance"),
            event.get("severity"),
            event.get("ts"),
            now.timestamp(),
            now.timestamp() + 86400 * recall_days,
        )
        for symbol, status in observations.items()
    ]
    if rows:
        with box.connection() as db:
            db.executemany(
                """INSERT OR IGNORE INTO signal_candidates
                (cause_id,cause_version,symbol,eligibility,stance,severity,source_at,observed_at,valid_until)
                VALUES(?,?,?,?,?,?,?,?,?)""",
                rows,
            )
