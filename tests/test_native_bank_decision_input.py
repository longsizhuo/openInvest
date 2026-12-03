"""The same approved bank observations reach both committee entry points."""
import json
from datetime import datetime, time, timedelta, timezone

import pytest

from openinvest.core.evidence_eligibility import Eligibility, digest
from openinvest.core.memory_store import MemoryStore
from openinvest.core.runner.loaders import add_bank_plan_trigger_evidence, load_committee_history, load_market_reference
from tests.test_committee_contract import _mock_for_symbol_path, _seed_minimal_memory
from tests.test_evidence_eligibility import approve
from tests.test_prepare_committee import _mock_world, _FakePM

SYMBOL = "BOT-CNY-GOLD"
TAIPEI = timezone(timedelta(hours=8))


def _tape(cutoff):
    day = cutoff.astimezone(TAIPEI).date()
    quotes = []
    for offset in range(12, 0, -1):
        observed = datetime.combine(day - timedelta(days=offset), time(21), TAIPEI)
        quotes.append({
            "observed_at": observed.isoformat(),
            "received_at": (observed + timedelta(minutes=2)).isoformat(),
            "bid": str(700 - offset),
            "ask": str(702 - offset),
        })
    return {
        "contract": "openinvest.native_bank_tape.v1",
        "symbol": SYMBOL,
        "source_id": "bank_of_taiwan_gold_passbook_after_hours",
        "currency": "CNY",
        "unit": "g",
        "origin": "live",
        "series": "completed_after_hours",
        "valid_until": (cutoff + timedelta(days=1)).isoformat(),
        "quotes": quotes,
    }


def _write_tape(store, tape, *, grant=True):
    tape_id = "native_bank_tape:" + digest(tape)
    path = store.data_root / "integrity" / "native-bank-tape.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(tape))
    if grant:
        approve(store.data_root, tape_id, tape)
    return tape_id


def _forbidden_fetch(*args, **kwargs):
    pytest.fail("native bank history reached a generic fetch")


def _write_current_quote(store, at):
    from tests.test_review_plans_quality import _bank_quote

    quote = {**_bank_quote(at, origin='live'), 'bid': 735.25, 'ask': 741.75}
    key = 'native_bank_quote:' + digest(quote)
    path = store.data_root / 'integrity/native-bank-quote.json'
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(quote))
    approve(store.data_root, key, quote)
    return quote, key


@pytest.mark.parametrize("has_plans", [True, False])
def test_sealed_bank_decision_retains_independent_deadlines_after_posting_expiry(
        tmp_path, native_bank_session_clock, has_plans):
    from openinvest.core.decision_evidence import load_context, prepare_context, record_decision

    store = MemoryStore(tmp_path / "memory")
    published = native_bank_session_clock[0]
    quote, _ = _write_current_quote(store, published)
    target = {"instrument": SYMBOL, "currency": "CNY", "unit": "g", "feed": quote["source_id"],
              "roll_rule": "fixed", "horizon_sessions": 5, "anchor_sha256": "a" * 64}
    endpoint = (published + timedelta(days=7)).isoformat()
    prepared = prepare_context(store.root, SYMBOL, {
        "native_bank_quote": quote, "forecast_evaluation": {"target": target, "forecast_endpoint": endpoint},
    })
    frozen = load_context(store.root, prepared["context_id"], SYMBOL)
    native_bank_session_clock[0] += timedelta(minutes=26)
    decision = {"verdict": "HOLD", "market_assessment": {"event": "terminal_return", "direction": "bearish"}}
    if has_plans:
        decision["market_assessment"]["forecast_target"] = target
        for name, hours in (("review_plan", 1), ("risk_review_plan", 2)):
            decision[name] = {"conditions": [{"metric": "bank_bid", "op": "<", "value": 730, "unit": "CNY/g"}],
                              "expires_at": (published + timedelta(hours=hours)).isoformat()}
    result = record_decision(store.root, SYMBOL, {}, decision, {}, context_id=prepared["context_id"],
                             prepared_context=frozen, defer_generation=True)
    path = store.root / ".evidence/decisions" / (result["decision_id"] + ".json")
    payload = json.loads(path.read_text())["payload"]
    assert payload["execution"] == "unknown"
    clocks = payload["decision_clocks"]
    assert set(clocks) == ({"review_plan", "risk_review_plan"} if has_plans else {"market_assessment"})
    for name, clock in clocks.items():
        assert clock == {
            "source_published_at": quote["observed_at"], "system_visible_at": quote["received_at"],
            "decision_completed_at": native_bank_session_clock[0].isoformat(),
            "quote_expires_at": (published + timedelta(minutes=25)).isoformat(),
            "review_expires_at": decision[name]["expires_at"] if has_plans else None,
            "forecast_endpoint": endpoint if has_plans else None,
        }


def test_approved_bank_input_is_dated_close_only_and_revocable(tmp_path):
    store = MemoryStore(tmp_path / "memory")
    cutoff = datetime(2025, 2, 8, 2, tzinfo=TAIPEI)
    tape = _tape(cutoff)
    tape_id = _write_tape(store, tape)

    frame = load_committee_history(SYMBOL, "2y", store, fetch=_forbidden_fetch, as_of=cutoff)
    assert list(frame) == ["Close"]
    assert frame["Close"].iloc[-1] == 700.0
    assert frame.attrs["native_bank_tape_id"] == tape_id
    assert "native_bank_quote" not in frame.attrs
    assert "bank bid 699.00000; bank ask 701.00000" in frame.attrs["native_bank_entry_brief"]
    assert "bank bid 699.00000 is above its own prior range 694.00000 to 698.00000" in frame.attrs["native_bank_entry_brief"]
    market = load_market_reference(SYMBOL, frame, 700.0)
    assert market["status"] == "qualified" and market["is_fresh"] is False
    assert market["scope"] == "market_snapshot_not_position_quote"
    assert (market["currency"], market["unit"]) == ("CNY", "g")

    Eligibility(store.data_root).revoke(tape_id, "synthetic withdrawal")
    frame = load_committee_history(SYMBOL, "2y", store, fetch=_forbidden_fetch, as_of=cutoff)
    assert frame.empty and frame.attrs["native_bank_tape_unavailable"]


