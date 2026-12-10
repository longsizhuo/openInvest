"""The capture bridge preserves the exact first receipt and still needs approval."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import gzip
import hashlib
import json
import sqlite3

import pytest

from openinvest.core.evidence_eligibility import Eligibility
from openinvest.core.memory_store import MemoryStore
from openinvest.services.native_bank_capture import extract_bank_posting, publish_reviewed_posting, stage_bank_posting
from openinvest.services.review_plans import load_approved_native_bank_quote
from tests.test_evidence_eligibility import approve
from tests.test_native_bank_user_alerts import bank_alerts

URL = "https://rate.bot.com.tw/gold/obu?Lang=zh-TW"
OBSERVED = datetime(2026, 11, 30, 11, 42, tzinfo=timezone.utc)
RECEIVED = OBSERVED + timedelta(minutes=2)


def page(clock="19:42", bid="910.60", ask="921.60", usd="3991.15"):
    return f"""
      <span id="h1_small_id">2026/11/30</span>
      <span id="h1_id"><span>盤後交易</span><span>外幣計價黃金存摺牌價</span></span>
      <table title="外幣計價黃金存摺牌價"><thead><tr>
      <th>掛牌時間</th><th>幣別</th><th>掛牌單位</th><th>本行買進</th><th>本行賣出</th>
      </tr></thead><tbody>
      <tr><td>21:01</td><td><span class="zh-TW_show">美金</span></td><td>1英兩</td><td>{usd}</td><td>4026.05</td></tr>
      <tr><td>{clock}</td><td><span class="zh-TW_show">人民幣</span><span lang="en">Chinese Yuan</span></td>
      <td>1公克</td><td>{bid}</td><td>{ask}</td></tr>
      </tbody></table>
    """.encode()


def stage(store, raw, clock=RECEIVED):
    return stage_bank_posting(store, raw, source_url=URL, received_at=clock, now=clock)


def test_repeated_capture_preserves_first_response_and_does_not_grant_use(tmp_path):
    store = MemoryStore(tmp_path / "memory")
    raw = gzip.compress(page())
    assert extract_bank_posting(raw)["observed_at"] == OBSERVED.isoformat()
    first = stage(store, raw)
    second = stage(store, page(usd="4001.50"), RECEIVED + timedelta(minutes=1))
    assert second == first
    assert first["quote"]["received_at"] == RECEIVED.isoformat()
    assert first["quote"]["snapshot_sha256"] == hashlib.sha256(raw).hexdigest()

    path = store.data_root / "integrity/native-bank-quote.json"
    assert not path.exists()
    with pytest.raises(ValueError, match="native_bank_quote_approval_missing"):
        publish_reviewed_posting(store, first["candidate_id"], now=RECEIVED)
    approve(store.data_root, first["review_id"], first["quote"])
    assert publish_reviewed_posting(store, first["candidate_id"], now=RECEIVED) == "published"
    assert publish_reviewed_posting(store, second["candidate_id"], now=RECEIVED) == "already_current"
    assert load_approved_native_bank_quote(store, "BOT-CNY-GOLD", now=RECEIVED) == first["quote"]
    with pytest.raises(ValueError, match="clock_unverified"):
        publish_reviewed_posting(store, first["candidate_id"], now=OBSERVED + timedelta(minutes=26))


def test_approved_evening_quote_ends_at_close_but_keeps_earlier_receipt(tmp_path):
    store = MemoryStore(tmp_path / "memory")
    candidate = stage(store, page())
    approve(store.data_root, candidate["review_id"], candidate["quote"])
    assert publish_reviewed_posting(store, candidate["candidate_id"], now=RECEIVED) == "published"
    close = OBSERVED.replace(hour=12, minute=0)
    assert load_approved_native_bank_quote(store, "BOT-CNY-GOLD", now=close - timedelta(seconds=1)) == candidate["quote"]
    for at in (close, close + timedelta(minutes=5)):
        with pytest.raises(ValueError, match="native_bank_quote_live_window_ended"):
            load_approved_native_bank_quote(store, "BOT-CNY-GOLD", now=at)
        assert load_approved_native_bank_quote(store, "BOT-CNY-GOLD", now=at, for_plan_review=True) == candidate["quote"]


def test_approved_quote_can_be_used_at_exactly_opening(tmp_path):
    store = MemoryStore(tmp_path / "memory")
    opened = OBSERVED.replace(hour=8, minute=0)
    candidate = stage(store, page(clock="16:00"), opened)
    approve(store.data_root, candidate["review_id"], candidate["quote"])
    assert publish_reviewed_posting(store, candidate["candidate_id"], now=opened) == "published"
    assert load_approved_native_bank_quote(store, "BOT-CNY-GOLD", now=opened) == candidate["quote"]


def test_approved_publication_captures_a_short_cost_opportunity_between_scans(tmp_path, monkeypatch):
    from openinvest.core.config import set_config_override
    from openinvest.services.bank_cost_opportunity import request_current
    from openinvest.services.notification_outbox import NotificationOutbox

    store = MemoryStore(tmp_path / "memory")
    symbol = "BOT-CNY-GOLD"
    monkeypatch.setattr("openinvest.paths.INVEST_ROOT", store.data_root)
    monkeypatch.setattr("openinvest.core.memory_store.MEMORY_ROOT", store.root)
    set_config_override({"event": {"enabled": True, "sentinel_enabled": True}})
    store.write("user", "user", {}, "Synthetic owner")
    store.write("strategy", "strategy", {"target_assets": [{"symbol": symbol}]}, "")
    store.write("portfolio", "portfolio", {"ledger_domain": "client_reported", "holdings": [{
        "symbol": symbol, "native_instrument": symbol, "kind": "metal", "proxy_kind": "direct",
        "unit_label": "克", "cost_currency": "CNY", "units": 20, "avg_cost": 921.50,
    }]}, "")

    def publish(pane, at):
        candidate = stage(store, pane, at)
        approve(store.data_root, candidate["review_id"], candidate["quote"])
        return publish_reviewed_posting(store, candidate["candidate_id"], now=at), candidate

    outcome, _ = publish(page(bid="910.00", ask="921.00"), RECEIVED)
    assert outcome == "published"
    box = NotificationOutbox(store)
    with box.connection() as db:
        row, = db.execute("SELECT id,policy FROM notifications WHERE category='bank_entry_cost_review'")
    assert row["policy"] == "internal"
    assert request_current(store, row["id"], now=RECEIVED)
    assert publish(page(bid="910.00", ask="921.00"), RECEIVED)[0] == "already_current"

    newer = RECEIVED + timedelta(minutes=2)
    assert publish(page(clock="19:44", bid="912.00", ask="922.00"), newer)[0] == "published"
    assert not request_current(store, row["id"], now=newer)
    last = newer + timedelta(minutes=2)
    assert publish(page(clock="19:46", bid="911.00", ask="921.20"), last)[0] == "published"
    with box.connection() as db:
        rows = db.execute("SELECT id FROM notifications WHERE category='bank_entry_cost_review'").fetchall()
    assert len(rows) == 2
    assert all(c["status"] == "disabled" for c in box.receipt(row["id"])["channels"].values())


def test_publication_and_scan_share_the_same_authorized_opportunity(bank_alerts, monkeypatch):
    from openinvest.jobs import price_sentinel
    from openinvest.services.notification_outbox import NotificationOutbox

    store, clock, _ = bank_alerts
    clock[0] = RECEIVED
    symbol = "BOT-CNY-GOLD"
    store.write("strategy", "strategy", {"target_assets": [{"symbol": symbol, "alerts": {"price_above": 697}}]}, "")
    monkeypatch.setattr("openinvest.paths.INVEST_ROOT", store.data_root)
    monkeypatch.setattr("openinvest.jobs.event_watch._load_user_context",
                        lambda: {"holdings": [symbol], "watching": [symbol]})
    candidate = stage(store, page(bid="699.00", ask="701.00"))
    approve(store.data_root, candidate["review_id"], candidate["quote"])
    assert publish_reviewed_posting(store, candidate["candidate_id"], now=RECEIVED) == "published"
    price_sentinel.run(dry_run=False)
    assert publish_reviewed_posting(store, candidate["candidate_id"], now=RECEIVED) == "already_current"
    box = NotificationOutbox(store)
    with box.connection() as db:
        row, = db.execute("SELECT n.id,n.category FROM notifications n JOIN followups f ON f.notification_id=n.id")
    assert row["category"] == "market_opportunity"
    assert store.state_get("bank_entry_cost_review")["shared_review_id"] == row["id"]


def test_publication_to_another_root_only_records_evidence_until_that_instance_scans(bank_alerts, monkeypatch):
    from openinvest.jobs import price_sentinel
    from openinvest.services.notification_outbox import NotificationOutbox

    store, clock, _ = bank_alerts
    clock[0] = RECEIVED
    symbol = "BOT-CNY-GOLD"
    store.write("strategy", "strategy", {"target_assets": [{"symbol": symbol}]}, "")
    other = store.data_root / "other_instance"
    monkeypatch.setattr("openinvest.paths.INVEST_ROOT", other)
    monkeypatch.setattr("openinvest.core.memory_store.MEMORY_ROOT", other / "memory")
    candidate = stage(store, page(bid="699.00", ask="701.00"))
    approve(store.data_root, candidate["review_id"], candidate["quote"])
    assert publish_reviewed_posting(store, candidate["candidate_id"], now=RECEIVED) == "published"
    assert load_approved_native_bank_quote(store, symbol, now=RECEIVED) == candidate["quote"]
    assert not (store.data_root / "db/notification_outbox.sqlite").exists()
    assert not other.exists()

    monkeypatch.setattr("openinvest.paths.INVEST_ROOT", store.data_root)
    monkeypatch.setattr("openinvest.core.memory_store.MEMORY_ROOT", store.root)
    monkeypatch.setattr("openinvest.jobs.event_watch._load_user_context",
                        lambda: {"holdings": [symbol], "watching": [symbol]})
    price_sentinel.run(dry_run=False)
    with NotificationOutbox(store).connection() as db:
        row, = db.execute("SELECT payload FROM notifications WHERE category='bank_entry_cost_review'")
    assert json.loads(row["payload"])["instance_environment_bound"] is True


def test_risk_line_write_failure_delays_same_posting_cost_review(bank_alerts, monkeypatch):
    from openinvest.jobs import price_sentinel
    from openinvest.services.notification_outbox import NotificationOutbox

    store, clock, _ = bank_alerts
    clock[0] = RECEIVED
    symbol = "BOT-CNY-GOLD"
    store.write("strategy", "strategy", {"target_assets": [{"symbol": symbol, "alerts": {"price_below": 700}}]}, "")
    monkeypatch.setattr("openinvest.paths.INVEST_ROOT", store.data_root)
    candidate = stage(store, page(bid="697.00", ask="701.00"))
    approve(store.data_root, candidate["review_id"], candidate["quote"])

    outbox = NotificationOutbox(store)
    with outbox.connection() as db:
        db.execute("CREATE TRIGGER reject_risk_line BEFORE INSERT ON notifications "
                   "WHEN NEW.category='market_risk' BEGIN SELECT RAISE(ABORT,'risk line unavailable'); END")
    with pytest.raises(sqlite3.IntegrityError, match="risk line unavailable"):
        publish_reviewed_posting(store, candidate["candidate_id"], now=RECEIVED)
    with pytest.raises(sqlite3.IntegrityError, match="risk line unavailable"):
        price_sentinel.run(dry_run=False)
    assert store.state_get("bank_entry_cost_review") is None

    with outbox.connection() as db:
        db.execute("DROP TRIGGER reject_risk_line")
    assert publish_reviewed_posting(store, candidate["candidate_id"], now=RECEIVED) == "already_current"
    price_sentinel.run(dry_run=False)
    with outbox.connection() as db:
        receipts = db.execute("SELECT category FROM notifications ORDER BY rowid").fetchall()
    assert [row["category"] for row in receipts] == ["market_risk", "bank_entry_cost_review"]


def test_earlier_published_quotes_are_available_only_by_cutoff_and_retractable(tmp_path):
    from openinvest.core.runner.loaders import load_committee_history
    from openinvest.services.native_bank_capture import (
        load_published_bank_prefix,
        validate_published_bank_prefix,
    )
    from tests.test_native_bank_decision_input import _forbidden_fetch, _tape, _write_tape

    store = MemoryStore(tmp_path / "memory")
    first = stage(store, page())
    missed = stage(store, page(clock="19:43", bid="911.10"), RECEIVED + timedelta(minutes=1))
    last = stage(store, page(clock="19:45", bid="910.25"), RECEIVED + timedelta(minutes=3))
    for row in (first, missed, last):
        approve(store.data_root, row["review_id"], row["quote"])
    now = RECEIVED + timedelta(minutes=3)
    assert publish_reviewed_posting(store, first["candidate_id"], now=RECEIVED) == "published"
    assert publish_reviewed_posting(store, last["candidate_id"], now=now) == "published"
    assert publish_reviewed_posting(store, last["candidate_id"], now=now + timedelta(minutes=1)) == "already_current"

    assert load_published_bank_prefix(store, last["quote"], as_of=now - timedelta(seconds=1)) == []
    prefix = load_published_bank_prefix(store, last["quote"], as_of=now)
    assert prefix == [first["quote"], last["quote"]]
    inputs = {"native_bank_quote": last["quote"], "native_bank_intraday_quotes": prefix}
    validate_published_bank_prefix(store, inputs, as_of=now)
    completed = _tape(now)
    completed["quotes"][-2].update(bid="912.00", ask="923.00")
    completed["quotes"][-1].update(bid="910.50", ask="921.50")
    _write_tape(store, completed)
    loaded = load_committee_history("BOT-CNY-GOLD", "2y", store, fetch=_forbidden_fetch, as_of=now)
    assert loaded.attrs["native_bank_intraday_quotes"] == prefix
    assert "lost one or both sides" in loaded.attrs["native_bank_entry_brief"]

    Eligibility(store.data_root).revoke(first["review_id"], "synthetic earlier posting withdrawal")
    assert load_published_bank_prefix(store, last["quote"], as_of=now) == [last["quote"]]
    with pytest.raises(ValueError, match="referenced_intraday_bank_posting_changed_or_unqualified"):
        validate_published_bank_prefix(store, inputs, as_of=now)
    current_only = load_committee_history("BOT-CNY-GOLD", "2y", store, fetch=_forbidden_fetch, as_of=now)
    single = {key: current_only.attrs[key] for key in ("native_bank_quote", "native_bank_intraday_quotes")}
    assert single["native_bank_intraday_quotes"] == [last["quote"]]
    validate_published_bank_prefix(store, single, as_of=now)
    assert "Last completed posting" in current_only.attrs["native_bank_entry_brief"]
    assert "Intraday change requires a second posting" in current_only.attrs["native_bank_entry_brief"]
    assert "lost one or both sides" not in current_only.attrs["native_bank_entry_brief"]
    Eligibility(store.data_root).revoke(last["review_id"], "synthetic latest posting withdrawal")
    with pytest.raises(ValueError, match="referenced_intraday_bank_posting_changed_or_unqualified"):
        validate_published_bank_prefix(store, single, as_of=now)


def test_verified_intraday_prefix_retains_narrower_spread_below_old_reference(tmp_path):
    from openinvest.core.runner.loaders import load_committee_history
    from openinvest.services.native_bank_capture import validate_published_bank_prefix
    from tests.test_native_bank_decision_input import _forbidden_fetch, _tape, _write_tape

    store = MemoryStore(tmp_path / "memory")
    cutoff = RECEIVED + timedelta(minutes=3)
    prior_close = _tape(cutoff)
    prior_close["quotes"][-2].update(bid="725.80", ask="735.20")
    prior_close["quotes"][-1].update(bid="710.25", ask="719.55")
    _write_tape(store, prior_close)

    first = stage(store, page(bid="708.50", ask="719.60"))
    latest = stage(store, page(clock="19:45", bid="716.00", ask="719.20"), cutoff)
    for candidate, available_at in ((first, RECEIVED), (latest, cutoff)):
        approve(store.data_root, candidate["review_id"], candidate["quote"])
        assert publish_reviewed_posting(store, candidate["candidate_id"], now=available_at) == "published"

    # The holder's sell side improves while the entry ask falls. Both remain
    # below the old 722.50 reference, so the prior rebound filter erased them.
    loaded = load_committee_history("BOT-CNY-GOLD", "2y", store, fetch=_forbidden_fetch, as_of=cutoff)
    prefix = [first["quote"], latest["quote"]]
    inputs = {key: loaded.attrs[key] for key in ("native_bank_quote", "native_bank_intraday_quotes")}
    assert inputs == {"native_bank_quote": latest["quote"], "native_bank_intraday_quotes": prefix}
    validate_published_bank_prefix(store, inputs, as_of=cutoff)

    close = OBSERVED.replace(hour=12, minute=0)
    after_close = load_committee_history("BOT-CNY-GOLD", "2y", store, fetch=_forbidden_fetch, as_of=close)
    assert "native_bank_quote" not in after_close.attrs
    assert "native_bank_intraday_quotes" not in after_close.attrs

    Eligibility(store.data_root).revoke(first["review_id"], "synthetic withdrawal")
    with pytest.raises(ValueError, match="referenced_intraday_bank_posting_changed_or_unqualified"):
        validate_published_bank_prefix(store, inputs, as_of=cutoff)
    current_only = load_committee_history("BOT-CNY-GOLD", "2y", store, fetch=_forbidden_fetch, as_of=cutoff)
    assert current_only.attrs["native_bank_quote"] == latest["quote"]
    assert current_only.attrs["native_bank_intraday_quotes"] == [latest["quote"]]


def test_quote_received_after_close_cannot_establish_an_in_session_trigger(tmp_path):
    store = MemoryStore(tmp_path / "memory")
    after_close = OBSERVED.replace(hour=12, minute=5)
    candidate = stage(store, page(clock="19:59"), after_close)
    approve(store.data_root, candidate["review_id"], candidate["quote"])
    assert publish_reviewed_posting(store, candidate["candidate_id"], now=after_close) == "published"
    with pytest.raises(ValueError, match="native_bank_quote_live_window_ended"):
        load_approved_native_bank_quote(store, "BOT-CNY-GOLD", now=after_close, for_plan_review=True)


def test_retry_records_only_the_known_publication_time_when_history_write_fails(tmp_path, monkeypatch):
    from openinvest.services import native_bank_capture

    store = MemoryStore(tmp_path / "memory")
    candidate = stage(store, page())
    approve(store.data_root, candidate["review_id"], candidate["quote"])
    with monkeypatch.context() as fault:
        def fail(*args, **kwargs):
            raise OSError("synthetic history write interrupted")

        fault.setattr(native_bank_capture, "_write_once", fail)
        with pytest.raises(OSError, match="history write interrupted"):
            publish_reviewed_posting(store, candidate["candidate_id"], now=RECEIVED)
    assert load_approved_native_bank_quote(store, "BOT-CNY-GOLD", now=RECEIVED) == candidate["quote"]
    later = RECEIVED + timedelta(minutes=1)
    assert publish_reviewed_posting(store, candidate["candidate_id"], now=later) == "already_current"
    assert native_bank_capture.load_published_bank_prefix(store, candidate["quote"], as_of=RECEIVED) == []
    assert native_bank_capture.load_published_bank_prefix(store, candidate["quote"], as_of=later) == [candidate["quote"]]


@pytest.mark.parametrize("raw", [
    b"<html><title>Challenge Validation</title></html>",
    page(clock="15:54"), page(ask="905.00"),
    page().replace("盤後交易".encode(), "營業時間".encode()),
    page().replace("1公克".encode(), "1英兩".encode()),
    page().replace("本行買進".encode(), "本行賣出".encode()),
])
def test_unusable_responses_do_not_stage(tmp_path, raw):
    store = MemoryStore(tmp_path / "memory")
    with pytest.raises(ValueError):
        stage(store, raw)
    assert not (store.data_root / "db/source_snapshots.sqlite").exists()


def test_missing_or_wrong_time_and_source_do_not_create_a_live_candidate(tmp_path):
    store = MemoryStore(tmp_path / "memory")
    with pytest.raises(ValueError, match="unsupported_bank_capture_source"):
        stage_bank_posting(store, page(), source_url="https://example.test/gold/obu", received_at=RECEIVED, now=RECEIVED)
    with pytest.raises(ValueError, match="clock_unverified_or_stale"):
        stage(store, page(), OBSERVED + timedelta(minutes=30))


def test_same_minute_correction_requires_withdrawal_and_cannot_replay_older(tmp_path):
    store = MemoryStore(tmp_path / "memory")
    first = stage(store, page())
    conflict = stage(store, page(bid="911.00"), RECEIVED + timedelta(minutes=1))
    for item in (first, conflict):
        approve(store.data_root, item["review_id"], item["quote"])
    second_attempt = RECEIVED + timedelta(minutes=2)
    assert publish_reviewed_posting(store, first["candidate_id"], now=second_attempt) == "published"
    with pytest.raises(ValueError, match="same_minute_bank_posting_requires_source_resolution"):
        publish_reviewed_posting(store, conflict["candidate_id"], now=second_attempt)
    Eligibility(store.data_root).revoke(first["review_id"], "synthetic corrected publication")
    assert publish_reviewed_posting(store, conflict["candidate_id"], now=second_attempt) == "published"
    newer = stage(store, page(clock="19:44", bid="912.00"), second_attempt)
    approve(store.data_root, newer["review_id"], newer["quote"])
    assert publish_reviewed_posting(store, newer["candidate_id"], now=second_attempt) == "published"
    with pytest.raises(ValueError, match="move_live_pointer_back"):
        publish_reviewed_posting(store, conflict["candidate_id"], now=second_attempt)


@pytest.mark.parametrize("mode", ["enabled", "sentinel_disabled", "dry_run", "target_removed", "revoked",
                                  "received_at_close", "outbox_interrupted"])
def test_displaced_approved_posting_is_checked_once_before_overwrite(tmp_path, monkeypatch, mode):
    from openinvest.core.config import set_config_override
    from openinvest.services.notification_outbox import NotificationOutbox
    from openinvest.services.review_plans import plan_notice_current
    from tests.test_review_plans_quality import BANK_GOLD, _bound_family_plan

    store = MemoryStore(tmp_path / "memory")
    monkeypatch.setattr("openinvest.paths.INVEST_ROOT", store.data_root)
    monkeypatch.setattr("openinvest.core.memory_store.MEMORY_ROOT", store.root)
    close = OBSERVED.replace(hour=12, minute=0)
    first_receipt = close if mode == "received_at_close" else close - timedelta(minutes=2)
    new_receipt = close + timedelta(minutes=1)
    spec = {
        "conditions": [{"metric": "bank_bid", "op": ">=", "value": 910, "unit": "CNY/g"}],
        "logic": "all",
        "expires_at": (close + timedelta(minutes=20)).isoformat(),
    }
    store.write("strategy", "strategy", {"target_assets": [{"symbol": BANK_GOLD}]}, "")
    saved = _bound_family_plan(store, spec, {"event_brief": ""}, symbol=BANK_GOLD)
    first = stage(store, page(clock="19:57"), first_receipt)
    newer = stage(store, page(clock="19:59", bid="909.00"), new_receipt)
    for item in (first, newer):
        approve(store.data_root, item["review_id"], item["quote"])

    # Leave a pending numeric plan on the old pointer to exercise the fallback
    # when observation resumes at the next publication.
    set_config_override({"event": {"sentinel_enabled": False}})
    assert publish_reviewed_posting(store, first["candidate_id"], now=first_receipt) == "published"
    assert store.state_get("review_plan_" + BANK_GOLD)["state"] == "active"
    set_config_override({"event": {"sentinel_enabled": mode != "sentinel_disabled"}})
    monkeypatch.setenv("INVEST_SENTINEL_DRY_RUN", "true" if mode == "dry_run" else "false")
    if mode == "target_removed":
        store.write("strategy", "strategy", {"target_assets": []}, "")
    if mode == "revoked":
        Eligibility(store.data_root).revoke(first["review_id"], "synthetic source withdrawal")

    if mode == "outbox_interrupted":
        def unavailable(*_args, **_kwargs):
            raise OSError("synthetic outbox interruption")

        with monkeypatch.context() as temporary:
            temporary.setattr(NotificationOutbox, "enqueue", unavailable)
            with pytest.raises(OSError, match="synthetic outbox interruption"):
                publish_reviewed_posting(store, newer["candidate_id"], now=new_receipt)
        assert load_approved_native_bank_quote(store, BANK_GOLD, now=new_receipt, for_plan_review=True) == first["quote"]

    def publish_newer(_attempt):
        return publish_reviewed_posting(store, newer["candidate_id"], now=new_receipt)

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(publish_newer, range(2))) == ["already_current", "published"]
    assert json.loads((store.data_root / "integrity/native-bank-quote.json").read_text()) == newer["quote"]
    current = store.state_get("review_plan_" + BANK_GOLD)
    if mode not in ("enabled", "outbox_interrupted"):
        assert current == saved
        assert not (store.data_root / "db/notification_outbox.sqlite").exists()
        return

    assert current["state"] == "triggered" and current["plan_id"] == saved["plan_id"]
    assert current["trigger_observation"]["quote"] == first["quote"]
    assert current["changed_at"] == first_receipt.isoformat()
    assert not current["execution_authorized"]
    history = (store.root / ".evidence/review_plan_events.jsonl").read_text().splitlines()
    assert [json.loads(line)["event"] for line in history] == ["created", "conditions_met"]
    with NotificationOutbox(store).connection() as db:
        notice, = db.execute("SELECT payload FROM notifications WHERE category='plan_review'").fetchall()
        pending, = db.execute("SELECT status FROM followups").fetchall()
        assert pending["status"] == "pending"
    assert plan_notice_current(store, json.loads(notice["payload"]))


def test_approved_candidate_still_requires_the_exact_original_bytes(tmp_path):
    store = MemoryStore(tmp_path / "memory")
    candidate = stage(store, page())
    approve(store.data_root, candidate["review_id"], candidate["quote"])
    with sqlite3.connect(store.data_root / "db/source_snapshots.sqlite") as db:
        db.execute("UPDATE raw_responses SET body_gzip=?", (gzip.compress(page(usd="4001.50")),))
    with pytest.raises(ValueError, match="bank_capture_original_mismatch"):
        publish_reviewed_posting(store, candidate["candidate_id"], now=RECEIVED)
    assert not (store.data_root / "integrity/native-bank-quote.json").exists()


@pytest.mark.parametrize("plan_kind", ["next_posting", "opportunity_price", "risk_price"])
@pytest.mark.parametrize("interrupted", [False, True])
def test_first_posting_is_processed_at_publication_before_the_sentinel(tmp_path, monkeypatch, interrupted, plan_kind):
    from openinvest.core.config import set_config_override
    from openinvest.services.notification_outbox import NotificationOutbox
    from tests.test_review_plans_quality import BANK_GOLD, _bound_family_plan, _next_posting_spec

    store = MemoryStore(tmp_path / "memory")
    monkeypatch.setattr("openinvest.paths.INVEST_ROOT", store.data_root)
    monkeypatch.setattr("openinvest.core.memory_store.MEMORY_ROOT", store.root)
    store.write("strategy", "strategy", {"target_assets": [{"symbol": BANK_GOLD}]}, "")
    close = OBSERVED.replace(hour=12, minute=0)
    created = close - timedelta(minutes=5)
    purpose = "risk" if plan_kind == "risk_price" else "review"
    spec = _next_posting_spec(close + timedelta(hours=1))
    if plan_kind != "next_posting":
        spec = {"conditions": [{"metric": "bank_bid", "unit": "CNY/g",
                                "op": "<" if purpose == "risk" else ">=",
                                "value": 911 if purpose == "risk" else 910}],
                "logic": "all", "expires_at": spec["expires_at"]}
    _bound_family_plan(store, spec, {"event_brief": ""}, purpose=purpose, symbol=BANK_GOLD, now=created)
    set_config_override({"event": {"sentinel_enabled": True}})
    monkeypatch.setenv("INVEST_SENTINEL_DRY_RUN", "false")
    at = close - timedelta(minutes=2)
    first = stage(store, page(clock="19:57"), at)
    newer = stage(store, page(clock="19:59"), close)
    for capture in (first, newer):
        approve(store.data_root, capture["review_id"], capture["quote"])

    if interrupted:
        def unavailable(*_args, **_kwargs):
            raise OSError("synthetic outbox interruption")

        with monkeypatch.context() as temporary:
            temporary.setattr(NotificationOutbox, "enqueue", unavailable)
            with pytest.raises(OSError, match="synthetic outbox interruption"):
                publish_reviewed_posting(store, first["candidate_id"], now=at)
        assert publish_reviewed_posting(store, first["candidate_id"], now=at) == "already_current"
    else:
        assert publish_reviewed_posting(store, first["candidate_id"], now=at) == "published"

    key = ("review_plan_risk_" if purpose == "risk" else "review_plan_") + BANK_GOLD
    assert store.state_get(key)["state"] == "triggered"
    assert publish_reviewed_posting(store, newer["candidate_id"], now=close) == "published"
    current = store.state_get(key)
    assert current["state"] == "triggered" and current["trigger_observation"]["quote"] == first["quote"]
    assert current["execution_authorized"] is False
    history = (store.root / ".evidence/review_plan_events.jsonl").read_text().splitlines()
    assert [json.loads(line)["event"] for line in history] == ["created", "conditions_met"]
    with NotificationOutbox(store).connection() as db:
        notice, = db.execute("SELECT payload,expires FROM notifications WHERE category='plan_review'").fetchall()
    followup = json.loads(notice["payload"])["followup"]
    if plan_kind == "next_posting":
        assert notice["expires"] == close.timestamp()
        assert followup["valid_until"] == close.timestamp()
    else:
        assert not followup.get("next_bank_posting")
        assert followup["valid_until"] > close.timestamp()


def test_first_posting_does_not_use_a_pre_lock_clock_when_publication_crosses_close(tmp_path, monkeypatch):
    from contextlib import contextmanager

    from openinvest.core.config import set_config_override
    from openinvest.services import native_bank_capture as capture
    from tests.test_review_plans_quality import BANK_GOLD, _bound_family_plan, _next_posting_spec

    store = MemoryStore(tmp_path / "memory")
    monkeypatch.setattr("openinvest.paths.INVEST_ROOT", store.data_root)
    monkeypatch.setattr("openinvest.core.memory_store.MEMORY_ROOT", store.root)
    close = OBSERVED.replace(hour=12, minute=0)
    store.write("strategy", "strategy", {"target_assets": [{"symbol": BANK_GOLD}]}, "")
    _bound_family_plan(store, _next_posting_spec(close + timedelta(hours=1)), {"event_brief": ""},
                       symbol=BANK_GOLD, now=close - timedelta(minutes=5))
    set_config_override({"event": {"sentinel_enabled": True}})
    posting = stage(store, page(clock="19:57"), close - timedelta(minutes=2))
    approve(store.data_root, posting["review_id"], posting["quote"])
    lock = capture._file_lock
    clock = close - timedelta(seconds=1)

    class FakeClock(datetime):
        @classmethod
        def now(cls, _timezone):
            return clock

    @contextmanager
    def busy_publication(path):
        nonlocal clock
        with lock(path):
            clock = close
            yield

    monkeypatch.setattr(capture, "datetime", FakeClock)
    monkeypatch.setattr(capture, "_file_lock", busy_publication)
    assert publish_reviewed_posting(store, posting["candidate_id"]) == "published"
    saved = store.state_get("review_plan_" + BANK_GOLD)
    assert saved["state"] == "active" and "trigger_observation" not in saved
    assert not (store.data_root / "db/notification_outbox.sqlite").exists()
    record, = (store.root / ".evidence/native-bank-publications").glob("*/*.json")
    assert json.loads(record.read_text())["payload"]["published_at"] == close.isoformat()


def test_corrupt_published_prefix_cannot_be_returned_as_a_shorter_chart(tmp_path):
    from openinvest.core.evidence_eligibility import EvidenceIntegrityError, digest
    from openinvest.services.native_bank_capture import load_published_bank_prefix

    store = MemoryStore(tmp_path / "memory")
    now = RECEIVED + timedelta(minutes=4)
    earlier = stage(store, page())
    later = stage(store, page(clock="19:44"), now)
    for record, at in ((earlier, RECEIVED), (later, now)):
        approve(store.data_root, record["review_id"], record["quote"])
        publish_reviewed_posting(store, record["candidate_id"], now=at)
    assert len(load_published_bank_prefix(store, later["quote"], as_of=now)) == 2
    path = next((store.root / ".evidence/native-bank-publications").rglob(digest(earlier["quote"]) + ".json"))
    path.write_bytes(b"{")
    with pytest.raises(EvidenceIntegrityError, match="invalid sealed evidence encoding"):
        load_published_bank_prefix(store, later["quote"], as_of=now)
