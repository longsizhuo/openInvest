"""Generated reference-price plans may open reviews, never a bank-price or order channel."""
from copy import deepcopy
from datetime import timedelta
import json

import pytest

from openinvest.core.memory_store import MemoryStore
from openinvest.services import review_plans as plans
from openinvest.services.notification_outbox import NotificationOutbox
from tests.test_review_plans_quality import NOW, _bound_family_plan


METRIC = "futures_fx_cny_per_gram"


def spec(metric, level=719):
    return {"conditions": [{"metric": metric, "value": level, "op": ">=", "unit": "CNY/g"}],
            "logic": "all", "expires_at": (NOW + timedelta(hours=1)).isoformat()}


def reference(at):
    legs = {
        "GC=F": {"symbol": "GC=F", "currency": "USD", "unit": "oz", "price": 3110.35},
        "USDCNY=X": {"symbol": "USDCNY=X", "currency": "CNY", "unit": "USD", "price": 7.2},
    }
    for leg in legs.values():
        leg.update(observed_at=at.isoformat(), received_at=at.isoformat())
    return {"instrument": "GC=F", "price": 720.0, "currency": "CNY", "unit": "g", "legs": legs}


def test_gold_plan_accepts_explicit_reference_and_rejects_unknown_bank_price():
    assert plans.validate_plan(spec(METRIC), NOW, "GC=F")["conditions"] == spec(METRIC)["conditions"]
    with pytest.raises(ValueError):
        plans.validate_plan(spec("price_cny_per_gram"), NOW, "GC=F")
    for other in ("AAPL", "BOT-CNY-GOLD"):
        with pytest.raises(ValueError):
            plans.validate_plan(spec(METRIC), NOW, other)
    assert plans.validate_plan(spec("price_cny_per_gram"), NOW, "BOT-CNY-GOLD")["intent"] == "review_only"


def test_legacy_gram_threshold_is_not_reinterpreted_on_upgrade(tmp_path, monkeypatch):
    store = MemoryStore(tmp_path/"memory")
    original = spec("price_cny_per_gram")
    validate = plans.validate_plan
    with monkeypatch.context() as old:
        def grandfathered(plan, now, symbol, **kwargs):
            return validate(plan, now, symbol, **{**kwargs, "_existing": True})
        old.setattr(plans, "validate_plan", grandfathered)
        saved = _bound_family_plan(store, original, {}, symbol="GC=F", now=NOW)
    assert plans.plan_qualification(store, "GC=F", saved)["allowed"]
    monkeypatch.setattr(plans, "_now", lambda now=None: now or NOW)
    assert "unavailable_price_source" in plans.plan_brief(store, "GC=F", purpose="review")
    before = store.state_get(plans._key("GC=F", "review"))
    at = NOW + timedelta(minutes=2)
    retry = plans.update_plan(store, "GC=F", original, evidence_id=saved["evidence_id"], now=at)
    assert retry["plan_id"] == before["plan_id"] and retry["spec"] == before["spec"]
    still_active = plans.update_plan(store, "GC=F", now=at, _gold_reference=reference(at))
    assert still_active["state"] == "active"
    assert "trigger_observation" not in still_active