@pytest.mark.parametrize("reason", [
    "missing", "unapproved", "tampered", "archive", "late_reception", "only_current_taipei_day",
    "naive_timestamp", "crossed", "expired", "expiry_beyond_four_days", "crossed_same_day",
])
def test_bank_input_refuses_ineligible_dated_rows(tmp_path, reason):
    store = MemoryStore(tmp_path / "memory")
    cutoff = datetime(2025, 2, 8, 2, tzinfo=TAIPEI)
    tape = _tape(cutoff)
    if reason == "tampered":
        _write_tape(store, tape)
        tape["quotes"][-1]["bid"] = "698"
    elif reason == "archive":
        tape["origin"] = "archive"
    elif reason == "late_reception":
        tape["quotes"][-1]["received_at"] = (cutoff + timedelta(seconds=1)).isoformat()
    elif reason in ("only_current_taipei_day", "crossed_same_day"):
        tape["quotes"][-1]["observed_at"] = (cutoff - timedelta(minutes=2)).isoformat()
        tape["quotes"][-1]["received_at"] = (cutoff - timedelta(minutes=1)).isoformat()
        if reason == "only_current_taipei_day":
            tape["quotes"] = tape["quotes"][-1:]
        else:
            tape["quotes"][-1]["bid"] = "702"
    elif reason == "naive_timestamp":
        tape["quotes"][-1]["received_at"] = "2025-02-07T21:02:00"
    elif reason == "crossed":
        tape["quotes"][-1]["bid"] = "702"
    elif reason == "expired":
        tape["valid_until"] = (cutoff - timedelta(seconds=1)).isoformat()
    elif reason == "expiry_beyond_four_days":
        tape["valid_until"] = (cutoff + timedelta(days=4)).isoformat()
    if reason != "missing":
        _write_tape(store, tape, grant=reason not in {"unapproved", "tampered"})

    frame = load_committee_history(SYMBOL, "2y", store, fetch=_forbidden_fetch, as_of=cutoff)
    assert frame.empty and frame.attrs["native_bank_tape_unavailable"]


@pytest.mark.parametrize("posting", ["newer", "same", "contradictory", "older", "unapproved"])
def test_current_taipei_completed_row_does_not_hide_earlier_history(tmp_path, posting):
    store = MemoryStore(tmp_path / "memory")
    cutoff = datetime(2025, 2, 7, 19, 20, tzinfo=TAIPEI)
    completed_at = cutoff - timedelta(minutes=10)
    quote_at = completed_at + timedelta(minutes={"newer": 3, "same": 0, "contradictory": 0,
                                                "older": -1, "unapproved": 3}[posting])
    quote, quote_id = _write_current_quote(store, quote_at)
    if posting == "unapproved":
        Eligibility(store.data_root).revoke(quote_id, "synthetic withdrawal")
    tape = _tape(cutoff)
    tape["quotes"].append({
        "observed_at": completed_at.isoformat(),
        "received_at": (completed_at + timedelta(minutes=1)).isoformat(),
        "bid": quote["bid"],
        "ask": quote["ask"] + int(posting == "contradictory"),
    })
    tape_id = _write_tape(store, tape)
    frame = load_committee_history(SYMBOL, "2y", store, fetch=_forbidden_fetch, as_of=cutoff)
    assert not frame.empty and len(frame) == 12
    assert frame.index[-1].date() == cutoff.date() - timedelta(days=1)
    assert frame["Close"].iloc[-1] == 700.0
    assert frame.attrs["native_bank_tape_id"] == tape_id
    assert all(row["date"] < cutoff.date().isoformat() for row in frame.attrs["native_bank_completed_quotes"])

    market = load_market_reference(SYMBOL, frame, 700.0)
    if posting in ("newer", "same"):
        assert frame.attrs["native_bank_quote"] == quote
        assert market["price"] == 738.50 and market["freshness"] == "observed_quote"
        assert "BANK POSTING CLOCK (all times in Taipei UTC+08:00)" in frame.attrs["native_bank_entry_brief"]
        assert "analysis cutoff 2025-02-07T19:20:00+08:00" in frame.attrs["native_bank_entry_brief"]
        assert "Valid for price evidence at analysis cutoff" in frame.attrs["native_bank_entry_brief"]
    else:
        assert "native_bank_quote" not in frame.attrs and market["price"] == 700
        assert market["freshness"] == "completed_session_reference"
        assert "No independently approved current bank posting is available" in frame.attrs["native_bank_entry_brief"]
        assert "BANK POSTING CLOCK" not in frame.attrs["native_bank_entry_brief"]
    # Even a row omitted from the indicators is covered by the whole tape identity.
    tape["quotes"][-1]["ask"] += 1
    _write_tape(store, tape, grant=False)
    assert load_committee_history(SYMBOL, "2y", store, fetch=_forbidden_fetch, as_of=cutoff).empty


def test_bank_moves_skips_return_checks_when_tape_only_covers_the_posting_day(tmp_path, monkeypatch):
    from openinvest.core.config import load_config
    from openinvest.jobs.price_sentinel import _native_bank_moves

    store = MemoryStore(tmp_path / "memory")
    cutoff = datetime(2025, 2, 8, 2, tzinfo=TAIPEI)
    posting, _ = _write_current_quote(store, datetime(2025, 2, 7, 19, 55, tzinfo=TAIPEI))
    tape = _tape(cutoff)
    tape["quotes"] = [{key: posting[key] for key in ("observed_at", "received_at", "bid", "ask")}]
    _write_tape(store, tape)
    history = load_committee_history(SYMBOL, "2y", store, fetch=None, as_of=cutoff, include_live_quote=False)
    assert list(history.index.date) == [cutoff.date() - timedelta(days=1)]
    monkeypatch.setattr("openinvest.calc.risk_observations.return_risk_observations",
                        lambda *args, **kwargs: pytest.fail("return comparison needs an earlier session"))
    assert _native_bank_moves(store, SYMBOL, posting, cutoff, load_config().event) == ([], "insufficient_history")


def test_same_day_storage_rotation_keeps_pullback_with_only_earlier_sessions(tmp_path):
    from openinvest.core.config import load_config
    from openinvest.jobs.price_sentinel import _native_bank_moves

    store = MemoryStore(tmp_path / "memory")
    cutoff = datetime(2025, 2, 7, 19, 20, tzinfo=TAIPEI)
    tape = _tape(cutoff)
    tape["quotes"][-2].update(bid="725", ask="727")
    tape["quotes"][-1].update(bid="695", ask="697")
    quote, _ = _write_current_quote(store, cutoff - timedelta(minutes=1))
    tape["quotes"].append({key: quote[key] for key in ("observed_at", "received_at", "bid", "ask")})
    _write_tape(store, tape)
    hits, _ = _native_bank_moves(store, SYMBOL, quote, cutoff, load_config().event)
    pullback, = (hit for hit in hits if hit["basis"] == "native_bank_pullback")
    dates = [row["date"] for row in pullback["witness"]["prior_completed"]]
    assert dates == [(cutoff.date() - timedelta(days=days)).isoformat() for days in (2, 1)]


