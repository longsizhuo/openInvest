"""Read the private decision journal and price registered plans at completed native sessions."""
from __future__ import annotations

from collections import defaultdict
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
import math
from pathlib import Path
import sqlite3
from zoneinfo import ZoneInfo

from openinvest.calc.user_alpha import evidence_cohorts, fill_legs, net_results
from openinvest.core.decision_calc import execution_evidence, history_as_trades, trade_identity
from openinvest.core.decision_ledger import _load_jsonl, list_decisions
from openinvest.core.evidence_eligibility import digest, read_sealed_record
from openinvest.services.ledger_evidence import _validate_fee_report


def _rows(path, query, params=(), *, optional_table=None):
    if not path.exists():
        return []
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        if optional_table and not db.execute("SELECT 1 FROM sqlite_master WHERE name=?", (optional_table,)).fetchone():
            return []
        return [dict(row) for row in db.execute(query, params)]


def _fill_fees(root, trades):
    """Bind late commissions by broker account, mode, execution and symbol. Never infer a zero."""
    reports = defaultdict(set)
    receipts = {}
    for file in (root / ".evidence/broker_fee_reports").glob("*.json"):
        record = read_sealed_record(file, id_field="report_hash")
        value = record["payload"]
        _validate_fee_report(value)
        report = value["report"]
        if digest(report) != file.stem:
            raise ValueError("broker commission identity mismatch")
        receipts[file.stem] = record["sha256"]
        if report["fee_status"] in ("reported", "reported_zero"):
            key = report["account"], report["execution_domain"], report["exec_id"], value["symbol"]
            reports[key].add((report["reported_commission"], report["currency"]))
    for t in trades:
        if (t["evidence_basis"] != "broker_observed_fill"
                or t["execution_domain"] not in ("broker_live", "broker_paper")):
            continue
        ref = t["source_reference"]
        if (ref.get("quantity") != t["units"] or ref.get("price") != t["price"]
                or ref.get("side") != {"BUY": "BOT", "SELL": "SLD"}[t["direction"]]):
            t["fill_conflict"] = True
        key = ref["account"], t["execution_domain"], ref["exec_id"], t["symbol"]
        fees = reports[key].copy()
        if t["fee_status"] in ("reported", "reported_zero") and ref.get("commission") is not None:
            fees.add((ref["commission"], ref.get("commission_currency")))
        t["fee"] = None
        version = ref.get("fee_report_hash")
        if version and (version not in receipts or receipts[version] != ref.get("fee_report_sha256")):
            continue
        if len(fees) == 1:
            fee, currency = fees.pop()
            if fee >= 0 and math.isfinite(fee) and (fee == 0 or currency):
                t.update(fee=fee, fee_currency=currency, fee_status="reported_zero" if fee == 0 else "reported")


