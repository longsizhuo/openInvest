"""Synthetic copies of documented bank chart columns exercise closing provenance."""
from datetime import datetime, timedelta, timezone
from dataclasses import replace
import json
import sqlite3
from decimal import Decimal

import pytest

from openinvest.core.evidence_eligibility import Eligibility, EvidenceIntegrityError
from openinvest.core.memory_store import MemoryStore
from openinvest.core.runner.loaders import load_committee_history
from openinvest.services.native_bank_tape import Capture, daily_bank_pairs, final_bank_posting, publish_reviewed_tape, stage_completed_tape
from tests.test_evidence_eligibility import approve

BASE = "https://rate.bot.com.tw/gold/chart"
AT = datetime(2026, 6, 30, 12, 5, tzinfo=timezone.utc)
LATEST = "2026-06-30"
EARLIER = "2026-06-29"


def page(first, rows, label="", currency="Chinese Yuan (CNY)"):
    header = "".join(f"<th>{col}</th>" for col in [first, "Currency of Price", "Weight", "Buying Price", "Selling Price"])
    entries = "".join(f"<tr><td>{key}</td><td>{currency}</td><td>1 g</td><td>{bid}</td><td>{ask}</td></tr>"
                      for key, bid, ask in rows)
    return (f'<html><body><h1><span id="h1_id">Historical Price of Gold Passbook - After Business Hours</span></h1>'
            f'<div class="value">{label}</div><table><thead><tr>{header}</tr></thead>'
            f'<tbody>{entries}</tbody></table></body></html>').encode()


def captures():
    pairs = [
        ("2026/06/24", "880.00", "890.00"), ("2026/06/25", "870.00", "880.00"),
        ("2026/06/26", "880.00", "890.00"), ("2026/06/29", "875.00", "885.00"),
        ("2026/06/30", "870.35", "880.35"),
    ]
    daily = Capture(BASE + "/year/CNY/1", AT - timedelta(seconds=5), AT, page("Date", pairs))
    intradays = {}
    for label, bid, ask in pairs:
        day = label.replace("/", "-")
        requested = datetime.fromisoformat(day + "T12:01:00+00:00")
        html = page("Time", [("15:54", "870.00", "881.00"), ("16:33", bid, ask), ("19:18", bid, ask)], label)
        intradays[day] = Capture(f"{BASE}/{day}/CNY//1", requested, requested + timedelta(seconds=2), html)
    return daily, intradays


