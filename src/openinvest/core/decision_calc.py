"""Pure projections for decision-linked trade evidence and explicit user feedback."""
from __future__ import annotations

from typing import Any, Collection, Dict, List, Literal, get_args

from openinvest.calc.ledger_replay import execution_domain as _ledger_execution_domain
from openinvest.calc.ledger_replay import execution_basis, replay_ledger
from openinvest.calc.symbols import safe_symbol

# verdict → 期望交易方向（执行匹配用；HOLD 无方向）
_VERDICT_DIRECTION = {"BUY": "BUY", "ACCUMULATE": "BUY", "SELL": "SELL", "TRIM": "SELL"}


FeedbackStatus = Literal["accepted", "partially_accepted", "declined", "deferred", "no_response"]
FeedbackReason = Literal["liquidity", "cost", "disagree", "timing", "unspecified"]
FillStatus = Literal["partial", "filled"]
ExecutionEvidence = Literal["unknown", "self_reported", "broker_confirmed", "paper", "ambiguous"]

# Activity.action → trades.db 的 direction。buy/sell 已含 PortfolioManager.buy/sell 与 CommSec 邮件回灌
# （bought/sold 在 replay_ledger 里归一）。deposit/withdraw/gift/delete_holding/correction 不是成交，不映射。
_HISTORY_DIRECTION = {"buy": "BUY", "sell": "SELL",
                      "fund_order_placed": "BUY", "fund_order_confirmed": "BUY"}

# Scheduled investments and reinvestments have their own independent instruction.
_AUTO_SOURCES = frozenset({"dca_daily", "dca_reconcile", "drip"})   # drip = 分红再投资（ADR-027），不是"执行了决议"
_REAL_EXECUTION_DOMAINS = frozenset({"client_reported", "broker_live", "real", "user_ledger", "live"})


def execution_domain(record: Dict[str, Any]) -> str:
    """Known paper producers stay simulated, including their legacy feedback rows."""
    if record.get("kind") == "execution" and record.get("schema") == 3:
        return record["execution_domain"]
    explicit = record.get("execution_domain")
    if explicit and explicit not in _REAL_EXECUTION_DOMAINS | {"paper_simulation", "broker_paper", "projection", "broker_unknown", "unknown"}:
        return "unknown"
    reason = str(record.get("reason") or "")
    if not explicit and reason.split(":", 1)[0] == "paper_autopilot":
        return "paper_simulation"
    domain = _ledger_execution_domain(record)
    if domain in {"broker_live", "broker_paper"} and execution_basis(record) == "broker_observed_fill":
        reference = record["source_reference"]
        account = reference.get("account")
        mode = domain.removeprefix("broker_")
        if not isinstance(account, str) or not account.strip() or reference.get("account_mode") != mode:
            return "broker_unknown"
        declaration = reference.get("account_mode_evidence")
        if declaration is not None and (
            not isinstance(declaration, dict) or declaration.get("account") != account
            or declaration.get("mode") != mode or not declaration.get("source_reference")
        ):
            return "broker_unknown"
    return domain