def test_posting_from_the_previous_taipei_session_is_only_a_completed_reference_after_midnight(tmp_path):
    store = MemoryStore(tmp_path / "memory")
    cutoff = datetime(2025, 2, 8, 0, 10, tzinfo=TAIPEI)
    tape = _tape(cutoff)
    completed_at = (cutoff - timedelta(days=1)).replace(hour=19, minute=55)
    tape["quotes"][-1].update(observed_at=completed_at.isoformat(),
                              received_at=(completed_at + timedelta(minutes=1)).isoformat(),
                              bid="730", ask="732")
    _write_tape(store, tape)
    _write_current_quote(store, completed_at + timedelta(minutes=1))

    frame = load_committee_history(SYMBOL, "2y", store, fetch=_forbidden_fetch, as_of=cutoff)
    assert "native_bank_quote" not in frame.attrs
    assert frame["Close"].iloc[-1] == 731.0
    assert load_market_reference(SYMBOL, frame, 731.0)["freshness"] == "completed_session_reference"


def _sealed(store, context_id):
    path = store.root / ".evidence" / "contexts" / f"{context_id}.json"
    return json.loads(path.read_text())["payload"]["inputs"]


@pytest.mark.usefixtures("native_bank_session_clock")
def test_bank_tape_reaches_direct_and_coordinator_and_never_values_holdings(_mock_world, monkeypatch):
    from openinvest.core.runner import coordinator, session
    from openinvest.utils import exchange_fee

    store = MemoryStore()
    _seed_minimal_memory(store.root)
    strategy_path = store.root / "strategy.md"
    strategy_path.write_text(strategy_path.read_text().replace("TEST.AX", SYMBOL))
    captured = _mock_for_symbol_path(monkeypatch)
    monkeypatch.setattr(session, "get_history_data", _forbidden_fetch)
    monkeypatch.setattr(exchange_fee, "get_history_data", _forbidden_fetch)

    class BankPM(_FakePM):
        def __init__(self):
            super().__init__()
            self.strategy["target_assets"][0]["symbol"] = SYMBOL

    monkeypatch.setattr("openinvest.core.portfolio_manager.PortfolioManager", BankPM)
    cutoff = datetime.now(timezone.utc)
    tape = _tape(cutoff)
    tape_id = _write_tape(store, tape)
    live, _ = _write_current_quote(store, cutoff)
    direct = session.run_committee_for_symbol(SYMBOL, portfolio_summary_override="account")
    prepared = coordinator.prepare_committee_brief(SYMBOL)

    assert "error" not in direct, direct
    assert "error" not in prepared, prepared
    memo = "bank bid 699.00000; bank ask 701.00000"
    assert memo in captured[0]["market_data"] and memo in prepared["prompts"]["cio"]
    current = "bank bid 735.25000; bank ask 741.75000"
    for text in (captured[0]["market_data"], prepared["prompts"]["cio"]):
        assert text.index(current) < text.index(memo)
        assert "break-even future bank bid would be 741.75000" in text
        assert "bank bid 735.25000 is above its own prior range 695.00000 to 699.00000" in text
    assert captured[0]["market_reference"] == prepared["market_reference"]
    assert prepared['market_reference']['price'] == 738.50
    assert prepared['market_reference']['freshness'] == 'observed_quote'
    for context_id in (direct["input_health"]["context_id"], prepared["context_id"]):
        inputs = _sealed(store, context_id)
        assert inputs["native_bank_tape_id"] == tape_id
        assert inputs["native_bank_quote"] == live
        assert datetime.fromisoformat(inputs["native_bank_tape_valid_until"]) == datetime.fromisoformat(tape["valid_until"])
        assert inputs["position_facts"]["quote"]["status"] == "unknown"
        assert inputs["market_reference"]["price_basis"] == "native_bank_bid_ask_midpoint"

    tape["valid_until"] = (cutoff - timedelta(seconds=1)).isoformat()
    _write_tape(store, tape)
    direct = session.run_committee_for_symbol(SYMBOL, portfolio_summary_override="account")
    prepared = coordinator.prepare_committee_brief(SYMBOL)
    assert direct["error"].startswith("native_bank_tape_unavailable")
    assert prepared["error"].startswith("native_bank_tape_unavailable")
    assert len(captured) == 1


def test_current_quote_requires_fresh_approval_but_does_not_change_the_daily_series(tmp_path):
    store = MemoryStore(tmp_path / 'memory')
    cutoff = datetime(2026, 11, 7, 19, tzinfo=TAIPEI)
    _write_tape(store, _tape(cutoff))
    live, key = _write_current_quote(store, cutoff)
    frame = load_committee_history(SYMBOL, '2y', store, fetch=_forbidden_fetch, as_of=cutoff)
    assert frame.attrs['native_bank_quote'] == live
    assert len(frame) == 12 and frame['Close'].iloc[-1] == 700
    assert load_market_reference(SYMBOL, frame, 700)['asof'] == live['observed_at']

    expired = load_committee_history(SYMBOL, '2y', store, fetch=_forbidden_fetch,
                                    as_of=cutoff + timedelta(minutes=26))
    assert 'native_bank_quote' not in expired.attrs
    assert expired['Close'].equals(frame['Close'])
    assert load_market_reference(SYMBOL, expired, 700)['price'] == 700
    Eligibility(store.data_root).revoke(key, 'synthetic withdrawal')
    revoked = load_committee_history(SYMBOL, '2y', store, fetch=_forbidden_fetch, as_of=cutoff)
    assert 'native_bank_quote' not in revoked.attrs
    assert revoked['Close'].equals(frame['Close'])