def test_only_new_approval_covers_the_first_posting_after_long_holiday(tmp_path, monkeypatch):
    from openinvest.core import decision_evidence
    from openinvest.core.runner.loaders import add_bank_entry_brief
    from openinvest.services import native_bank_tape
    from openinvest.services.review_plans import observe_native_bank_quote, plan_qualification
    from tests.test_native_bank_decision_input import _write_current_quote
    from tests.test_review_plans_quality import _bound_family_plan, _next_posting_spec

    store = MemoryStore(tmp_path / "memory")
    at = datetime.fromisoformat("2024-04-03T20:05:00+08:00")
    reopened = datetime.fromisoformat("2024-04-08T16:02:00+08:00")
    scheduled_close = datetime.fromisoformat("2024-04-08T20:00:00+08:00")
    daily = Capture(BASE + "/year/CNY/1", at, at, page("Date", [("2024/04/03", "526.05", "533.65")]))
    quote = Capture(BASE + "/2024-04-03/CNY//1", at, at,
                    page("Time", [("19:58", "526.05", "533.65")], "2024/04/03"))

    with monkeypatch.context() as previous:
        previous.setattr(native_bank_tape, "holiday_tape_bridge", lambda _: None)
        legacy = stage_completed_tape(store, daily, [quote], now=at)
        approve(store.data_root, legacy["review_id"], legacy["tape"])
        assert publish_reviewed_tape(store, legacy["candidate_id"], now=at) == "published"
    planning_clock = datetime.fromisoformat("2024-04-04T08:05:00+08:00")
    monkeypatch.setattr(decision_evidence, "utc_now", lambda: planning_clock)
    initial = load_committee_history("BOT-CNY-GOLD", "2y", store, fetch=None, as_of=planning_clock)
    parent_inputs = {name: initial.attrs[name] for name in ("native_bank_tape_id", "native_bank_tape_valid_until")}
    plan = _bound_family_plan(store, _next_posting_spec(scheduled_close), parent_inputs,
                              symbol="BOT-CNY-GOLD", now=planning_clock)
    assert plan["state"] == "active"
    extended = stage_completed_tape(store, daily, [quote], now=at)
    assert extended["candidate_id"] != legacy["candidate_id"]
    assert extended["tape"]["quotes"] == legacy["tape"]["quotes"]
    assert extended["tape"]["holiday_bridge"]["next_closes_at"] == scheduled_close.isoformat()

    with pytest.raises(ValueError, match="native_bank_tape_approval_missing"):
        publish_reviewed_tape(store, extended["candidate_id"], now=at)
    raw, _ = _write_current_quote(store, reopened)
    assert load_committee_history("BOT-CNY-GOLD", "2y", store, fetch=None, as_of=reopened).empty

    approve(store.data_root, extended["review_id"], extended["tape"])
    published = reopened - timedelta(minutes=1)
    assert publish_reviewed_tape(store, extended["candidate_id"], now=published) == "published"
    too_early = datetime.fromisoformat("2024-04-07T20:30:00+08:00")
    assert load_committee_history("BOT-CNY-GOLD", "2y", store, fetch=None, as_of=too_early).empty
    observed = observe_native_bank_quote(store, "BOT-CNY-GOLD", raw, now=reopened)
    assert observed["plan_id"] == plan["plan_id"] and observed["state"] == "triggered"
    loaded = load_committee_history("BOT-CNY-GOLD", "2y", store, fetch=None, as_of=reopened)
    assert loaded.attrs["native_bank_tape_id"] == extended["review_id"]
    assert loaded.attrs["native_bank_quote"] == raw
    assert "2024-04-08T16:00:00+08:00" in add_bank_entry_brief("market", loaded)
    assert load_committee_history("BOT-CNY-GOLD", "2y", store, fetch=None, as_of=scheduled_close).empty
    monkeypatch.setattr(decision_evidence, "utc_now", lambda: reopened)
    fields = {name: loaded.attrs[name] for name in ("native_bank_tape_id", "native_bank_tape_valid_until",
                                                    "native_bank_holiday_candidate_id", "native_bank_quote")}
    context = decision_evidence.prepare_context(store.root, "BOT-CNY-GOLD", fields)
    assert decision_evidence.load_context(store.root, context["context_id"], "BOT-CNY-GOLD")["inputs"] == fields
    next_expiry = scheduled_close + timedelta(days=1)
    successor = _bound_family_plan(store, {**_next_posting_spec(next_expiry), "replaces_plan_id": plan["plan_id"]},
                                   fields, symbol="BOT-CNY-GOLD", now=reopened)
    assert successor["plan_id"] != plan["plan_id"]
    assert plan_qualification(store, "BOT-CNY-GOLD", successor)["allowed"]
    publication = native_bank_tape._publication_path(store, extended["tape"])
    hidden = publication.with_suffix(".withdrawn")
    publication.rename(hidden)
    try:
        with pytest.raises(ValueError, match="referenced_bank_holiday_bridge_changed_or_unqualified"):
            decision_evidence.load_context(store.root, context["context_id"], "BOT-CNY-GOLD")
    finally:
        hidden.rename(publication)
    source = extended["intraday_captures"][-1]["capture_id"]
    Eligibility(store.data_root).revoke("source_capture:" + source, "withdraw the paired original")
    assert load_committee_history("BOT-CNY-GOLD", "2y", store, fetch=None, as_of=reopened).empty
    assert not plan_qualification(store, "BOT-CNY-GOLD", successor)["allowed"]