def test_qualified_reference_triggers_only_one_internal_plan_review(tmp_path, monkeypatch):
    store = MemoryStore(tmp_path/"memory")
    saved = _bound_family_plan(store, spec(METRIC), {}, symbol="GC=F", now=NOW)
    at = NOW + timedelta(minutes=2)
    # A scalar, even the exact same number, cannot stand in for the two-leg witness.
    skipped = plans.update_plan(store, "GC=F", observations={METRIC: {"value":720,"unit":"CNY/g"}}, now=at)
    assert skipped["state"] == "active"
    monkeypatch.setattr(plans, "_capture_gold_reference", lambda now: (reference(at), now))
    result = plans.observe_quote(store, "GC=F", 3110.35, now=at)
    again = plans.observe_quote(store, "GC=F", 3110.35, now=at)
    assert result["plan_id"] == saved["plan_id"] and result["state"] == "triggered"
    assert result["notification_id"] == again["notification_id"]
    assert result["execution_authorized"] is False
    assert plans.plan_qualification(store, "GC=F", result)["allowed"]
    with NotificationOutbox(store).connection() as db:
        notice, = db.execute("SELECT policy,payload FROM notifications WHERE category='plan_review'").fetchall()
        assert notice["policy"] == "internal"
        assert json.loads(notice["payload"])["followup"]["symbols"] == ["GC=F"]
    changed = deepcopy(result)
    witness = changed["trigger_observation"]
    assert witness["evidence_mode"] == "futures_fx_reference"
    assert witness["reference"]["price"] == 720
    witness["reference"]["legs"]["USDCNY=X"]["price"] = 3.0
    assert not plans.plan_qualification(store, "GC=F", changed)["allowed"]
    from openinvest.core.evidence_eligibility import Eligibility

    receipt, = (store.root/".evidence/gold_reference_triggers").glob("*.json")
    Eligibility(store.data_root).revoke("gold_reference_trigger:" + receipt.stem, "synthetic withdrawal")
    assert not plans.plan_qualification(store, "GC=F", result)["allowed"]
    assert not plans.plan_notice_current(store, json.loads(notice["payload"]), now=at)


@pytest.mark.parametrize(("logic", "usd_price", "expected"), [
    ("all", 3200, "active"), ("any", 3200, "triggered"), ("any", 3000, "active"),
])
def test_before_plan_fx_cannot_cross_but_independent_usd_condition_can(tmp_path, monkeypatch, logic, usd_price, expected):
    store = MemoryStore(tmp_path/"memory")
    mixed = spec(METRIC)
    mixed["conditions"].append({"metric":"quote_price", "value":3150, "op":">=", "unit":"USD/oz"})
    mixed["logic"] = logic
    _bound_family_plan(store, mixed, {}, symbol="GC=F", now=NOW)
    monkeypatch.setattr(plans, "_capture_gold_reference", lambda now: (reference(NOW-timedelta(seconds=1)), now))
    result = plans.observe_quote(store, "GC=F", usd_price, now=NOW+timedelta(seconds=2), queue=False)
    assert result["state"] == expected
    if expected == "triggered":
        assert result["trigger_observation"]["reference"] is None
        assert plans.plan_qualification(store, "GC=F", result)["allowed"]


@pytest.mark.parametrize(("logic", "primary_fresh", "reference_valid", "expected_mode"), [
    ("all", False, False, None),
    ("all", False, True, None),
    ("all", True, True, "futures_fx_reference"),
    ("any", False, True, "futures_fx_reference"),
    ("any", True, False, "market_review_conditions"),
    ("any", False, False, None),
])
def test_committee_preparation_observes_reference_independently_of_single_leg(
        tmp_path, monkeypatch, logic, primary_fresh, reference_valid, expected_mode):
    import pandas as pd
    from openinvest.utils import market_observation
    from tests.test_gold_reference_plan_observation import NOW as quote_at, _observed_quote

    quote, _, _ = _observed_quote(monkeypatch)
    if not reference_valid:
        del quote.source_observation["legs"]["USDCNY=X"]
    store = MemoryStore(tmp_path / "memory")
    mixed = spec(METRIC)
    mixed["expires_at"] = (quote_at + timedelta(hours=1)).isoformat()
    mixed["conditions"].append({"metric": "quote_price", "value": 3300, "op": ">=", "unit": "USD/oz"})
    mixed["logic"] = logic
    _bound_family_plan(store, mixed, {}, symbol="GC=F", now=quote_at - timedelta(minutes=5))

    actual = quote_at + timedelta(seconds=2)
    clock = quote_at - timedelta(minutes=4)
    requests = []

    def fetch(symbol, holding):
        nonlocal clock
        requests.append((symbol, holding["proxy_kind"]))
        clock = actual
        return quote

    monkeypatch.setattr("openinvest.services.price_alerts.fetch_quote", fetch)
    monkeypatch.setattr(market_observation, "observation_now", lambda: clock)
    frame = pd.DataFrame({"Close": [3400.0]})
    frame.attrs["source_observation"] = {"quote_fresh": primary_fresh}
    plans.observe_prepared_market(store, "GC=F", frame)

    assert requests == [("GC=F", "gold_cny_per_gram")]
    saved = store.state_get(plans._key("GC=F", "review"))
    assert saved["state"] == ("triggered" if expected_mode else "active")
    if expected_mode:
        trigger = saved["trigger_observation"]
        assert saved["changed_at"] == trigger["processed_at"] == actual.isoformat()
        assert trigger["evidence_mode"] == expected_mode
        assert (trigger["reference"] is not None) is reference_valid
        assert ("quote_price" in trigger["other_observations"]) is primary_fresh
        assert plans.plan_qualification(store, "GC=F", saved)["allowed"]
    assert not (store.data_root / "db/notification_outbox.sqlite").exists()