def test_native_bank_context_cannot_reuse_live_quote_at_close(tmp_path, monkeypatch):
    from openinvest.core.decision_evidence import load_context, prepare_context

    store = MemoryStore(tmp_path / "memory")
    before_close = datetime(2026, 11, 30, 19, 59, 40, tzinfo=TAIPEI)
    close = before_close.replace(hour=20, minute=0, second=0)
    monkeypatch.setattr("openinvest.core.decision_evidence.utc_now", lambda: before_close)
    _write_tape(store, _tape(before_close))
    live, _ = _write_current_quote(store, before_close - timedelta(seconds=4))
    context = prepare_context(store.root, SYMBOL, {"native_bank_quote": live})

    loaded = load_context(store.root, context["context_id"], SYMBOL, now=close - timedelta(seconds=1))
    assert loaded["inputs"]["native_bank_quote"] == live
    with pytest.raises(ValueError, match="live bank quote window ended"):
        load_context(store.root, context["context_id"], SYMBOL, now=close)
    historical = load_committee_history(SYMBOL, "2y", store, fetch=_forbidden_fetch, as_of=close)
    assert "native_bank_quote" not in historical.attrs
    assert load_market_reference(SYMBOL, historical, 700)["freshness"] == "completed_session_reference"


def test_approved_preopening_posting_cannot_supply_live_quote_or_trigger(tmp_path, monkeypatch):
    from openinvest.core.decision_evidence import load_context, prepare_context
    from openinvest.services.review_plans import load_approved_native_bank_quote

    store = MemoryStore(tmp_path / "memory")
    posted = datetime(2026, 6, 10, 15, 54, tzinfo=TAIPEI)
    opened = posted.replace(hour=16, minute=0)
    _write_tape(store, _tape(opened))
    quote, _ = _write_current_quote(store, posted)
    monkeypatch.setattr("openinvest.core.decision_evidence.utc_now", lambda: opened)
    context = prepare_context(store.root, SYMBOL, {"native_bank_quote": quote})

    for at in (posted, opened):
        for for_plan_review in (False, True):
            with pytest.raises(ValueError, match="native_bank_quote_outside_live_session"):
                load_approved_native_bank_quote(store, SYMBOL, now=at, for_plan_review=for_plan_review)
    with pytest.raises(ValueError, match="native_bank_quote_outside_live_session"):
        load_context(store.root, context["context_id"], SYMBOL, now=opened)
    historical = load_committee_history(SYMBOL, "2y", store, fetch=_forbidden_fetch, as_of=opened)
    assert "native_bank_quote" not in historical.attrs
    assert load_market_reference(SYMBOL, historical, 700)["freshness"] == "completed_session_reference"


@pytest.mark.usefixtures("native_bank_session_clock")
def test_frozen_current_quote_is_rechecked_even_if_authority_snapshot_contains_revocation(tmp_path, monkeypatch):
    from openinvest.core.decision_evidence import load_context, preparation_state, prepare_context
    from openinvest.services import ledger_evidence

    store = MemoryStore(tmp_path / 'memory')
    cutoff = datetime.now(timezone.utc)
    _write_tape(store, _tape(cutoff))
    quote, key = _write_current_quote(store, cutoff)
    state = preparation_state(store.root)
    original = ledger_evidence.store_source_status

    def revoke_during_prepare(store):
        Eligibility(store.data_root).revoke(key, 'synthetic withdrawal before authority snapshot')
        return original(store)

    with monkeypatch.context() as patch:
        patch.setattr(ledger_evidence, 'store_source_status', revoke_during_prepare)
        context = prepare_context(store.root, SYMBOL, {'native_bank_quote': quote}, expected_state=state)
    assert key in context['context_authority']['denied']
    with pytest.raises(ValueError, match='native_bank_quote_approval_missing'):
        load_context(store.root, context['context_id'], SYMBOL)


def _prepared_tape_inputs(store, cutoff):
    frame = load_committee_history(SYMBOL, "2y", store, fetch=_forbidden_fetch, as_of=cutoff)
    return {key: frame.attrs[key] for key in ("native_bank_tape_id", "native_bank_tape_valid_until")}


def test_context_rejects_tape_revoked_between_prepare_checks(tmp_path, monkeypatch):
    from openinvest.core.decision_evidence import load_context, preparation_state, prepare_context
    from openinvest.services import ledger_evidence

    store = MemoryStore(tmp_path / "memory")
    cutoff = datetime.now(timezone.utc)
    tape_id = _write_tape(store, _tape(cutoff))
    before = preparation_state(store.root)
    inputs = _prepared_tape_inputs(store, cutoff)
    original_status = ledger_evidence.store_source_status

    def revoke_before_context_snapshot(store):
        Eligibility(store.data_root).revoke(tape_id, "synthetic withdrawal during prepare")
        return original_status(store)

    with monkeypatch.context() as patch:
        # The preparation state comparison has completed before this read.
        patch.setattr(ledger_evidence, "store_source_status", revoke_before_context_snapshot)
        context = prepare_context(store.root, SYMBOL, inputs, expected_state=before)
    assert tape_id in context["context_authority"]["denied"]
    with pytest.raises(ValueError, match="referenced_bank_tape_changed_or_unqualified"):
        load_context(store.root, context["context_id"], SYMBOL)


@pytest.mark.parametrize("change", ["missing", "approved_replacement", "modified"])
def test_context_checks_frozen_bank_tape_even_without_authority_change(tmp_path, change):
    from openinvest.core.decision_evidence import load_context, prepare_context

    store = MemoryStore(tmp_path / "memory")
    cutoff = datetime.now(timezone.utc)
    tape = _tape(cutoff)
    replacement = _tape(cutoff)
    replacement["quotes"][-1]["ask"] = "703"
    _write_tape(store, replacement)
    tape_id = _write_tape(store, tape)
    context = prepare_context(store.root, SYMBOL, _prepared_tape_inputs(store, cutoff))
    path = store.data_root / "integrity/native-bank-tape.json"
    assert load_context(store.root, context["context_id"], SYMBOL)["inputs"]["native_bank_tape_id"] == tape_id

    if change == "missing":
        path.unlink()
    elif change == "approved_replacement":
        _write_tape(store, replacement, grant=False)
    else:
        tape["quotes"][-1]["ask"] = "704"
        _write_tape(store, tape, grant=False)
    with pytest.raises(ValueError, match="referenced_bank_tape_changed_or_unqualified"):
        load_context(store.root, context["context_id"], SYMBOL)


