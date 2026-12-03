"""Qualified public JD quotes remain market evidence in both preparation paths."""

from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json

import pytest

from openinvest.services import jd_gold_quote as jd
from tests.test_gc_holder_market_plans import DOWN, UP, proxy_source, run_direct
from tests.test_gold_reference_opportunity import fx_market
from tests.test_market_reference import NOW
from tests.test_price_sentinel import pipeline


CUTOFF = datetime(2026, 12, 1, 8, 30, tzinfo=timezone.utc)


def _original(cutoff, updates=None):
    requested, received = cutoff - timedelta(seconds=3), cutoff - timedelta(seconds=1)
    payload = {"success": True, "resultCode": 0, "resultData": {"code": "00000000", "data": {
        "productSku": jd.SKU, "demode": False, "time": str(int((cutoff - timedelta(seconds=2)).timestamp() * 1000)),
        "buyPrice": "800.12", "sellPrice": "796.10", **(updates or {}),
    }}}
    raw = (json.dumps(payload) + "\n").encode()
    return raw, requested, received


def _original_terms(cutoff, updates=None):
    payload = {"success": True, "resultCode": 0, "resultData": {"code": "00000000", "data": {
        "productSku": int(jd.SKU), "tradeStatus": 0, "buyRate": 0, "sellRate": 0.4, **(updates or {}),
    }}}
    raw = (json.dumps(payload) + "\n").encode()
    return raw, cutoff - timedelta(seconds=1), cutoff


def test_exact_public_response_rebinds_the_two_sides_and_clocks():
    raw, requested, received = _original(CUTOFF)
    quote = jd.capture_jd_gold_quote(fetch=lambda: (raw, requested, received), now=CUTOFF)
    assert quote["customer_buy"] == "800.12"
    assert quote["customer_sell"] == "796.10"
    assert quote["source_sha256"] == sha256(raw).hexdigest()
    assert quote["raw_response"].encode() == raw
    assert quote["requested_at"] == requested.isoformat()
    assert quote["received_at"] == received.isoformat()
    assert "Bank bid 796.10 (sellPrice), bank ask 800.12 (buyPrice) CNY/g" in jd.jd_gold_quote_brief(quote)
    assert jd.validate_jd_gold_quote(quote, as_of=CUTOFF) == quote
    assert jd.validate_jd_gold_quote({**quote, "customer_buy": "798.20"}, as_of=CUTOFF) is None
    assert jd.validate_jd_gold_quote({**quote, "raw_response": quote["raw_response"].strip()}, as_of=CUTOFF) is None
    assert jd.validate_jd_gold_quote(quote, as_of=CUTOFF - timedelta(seconds=2)) is None
    assert jd.validate_jd_gold_quote(quote, as_of=CUTOFF + timedelta(minutes=5)) is None
    assert jd.capture_jd_gold_quote(fetch=lambda: _original(CUTOFF, {"sellPrice": "800.12"}), now=CUTOFF)


@pytest.mark.parametrize(("code", "label"), [(0, "trading"), (1, "market closed"), (2, "under maintenance")])
def test_public_product_terms_are_hash_bound_to_the_same_posting(code, label):
    original = _original_terms(CUTOFF, {"tradeStatus": code})
    quote = jd.capture_jd_gold_quote(fetch=lambda: _original(CUTOFF), fetch_terms=lambda: original, now=CUTOFF)
    terms = quote["public_product_terms"]
    assert terms["source_sha256"] == sha256(original[0]).hexdigest()
    assert terms["public_trade_status"] == label
    assert (terms["published_buy_fee_percent"], terms["published_sell_fee_percent"]) == ("0", "0.4")
    assert jd.validate_jd_gold_quote(quote, as_of=CUTOFF) == quote
    assert jd.validate_jd_gold_quote({**quote, "public_product_terms": {
        **terms, "published_sell_fee_percent": "0.04"
    }}, as_of=CUTOFF) is None
    assert jd.validate_jd_gold_quote({**quote, "public_product_terms": {
        **terms, "raw_response": terms["raw_response"].strip()
    }}, as_of=CUTOFF) is None
    brief = jd.jd_gold_quote_brief(quote)
    assert f"JD marks this public product as {label}" in brief
    assert "purchase fee 0% and redemption fee 0.4%" in brief
    assert "the customer's ability to execute remain unknown" in brief