def test_tape_keeps_recent_contiguous_segment_and_real_closing_timestamp(tmp_path):
    store = MemoryStore(tmp_path / "memory")
    daily, ticks = captures()
    assert daily_bank_pairs(daily)[datetime.fromisoformat(LATEST).date()] == (Decimal("870.35"), Decimal("880.35"))
    assert final_bank_posting(ticks[LATEST])[1].strftime("%H:%M") == "19:18"
    selected = [tick for day, tick in ticks.items() if day != "2026-06-26"]
    first = stage_completed_tape(store, daily, selected, now=AT)
    tape = first["tape"]
    assert tape["first_missing_prior_session"] == "2026-06-26"
    assert [row["observed_at"] for row in tape["quotes"]] == [
        "2026-06-29T11:18:00+00:00", "2026-06-30T11:18:00+00:00",
    ]
    assert all(row["received_at"] == AT.isoformat() for row in tape["quotes"])
    later = AT + timedelta(minutes=1)
    assert stage_completed_tape(store, replace(daily, received_at=later), selected, now=later) == first
    with pytest.raises(ValueError, match="native_bank_tape_approval_missing"):
        publish_reviewed_tape(store, first["candidate_id"], now=AT)
    approve(store.data_root, first["review_id"], tape)
    assert publish_reviewed_tape(store, first["candidate_id"], now=AT) == "published"
    assert publish_reviewed_tape(store, first["candidate_id"], now=AT) == "already_current"
    next_morning = datetime.fromisoformat("2026-07-01T08:05:00+08:00")
    frame = load_committee_history("BOT-CNY-GOLD", "2y", store, fetch=None, as_of=next_morning)
    assert [stamp.date().isoformat() for stamp in frame.index] == [EARLIER, LATEST]
    assert frame.attrs["source_observation"]["first_missing_prior_session"] == "2026-06-26"
    assert "2026-06-26" in frame.attrs["native_bank_entry_brief"]


@pytest.mark.parametrize("condition", ["published", "manual_grant", "published_after_cutoff",
                                      "daily_original_missing", "intraday_original_revoked"])
def test_same_day_close_needs_published_post_close_originals(tmp_path, condition):
    store = MemoryStore(tmp_path / "memory")
    daily, ticks = captures()
    candidate = stage_completed_tape(store, daily, ticks.values(), now=AT)
    approve(store.data_root, candidate["review_id"], candidate["tape"])
    if condition == "manual_grant":
        (store.data_root / "integrity/native-bank-tape.json").write_text(json.dumps(candidate["tape"]))
    else:
        published_at = AT + timedelta(seconds=1) if condition == "published_after_cutoff" else AT
        assert publish_reviewed_tape(store, candidate["candidate_id"], now=published_at) == "published"
    if condition == "daily_original_missing":
        with sqlite3.connect(store.data_root / "db/source_snapshots.sqlite") as db:
            db.execute("DELETE FROM response_captures WHERE id=?", (candidate["daily_capture"]["capture_id"],))
    if condition == "intraday_original_revoked":
        capture_id = candidate["intraday_captures"][-1]["capture_id"]
        Eligibility(store.data_root).revoke("source_capture:" + capture_id, "synthetic withdrawal")

    if condition == "daily_original_missing":
        with pytest.raises(EvidenceIntegrityError, match="bank_capture_original_unavailable"):
            load_committee_history("BOT-CNY-GOLD", "2y", store, fetch=None, as_of=AT)
        return

    frame = load_committee_history("BOT-CNY-GOLD", "2y", store, fetch=None, as_of=AT)
    assert frame.index[-1].date().isoformat() == (LATEST if condition == "published" else EARLIER)
    ref = frame.attrs["native_bank_market_reference"]
    assert ref["is_fresh"] is False and ref["freshness"] == "completed_session_reference"
    assert "native_bank_quote" not in frame.attrs
    assert ("native_bank_close_proof" in ref) == (condition == "published")


def test_same_day_publication_uses_postcommit_clock(tmp_path, monkeypatch):
    from openinvest.services import native_bank_tape

    store = MemoryStore(tmp_path / "memory")
    daily, ticks = captures()
    candidate = stage_completed_tape(store, daily, ticks.values(), now=AT)
    approve(store.data_root, candidate["review_id"], candidate["tape"])
    wall = AT
    committed = AT + timedelta(seconds=15)

    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return wall.astimezone(tz)

    original = native_bank_tape._atomic_write_text

    def delayed_swap(path, text):
        nonlocal wall
        if path.name == "native-bank-tape.json":
            wall = committed
        return original(path, text)

    monkeypatch.setattr(native_bank_tape, "datetime", Clock)
    monkeypatch.setattr(native_bank_tape, "_atomic_write_text", delayed_swap)
    assert publish_reviewed_tape(store, candidate["candidate_id"]) == "published"
    before = load_committee_history("BOT-CNY-GOLD", "2y", store, fetch=None, as_of=AT)
    after = load_committee_history("BOT-CNY-GOLD", "2y", store, fetch=None, as_of=committed)
    assert before.index[-1].date().isoformat() == EARLIER
    assert after.index[-1].date().isoformat() == LATEST