@pytest.mark.parametrize("state", ["approved", "missing", "unapproved", "archive", "stale", "revoked"])
def test_sentinel_uses_only_current_approved_bank_quotes_for_saved_plans(tmp_path, monkeypatch, state):
    from openinvest.jobs import price_sentinel
    from openinvest.services.notification_outbox import NotificationOutbox
    from openinvest.services.review_plans import plan_notice_current
    from tests.test_review_plans_quality import NOW, _bank_quote, _bound_family_plan, plan

    store = MemoryStore(tmp_path / "memory")
    monkeypatch.setattr("openinvest.core.memory_store.MEMORY_ROOT", store.root)
    monkeypatch.setattr("openinvest.jobs.event_watch._load_user_context", lambda: {"holdings": [], "watching": [SYMBOL]})
    monkeypatch.setattr(price_sentinel, "_alert_targets", lambda **_: [{"symbol": SYMBOL}])
    monkeypatch.setattr(price_sentinel, "_fetch_frames", _forbidden_fetch)
    monkeypatch.setattr("openinvest.services.price_alerts.fetch_quote", _forbidden_fetch)
    at = NOW + timedelta(days=1)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return at

    monkeypatch.setattr(price_sentinel, "datetime", Clock)
    spec = plan(367.40)
    spec["conditions"][0]["unit"] = "CNY/g"
    saved = _bound_family_plan(store, spec, {"event_brief": ""}, symbol=SYMBOL)
    quote_at = at - timedelta(minutes=26) if state == "stale" else at
    quote = _bank_quote(quote_at, origin="archival" if state == "archive" else "live")
    tape_id = "native_bank_quote:" + digest(quote)
    path = store.data_root / "integrity" / "native-bank-quote.json"
    if state != "missing":
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps(quote))
        if state != "unapproved":
            approve(store.data_root, tape_id, quote)
        if state == "revoked":
            Eligibility(store.data_root).revoke(tape_id, "withdrawn synthetic quote")

    dry = price_sentinel.run(dry_run=True)
    assert dry["notifications_queued"] == 0
    assert store.state_get("review_plan_" + SYMBOL) == saved
    assert not (store.data_root / "db/notification_outbox.sqlite").exists()

    first = price_sentinel.run(dry_run=False)
    second = price_sentinel.run(dry_run=False)
    current = store.state_get("review_plan_" + SYMBOL)
    if state != "approved":
        assert first["coverage"][SYMBOL]["status"] == "native_bank_quote_unavailable"
        assert first["notifications_queued"] == second["notifications_queued"] == 0
        assert current == saved
        return

    assert first["coverage"][SYMBOL] == {
        "status": "observed", "observed_at": at.isoformat(),
        "return_reference": "approved_history_unavailable",
    }
    assert first["notifications_queued"] == second["notifications_queued"] == 1
    assert current["plan_id"] == saved["plan_id"]
    assert current["state"] == "triggered" and not current["execution_authorized"]
    assert current["trigger_observation"]["quote"] == quote
    with NotificationOutbox(store).connection() as db:
        rows = db.execute("SELECT category,payload FROM notifications").fetchall()
    assert len(rows) == 1 and rows[0]["category"] == "plan_review"
    payload = json.loads(rows[0]["payload"])
    assert plan_notice_current(store, payload)
    Eligibility(store.data_root).revoke(tape_id, "withdrawn synthetic quote before dispatch")
    assert not plan_notice_current(store, payload)


@pytest.mark.parametrize("case", ["received_before_expiry", "received_at_expiry", "received_late",
                                   "stale_at_scan", "already_expired", "no_approval", "scanned_after_session_close"])
def test_native_bank_deadline_uses_approved_receipt_before_late_scan(tmp_path, monkeypatch, case):
    from openinvest.jobs import price_sentinel
    from openinvest.services.agent_queue import COMMITTEE_TTL
    from openinvest.services.notification_outbox import NotificationOutbox
    from openinvest.services.review_plans import plan_notice_current, plan_qualification, update_plan
    from tests.test_review_plans_quality import NOW, _bank_quote, _bound_family_plan, plan

    store = MemoryStore(tmp_path / "memory")
    monkeypatch.setattr("openinvest.core.memory_store.MEMORY_ROOT", store.root)
    monkeypatch.setattr("openinvest.jobs.event_watch._load_user_context", lambda: {"holdings": [], "watching": [SYMBOL]})
    monkeypatch.setattr(price_sentinel, "_alert_targets", lambda **_: [{"symbol": SYMBOL}])
    monkeypatch.setattr(price_sentinel, "_fetch_frames", _forbidden_fetch)

    expires = NOW + timedelta(days=1)
    if case == "scanned_after_session_close":
        monday = (NOW + timedelta(days=3)).astimezone(TAIPEI).date()
        expires = datetime.combine(monday, time(20), TAIPEI).astimezone(timezone.utc)
        monkeypatch.setattr(price_sentinel, "_native_bank_moves", _forbidden_fetch)
    scan = expires + timedelta(minutes=5)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return scan

    monkeypatch.setattr(price_sentinel, "datetime", Clock)
    spec = {**plan(367.40), "expires_at": expires.isoformat()}
    spec["conditions"][0]["unit"] = "CNY/g"
    saved = _bound_family_plan(store, spec, {"event_brief": ""}, symbol=SYMBOL)
    if case == "already_expired":
        update_plan(store, SYMBOL, now=expires)

    received = expires + timedelta(minutes={"received_at_expiry": 0, "received_late": 1}.get(case, -1))
    observed = expires - timedelta(minutes=21 if case == "stale_at_scan" else 2)
    quote = {**_bank_quote(observed, origin="live"), "received_at": received.isoformat()}
    path = store.data_root / "integrity" / "native-bank-quote.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(quote))
    if case != "no_approval":
        approve(store.data_root, "native_bank_quote:" + digest(quote), quote)

    price_sentinel.run(dry_run=False)
    current = store.state_get("review_plan_" + SYMBOL)
    history = [json.loads(line) for line in (store.root / ".evidence/review_plan_events.jsonl").read_text().splitlines()]
    assert current["plan_id"] == saved["plan_id"]
    assert current["execution_authorized"] is False
    received_before_deadline = case in ("received_before_expiry", "scanned_after_session_close")
    assert [event["event"] for event in history] == ["created", "conditions_met" if received_before_deadline else "expired"]

    if not received_before_deadline:
        assert current["state"] == "expired" and "trigger_observation" not in current
        return

    assert current["state"] == "triggered" and current["changed_at"] == received.isoformat()
    trigger = current["trigger_observation"]
    assert trigger["quote"] == quote and trigger["processed_at"] == scan.isoformat()
    assert history[-1]["at"] == scan.isoformat() and history[-1]["record"]["changed_at"] == received.isoformat()
    assert plan_qualification(store, SYMBOL, current)["allowed"]
    assert not plan_qualification(store, SYMBOL, {**current, "changed_at": observed.isoformat()})["allowed"]
    too_late = {**trigger, "processed_at": (scan + timedelta(minutes=19)).isoformat()}
    assert not plan_qualification(store, SYMBOL, {**current, "trigger_observation": too_late})["allowed"]
    with NotificationOutbox(store).connection() as db:
        row, = db.execute("SELECT payload FROM notifications WHERE category='plan_review'").fetchall()
    payload = json.loads(row["payload"])
    assert payload["plan_causes"] == [[saved["plan_id"], "triggered"]]
    assert payload["followup"]["valid_until"] == (received + COMMITTEE_TTL).timestamp()
    rejected = update_plan(store, SYMBOL, {**spec, "expires_at": (expires + timedelta(days=1)).isoformat()},
                           now=scan + timedelta(minutes=1))
    assert rejected["last_error"] == "replacement_requires_old_plan_id_and_reason"
    assert rejected["state"] == "triggered" and rejected["changed_at"] == received.isoformat()
    assert rejected["trigger_observation"] == trigger
    assert plan_notice_current(store, payload)