@pytest.mark.parametrize("generic_frame", ["missing", "stale"])
def test_price_sentinel_observes_reference_without_generic_5m_frame_unless_dry_run(
        tmp_path, monkeypatch, generic_frame):
    from openinvest.core.config import set_config_override
    from openinvest.jobs import price_sentinel
    from openinvest.utils import market_observation
    from tests.test_gold_reference_plan_observation import NOW as quote_at, _observed_quote

    quote, _, _ = _observed_quote(monkeypatch)
    unavailable = deepcopy(quote)
    del unavailable.source_observation["legs"]["USDCNY=X"]
    store = MemoryStore(tmp_path / "memory")
    plan = spec(METRIC)
    plan["expires_at"] = (quote_at + timedelta(hours=1)).isoformat()
    _bound_family_plan(store, plan, {}, symbol="GC=F", now=quote_at - timedelta(minutes=5))
    monkeypatch.setattr("openinvest.core.memory_store.MEMORY_ROOT", store.root)
    monkeypatch.setattr("openinvest.jobs.event_watch._load_user_context",
                        lambda: {"holdings": [], "watching": ["GC=F"]})
    set_config_override({"event": {"sentinel_enabled": True}})
    monkeypatch.setattr(price_sentinel, "_check_user_alerts", lambda *args: price_sentinel.AlertObservations())
    monkeypatch.setattr(price_sentinel, "_daily_baseline", lambda *args, **kwargs: False)

    class ScanClock:
        @classmethod
        def now(cls, tz=None):
            return quote_at - timedelta(minutes=4)

    monkeypatch.setattr(price_sentinel, "datetime", ScanClock)
    frames = None
    if generic_frame == "stale":
        frames = {"intraday": {"status": "stale", "price": 3400.0,
                               "last_bar_utc": quote_at - timedelta(hours=1),
                               "source_observation": {"quote_fresh": False}}}
    monkeypatch.setattr(price_sentinel, "_fetch_frames", lambda symbol: frames)
    selected = unavailable
    requests = []
    actual = quote_at + timedelta(seconds=2)

    def fetch(symbol, holding):
        requests.append((symbol, holding["proxy_kind"]))
        return selected

    monkeypatch.setattr("openinvest.services.price_alerts.fetch_quote", fetch)
    monkeypatch.setattr(market_observation, "observation_now", lambda: actual)
    state_key = plans._key("GC=F", "review")
    assert price_sentinel.run(dry_run=True)["notifications_queued"] == 0
    assert requests == [] and store.state_get(state_key)["state"] == "active"
    assert price_sentinel.run(dry_run=False)["notifications_queued"] == 0
    assert len(requests) == 1 and store.state_get(state_key)["state"] == "active"

    selected = quote
    observed = price_sentinel.run(dry_run=False)
    saved = store.state_get(state_key)
    assert observed["notifications_queued"] == 1 and observed["alerted"] == 0
    assert saved["state"] == "triggered" and saved["changed_at"] == actual.isoformat()
    assert saved["trigger_observation"]["evidence_mode"] == "futures_fx_reference"
    assert requests == [("GC=F", "gold_cny_per_gram")] * 2
    with NotificationOutbox(store).connection() as db:
        [row] = db.execute("SELECT policy,payload FROM notifications WHERE category='plan_review'").fetchall()
    assert row["policy"] == "internal"
    assert json.loads(row["payload"])["plan_causes"] == [[saved["plan_id"], "triggered"]]