def test_sealed_same_day_close_rejects_removed_original(tmp_path, monkeypatch):
    from openinvest.core.decision_evidence import load_context, prepare_context

    store = MemoryStore(tmp_path / "memory")
    daily, ticks = captures()
    candidate = stage_completed_tape(store, daily, ticks.values(), now=AT)
    approve(store.data_root, candidate["review_id"], candidate["tape"])
    publish_reviewed_tape(store, candidate["candidate_id"], now=AT)
    store.write("portfolio", "portfolio", {"holdings": [], "cash": {}}, "Test account")
    monkeypatch.setattr("openinvest.core.decision_evidence.utc_now", lambda: AT)
    frame = load_committee_history("BOT-CNY-GOLD", "2y", store, fetch=None, as_of=AT)
    inputs = {"market_reference": frame.attrs["native_bank_market_reference"],
              "native_bank_tape_id": frame.attrs["native_bank_tape_id"],
              "native_bank_tape_valid_until": frame.attrs["native_bank_tape_valid_until"]}
    context = prepare_context(store.root, "BOT-CNY-GOLD", inputs)
    assert load_context(store.root, context["context_id"], "BOT-CNY-GOLD", now=AT)["inputs"] == inputs
    with sqlite3.connect(store.data_root / "db/source_snapshots.sqlite") as db:
        db.execute("DELETE FROM response_captures WHERE id=?", (candidate["intraday_captures"][-1]["capture_id"],))
    with pytest.raises(EvidenceIntegrityError, match="bank_capture_original_unavailable"):
        load_context(store.root, context["context_id"], "BOT-CNY-GOLD", now=AT)
    with pytest.raises(EvidenceIntegrityError, match="bank_capture_original_unavailable"):
        prepare_context(store.root, "BOT-CNY-GOLD", inputs)


@pytest.mark.parametrize(("case", "error"), [
    ("wrong_venue", "unsupported_bank_intraday_chart_source"),
    ("wrong_currency", "row_source_or_unit_unverified"),
    ("proxy_clock", "session_mismatch"),
    ("request_before_close", "clock_or_scope_unverified"),
    ("only_earlier_pair_matches", "final_pair_differs"),
    ("missing_final_date", "latest_bank_completed_session_missing"),
    ("dom_challenge", "completed_chart_unavailable"),
    ("truncated_day", "completed_chart_unavailable_or_truncated"),
])
def test_unproved_final_session_does_not_stage(tmp_path, case, error):
    store = MemoryStore(tmp_path / "memory")
    daily, ticks = captures()
    latest = ticks[LATEST]
    if case == "wrong_venue":
        ticks[LATEST] = replace(latest, url=latest.url.replace("CNY", "TWD"))
    elif case == "wrong_currency":
        ticks[LATEST] = replace(latest, body=latest.body.replace(b"Chinese Yuan (CNY)", b"Taiwan Dollar (TWD)"))
    elif case == "proxy_clock":
        ticks[LATEST] = replace(latest, body=latest.body.replace(b"2026/06/30", b"2026/06/29"))
    elif case == "request_before_close":
        ticks[LATEST] = replace(latest, requested_at=AT - timedelta(minutes=6))
    elif case == "only_earlier_pair_matches":
        ticks[LATEST] = replace(latest, body=latest.body.replace(b"19:18</td><td>Chinese Yuan (CNY)</td><td>1 g</td><td>870.35",
                                                               b"19:18</td><td>Chinese Yuan (CNY)</td><td>1 g</td><td>870.30"))
    elif case == "missing_final_date":
        del ticks[LATEST]
    elif case == "truncated_day":
        ticks[LATEST] = replace(latest, body=latest.body.split(b"19:18")[0])
    else:
        daily = replace(daily, body=b"<title>Challenge Validation</title>")
    with pytest.raises(ValueError, match=error):
        stage_completed_tape(store, daily, ticks.values(), now=AT)
    assert not (store.data_root / "db/source_snapshots.sqlite").exists()