@pytest.mark.parametrize(("midpoint", "category", "revoke_quote"), [
    (740, "market_opportunity", True), (660, "market_risk", False),
])
@pytest.mark.usefixtures("native_bank_session_clock")
def test_native_bank_detection_starts_analysis_without_a_review_plan(tmp_path, monkeypatch, midpoint, category, revoke_quote):
    from openinvest.core.config import set_config_override
    from openinvest.core.runner.event_format import EventBrief
    from openinvest.db.event_store import EventStore
    from openinvest.jobs import price_sentinel
    from openinvest.services.agent_queue import bind_context_requests, pending_committee_items
    from openinvest.services.analysis_dispatch import dispatch_followups
    from openinvest.services.notification_outbox import NotificationOutbox
    from tests.test_review_plans_quality import _bank_quote

    at = datetime.now(timezone.utc) - timedelta(seconds=10)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return at

    store = MemoryStore(tmp_path / 'memory')
    store.write('strategy', 'strategy', {'target_assets': [{'symbol': SYMBOL}]}, '')
    monkeypatch.setattr('openinvest.paths.INVEST_ROOT', tmp_path)
    monkeypatch.setattr('openinvest.core.memory_store.MEMORY_ROOT', store.root)
    monkeypatch.setattr('openinvest.jobs.event_watch._load_user_context', lambda: {'holdings': [], 'watching': [SYMBOL]})
    monkeypatch.setattr(price_sentinel, 'datetime', Clock)
    monkeypatch.setattr(price_sentinel, '_alert_targets', lambda **_: [])
    monkeypatch.setattr(price_sentinel, '_fetch_frames', _forbidden_fetch)
    submissions = []
    monkeypatch.setenv('INVEST_REASONING_BY', 'backend')
    monkeypatch.setattr('openinvest.services.event_trigger._trigger_committee',
                        lambda **request: submissions.append(request) or 'synthetic-task')
    set_config_override({'event': {'enabled': True, 'min_severity': 'mid', 'email_mode': 'daily_and_signals'}})
    tape = _tape(at)
    earlier = []
    for offset in range(90, 12, -1):
        observed = datetime.combine(at.astimezone(TAIPEI).date() - timedelta(days=offset), time(21), TAIPEI)
        earlier.append({'observed_at': observed.isoformat(), 'received_at': observed.isoformat(),
                        'bid': 685 + (offset % 6), 'ask': 687 + (offset % 6)})
    tape['quotes'] = earlier + tape['quotes']
    if midpoint > 700:
        # The same quote also meets the ordinary pullback recovery rule.
        tape['quotes'][-2].update(bid='710', ask='712')
    tape_id = _write_tape(store, tape)
    quote = {**_bank_quote(at, origin='live'), 'bid': midpoint - 1, 'ask': midpoint + 1}
    quote_id = 'native_bank_quote:' + digest(quote)
    (store.data_root / 'integrity/native-bank-quote.json').write_text(json.dumps(quote))
    approve(store.data_root, quote_id, quote)

    assert price_sentinel.run(dry_run=True)['detected_symbols'] == [SYMBOL]
    assert not (store.data_root / 'db/notification_outbox.sqlite').exists()
    for _ in range(2):
        result = price_sentinel.run(dry_run=False)
        assert result['notifications_queued'] == 1
        assert result['coverage'][SYMBOL]['return_reference'] == 'ok'
    assert store.state_get('review_plan_' + SYMBOL) is None
    box = NotificationOutbox(store)
    with box.connection() as db:
        item, = db.execute('SELECT category,payload FROM notifications').fetchall()
        assert item['category'] == category
        notice = json.loads(item['payload'])
        event_id, = notice['followup']['event_ids']
        assert notice['followup']['symbols'] == [SYMBOL]
    events = EventStore(str(store.data_root / 'db/events.db'))
    try:
        assert events.get_event(event_id)['event_type'] == 'price_action'
        if revoke_quote:
            # A later dispatch, including retries, spends once for the observed cause.
            for delay in (1, 2):
                dispatch_followups(box, now=at + timedelta(minutes=delay), event_store=events)
            assert [request['event_ids'] for request in submissions] == [[event_id]]
            at_review = at + timedelta(minutes=3)
            group, = pending_committee_items(now=at_review, memory_root=store.root)
            request, = group['requests']
            version = events.get_event(event_id)['_version_id']
            assert request['event_versions'] == {event_id: version}
            brief = EventBrief('Synthetic bank signal', {event_id: version})
            binding, = bind_context_requests(store.root, SYMBOL, brief, at_review.isoformat())
            assert binding['request_id'] == request['id']
            with box.connection() as db:
                received = db.execute('SELECT task_id,submitted FROM followups').fetchone()
            assert received['task_id'] == 'synthetic-task'
            assert json.loads(received['submitted']) == {SYMBOL: 'queued:' + request['id']}
        Eligibility(store.data_root).revoke(quote_id if revoke_quote else tape_id, 'synthetic withdrawal')
        assert events.get_event(event_id) is None
        assert events.get_event(event_id, purpose='audit') is not None
        dispatch_followups(box, now=at + timedelta(minutes=3), event_store=events)
        assert len(submissions) == int(revoke_quote)
    finally:
        events.conn.close()