@pytest.mark.parametrize("defect", [
    "late", "before_price", "unknown_status", "boolean_status", "other_sku", "invalid_fee", "over_nested_json",
    "unavailable",
])
def test_absent_or_unqualified_product_terms_do_not_discard_a_fresh_posting(defect):
    def fetch_terms():
        if defect == "unavailable":
            raise TimeoutError
        if defect == "late":
            return _original_terms(CUTOFF + timedelta(seconds=1))
        if defect == "before_price":
            return _original_terms(CUTOFF - timedelta(seconds=1))
        if defect == "over_nested_json":
            return b"[" * 8000 + b"0" + b"]" * 8000, CUTOFF - timedelta(seconds=1), CUTOFF
        return _original_terms(CUTOFF, {
            "unknown_status": {"tradeStatus": 3}, "boolean_status": {"tradeStatus": True},
            "other_sku": {"productSku": 123}, "invalid_fee": {"sellRate": -0.4},
        }[defect])

    quote = jd.capture_jd_gold_quote(fetch=lambda: _original(CUTOFF), fetch_terms=fetch_terms, now=CUTOFF)
    assert quote == jd.capture_jd_gold_quote(fetch=lambda: _original(CUTOFF), now=CUTOFF)
    assert "public_product_terms" not in quote


def test_rechecks_original_posting_age_after_terms_timeout(monkeypatch):
    def timeout():
        raise TimeoutError

    clocks = iter((CUTOFF, CUTOFF + jd.MAX_QUOTE_AGE))
    monkeypatch.setattr(jd, "observation_now", lambda: next(clocks))
    assert jd.capture_jd_gold_quote(fetch=lambda: _original(CUTOFF), fetch_terms=timeout) is None


@pytest.mark.parametrize("fields", [
    {"productSku": "2000012345"}, {"demode": True}, {"demode": 0}, {"sellPrice": "801.12"},
    {"sellPrice": "0"}, {"sellPrice": None}, {"buyPrice": "NaN"}, {"dataList": []},
    {"time": "1796113800"}, {"time": str(int((CUTOFF + timedelta(seconds=5)).timestamp() * 1000))},
    {"time": str(int((CUTOFF - timedelta(minutes=6)).timestamp() * 1000))},
])
def test_mock_wrong_product_invalid_prices_bars_and_unavailable_clocks_are_unknown(fields):
    assert jd.capture_jd_gold_quote(fetch=lambda: _original(CUTOFF, fields), now=CUTOFF) is None


@pytest.mark.parametrize(("old", "replacement"), [
    (b'"success": true', b'"success": false'), (b'"resultCode": 0', b'"resultCode": true'),
    (b'"00000000"', b'"ERROR"'), (b'"buyPrice":', b'"buyPrice": 1, "buyPrice":'),
    (b'"800.12"', b'1.1e9999999999999999999999999999'),
])
def test_failed_and_ambiguous_response_wrappers_are_unknown(old, replacement):
    raw, requested, received = _original(CUTOFF)
    changed = raw.replace(old, replacement)
    assert changed != raw
    assert jd.capture_jd_gold_quote(fetch=lambda: (changed, requested, received), now=CUTOFF) is None


def test_isolation_wrong_product_and_unconfirmed_holding_never_fetch(monkeypatch):
    from openinvest.core.runner.loaders import add_jd_gold_market_quote

    def fail_fetch():
        pytest.fail("historical and unconfigured use must never request a live quote")

    monkeypatch.setattr(jd, "_fetch_public", fail_fetch)
    monkeypatch.setenv("INVEST_TEST_ISOLATED", "1")
    assert jd.capture_jd_gold_quote() is None
    monkeypatch.delenv("INVEST_TEST_ISOLATED")
    assert jd.capture_jd_gold_quote(now=CUTOFF) is None
    monkeypatch.setattr(jd, "capture_jd_gold_quote", fail_fetch)
    quantity = {"status": "qualified", "value": 1.0, "unit": "g"}
    position = {"symbol": "GC=F", "quantity": quantity}
    opted_in = {"symbol": "GC=F", "gold_review_product": jd.PRODUCT}
    assert add_jd_gold_market_quote("market", {"symbol": "GC=F"}, position, None) == ("market", None)
    assert add_jd_gold_market_quote("market", {**opted_in, "gold_review_product": jd.SKU}, position, None) == ("market", None)
    assert add_jd_gold_market_quote("market", {**opted_in, "symbol": "GLD"}, position, None) == ("market", None)
    assert add_jd_gold_market_quote("market", opted_in, {**position, "quantity": {**quantity, "unit": "oz"}}, None) == ("market", None)
    assert add_jd_gold_market_quote("market", opted_in, {**position, "quantity": {**quantity, "status": "unknown"}}, None) == ("market", None)