def test_fresh_approval_cannot_publish_without_original_or_over_older_version(tmp_path):
    store = MemoryStore(tmp_path / "memory")
    daily, ticks = captures()
    old = stage_completed_tape(store, daily, ticks.values(), now=AT)
    approve(store.data_root, old["review_id"], old["tape"])
    assert publish_reviewed_tape(store, old["candidate_id"], now=AT) == "published"
    changed = dict(ticks)
    changed[LATEST] = replace(ticks[LATEST], body=ticks[LATEST].body.replace(b"870.35", b"870.30"))
    daily_correction = replace(daily, body=daily.body.replace(b"870.35", b"870.30"))
    revised = stage_completed_tape(store, daily_correction, changed.values(), now=AT)
    approve(store.data_root, revised["review_id"], revised["tape"])
    with pytest.raises(ValueError, match="bank_tape_correction_requires_source_resolution"):
        publish_reviewed_tape(store, revised["candidate_id"], now=AT)
    Eligibility(store.data_root).revoke(old["review_id"], "synthetic correction")
    assert publish_reviewed_tape(store, revised["candidate_id"], now=AT) == "published"
    with sqlite3.connect(store.data_root / "db/source_snapshots.sqlite") as db:
        db.execute("DELETE FROM response_captures WHERE id=?", (revised["daily_capture"]["capture_id"],))
    with pytest.raises(ValueError, match="bank_capture_original_unavailable"):
        publish_reviewed_tape(store, revised["candidate_id"], now=AT)


@pytest.mark.parametrize("prior_state", ["eligible", "withdrawn", "missing_original", "genuine_gap", "corrected_daily", "expired"])
@pytest.mark.parametrize("fresh_only", [False, True])
def test_new_day_reuses_verified_overlapping_history_without_obstructing_fresh_tape(tmp_path, prior_state, fresh_only):
    store = MemoryStore(tmp_path / "memory")
    daily, ticks = captures()
    if prior_state == "genuine_gap":
        del ticks["2026-06-26"]
    previous = stage_completed_tape(store, daily, ticks.values(), now=AT)
    approve(store.data_root, previous["review_id"], previous["tape"])
    assert publish_reviewed_tape(store, previous["candidate_id"], now=AT) == "published"
    if prior_state == "withdrawn":
        Eligibility(store.data_root).revoke(previous["review_id"], "withdrawn synthetic approval")
    if prior_state == "missing_original":
        with sqlite3.connect(store.data_root / "db/source_snapshots.sqlite") as db:
            db.execute("DELETE FROM response_captures WHERE id=?", (previous["intraday_captures"][-2]["capture_id"],))

    tomorrow = AT + timedelta(days=6 if prior_state == "expired" else 1)
    added = tomorrow.date().isoformat()
    label = added.replace("-", "/")
    if prior_state == "expired":
        expired = load_committee_history("BOT-CNY-GOLD", "2y", store, fetch=None, as_of=tomorrow)
        assert expired.empty and expired.attrs["native_bank_tape_unavailable"]
    old_rows = [(f"{day:%Y/%m/%d}", f"{bid:.2f}", f"{ask:.2f}") for day, (bid, ask) in daily_bank_pairs(daily).items()]
    new_daily = replace(daily, requested_at=tomorrow - timedelta(seconds=5), received_at=tomorrow,
                        body=page("Date", [*old_rows, (label, "871.25", "881.25")]))
    if prior_state == "corrected_daily":
        new_daily = replace(new_daily, body=new_daily.body.replace(b"875.00", b"875.05"))
    new_latest = Capture(f"{BASE}/{added}/CNY//1", tomorrow - timedelta(seconds=5), tomorrow,
                         page("Time", [("19:25", "871.25", "881.25")], label))
    new_captures = [new_latest] if fresh_only else [ticks[LATEST], new_latest]
    if prior_state == "missing_original":
        with pytest.raises(EvidenceIntegrityError, match="bank_capture_original_unavailable"):
            stage_completed_tape(store, new_daily, new_captures, now=tomorrow)
        return
    successor = stage_completed_tape(store, new_daily, new_captures, now=tomorrow)
    tape = successor["tape"]
    expected = {
        "eligible": (6, None), "expired": (6, None),
        "withdrawn": (1, LATEST) if fresh_only else (2, "2026-06-29"),
        "genuine_gap": (3, "2026-06-26"),
        "corrected_daily": (2, "2026-06-29"),
    }[prior_state]
    assert (len(tape["quotes"]), tape["first_missing_prior_session"]) == expected
    if prior_state in {"eligible", "expired"}:
        reused = 5 if fresh_only else 4
        assert successor["intraday_captures"][:reused] == previous["intraday_captures"][:reused]
        assert [row["received_at"] for row in tape["quotes"]] == [tomorrow.isoformat()] * 6
    with pytest.raises(ValueError, match="native_bank_tape_approval_missing"):
        publish_reviewed_tape(store, successor["candidate_id"], now=tomorrow)
    approve(store.data_root, successor["review_id"], tape)
    assert publish_reviewed_tape(store, successor["candidate_id"], now=tomorrow) == "published"
    frame = load_committee_history("BOT-CNY-GOLD", "2y", store, fetch=None,
                                   as_of=tomorrow + timedelta(hours=12))
    assert len(frame) == expected[0] and frame.index[-1].date().isoformat() == added