@pytest.mark.parametrize('mode', ['current', 'expired', 'disabled_then_enabled', 'unknown_http_receipt'])
def test_backend_plan_dispatch_preserves_exact_cause_and_deadline(tmp_path, monkeypatch, mode):
    from openinvest.core.config import set_config_override
    from openinvest.services.agent_queue import COMMITTEE_TTL, pending_committee_items
    from openinvest.services.analysis_dispatch import dispatch_followups
    from openinvest.services.notification_outbox import NotificationOutbox
    from openinvest.services.review_plans import observe_native_bank_quote, plan_brief, queue_plan_reviews
    from tests.test_review_plans_quality import NOW, _bound_family_plan, plan

    store = MemoryStore(tmp_path / 'memory')
    store.write('strategy', 'strategy', {'target_assets': [{'symbol': SYMBOL}]}, '')
    monkeypatch.setattr('openinvest.paths.INVEST_ROOT', tmp_path)
    at = NOW + timedelta(days=1)
    dispatch_at = at + COMMITTEE_TTL if mode == 'expired' else at + timedelta(minutes=2)
    monkeypatch.setattr('openinvest.services.agent_queue._now', lambda: dispatch_at)
    specs = plan(730)
    specs['conditions'][0].update(unit='CNY/g', metric='bank_bid')
    saved = _bound_family_plan(store, specs, {'event_brief': ''}, symbol=SYMBOL)
    quote, _ = _write_current_quote(store, at)
    triggered = observe_native_bank_quote(store, SYMBOL, quote, now=at)
    assert triggered['plan_id'] == saved['plan_id']
    assert triggered['state'] == 'triggered'
    rendered = plan_brief(store, SYMBOL)
    box = NotificationOutbox(store)
    set_config_override({'event': {'enabled': mode != 'disabled_then_enabled'}})
    submissions = []
    def submit(**task):
        submissions.append(task)
        return None if mode == 'unknown_http_receipt' else 'direct-api-task'
    monkeypatch.setattr('openinvest.services.event_trigger._trigger_committee', submit)

    ident = triggered['notification_id']
    dispatch_followups(box, now=dispatch_at, only_id=ident)
    if mode == 'disabled_then_enabled':
        with box.connection() as db:
            deferred = db.execute('SELECT status,defer_reason FROM followups WHERE notification_id=?', (ident,)).fetchone()
        assert tuple(deferred) == ('pending', 'analysis_disabled') and not submissions
        set_config_override({'event': {'enabled': True}})
        dispatch_followups(box, now=dispatch_at, only_id=ident)
    with box.connection() as db:
        delivery = db.execute('SELECT status,task_id,submitted FROM followups WHERE notification_id=?', (ident,)).fetchone()
    if mode == 'expired':
        assert delivery['status'] == 'expired' and not submissions
        assert not pending_committee_items(now=dispatch_at, memory_root=store.root)
        assert queue_plan_reviews(store, SYMBOL, [triggered], now=dispatch_at) is None
        return

    group, = pending_committee_items(now=dispatch_at, memory_root=store.root)
    request, = group['requests']
    if mode == 'unknown_http_receipt':
        assert delivery['status'] == 'unknown' and delivery['task_id'] is None
        assert json.loads(delivery['submitted']) == {}
        dispatch_followups(box, now=dispatch_at + timedelta(minutes=1), only_id=ident)
    else:
        assert delivery['status'] == 'queued' and delivery['task_id'] == 'direct-api-task'
        assert json.loads(delivery['submitted']) == {SYMBOL: 'queued:' + request['id']}
    assert request['source_notification_id'] == ident
    assert request['plan_source']['plan_bindings'] == rendered.plan_bindings
    assert request['valid_until'] == (at + COMMITTEE_TTL).timestamp()
    assert submissions == [{'symbols': [SYMBOL], 'event_ids': []}]


def test_plan_trigger_after_prompt_rendering_cannot_be_frozen_as_if_seen(tmp_path, monkeypatch):
    from openinvest.core.decision_evidence import prepare_context
    from openinvest.services.review_plans import observe_native_bank_quote, plan_brief
    from tests.test_review_plans_quality import NOW, _bound_family_plan, plan

    store = MemoryStore(tmp_path / 'memory')
    at = NOW + timedelta(days=1)
    monkeypatch.setattr('openinvest.services.review_plans._now', lambda now=None: now or at)
    specs = plan(730)
    specs['conditions'][0].update(unit='CNY/g', metric='bank_bid')
    saved = _bound_family_plan(store, specs, {'event_brief': ''}, symbol=SYMBOL)
    rendered = plan_brief(store, SYMBOL)
    assert rendered.plan_bindings[0]['state'] == 'active'
    assert add_bank_plan_trigger_evidence('market', rendered) == 'market'
    quote, _ = _write_current_quote(store, at)
    triggered = observe_native_bank_quote(store, SYMBOL, quote, now=at, queue=False)
    assert triggered['state'] == 'triggered'

    def freeze(brief):
        return prepare_context(store.root, SYMBOL, {'portfolio_summary': brief,
            'source_plan_refs': brief.plan_refs, 'source_plan_bindings': brief.plan_bindings})

    with pytest.raises(ValueError, match='rendered_plan_changed_during_preparation'):
        freeze(rendered)
    current = plan_brief(store, SYMBOL)
    assert current.plan_bindings[0]['trigger_observation_sha256'] == digest(triggered['trigger_observation'])
    market = add_bank_plan_trigger_evidence('market', current)
    assert 'Bank bid 735.25000 CNY/g, bank ask 741.75000 CNY/g' in market
    assert quote['observed_at'] in market and 'Recheck both sides' in market
    assert saved['plan_id'] in freeze(current)['source_plan_states']