def _market_window(plan, bound, window_days, prices, now):
    if not prices:
        return None, None, "缺少已核实的原生收盘记录"
    zone = ZoneInfo(prices[0]["timezone"])
    start_day = datetime.fromisoformat(plan["valuation_at"]).astimezone(zone).date().isoformat()
    due = (bound.astimezone(zone).date() + timedelta(days=window_days)).isoformat()
    start = next((i for i, row in enumerate(prices) if row["day"] == start_day), None)
    if start is None:
        return None, None, "缺少方案报价日的同源价格"
    rows = prices[start:]
    if not math.isclose(rows[0]["close"], plan["price"], rel_tol=1e-8):
        return None, None, "原收盘价已修订或拆股，数量口径需要核实"
    # Use a full post-registration session: a day label alone cannot establish
    # that a same-day close came after the user saw the recommendation.
    registration_day = bound.astimezone(zone).date().isoformat()
    entry = None
    prior = start_day
    prior_close = rows[0]["close"]
    for i, row in enumerate(rows):
        if (row["currency"], row["instrument_type"], row["timezone"]) != (
            plan["currency"], plan["instrument_type"], zone.key
        ):
            return None, None, "前后行情币种、交易日历或品种口径不一致"
        observed = datetime.fromisoformat(row["received_at"])
        end = datetime.fromisoformat(row["end_at"]) if row["end_at"] else None
        if (observed > now or (end is not None and (end > observed or end.astimezone(zone).date().isoformat() != row["day"]))
                or end is None and row["day"] >= observed.astimezone(zone).date().isoformat()):
            return None, None, "收盘记录时间尚未通过核实"
        if i:
            if row["previous_day"] != prior:
                return None, None, "估值窗口缺少交易日行情"
            if row["previous_close"] is None or not math.isclose(row["previous_close"], prior_close, rel_tol=1e-8):
                return None, None, "相邻收盘的份额基准或数据版本不一致，需要核实"
            if row["corporate_action"] != 0:
                return None, None, "窗口包含分配、拆股或未知公司行动，净现金流尚未核实"
        if entry is None and row["day"] > registration_day:
            entry = row
        if row["day"] >= due:
            return (entry, row), zone, None
        prior, prior_close = row["day"], row["close"]
    return None, None, "尚无窗口结束后的已确认收盘价"


def _score_row(d, prices, now, window_days):
    row = {k: d[k] for k in ("decision_id", "date", "symbol", "verdict", "feedback_status", "execution_evidence")}
    row.update(status="unavailable", reason=None, currency=None, system_net=None, user_net=None,
               hold_net=None, paper_net=None, user_minus_system=None, user_minus_hold=None,
               reference_notional=None, terminal_day=None, plan_ref=None, bound_at=None,
               entry_day=None, entry_reference_price=None, suggested_price=None, system_reason=None)
    real = d["matched_trades"]
    stated = (d["execution"] or {}).get("reported_fills")
    if ((real and stated) or any(execution_evidence(t) == "ambiguous" for t in d["linked_trades"])
            or len({execution_evidence(t) for t in real}) > 1 or any(t.get("fill_conflict") for t in real)
            or len({trade_identity(t) for t in real}) != len(real)):
        row["execution_evidence"] = "ambiguous"
    registered = d["registered_plan"]
    day = date.fromisoformat(d["date"])
    plan = None
    if registered:
        plan = registered["receipt"]
        bound = datetime.fromisoformat(registered["bound_at"])
        zone = ZoneInfo(prices[0]["timezone"]) if prices else timezone.utc
        day = bound.astimezone(zone).date()
        row.update(currency=plan["currency"], plan_ref=plan["plan_ref"], bound_at=bound.isoformat(),
                   suggested_price=plan["price"])
    else:
        zone = timezone.utc
    due = day + timedelta(days=window_days)
    row["due_day"] = due.isoformat()
    if now.astimezone(zone).date() < due:
        row.update(status="unmatured", reason="尚未到登记窗口的估值日")
        return row
    if not plan:
        row["reason"] = "此决议没有登记当时展示的数量、报价和费用"
        return row
    marks, zone, error = _market_window(plan, bound, window_days, prices, now)
    if error:
        row["reason"] = error
        return row
    entry, mark = marks
    row.update(terminal_day=mark["day"], entry_day=entry["day"], entry_reference_price=entry["close"])
    first_at = datetime.fromisoformat(entry["end_at"]) if entry["end_at"] else date.fromisoformat(entry["day"])
    terminal = datetime.fromisoformat(mark["end_at"]) if mark["end_at"] else date.fromisoformat(mark["day"])
    evidence = row["execution_evidence"]

    def observed(trades, executed, evidence):
        if (evidence == "ambiguous" or any(t.get("fill_conflict") for t in trades)
                or len({trade_identity(t) for t in trades}) != len(trades)):
            return None, "成交来源、归属或重复记录需要核对"
        if executed is None:
            return None, "尚无实际成交或明确未执行的记录"
        if executed is False:
            return (), None
        if not trades:
            return None, "已回报执行，缺少绑定的成交数量、成本和时间"
        return fill_legs(trades, plan, bound, terminal, mark["day"], zone)

    if stated and evidence == "self_reported":
        # Explicit user-reported fills belong to the decision journal only. Linked
        # ledger fills take their independent provenance from the execution ledger.
        details = [{"ts": f["executed_at"], "direction": f["side"], "units": f["units"], "price": f["price"],
                    "fill_currency": f["currency"], "fee": f["fee"], "fee_currency": f["currency"],
                    "fee_status": "reported" if f["fee"] else "reported_zero"} for f in stated]
        legs, reason = fill_legs(details, plan, bound, terminal, mark["day"], zone)
    else:
        legs, reason = observed(real, d["executed"], evidence)
    def amounts(legs):
        return net_results(plan, entry["close"], mark["close"], first_at=first_at, terminal_at=terminal, fills=legs)

    row.update(amounts(legs))
    if (plan["action"] == "BUY" and entry["close"] > plan["price"]
            or plan["action"] == "SELL" and entry["close"] < plan["price"]):
        row["system_reason"] = "登记后首个完整交易日收盘未达到展示价的买入上限或卖出下限，无法确认模拟成交"
    if d["simulated_executed"] is not None or d["simulated_matched_trades"]:
        paper, paper_reason = observed(d["simulated_matched_trades"], d["simulated_executed"], "paper")
        paper_amounts = amounts(paper)
        row["paper_net"] = paper_amounts["user_net"]
        row["paper_reason"] = paper_reason
        if evidence == "paper":
            reason = paper_reason
    if reason or row["system_reason"]:
        row["reason"] = reason or row["system_reason"]
    elif None in (row["system_net"], row["hold_net"], row["paper_net"] if evidence == "paper" else row["user_net"]):
        row["reason"] = "缺少适用于期末剩余持仓的退出费率"
    else:
        row["status"] = "scored"
    return row