@pytest.mark.parametrize("missing_session", [False, True])
def test_fresh_only_candidate_cannot_bridge_unverified_previous_session(tmp_path, missing_session):
    store = MemoryStore(tmp_path / "memory")
    daily, ticks = captures()
    previous = stage_completed_tape(store, daily, ticks.values(), now=AT)
    approve(store.data_root, previous["review_id"], previous["tape"])
    assert publish_reviewed_tape(store, previous["candidate_id"], now=AT) == "published"

    days = 2 if missing_session else 1
    tomorrow = AT + timedelta(days=days)
    added = f"2026-07-0{days}"
    label = added.replace("-", "/")
    new_latest = Capture(f"{BASE}/{added}/CNY//1", tomorrow, tomorrow,
                         page("Time", [("19:25", "871.25", "881.25")], label))
    before = [("2026/06/29", "875.00", "885.00"),
              ("2026/06/30", "870.35" if missing_session else "870.36", "880.35")]
    if missing_session:
        before.append(("2026/07/01", "874.35", "884.35"))
    corrected = replace(daily, requested_at=tomorrow, received_at=tomorrow,
                        body=page("Date", [*before, (label, "871.25", "881.25")]))
    value = stage_completed_tape(store, corrected, [new_latest], now=tomorrow)
    assert value["tape"]["first_missing_prior_session"] == ("2026-07-01" if missing_session else LATEST)
    assert len(value["tape"]["quotes"]) == 1
    approve(store.data_root, value["review_id"], value["tape"])
    assert publish_reviewed_tape(store, value["candidate_id"], now=tomorrow) == "published"