def test_triggered_bank_review_keeps_its_reviewed_hold_reason_after_tape_rotation(tmp_path, monkeypatch):
    from openinvest.core import decision_evidence as evidence
    from openinvest.services import review_plans
    from tests.test_review_plans_quality import NOW, plan

    store = MemoryStore(tmp_path / 'memory')
    store.write('portfolio', 'portfolio', {'holdings': [], 'cash': {}}, 'Synthetic account')
    clock = [NOW]
    monkeypatch.setattr(evidence, 'utc_now', lambda: clock[0])
    monkeypatch.setattr(review_plans, '_now', lambda explicit=None: explicit or clock[0])
    _write_tape(store, _tape(NOW))
    original = load_committee_history(SYMBOL, '2y', store, fetch=_forbidden_fetch, as_of=NOW)
    old_quote = original.attrs['native_bank_market_reference']
    prior = evidence.prepare_context(store.root, SYMBOL, {
        'native_bank_tape_id': original.attrs['native_bank_tape_id'],
        'native_bank_tape_valid_until': original.attrs['native_bank_tape_valid_until'],
        'market_reference': old_quote,
    })
    spec = {**plan(730), 'change_reason': 'Choose the bank bid that would invalidate the prior weak recovery.'}
    spec['conditions'][0].update(metric='bank_bid', unit='CNY/g')
    outlook = {'direction': 'bearish', 'horizon': 'Five bank sessions from the next eligible posting.',
               'support': 'The original quote left the earlier recovery unconfirmed.',
               'counterevidence': 'The prior bank bid still held its recent range.'}
    hold = {'kind': 'HOLD_EXISTING', 'applicability': 'applicable', 'support': 'The rebound remains possible.',
            'counterevidence': 'The retained exposure remains vulnerable to a failed rebound.'}
    proposal = {'verdict': 'HOLD', 'market_assessment': outlook, 'alternatives': [hold], 'review_plan': spec}
    checked = {**proposal, 'decision_status': 'READY', 'reasoning_review': {'status': 'passed'}}
    committed = evidence.record_decision(store.root, SYMBOL, proposal, checked, {}, context_id=prior['context_id'])
    transcript = store.root / '.evidence/transcripts' / (committed['decision_id'] + '.json')
    evidence._write_once(transcript, {'text': 'Private untouched transcript marker.'})
    transcript.with_suffix('.md').write_text('Private untouched transcript marker.')
    saved = review_plans.update_plan(store, SYMBOL, spec, evidence_id=committed['decision_id'], now=NOW)

    clock[0] += timedelta(days=1)
    _write_tape(store, _tape(clock[0]))
    quote, _ = _write_current_quote(store, clock[0])
    triggered = review_plans.observe_native_bank_quote(store, SYMBOL, quote, now=clock[0], queue=False)
    assert triggered['plan_id'] == saved['plan_id'] and triggered['state'] == 'triggered'
    brief = review_plans.plan_brief(store, SYMBOL)
    assert brief.prior_decision_ref is None  # The old tape is no longer the current pointer.
    for phrase in (prior['prepared_at'], old_quote['asof'], outlook['horizon'], outlook['support'],
                   outlook['counterevidence'], hold['support'], hold['counterevidence'], spec['change_reason']):
        assert phrase in brief
    assert 'Private untouched transcript marker' not in brief
    market = add_bank_plan_trigger_evidence('Current independent observations', brief)
    assert quote['observed_at'] in market and old_quote['asof'] not in market
    next_inputs = {'portfolio_summary': brief, 'market_data': market,
                   'source_plan_refs': brief.plan_refs, 'source_plan_bindings': brief.plan_bindings}
    successor = evidence.prepare_context(store.root, SYMBOL, next_inputs)
    assert evidence.load_context(store.root, successor['context_id'], SYMBOL)['inputs']['source_plan_refs'] == brief.plan_refs

    original_context = store.root / '.evidence/contexts' / (prior['context_id'] + '.json')
    modified = json.loads(original_context.read_text())
    modified['payload']['inputs']['market_reference']['asof'] = '2026-11-05T12:00:00+00:00'
    modified['sha256'] = digest(modified['payload'])
    original_context.write_text(json.dumps(modified))
    with pytest.raises(ValueError, match='plan_parent_reasoning_changed'):
        evidence.load_context(store.root, successor['context_id'], SYMBOL)


@pytest.mark.parametrize('same_parent', [True, False])
def test_native_plan_summary_deduplicates_a_parent_without_dropping_slot_proofs(tmp_path, monkeypatch, same_parent):
    from openinvest.core import decision_evidence as evidence
    from openinvest.services import review_plans
    from tests.test_review_plans_quality import NOW, plan

    store = MemoryStore(tmp_path / 'memory')
    store.write('portfolio', 'portfolio', {'holdings': [], 'cash': {}}, 'Synthetic account')
    monkeypatch.setattr(evidence, 'utc_now', lambda: NOW)
    monkeypatch.setattr(review_plans, '_now', lambda explicit=None: explicit or NOW)
    opportunity, risk = plan(730), plan(720)
    opportunity['conditions'][0].update(metric='bank_bid', unit='CNY/g')
    risk['conditions'][0].update(metric='bank_bid', unit='CNY/g', op='<')
    support = 'Identical text from a reviewed historical decision.'

    def seal(horizon, **plans):
        context = evidence.prepare_context(store.root, SYMBOL, {})
        raw = {'verdict': 'HOLD', 'market_assessment': {'direction': 'uncertain', 'horizon': horizon, 'support': support}, **plans}
        checked = {**raw, 'decision_status': 'READY', 'reasoning_review': {'status': 'passed'}}
        decision = evidence.record_decision(store.root, SYMBOL, raw, checked, {}, context_id=context['context_id'])
        transcript = store.root / '.evidence/transcripts' / (decision['decision_id'] + '.json')
        evidence._write_once(transcript, {'text': 'Archived model transcript.'})
        transcript.with_suffix('.md').write_text('Archived model transcript.')
        return decision['decision_id']

    earlier = seal('Original opportunity horizon.', review_plan=opportunity,
                   **({'risk_review_plan': risk} if same_parent else {}))
    later = earlier if same_parent else seal('Original risk horizon.', risk_review_plan=risk)
    review_plans.update_plan(store, SYMBOL, opportunity, evidence_id=earlier, now=NOW)
    review_plans.update_plan(store, SYMBOL, risk, evidence_id=later, now=NOW, purpose='risk')

    by_slot = [review_plans.plan_brief(store, SYMBOL, purpose=slot) for slot in ('review', 'risk')]
    assert all(brief.count(support) == 1 for brief in by_slot)
    combined = review_plans.plan_brief(store, SYMBOL)
    assert combined.count(support) == (1 if same_parent else 2)
    assert 'Original opportunity horizon.' in combined
    assert ('Original risk horizon.' in combined) is not same_parent
    assert combined.prior_decision_ref['decision_id'] == later
    assert combined.prior_decision_ref['historical_reasoning']['market_assessment']['support'] == support
    assert combined.plan_refs == [item.plan_refs[0] for item in by_slot]
    assert len({item['plan_id'] for item in combined.plan_refs}) == 2
    assert len({item['parent_reasoning_sha256'] for item in combined.plan_refs}) == (1 if same_parent else 2)
    assert combined.plan_bindings == [item.plan_bindings[0] for item in by_slot]
