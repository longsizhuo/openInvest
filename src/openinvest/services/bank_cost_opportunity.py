"""Private review when a held native bank product's posted ask falls below its book cost."""

from contextlib import closing
from hashlib import sha256
import json
import sqlite3
from decimal import Decimal

from openinvest.core.evidence_eligibility import Eligibility, EvidenceIntegrityError, digest
from openinvest.utils.market_observation import native_bank_posting_deadline, utc_time
from openinvest.utils.read_only import sqlite_reader, storage_is_read_only

CATEGORY = "bank_entry_cost_review"
STATE = "bank_entry_cost_review"
REASON = "same_bank_ask_below_qualified_book_cost_before_fees"


def _book_basis(store, symbol, quote):
    from openinvest.calc.position_scenarios import canonical_unit
    from openinvest.services.analysis_targets import qualified_holdings
    from openinvest.services.position_facts import bank_cost_balances_confirmed

    row, grade = qualified_holdings(store).get(symbol, ({}, {}))
    cost = row.get("avg_cost")
    if (
        not bank_cost_balances_confirmed(grade)
        or row.get("symbol") != symbol
        or row.get("cost_currency") != quote["currency"]
        or canonical_unit(row.get("unit_label")) != quote["unit"]
        or type(cost) not in (float, int)
    ):
        return None
    cost_value = Decimal(str(cost)).normalize()
    if not cost_value.is_finite() or cost_value <= 0:
        return None
    relation = Decimal(str(quote["ask"])) < cost_value
    return digest(
        {
            "symbol": symbol,
            "currency": quote["currency"],
            "unit": quote["unit"],
            "source": quote["source_id"],
            "qualified_cost": str(cost_value),
        }
    ), relation


def review_current(store, witness, *, now):
    from openinvest.core.config import load_config
    from openinvest.services.analysis_targets import eligible_assets
    from openinvest.services.review_plans import (
        _BANK_GOLD_SYMBOL,
        _native_bank_observations,
        load_approved_native_bank_quote,
        NativeBankQuoteUnavailable,
    )

    if not isinstance(witness, dict) or witness.get("symbol") != _BANK_GOLD_SYMBOL:
        return False
    policy = load_config().event
    if (
        not policy.enabled
        or not policy.sentinel_enabled
        or (store.data_root / "integrity/restore_pending.json").exists()
    ):
        return False
    state = store.state_get(STATE)
    if state is None or state.get("episode") != witness:
        return False
    strategy = store.read("strategy")
    if strategy is None or not any(
        row.get("symbol") == _BANK_GOLD_SYMBOL for row in eligible_assets(store, strategy.metadata)
    ):
        return False
    old_quote = witness["quote"]
    if utc_time(now) >= native_bank_posting_deadline(old_quote["observed_at"]):
        return False
    try:
        _native_bank_observations(store, _BANK_GOLD_SYMBOL, old_quote, now=now, evidence_mode="live")
        latest = load_approved_native_bank_quote(store, _BANK_GOLD_SYMBOL, now=now)
    except (NativeBankQuoteUnavailable, FileNotFoundError):
        return False
    if _book_basis(store, _BANK_GOLD_SYMBOL, latest) != (witness["book_basis_sha256"], True):
        return False
    # A new crossing can supersede the episode while the account and quote are read.
    current = store.state_get(STATE)
    if current is None or current.get("episode") != witness:
        return False
    most_recent = utc_time(current.get("last_observed") or old_quote["observed_at"])
    return (
        utc_time(latest["received_at"]) >= utc_time(old_quote["received_at"])
        and utc_time(latest["observed_at"]) >= most_recent
    )


def _existing_outbox(store):
    path = store.data_root / "db/notification_outbox.sqlite"
    try:
        path.stat()
    except FileNotFoundError:
        return None
    return path