@pytest.mark.parametrize("state", ["off", "qualified", "missing"])
def test_normal_direct_and_coordinator_bind_same_public_quote_without_changing_native_mark(fx_market, monkeypatch, state):
    from openinvest.core.committee.reasoning_quality import proposal_sources
    from openinvest.core.committee.scenarios import validate_market_citations
    from openinvest.core.decision_evidence import load_context
    from openinvest.core.portfolio_manager import PortfolioManager
    from openinvest.core.runner import coordinator, session
    from openinvest.utils import exchange_fee
    from tests.test_committee_contract import _mock_for_symbol_path
    from tests.test_prepare_committee import _mock_world

    model_frames, frames = fx_market
    store = model_frames.store
    strategy = store.read("strategy")
    target, = strategy.metadata["target_assets"]
    if state != "off":
        store.write("strategy", "Synthetic", {**strategy.metadata,
            "target_assets": [{**target, "gold_review_product": jd.PRODUCT}]}, "")
    portfolio = PortfolioManager(store=store)
    _mock_world.__wrapped__(monkeypatch)
    forwarded = _mock_for_symbol_path(monkeypatch)
    monkeypatch.setattr("openinvest.core.portfolio_manager.PortfolioManager", lambda *args, **kwargs: portfolio)
    monkeypatch.setattr(session, "PortfolioManager", lambda: portfolio)
    monkeypatch.setattr(session, "get_history_data", lambda symbol, *args: frames[symbol])
    monkeypatch.setattr(exchange_fee, "get_history_data", lambda symbol, *args: frames[symbol])
    monkeypatch.setattr("openinvest.services.review_plans.observe_prepared_market", lambda *a, **kw: None)
    current = datetime.now(timezone.utc)
    witness = jd.capture_jd_gold_quote(fetch=lambda: _original(current), now=current)
    calls = []

    def fetch():
        calls.append(True)
        return witness if state == "qualified" else None

    monkeypatch.setattr(jd, "capture_jd_gold_quote", fetch)
    direct = session.run_committee_for_symbol("GC=F", max_debate_rounds=1, shared_macro_view="synthetic",
                                              event_brief="", portfolio_summary_override="synthetic")
    prepared = coordinator.prepare_committee_brief("GC=F")
    assert "context_id" in prepared and "input_health" in direct, (prepared, direct)
    assert len(calls) == (0 if state == "off" else 2)
    context_ids = [direct["input_health"]["context_id"], prepared["context_id"]]
    for context_id in context_ids:
        inputs = load_context(store.root, context_id, "GC=F")["inputs"]
        market = inputs["market_data"]
        if state != "off":
            brief = jd.jd_gold_quote_brief(witness if state == "qualified" else None)
            assert brief in market
            sources = proposal_sources(inputs, {})
            assert brief in sources["market"]["text"]
            checked = validate_market_citations([{"citation_id": "CzBank", "source_id": "market",
                "source_quote": brief.splitlines()[0]}], market_sources=sources, context_id=context_id)
            assert checked["status"] == "bound" and checked["citations"][0]["source_id"] == "market"
        else:
            assert jd.PRODUCT not in market
        assert inputs.get("jd_gold_market_quote") == (witness if state == "qualified" else None)
        assert inputs.get("native_bank_quote") is None
        assert inputs["position_facts"]["quote"].get("price") != 800.12
        assert (inputs.get("market_reference") or {}).get("price") != 800.12
        assert "raw_response" not in market
    assert (jd.PRODUCT in forwarded[0]["market_data"]) == (state != "off")
    assert (jd.PRODUCT in prepared["prompts"]["cio"]) == (state != "off")


def test_evidence_rejects_changed_market_text_and_wrong_association():
    from openinvest.core.decision_evidence import _validate_jd_gold_market_quote

    quote = jd.capture_jd_gold_quote(fetch=lambda: _original(CUTOFF), now=CUTOFF)
    facts = {"jd_gold_market_quote": quote, "target": {"gold_review_product": jd.PRODUCT},
             "market_data": jd.jd_gold_quote_brief(quote)}
    _validate_jd_gold_market_quote(facts, "GC=F", CUTOFF)
    with pytest.raises(ValueError, match="JD public gold"):
        _validate_jd_gold_market_quote({**facts, "market_data": facts["market_data"].replace("796.10", "797.00")}, "GC=F", CUTOFF)
    with pytest.raises(ValueError, match="JD public gold"):
        _validate_jd_gold_market_quote(facts, "GLD", CUTOFF)


