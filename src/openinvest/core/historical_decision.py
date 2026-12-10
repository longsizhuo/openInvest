"""Read original, sealed market reasoning without treating historical recommendations as fills."""

from pathlib import Path
import re

from openinvest.core.evidence_eligibility import read_sealed_record


def _original_comex_reference(inputs, prepared):
    """Recompute the original market citation from its sealed provider row."""
    from openinvest.services.position_facts import build_market_reference
    from openinvest.utils.market_observation import utc_time

    snapshot, reference = inputs.get("ohlcv_snapshot"), inputs.get("market_reference")
    if snapshot is None or reference is None:
        return None
    source = snapshot.get("source_observation")
    if not source or not snapshot.get("values") or "Close" not in snapshot.get("columns", []):
        return None
    observed = utc_time(snapshot["observed_by_analysis_at"])
    received = utc_time(source.get("received_at"))
    if (
        snapshot["fetch_failed"] is not False
        or not observed
        or not received
        or not received <= observed <= prepared
        or source.get("provider") != "yfinance"
        or source.get("symbol") != "GC=F"
        or source.get("provider_symbol") != "GC=F"
        or source.get("instrument_type") != "FUTURE"
        or source.get("currency") != "USD"
        or source.get("price_basis") not in ("adjusted_close", "raw_close")
    ):
        return None
    close = snapshot["values"][-1][snapshot["columns"].index("Close")]
    import pandas as pd

    rows = pd.DataFrame({"Close": [close]}, index=[pd.Timestamp(snapshot["index"][-1])])
    rows.attrs["source_observation"] = source
    rebuilt = build_market_reference("GC=F", frame=rows, current_price=reference["price"], as_of=prepared)
    if rebuilt != reference or rebuilt["status"] != "qualified":
        return None
    return {key: rebuilt[key] for key in ("price", "currency", "unit", "asof", "freshness", "source_ref")} | {
        "symbol": "GC=F",
        "market": "COMEX",
        "provider": source.get("provider"),
    }


def historical_native_reasoning(root: Path, symbol: str, decision_id: str) -> dict | None:
    """Project reviewed historical reasoning from the exact sealed parent and inputs."""
    from openinvest.services.review_plans import _BANK_GOLD_SOURCE, _BANK_GOLD_SYMBOL
    from openinvest.utils.market_observation import utc_time

    if symbol not in (_BANK_GOLD_SYMBOL, "GC=F") or not re.fullmatch(r"[a-f0-9]{32}", decision_id or ""):
        return None
    try:
        record = read_sealed_record(root / ".evidence/decisions" / (decision_id + ".json"), id_field="decision_id")
        decision = record["payload"]
        context_id = decision["context_id"]
        final = decision["validated_proposal"]
        review = final.get("reasoning_review") or {}
        if (
            decision["symbol"] != symbol
            or decision["decision_id"] != decision_id
            or not re.fullmatch(r"[a-f0-9]{32}", context_id or "")
            or review.get("status") != "passed"
            or review.get("issues")
            or final.get("decision_status") == "DATA_UNTRUSTED"
        ):
            return None
        sealed = read_sealed_record(root / ".evidence/contexts" / (context_id + ".json"), id_field="context_id")
        context = sealed["payload"]
        prepared = utc_time(context["prepared_at"])
        recorded = utc_time(decision["recorded_at"])
        if (
            context["context_id"] != context_id
            or context["symbol"] != symbol
            or not prepared
            or not recorded
            or prepared > recorded
        ):
            return None

        market = final.get("market_assessment") or {}
        result = {
            "decision_id": decision_id,
            "decision_sha256": record["sha256"],
            "context_sha256": sealed["sha256"],
            "analysis_as_of": context["prepared_at"],
            "direction": final.get("verdict"),
            "execution": "unknown",
            "original_forecast_horizon": market.get("horizon") if isinstance(market.get("horizon"), str) else None,
            "market_assessment": {k: market[k] for k in ("direction", "support", "counterevidence") if k in market},
        }
        proposed = final.get("_raw_proposal") or decision.get("raw_proposal") or {}
        if final.get("verdict") == proposed.get("verdict") == "HOLD":
            hold = next(
                (
                    option
                    for option in final.get("alternatives", [])
                    if isinstance(option, dict)
                    and option.get("kind") == "HOLD_EXISTING"
                    and option.get("applicability") == "applicable"
                ),
                None,
            )
            if hold:
                result["hold_tradeoff"] = {k: hold[k] for k in ("support", "counterevidence") if k in hold}
        inputs = context["inputs"]
        if symbol == "GC=F":
            original = _original_comex_reference(inputs, prepared)
            if original is None:
                result["original_market_reference_status"] = "unknown"
            else:
                result["original_market_reference"] = original
            return result
        reference = inputs.get("market_reference") or {}
        observed = utc_time(reference.get("asof"))
        if (
            reference.get("status") == "qualified"
            and reference.get("scope") == "market_snapshot_not_position_quote"
            and (reference.get("currency"), reference.get("unit")) == ("CNY", "g")
            and observed
            and observed <= prepared
        ):
            result["original_market_reference"] = {
                k: reference[k]
                for k in ("price", "currency", "unit", "asof", "freshness", "source_ref")
                if k in reference
            }
            if inputs.get("native_bank_tape_id"):
                result["original_market_reference"]["source_id"] = _BANK_GOLD_SOURCE
        posting = inputs.get("native_bank_quote") or {}
        posted, received = utc_time(posting.get("observed_at")), utc_time(posting.get("received_at"))
        if (
            posting.get("source_id") == _BANK_GOLD_SOURCE
            and posting.get("symbol") == symbol
            and (posting.get("currency"), posting.get("unit")) == ("CNY", "g")
            and posted
            and received
            and posted <= received <= prepared
        ):
            result["original_bank_posting"] = {
                k: posting[k] for k in ("source_id", "observed_at", "bid", "ask", "currency", "unit")
            }
        return result
    except FileNotFoundError:
        return None