def history_as_trades(records: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Expose journal activities with their original row references and provenance."""
    out: List[Dict[str, Any]] = []
    activities, _ = replay_ledger(records, alias={})
    cancelled = {a.raw.get("order_id") for a in activities if a.action == "fund_order_cancelled"} - {None}
    for a in sorted(activities, key=lambda x: x.seq):      # 文件顺序（回放序是日期升序）
        direction = _HISTORY_DIRECTION.get(a.action)
        source = a.source or ""
        if not direction or ":existing_position" in source or source in _AUTO_SOURCES:
            continue
        if a.action == "fund_order_placed" and a.raw.get("order_id") in cancelled:
            continue
        domain = execution_domain(a.raw)
        # 下单意向与确认分开保留。自动 NAV 确认仍是估算，只有具备成交依据的确认才可匹配。
        if a.action == "fund_order_placed":
            status = "planned"
        elif a.raw.get("status") not in (None, "executed"):
            status = a.raw["status"]
        elif domain == "paper_simulation" and a.evidence_basis == "paper_simulated_fill" and a.replayable:
            status = "simulated"
        elif a.replayable and a.evidence_basis == "broker_observed_fill" and domain in {"broker_paper", "broker_unknown"}:
            status = "executed"
        elif not a.execution_eligible:
            status = "unobserved"
        else:
            status = "executed"
        verdict_id = a.raw.get("verdict_id")
        if not verdict_id and a.source == "paper_autopilot" and isinstance(a.source_reference, str):
            prefix = "paper_autopilot:"
            if a.source_reference.startswith(prefix):
                verdict_id = a.source_reference[len(prefix):]
        out.append({
            "id": f"history:{a.seq}", "ts": a.ts, "verdict_id": verdict_id,
            "symbol": a.symbol, "direction": direction,
            # 保留历史 matched_trades 的 units/price 形状。
            "units": a.raw.get("units"), "price": a.raw.get("price"), "status": status,
            "source": a.source, "evidence_basis": a.evidence_basis,
            "execution_domain": domain,
            "fee_status": a.fee_status, "trade_date": a.trade_date, "fill_currency": a.raw.get("currency"),
            "fee": a.fee, "fee_currency": a.raw.get("currency"),
            "source_reference": a.source_reference,
        })
    return out


def _vid_matches(vid: str, decision_id: str, date: str, symbol: str, *, allow_legacy: bool = True) -> bool:
    if vid == decision_id and "/" not in vid:
        return True
    if not allow_legacy:
        return False
    path = f".committee/{date}/{safe_symbol(symbol)}.md"
    return vid == f"{date}/{symbol}" or vid == path or vid.endswith(f"/{path}")


def execution_evidence(trade: dict) -> ExecutionEvidence:
    """Classify an individual trade from its producer, domain and fill status."""
    if trade.get("status") not in {"executed", "simulated"}:
        return "unknown"
    domain = execution_domain(trade)
    basis = execution_basis(trade)
    if domain == "paper_simulation" and basis == "paper_simulated_fill":
        return "paper"
    if trade.get("status") != "executed":
        return "unknown"
    if basis == "broker_observed_fill":
        if domain == "broker_live":
            return "broker_confirmed"
        if domain == "broker_paper":
            return "paper"
        return "ambiguous"
    if domain == "client_reported" and basis == "client_reported_not_independently_verified":
        return "self_reported"
    if domain in {"broker_unknown", "unknown"} or basis == "broker_receipt_details_unverified":
        return "ambiguous"
    return "unknown"


def trade_identity(trade: dict) -> str:
    """Bind a ledger reference to one fill, independently of later fee reports."""
    from openinvest.core.evidence_eligibility import digest

    domain = execution_domain(trade)
    if execution_basis(trade) == "broker_observed_fill":
        reference = trade["source_reference"]
        return digest([domain, trade["source"], reference.get("account"), reference["exec_id"]])
    return digest([domain, *(trade.get(key) for key in (
        "id", "source", "ts", "symbol", "direction", "units", "price", "cost_currency"))])


def decision_trade_evidence(
    trades: list[dict], decision_id: str | None, date: str, symbol: str, verdict: str, *,
    allow_legacy: bool = True, citations: dict[int | str, str | None] | None = None,
    disputed: Collection[int | str] = (), allow_divergence: bool = False,
) -> dict:
    """Attribute explicitly linked fills and verify that cited IDs still identify the same trade."""
    citations = citations or {}
    missing = set(citations)
    linked, matched, paper = [], [], []
    levels = set()
    conflict = False
    direction = _VERDICT_DIRECTION.get(verdict)
    for trade in trades:
        ref, bound = trade["id"], trade.get("verdict_id")
        if bound:
            if not _vid_matches(bound, decision_id, date, symbol, allow_legacy=allow_legacy):
                continue
        elif ref not in citations:
            continue
        linked.append(trade)
        grade = execution_evidence(trade)
        fingerprint = citations.get(ref)
        if (ref in disputed and not bound) or (fingerprint and trade_identity(trade) != fingerprint):
            conflict = True
            continue
        if grade == "unknown":
            continue
        if trade.get("symbol") != symbol or trade.get("direction") not in ("BUY", "SELL") or (
            not allow_divergence and trade["direction"] != direction
        ):
            conflict = True
            continue
        missing.discard(ref)
        levels.add(grade)
        if grade == "paper":
            paper.append(trade)
        elif grade in {"self_reported", "broker_confirmed"}:
            matched.append(trade)
    grade = next((g for g in ("broker_confirmed", "self_reported", "ambiguous", "paper")
                  if g in levels), "unknown")
    return {"linked_trades": linked, "matched_trades": matched, "simulated_matched_trades": paper,
            "execution_evidence": "ambiguous" if conflict or missing else grade}


def summarize_decisions(decisions: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Adoption among explicit directional responses, with every missing response visible."""
    directional = [d for d in decisions if d["verdict"] in _VERDICT_DIRECTION]
    accepted = sum(d["feedback_status"] in {"accepted", "partially_accepted"} for d in directional)
    responded = accepted + sum(d["feedback_status"] == "declined" for d in directional)
    return {
        "total": len(decisions),
        "directional": len(directional),
        "executed": sum(d["executed"] is True for d in directional),
        "not_executed": sum(d["executed"] is False for d in directional),
        "unknown": sum(d["executed"] is None for d in directional),
        "overridden_by_rule": sum(bool(d["intervention"]) for d in decisions),
        "with_reason": sum(bool((d.get("feedback") or {}).get("reason") or
                                (d.get("execution") or {}).get("reason")) for d in directional),
        "feedback_counts": {s: sum(d["feedback_status"] == s for d in decisions) for s in get_args(FeedbackStatus)},
        "execution_evidence_counts": {s: sum(d["execution_evidence"] == s for d in decisions)
                                      for s in get_args(ExecutionEvidence)},
        "adoption_denominator": responded,
        "adoption_rate": round(accepted / responded, 3) if responded else None,
    }