def request_current(store, notification_id, *, now):
    """Reuse the immutable private outbox receipt when a worker or agent starts."""
    if not isinstance(notification_id, str):
        return False
    path = _existing_outbox(store)
    if path is None:
        return False
    with sqlite_reader(path) as db:
        if db is None or (storage_is_read_only() and not db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='notifications'"
        ).fetchone()):
            return False
        row = db.execute(
            "SELECT payload FROM notifications WHERE id=? AND category=? AND policy='internal'",
            (notification_id, CATEGORY),
        ).fetchone()
    if row is None:
        return False
    payload = json.loads(row[0])
    witness = payload["bank_cost_review"]
    followup = payload["followup"]
    if payload["notification_id"] != notification_id:
        raise EvidenceIntegrityError("private cost notification ID differs from its stored ID")
    return (
        followup["symbols"] == [witness["symbol"]]
        and followup["event_ids"] == []
        and followup["valid_until"] == native_bank_posting_deadline(witness["quote"]["observed_at"]).timestamp()
        and review_current(store, witness, now=now)
    )


def shared_review_current(store, notification_id, payload, live_events, *, now):
    """A shared opportunity gets revision priority only for the same live crossing."""
    from openinvest.db.event_store import EventStore
    from openinvest.services.notification_outbox import _opportunity_event_bound
    from openinvest.services.review_plans import _BANK_GOLD_SYMBOL
    from openinvest.services.source_reporting import NATIVE_BANK_WITNESS_KINDS, backend_observation_use

    if not notification_id or not isinstance(payload, dict):
        return False
    spec = payload.get("followup")
    events = payload.get("events")
    if (
        not isinstance(spec, dict)
        or spec.get("symbols") != [_BANK_GOLD_SYMBOL]
        or not isinstance(spec.get("event_ids"), list)
        or len(spec["event_ids"]) != 1
        or not isinstance(events, list)
        or len(events) != 1
        or not isinstance(events[0], dict)
        or type(spec.get("valid_until")) not in (int, float)
        or not now.timestamp() < spec["valid_until"]
    ):
        return False
    state = store.state_get(STATE) or {}
    if state.get("shared_review_id") != notification_id:
        return False
    (event_id,) = spec["event_ids"]
    event = events[0]
    market = event.get("_market_witness")
    if not isinstance(event_id, str) or not isinstance(market, dict) or not event.get("_backend_observation_id"):
        return False
    episode = state["episode"]
    if (
        event.get("event_id") != event_id
        or not live_events.get(event_id)
        or event.get("stance") != "opportunity"
        or market.get("kind") not in NATIVE_BANK_WITNESS_KINDS
        or not episode
        or market.get("quote") != episode["quote"]
        or not review_current(store, episode, now=now)
    ):
        return False
    path = store.data_root / "db/events.db"
    database = EventStore(str(path), readonly=True)
    with closing(database.conn):
        current = database.get_event(event_id)
        return (
            bool(current and current.get("_version_id") == live_events[event_id].get("_version_id"))
            and _opportunity_event_bound(database, event, current)
            and backend_observation_use(
                store.data_root, current, event["_backend_observation_id"], as_of=now, expected_market_witness=market
            )
        )


def _notification_id(scope, witness):
    return sha256(f"{scope}:{CATEGORY}:{digest(witness)}".encode()).hexdigest()


def _no_submission(store, episode, shared_id):
    """A dead receipt can be replaced only when no dispatch could have started."""
    path = _existing_outbox(store)
    if path is None:
        return shared_id is None
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        scope = db.execute("SELECT value FROM notification_meta WHERE key='scope'").fetchone()
        if not scope or not scope[0]:
            raise EvidenceIntegrityError("notification outbox scope is missing")
        private_id = _notification_id(scope[0], episode)
        identifiers = {private_id}
        if shared_id is not None:
            identifiers.add(shared_id)
        rows = db.execute(
            """SELECT f.status,f.task_id,f.submitted
            FROM notifications n LEFT JOIN followups f ON f.notification_id=n.id
            WHERE n.id IN (?,?)""",
            (private_id, shared_id),
        ).fetchall()
    for status, task, submitted in rows:
        if (
            status not in ("pending", "verification_required", "expired", "revoked", "cancelled")
            or task
            or json.loads(submitted) != {}
        ):
            return False
    journal = store.root / ".agent_queue/committees.jsonl"
    try:
        stream = journal.open(encoding="utf-8")
    except FileNotFoundError:
        return True
    with stream:
        return not any(
            json.loads(line).get("source_notification_id") in identifiers for line in stream if line.strip()
        )