def user_alpha_scorecard(days: int = 90, window_days: int = 30) -> dict:
    """Per-decision comparison; cohort means never add overlapping positions or currencies."""
    from openinvest.core.memory_store import MEMORY_ROOT
    from openinvest.db import market_store, trades_db

    if type(days) is not int or not 1 <= days <= 3650 or type(window_days) is not int or window_days not in (1, 7, 30):
        raise ValueError("days 须为 1..3650，window_days 须为 1、7 或 30")
    now = datetime.now(timezone.utc)
    trades = history_as_trades(_load_jsonl(MEMORY_ROOT / "portfolio_history.jsonl"))
    _fill_fees(MEMORY_ROOT, trades)
    trades += _rows(Path(trades_db.DB_PATH), "SELECT * FROM trades ORDER BY ts DESC")
    decisions = list_decisions(days, root=MEMORY_ROOT, trades=trades, as_of=now)
    prices = {}
    for d in decisions:
        if d["registered_plan"] and d["symbol"] not in prices:
            prices[d["symbol"]] = _rows(Path(market_store.DB_PATH), """
                SELECT * FROM completed_native_closes WHERE symbol=? AND julianday(received_at)<=julianday(?)
                ORDER BY day""", (d["symbol"], now.isoformat()), optional_table="completed_native_closes")
    rows = [_score_row(d, prices.get(d["symbol"], []), now, window_days) for d in decisions]
    return {"status": "ok", "days": days, "window_days": window_days, "count": len(rows), "rows": rows,
            "cohorts": evidence_cohorts(rows), "method":
            "按首次登记方案的原生币种计算持仓损益。系统保留登记数量，以登记后首个完整交易日收盘模拟限价成交：买入不得高于展示价，卖出不得低于展示价，按冻结费率计费。用户按已关联成交与实际费用计算。"
            "原持仓按该首日收盘估值，维持持仓作基线。三者均按窗口到期当日或之后首个收盘价和登记的卖出费率估算退出。均值按各决策的名义金额归一化，属于逐笔比较。"}