@pytest.mark.parametrize("older_source", ["approved", "revoked", "daily_mismatch", "interrupted_swap"])
def test_sparse_prestaged_roll_keeps_displaced_history_available_for_review(tmp_path, monkeypatch, older_source):
    store = MemoryStore(tmp_path / "memory")
    daily, ticks = captures()
    old = stage_completed_tape(store, daily, ticks.values(), now=AT)
    rows = [(f"{day:%Y/%m/%d}", f"{bid:.2f}", f"{ask:.2f}") for day, (bid, ask) in daily_bank_pairs(daily).items()]

    def capture_daily(at, pairs):
        return replace(daily, requested_at=at, received_at=at, body=page("Date", pairs))

    def capture_intraday(at, bid, ask):
        day = at.date().isoformat()
        return Capture(f"{BASE}/{day}/CNY//1", at, at, page("Time", [("19:25", bid, ask)], day.replace("-", "/")))

    next_at, last_at = AT + timedelta(days=1), AT + timedelta(days=2)
    next_pairs = [*rows, ("2026/07/01", "871.25", "881.25")]
    pre_staged = stage_completed_tape(store, capture_daily(next_at, next_pairs),
                                      [capture_intraday(next_at, "871.25", "881.25")], now=next_at)
    assert len(pre_staged["tape"]["quotes"]) == 1
    last_pairs = [*next_pairs, ("2026/07/02", "873.05", "883.05")]
    last_daily = capture_daily(last_at, last_pairs)
    last_intraday = capture_intraday(last_at, "873.05", "883.05")
    if older_source == "interrupted_swap":
        sparse_last = stage_completed_tape(store, last_daily, [last_intraday], now=last_at)
        approve(store.data_root, sparse_last["review_id"], sparse_last["tape"])
    for candidate, at in ((old, AT), (pre_staged, next_at)):
        approve(store.data_root, candidate["review_id"], candidate["tape"])
        assert publish_reviewed_tape(store, candidate["candidate_id"], now=at) == "published"

    def visible(at):
        return load_committee_history("BOT-CNY-GOLD", "2y", store, fetch=None, as_of=at + timedelta(hours=12))

    assert [stamp.date().isoformat() for stamp in visible(next_at).index] == ["2026-07-01"]
    if older_source == "revoked":
        Eligibility(store.data_root).revoke(old["review_id"], "synthetic archive approval withdrawal")
    if older_source == "daily_mismatch":
        last_daily = replace(last_daily, body=last_daily.body.replace(b"870.35", b"870.36"))
    if older_source == "interrupted_swap":
        from openinvest.services import native_bank_tape

        atomic_write = native_bank_tape._atomic_write_text

        def interrupt_pointer(path, content):
            if path.name == "native-bank-tape.json":
                raise OSError("synthetic interruption during pointer swap")
            atomic_write(path, content)

        with monkeypatch.context() as patch:
            patch.setattr(native_bank_tape, "_atomic_write_text", interrupt_pointer)
            with pytest.raises(OSError, match="interruption during pointer swap"):
                publish_reviewed_tape(store, sparse_last["candidate_id"], now=last_at)

    next_review = stage_completed_tape(store, last_daily, [last_intraday], now=last_at)
    expected_full = older_source in {"approved", "interrupted_swap"}
    assert (len(next_review["tape"]["quotes"]), next_review["tape"]["first_missing_prior_session"]) == (
        (7, None) if expected_full else (2, LATEST)
    )
    if expected_full:
        assert next_review["intraday_captures"][:-1] == old["intraday_captures"] + pre_staged["intraday_captures"]
    with pytest.raises(ValueError, match="native_bank_tape_approval_missing"):
        publish_reviewed_tape(store, next_review["candidate_id"], now=last_at)
    assert len(visible(next_at)) == 1
    approve(store.data_root, next_review["review_id"], next_review["tape"])
    assert publish_reviewed_tape(store, next_review["candidate_id"], now=last_at) == "published"
    assert len(visible(last_at)) == (7 if expected_full else 2)
    if expected_full:
        assert not (store.data_root / "integrity/native-bank-tape-continuity.json").exists()

@pytest.mark.parametrize("failure", ["publication_digest", "missing_candidate", "broken_database", "unreadable_pointer"])
def test_archived_storage_failure_propagates_through_history_loader(tmp_path, failure):
    from openinvest.services.native_bank_tape import _publication_path

    store = MemoryStore(tmp_path / "memory")
    daily, ticks = captures()
    value = stage_completed_tape(store, daily, ticks.values(), now=AT)
    approve(store.data_root, value["review_id"], value["tape"])
    publish_reviewed_tape(store, value["candidate_id"], now=AT)
    if failure == "publication_digest":
        path = _publication_path(store, value["tape"])
        record = json.loads(path.read_bytes())
        record["payload"]["published_at"] = (AT - timedelta(seconds=1)).isoformat()
        path.write_text(json.dumps(record))
        with pytest.raises(EvidenceIntegrityError):
            publish_reviewed_tape(store, value["candidate_id"], now=AT)
        expected = EvidenceIntegrityError
    elif failure == "missing_candidate":
        path = store.root / ".evidence/native-bank-tapes" / (value["candidate_id"] + ".json")
        path.unlink()
        expected = EvidenceIntegrityError
    elif failure == "broken_database":
        with sqlite3.connect(store.data_root / "db/source_snapshots.sqlite") as db:
            db.execute("DROP TABLE raw_responses")
        expected = sqlite3.OperationalError
    else:
        path = store.data_root / "integrity/native-bank-tape.json"
        path.unlink()
        path.mkdir()
        expected = (IsADirectoryError, PermissionError)
    with pytest.raises(expected):
        load_committee_history("BOT-CNY-GOLD", "2y", store, fetch=None, as_of=AT)


def test_corrupt_continuity_manifest_is_not_treated_as_no_history(tmp_path):
    from openinvest.services.native_bank_tape import _continuity_bindings

    pointer = tmp_path / "native-bank-tape.json"
    assert _continuity_bindings(pointer) == {}
    pointer.with_name("native-bank-tape-continuity.json").write_text('{"bad": "ref"}')
    with pytest.raises(EvidenceIntegrityError, match="invalid_bank_tape_continuity_manifest"):
        _continuity_bindings(pointer)