def observe_bank_cost(store, symbol, quote, *, now, same_quote_review):
    """Keep one submitted review per episode and retry an obsolete, unsubmitted receipt."""
    from openinvest.services.notification_outbox import NotificationOutbox
    from openinvest.services.review_plans import _BANK_GOLD_SYMBOL, _native_bank_observations

    if symbol != _BANK_GOLD_SYMBOL:
        return None
    _native_bank_observations(store, symbol, quote, now=now, evidence_mode="live")
    relation = _book_basis(store, symbol, quote)
    deadline = native_bank_posting_deadline(quote["observed_at"])
    if relation is None or now >= deadline:
        return None
    basis, below = relation

    observed, received = (utc_time(quote[key]) for key in ("observed_at", "received_at"))

    def transition(old):
        old = old or {}
        previous_received = utc_time(old.get("last_received"))
        old_episode = old.get("episode")
        previous_observed = utc_time(old.get("last_observed"))
        if previous_observed is None and old_episode is not None:
            previous_observed = utc_time(old_episode["quote"]["observed_at"])
        if (
            (previous_observed is not None and observed < previous_observed)
            or (previous_received is not None and received < previous_received)
            or (observed == previous_observed and received != previous_received)
        ):
            return old, None
        clocks = {"last_observed": observed.isoformat(), "last_received": received.isoformat()}
        if old.get("basis") == basis and old.get("below") is below:
            if not below:
                return {**old, **clocks}, None
            if old_episode is not None:
                old_quote = old_episode["quote"]
                approved = Eligibility(store.data_root).allows(
                    "native_bank_quote:" + digest(old_quote), old_quote, "advice"
                )
                dead = not approved or now >= native_bank_posting_deadline(old_quote["observed_at"])
                if not dead or not _no_submission(store, old_episode, old.get("shared_review_id")):
                    return {**old, **clocks}, old_episode
        if observed == previous_observed and old.get("basis") == basis:
            return old, None
        episode = {"symbol": symbol, "quote": quote, "book_basis_sha256": basis} if below else None
        return {"basis": basis, "below": below, **clocks, "episode": episode}, episode

    episode = store.state_update(STATE, transition)
    if episode is None or not review_current(store, episode, now=now):
        return None
    box = NotificationOutbox(store)
    shared_id = same_quote_review(box, symbol, episode["quote"], now)
    if shared_id:

        def register_shared(old):
            if old and old.get("episode") == episode:
                return {**old, "shared_review_id": shared_id}, None
            return old, None

        store.state_update(STATE, register_shared)
        return None
    expiry = native_bank_posting_deadline(episode["quote"]["observed_at"])
    key = f"{CATEGORY}:{digest(episode)}"
    ident = _notification_id(box.scope, episode)
    with box.connection() as db:
        if db.execute("SELECT 1 FROM notifications WHERE id=?", (ident,)).fetchone():
            return None
    return box.enqueue(
        key,
        {
            "bank_cost_review": episode,
            "followup": {
                "symbols": [symbol],
                "event_ids": [],
                "reason": REASON,
                "valid_until": expiry.timestamp(),
                "severity_by_symbol": {symbol: 1},
            },
        },
        category=CATEGORY,
        policy="internal",
        now=now,
        lifetime_seconds=(expiry - now).total_seconds(),
    )