@pytest.mark.parametrize("use_quote", ["support", "alternative", "status", "status_and_fee", "fee", "title", "unused", "absent"])
def test_current_gold_direction_expires_only_with_a_bound_jd_citation(monkeypatch, run_direct, use_quote):
    from openinvest.core import decision_evidence as evidence
    from openinvest.core.holder_direction import current_public_verdict
    from openinvest.utils.market_observation import utc_time

    quote = jd.capture_jd_gold_quote(fetch=lambda: _original(NOW), fetch_terms=lambda: _original_terms(NOW), now=NOW)
    lines = jd.jd_gold_quote_brief(quote).splitlines()
    quote_line = lines[0]
    jd_expiry = utc_time(quote["observed_at"]) + jd.MAX_QUOTE_AGE
    support = {
        "support": quote_line, "status": lines[3], "status_and_fee": "\n".join(lines[3:5]), "fee": lines[4],
        "title": quote_line.split(" Quote time ", 1)[0],
    }.get(use_quote, DOWN)
    citations = {"support": support, "counter": UP}
    market_assessment = {"event": "terminal_return", "direction": "uncertain", "horizon": "five completed sessions",
                         "support": "[support]", "counterevidence": "[counter]"}
    if use_quote == "alternative":
        citations["jd"] = quote_line
        market_assessment["support"] = "[jd]"
    verdict, public, store = run_direct({"market_assessment": market_assessment, "market_citations": [
        {"citation_id": ident, "source_id": "market", "source_quote": line} for ident, line in citations.items()
    ]}, jd_observation=None if use_quote == "absent" else quote)

    dependent = use_quote in ("support", "alternative", "status", "status_and_fee")
    assert public["verdict"] == "TRIM"
    public_expiry = utc_time(public["holder_direction_display"]["market_valid_until"])
    if dependent:
        assert public_expiry == jd_expiry
    else:
        assert public_expiry > jd_expiry
    assert evidence.load_context(store.root, verdict["context_id"], "GC=F")["inputs"].get(
        "jd_gold_market_quote") == (None if use_quote == "absent" else quote)
    reference = {"decision_id": verdict["decision_id"]}
    monkeypatch.setattr(evidence, "utc_now", lambda: jd_expiry)
    assert evidence.current_decision(store.root, reference, "GC=F", purpose="display")
    assert evidence.current_decision(store.root, reference, "GC=F", purpose="completion")

    monkeypatch.setattr(evidence, "utc_now", lambda: jd_expiry + timedelta(microseconds=1))
    assert evidence.current_decision(store.root, reference, "GC=F", purpose="display") is not dependent
    assert evidence.current_decision(store.root, reference, "GC=F", purpose="completion") is not dependent
    replay = current_public_verdict(store.root, "GC=F", verdict)
    assert replay["verdict"] == ("UNCLEAR" if dependent else "TRIM")
    historical = evidence.latest_display_decision(store.root, "GC=F", for_continuation=True)
    assert historical["decision_id"] == verdict["decision_id"]


def test_jd_quote_expires_while_the_committee_is_working(monkeypatch, run_direct):
    from openinvest.core import decision_evidence as evidence

    quote = jd.capture_jd_gold_quote(fetch=lambda: _original(NOW), now=NOW)
    quote_line = jd.jd_gold_quote_brief(quote).splitlines()[0]
    original_record = evidence.record_decision

    def delayed_record(*args, **kwargs):
        with monkeypatch.context() as clock:
            clock.setattr(evidence, "utc_now", lambda: NOW + jd.MAX_QUOTE_AGE)
            return original_record(*args, **kwargs)

    monkeypatch.setattr(evidence, "record_decision", delayed_record)
    verdict, public, store = run_direct({"market_citations": [
        {"citation_id": "support", "source_id": "market", "source_quote": quote_line},
        {"citation_id": "counter", "source_id": "market", "source_quote": UP},
    ]}, jd_observation=quote)

    assert public["verdict"] == "UNCLEAR"
    assert public["qualification_reason"] == "jd_gold_quote_expired"
    assert evidence.latest_display_decision(store.root, "GC=F") is None
    path = store.root / ".evidence/decisions" / (verdict["decision_id"] + ".json")
    payload = json.loads(path.read_text())["payload"]
    assert payload["raw_proposal"]["fields"]["market_citations"][0]["source_quote"] == quote_line
    assert payload["validated_proposal"]["alloc_cny"] == 0

def test_jd_logs_unconfirmed_http_and_raises_local_adapter_faults(tmp_path, caplog):
    from urllib.error import HTTPError

    def unavailable():
        raise HTTPError(jd.PRICE_URL, 503, "synthetic unavailable", {}, None)

    assert jd.capture_jd_gold_quote(fetch=unavailable, now=CUTOFF) is None
    quote = jd.capture_jd_gold_quote(fetch=lambda: _original(CUTOFF), fetch_terms=unavailable, now=CUTOFF)
    assert quote and "public_product_terms" not in quote
    assert [(r.source_stage, r.fetch_status, r.error_type) for r in caplog.records
            if r.msg == "jd_gold_source_unavailable"] == [
        ("price", "failed", "HTTPError"), ("terms", "failed", "HTTPError")
    ]

    def missing_file():
        return (tmp_path / "missing-local-terms").read_bytes()

    with pytest.raises(FileNotFoundError):
        jd.capture_jd_gold_quote(fetch=lambda: _original(CUTOFF), fetch_terms=missing_file, now=CUTOFF)
    with pytest.raises(ValueError, match="unpack"):
        jd.capture_jd_gold_quote(fetch=lambda: (), now=CUTOFF)
