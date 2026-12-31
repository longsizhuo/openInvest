"""Durable channel receipts. Detection and channel acceptance are separate events."""

from __future__ import annotations

import re

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import logging
import os
import sqlite3
import time
import uuid

from openinvest.core.memory_store import MemoryStore

log = logging.getLogger(__name__)


_RAW_CATEGORIES = ("event", "market_risk", "market_opportunity", "plan_review")


def decision_only(category, payload):
    """Raw messages are optional. A user-defined alert is a separate, explicit request."""
    if os.getenv("INVEST_DECISION_NOTICES_ONLY") != "1" or category not in _RAW_CATEGORIES:
        return False
    events = payload.get("events") or []
    return category == "plan_review" or not events or not all(
        event.get("event_type") == "price_alert" and "user_price_alert" in event.get("entities", ())
        and (event.get("_market_witness") or {}).get("kind") in ("native_quote_alert", "native_bank_alert")
        for event in events
    )


def _suppress_old_raw_deliveries(db, now, only_id):
    """Apply the new policy to old queue entries before the delivery LIMIT."""
    if os.getenv("INVEST_DECISION_NOTICES_ONLY") != "1":
        return
    marks = ",".join("?" for _ in _RAW_CATEGORIES)
    rows = db.execute(
        f"""SELECT n.id,n.category,n.payload FROM notifications n
            WHERE n.category IN ({marks}) AND n.policy != 'analysis_only' AND n.expires>?
              AND (? IS NULL OR n.id=?) AND EXISTS (
                SELECT 1 FROM deliveries d WHERE d.notification_id=n.id
                AND d.status NOT IN ('accepted','unknown','sending','suppressed','expired')
                AND COALESCE(d.lease_until,0)<=?)""",
        (*_RAW_CATEGORIES, now, only_id, only_id, now),
    ).fetchall()
    ids = [(row["id"], now) for row in rows if decision_only(row["category"], json.loads(row["payload"]))]
    db.executemany(
        """UPDATE deliveries SET status='suppressed',last_error='raw_notice_disabled_by_owner',
           lease_until=NULL,lease_token=NULL WHERE notification_id=? AND COALESCE(lease_until,0)<=?
           AND status NOT IN ('accepted','unknown','sending','suppressed','expired')""", ids,
    )


class NotificationOutbox:
    def __init__(self, store: MemoryStore | None = None):
        self.store = store or MemoryStore()
        self.path = self.store.data_root / "db/notification_outbox.sqlite"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS notification_meta (key TEXT PRIMARY KEY,value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS notifications (
                    id TEXT PRIMARY KEY, category TEXT NOT NULL, policy TEXT NOT NULL,
                    payload TEXT NOT NULL, created REAL NOT NULL, expires REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS deliveries (
                    notification_id TEXT NOT NULL, channel TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
                    accepted_at REAL, lease_token TEXT, lease_until REAL, retry_at REAL NOT NULL DEFAULT 0,
                    last_error TEXT, target TEXT, payload_sha256 TEXT, payload_json TEXT,
                    PRIMARY KEY(notification_id, channel));
                CREATE TABLE IF NOT EXISTS followups (
                    notification_id TEXT PRIMARY KEY, status TEXT NOT NULL DEFAULT 'pending',
                    task_id TEXT, error TEXT, changed REAL, submitted TEXT NOT NULL DEFAULT '{}',
                    reserved TEXT NOT NULL DEFAULT '[]',closed TEXT NOT NULL DEFAULT '{}',attempts INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS signal_candidates (
                    cause_id TEXT NOT NULL, cause_version TEXT NOT NULL, symbol TEXT NOT NULL,
                    eligibility TEXT NOT NULL, stance TEXT, severity TEXT, source_at TEXT,
                    observed_at REAL NOT NULL, valid_until REAL NOT NULL,
                    PRIMARY KEY(cause_id,cause_version,symbol,eligibility));
                CREATE TABLE IF NOT EXISTS analysis_causes (
                    symbol TEXT NOT NULL, cause_id TEXT NOT NULL, cause_version TEXT NOT NULL,
                    source_event_id TEXT NOT NULL, source_event_version TEXT NOT NULL,
                    notification_id TEXT NOT NULL, status TEXT NOT NULL,
                    task_id TEXT, changed REAL NOT NULL,
                    PRIMARY KEY(symbol,cause_id,cause_version));
            """)
            columns = {r[1] for r in db.execute("PRAGMA table_info(followups)").fetchall()}
            if "submitted" not in columns:
                db.execute("ALTER TABLE followups ADD COLUMN submitted TEXT NOT NULL DEFAULT '{}'")
            if "reserved" not in columns:
                db.execute("ALTER TABLE followups ADD COLUMN reserved TEXT NOT NULL DEFAULT '[]'")
            if "closed" not in columns:
                db.execute("ALTER TABLE followups ADD COLUMN closed TEXT NOT NULL DEFAULT '{}'")
            if "attempts" not in columns:
                db.execute("ALTER TABLE followups ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0")
            if "submitted_causes" not in columns:
                db.execute("ALTER TABLE followups ADD COLUMN submitted_causes TEXT NOT NULL DEFAULT '{}'")
            if "next_eligible_at" not in columns:
                db.execute("ALTER TABLE followups ADD COLUMN next_eligible_at REAL")
            if "defer_reason" not in columns:
                db.execute("ALTER TABLE followups ADD COLUMN defer_reason TEXT")
            if "defer_inputs_sha256" not in columns:
                db.execute("ALTER TABLE followups ADD COLUMN defer_inputs_sha256 TEXT")
            if "shared_causes" not in columns:
                db.execute("ALTER TABLE followups ADD COLUMN shared_causes TEXT NOT NULL DEFAULT '{}'")
            if "preparation_token" not in columns:
                db.execute("ALTER TABLE followups ADD COLUMN preparation_token TEXT")
            db.execute("INSERT OR IGNORE INTO notification_meta VALUES('scope',?)", (uuid.uuid4().hex,))
            self.scope = db.execute("SELECT value FROM notification_meta WHERE key='scope'").fetchone()[0]
        self.path.chmod(0o600)

    @contextmanager
    def connection(self):
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def enqueue(
        self, key: str, payload: dict, *, category: str, policy: str, now=None, lifetime_seconds=86400
    ) -> str:
        now = now or datetime.now(timezone.utc)
        ident = hashlib.sha256((self.scope + ":" + key).encode()).hexdigest()
        from openinvest.paths import INVEST_ROOT

        payload = {
            **payload,
            "notification_id": ident,
            "instance_environment_bound": self.store.data_root.resolve() == INVEST_ROOT.resolve(),
        }
        if decision_only(category, payload):
            policy = "analysis_only"
        with self.connection() as db:
            db.execute(
                "INSERT OR IGNORE INTO notifications VALUES(?,?,?,?,?,?)",
                (
                    ident,
                    category,
                    policy,
                    json.dumps(payload, ensure_ascii=False, allow_nan=False),
                    now.timestamp(),
                    now.timestamp() + lifetime_seconds,
                ),
            )
            for channel in ("discord", "email"):
                db.execute(
                    "INSERT OR IGNORE INTO deliveries(notification_id,channel,status) VALUES(?,?,?)",
                    (ident, channel, "pending" if policy_enabled(policy) else "disabled"),
                )
            if payload.get("followup"):
                db.execute(
                    "INSERT OR IGNORE INTO followups(notification_id,changed) VALUES(?,?)",
                    (ident, now.timestamp()),
                )
        return ident

    def receipt(self, ident: str) -> dict:
        with self.connection() as db:
            rows = db.execute(
                "SELECT channel,status,attempts,accepted_at,last_error,target FROM deliveries WHERE notification_id=?",
                (ident,),
            ).fetchall()
        channels = {r["channel"]: dict(r) for r in rows}
        return {
            "notification_id": ident,
            "accepted": any(r["status"] == "accepted" for r in rows),
            "channels": channels,
            "recipient_read_receipt": "unknown",
        }

    def last_accepted(self, domain: str, *, bar=None):
        with self.connection() as db:
            row = db.execute(
                """SELECT MAX(d.accepted_at) FROM deliveries d JOIN notifications n ON n.id=d.notification_id
                WHERE d.status='accepted' AND json_extract(n.payload,'$.cooldown.domain')=?
                  AND (? IS NULL OR json_extract(n.payload,'$.cooldown.bar')=?)""",
                (domain, bar, bar),
            ).fetchone()
        return row[0] if row else None

    def status_counts(self):
        with self.connection() as db:
            return dict(db.execute("SELECT status,COUNT(*) FROM deliveries GROUP BY status").fetchall())

    def recover_discord_receipts(self, *, now, limit=20, max_seconds=20):
        from openinvest.services.discord_notify import lookup_discord_alert_receipt
        from openinvest.paths import INVEST_ROOT

        if self.store.data_root.resolve() != INVEST_ROOT.resolve():
            return 0
        recovered = 0
        started = time.monotonic()
        with self.connection() as db:
            rows = db.execute(
                "SELECT notification_id,payload_json FROM deliveries WHERE channel='discord' AND status='unknown' AND payload_json IS NOT NULL AND retry_at<=? ORDER BY retry_at,notification_id LIMIT ?",
                (now.timestamp(), limit),
            ).fetchall()
        for row in rows:
            if time.monotonic() - started >= max_seconds:
                break
            with self.connection() as db:
                if not db.execute(
                    "UPDATE deliveries SET retry_at=? WHERE notification_id=? AND channel='discord' AND status='unknown' AND retry_at<=?",
                    (now.timestamp() + 300, row["notification_id"], now.timestamp()),
                ).rowcount:
                    continue
            payload = json.loads(row["payload_json"])
            receipt = lookup_discord_alert_receipt(row["notification_id"], payload["discord"])
            if not receipt["accepted"]:
                continue
            timestamp = receipt.get("accepted_at")
            try:
                accepted_at = datetime.fromisoformat(timestamp) if isinstance(timestamp, str) else None
            except ValueError:
                accepted_at = None
            if (
                accepted_at is None
                or accepted_at.utcoffset() is None
                or accepted_at.timestamp() > now.timestamp() + 300
            ):
                error = "discord_receipt_invalid_timestamp"
                log.warning(error, extra={"notification_id": row["notification_id"], "channel": "discord"})
                with self.connection() as db:
                    db.execute(
                        "UPDATE deliveries SET last_error=? WHERE notification_id=? AND channel='discord' AND status='unknown'",
                        (error, row["notification_id"]),
                    )
                continue
            accepted = accepted_at.timestamp()
            with self.connection() as db:
                recovered += db.execute(
                    """UPDATE deliveries SET status='accepted',accepted_at=?,target=?,last_error=NULL,
                    lease_token=NULL,lease_until=NULL WHERE notification_id=? AND channel='discord' AND status='unknown'""",
                    (accepted, receipt["target"], row["notification_id"]),
                ).rowcount
        return recovered

    def flush(
        self, *, now=None, limit=20, only_id: str | None = None, sender=None, max_seconds=45
    ) -> list[dict]:
        now = now or datetime.now(timezone.utc)
        started = time.monotonic()
        clock = now.timestamp()
        if (self.store.data_root / "integrity/restore_pending.json").exists():
            return []
        enabled_policies = [
            p for p in ("events", "risk", "opportunity", "decision", "operations") if policy_enabled(p)
        ]
        with self.connection() as db:
            db.execute(
                """UPDATE deliveries SET status='unknown',last_error='interrupted_delivery_acceptance_unknown'
                WHERE status='sending' AND lease_until<=?""",
                (clock,),
            )
            db.execute(
                """UPDATE deliveries SET status='pending',last_error='interrupted_before_send',
                lease_token=NULL,lease_until=NULL WHERE status='preparing' AND lease_until<=?""",
                (clock,),
            )
        if sender is None:
            self.recover_discord_receipts(now=now)
        with self.connection() as db:
            _suppress_old_raw_deliveries(db, clock, only_id)
            db.execute(
                """UPDATE deliveries SET status='expired',last_error='delivery_expired'
                WHERE status NOT IN ('accepted','expired','suppressed','unknown','sending')
                  AND NOT (status='disabled' AND attempts=0)
                  AND COALESCE(lease_until,0)<=?
                  AND notification_id IN (SELECT id FROM notifications WHERE expires<=?)""",
                (clock, clock),
            )
            placeholders = ",".join("?" for _ in enabled_policies)
            rows = (
                db.execute(
                    f"""SELECT n.* FROM notifications n WHERE n.policy IN ({placeholders})
                AND (? IS NULL OR n.id=?) AND n.expires>?
                AND EXISTS(SELECT 1 FROM deliveries d WHERE d.notification_id=n.id
                    AND d.status NOT IN ('accepted','expired','unknown','suppressed') AND d.retry_at<=? AND COALESCE(d.lease_until,0)<=?)
                ORDER BY n.created LIMIT ?""",
                    (*enabled_policies, only_id, only_id, clock, clock, clock, limit),
                ).fetchall()
                if enabled_policies
                else []
            )
        results = []
        delivery_started = time.monotonic()
        for item in rows:
            if len(results) >= limit or time.monotonic() - delivery_started >= max_seconds:
                break
            ident = item["id"]
            payload = json.loads(item["payload"])
            cooldown = payload.get("cooldown") or {}
            receipt = self.receipt(ident)
            if all(r["status"] in ("accepted", "expired") for r in receipt["channels"].values()):
                continue
            for channel in ("discord", "email"):
                if time.monotonic() - delivery_started >= max_seconds:
                    break
                clock = now.timestamp() + time.monotonic() - started
                enabled = policy_enabled(item["policy"]) and not decision_only(item["category"], payload)
                token = uuid.uuid4().hex
                with self.connection() as db:
                    db.execute("BEGIN IMMEDIATE")
                    # The other channel may have made this notification eligible.
                    # Never touch a terminal receipt or a lease owned by another worker.
                    candidate = db.execute(
                        """SELECT 1 FROM deliveries WHERE notification_id=? AND channel=?
                           AND status NOT IN ('accepted','unknown','sending','suppressed','expired')
                           AND COALESCE(lease_until,0)<=?""",
                        (ident, channel, clock),
                    ).fetchone()
                    if not candidate:
                        continue
                    if item["expires"] <= clock:
                        db.execute(
                            """UPDATE deliveries SET status='expired',last_error='delivery_expired'
                             WHERE notification_id=? AND channel=?
                               AND status NOT IN ('accepted','expired','suppressed','unknown','sending')
                               AND NOT (status='disabled' AND attempts=0)
                               AND COALESCE(lease_until,0)<=?""",
                            (ident, channel, clock),
                        )
                        continue
                    if not enabled:
                        db.execute(
                            "UPDATE deliveries SET status='disabled',last_error='notification_policy_disabled' WHERE notification_id=? AND channel=? AND status!='accepted' AND COALESCE(lease_until,0)<=?",
                            (ident, channel, clock),
                        )
                        continue
                    if payload.get("account_snapshot_downgraded") and payload.get("supersedes_notification"):
                        parent = db.execute(
                            "SELECT status,lease_until FROM deliveries WHERE notification_id=? AND channel=?",
                            (payload["supersedes_notification"], channel),
                        ).fetchone()
                        if (
                            parent is None
                            or parent["status"] in ("accepted", "unknown")
                            or (parent["status"] == "sending" and (parent["lease_until"] or 0) <= clock)
                        ):
                            db.execute(
                                "UPDATE deliveries SET status='suppressed',last_error='original_channel_already_sent_or_uncertain' WHERE notification_id=? AND channel=? AND status!='accepted'",
                                (ident, channel),
                            )
                            continue
                        if parent["status"] in ("sending", "preparing"):
                            continue  # Wait for its receipt; never race an in-flight original.
                    if cooldown.get("domain"):
                        other = db.execute(
                            """SELECT d.status,d.accepted_at,d.lease_until FROM deliveries d
                            JOIN notifications n ON n.id=d.notification_id WHERE n.id!=? AND d.channel=?
                            AND json_extract(n.payload,'$.cooldown.domain')=?
                            AND (? IS NULL OR json_extract(n.payload,'$.cooldown.bar')=?)
                            AND n.expires>?""",
                            (
                                ident,
                                channel,
                                cooldown["domain"],
                                cooldown.get("bar"),
                                cooldown.get("bar"),
                                clock,
                            ),
                        ).fetchall()
                        delivered = any(
                            r["status"] == "accepted"
                            and (cooldown.get("bar") or clock - r["accepted_at"] < cooldown.get("seconds", 0))
                            for r in other
                        )
                        if delivered:
                            db.execute(
                                "UPDATE deliveries SET status='suppressed',last_error='same_condition_already_accepted' WHERE notification_id=? AND channel=? AND status!='accepted'",
                                (ident, channel),
                            )
                            continue
                        if any(
                            r["status"] == "unknown"
                            or (r["status"] in ("sending", "preparing") and (r["lease_until"] or 0) > clock)
                            for r in other
                        ):
                            continue
                    claimed = db.execute(
                        """UPDATE deliveries SET status='preparing', lease_token=?,lease_until=?,attempts=attempts+1
                        WHERE notification_id=? AND channel=? AND status NOT IN ('accepted','expired','unknown','suppressed')
                          AND COALESCE(lease_until,0)<=? AND retry_at<=?""",
                        (token, clock + 300, ident, channel, clock, clock),
                    ).rowcount
                if not claimed:
                    continue
                disposition = _signal_delivery_block(
                    self.store,
                    self.scope,
                    item["category"],
                    payload,
                    datetime.fromtimestamp(clock, timezone.utc),
                )
                if disposition:
                    state, reason = disposition
                    retry_at = clock + 30 if state == "pending" else 0
                    with self.connection() as db:
                        db.execute(
                            """UPDATE deliveries SET status=?,last_error=?,retry_at=?,lease_token=NULL,lease_until=NULL
                            WHERE notification_id=? AND channel=? AND lease_token=?""",
                            (state, reason, retry_at, ident, channel, token),
                        )
                    continue
                if "plan_review_failure" in payload:
                    from openinvest.services.notification_signals import current_plan_failure_notice

                    binding = payload["plan_review_failure"]
                    canonical = current_plan_failure_notice(
                        self.store,
                        binding.get("source_notification_id") if isinstance(binding, dict) else None,
                        now=datetime.fromtimestamp(clock, timezone.utc),
                    )
                    if not canonical or payload != {
                        **canonical,
                        "notification_id": ident,
                        "instance_environment_bound": True,
                    }:
                        with self.connection() as db:
                            db.execute(
                                "UPDATE deliveries SET status='suppressed',last_error='plan_failure_no_longer_current',"
                                "lease_token=NULL,lease_until=NULL WHERE notification_id=? AND channel=? AND lease_token=?",
                                (ident, channel, token),
                            )
                        continue
                    delivery_payload = payload
                else:
                    delivery_payload = validated_delivery_payload(
                        self.store, payload, now=datetime.fromtimestamp(clock, timezone.utc)
                    )
                if delivery_payload != payload:
                    from openinvest.services.bank_cost_opportunity import CATEGORY as BANK_COST_REVIEW

                    trigger = payload.get("direction_trigger")
                    if (
                        payload.get("direction_only")
                        and isinstance(trigger, dict)
                        and trigger.get("category") == BANK_COST_REVIEW
                    ):
                        # A private cost review should stay silent once its premise is invalid.
                        with self.connection() as db:
                            db.execute(
                                "UPDATE deliveries SET status='suppressed',last_error='bank_cost_review_no_longer_current',"
                                "lease_token=NULL,lease_until=NULL WHERE notification_id=? AND channel=? AND lease_token=?",
                                (ident, channel, token),
                            )
                        continue
                    account_only = bool(
                        delivery_payload.get("account_snapshot_downgraded")
                    ) and not delivery_payload.get("decision_quality")
                    quality_refresh = (
                        payload.get("decision_quality") is True
                        and delivery_payload.get("decision_quality") is True
                    )
                    excluded = {"notification_id", "followup", "decision_id", "context_id", "decision_refs"}
                    if quality_refresh:
                        excluded.difference_update({"decision_id", "context_id"})
                    if not account_only:
                        excluded.update({"cooldown", "events"})
                    child = {key: value for key, value in delivery_payload.items() if key not in excluded}
                    child.update(supersedes_notification=ident)
                    if not account_only:
                        child = decision_quality_payload(child, store=self.store if quality_refresh else None)
                    semantic = {key: value for key, value in child.items() if key != "html"}
                    child_key = (
                        "supersede:"
                        + ident
                        + ":"
                        + hashlib.sha256(
                            json.dumps(semantic, sort_keys=True, ensure_ascii=False).encode()
                        ).hexdigest()
                    )
                    replacement = self.enqueue(
                        child_key,
                        child,
                        category=item["category"] if account_only else "decision_quality",
                        policy=item["policy"] if account_only else "decision",
                        now=now,
                        lifetime_seconds=max(0, item["expires"] - now.timestamp()),
                    )
                    with self.connection() as db:
                        db.execute(
                            """UPDATE deliveries SET status='suppressed',last_error=?,lease_token=NULL,lease_until=NULL
                            WHERE notification_id=? AND status NOT IN ('accepted','unknown') AND (lease_token=? OR COALESCE(lease_until,0)<=?)""",
                            ("superseded_by:" + replacement, ident, token, clock),
                        )
                    break
                serialized = json.dumps(delivery_payload, ensure_ascii=False, sort_keys=True)
                clock = now.timestamp() + time.monotonic() - started
                payload_hash = hashlib.sha256(serialized.encode()).hexdigest()
                with self.connection() as db:
                    if decision_only(item["category"], payload):
                        db.execute(
                            """UPDATE deliveries SET status='suppressed',last_error='raw_notice_disabled_by_owner',
                               lease_token=NULL,lease_until=NULL WHERE notification_id=? AND channel=?
                               AND status='preparing' AND lease_token=?""", (ident, channel, token)
                        )
                        continue
                    if clock >= item["expires"]:
                        db.execute(
                            "UPDATE deliveries SET status='expired',last_error='delivery_expired',"
                            "lease_token=NULL,lease_until=NULL WHERE notification_id=? AND channel=? AND lease_token=?",
                            (ident, channel, token),
                        )
                        continue
                    sending = db.execute(
                        """UPDATE deliveries SET status='sending',lease_until=?,payload_sha256=?,payload_json=?
                        WHERE notification_id=? AND channel=? AND lease_token=? AND lease_until>?
                            AND status='preparing'""",
                        (
                            clock + 300,
                            payload_hash,
                            serialized,
                            ident,
                            channel,
                            token,
                            clock,
                        ),
                    ).rowcount
                if not sending:
                    continue
                status, target, error, deferred_until = _send_attempt(
                    sender or send_channel,
                    channel,
                    {**delivery_payload, "_notification_category": item["category"]},
                )
                with self.connection() as db:
                    finished = now.timestamp() + time.monotonic() - started
                    db.execute(
                        """UPDATE deliveries SET status=?,accepted_at=?,target=?,lease_token=NULL,lease_until=NULL,
                        retry_at=?,last_error=? WHERE notification_id=? AND channel=? AND lease_token=?""",
                        (
                            status,
                            finished if status == "accepted" else None,
                            target,
                            max(finished + 300, deferred_until) if status == "deferred" else finished + 300,
                            error,
                            ident,
                            channel,
                            token,
                        ),
                    )
            results.append(self.receipt(ident))
        return results


def _signal_delivery_block(store, scope, category, payload, now):
    """Return the durable channel disposition when the exact signal no longer qualifies."""
    from openinvest.services.notification_signals import verified_signal_action, verified_signal_hold

    if payload.get("plan_causes"):
        from openinvest.services.review_plans import plan_notice_current

        if not plan_notice_current(store, payload, scope=scope, now=now):
            return "suppressed", "plan_no_longer_current"
    if payload.get("direction_only"):
        from openinvest.services.holder_direction_release import approved_release

        release = approved_release(
            store.data_root,
            payload.get("symbol"),
            payload.get("decision_direction"),
            payload.get("holder_release_model"),
        )
        if not release or release != payload.get("holder_release"):
            return "suppressed", "holder_notices_in_shadow"
    binding = payload.get("reviewed_signal_trigger")
    if payload.get("reviewed_signal_hold"):
        if (
            not isinstance(binding, dict)
            or not binding
            or not verified_signal_hold(
                store, payload.get("decision_id"), payload.get("symbol"), now=now, expected_trigger=binding
            )
        ):
            return "suppressed", "signal_review_no_longer_current"
    marked = payload.get("reviewed_signal_action")
    if marked or (
        category == "committee_result"
        and not payload.get("direction_only")
        and payload.get("decision_direction") in ("BUY", "ACCUMULATE", "TRIM", "SELL")
    ):
        required, verified = verified_signal_action(
            store,
            payload.get("decision_id"),
            payload.get("symbol"),
            now=now,
            expected_trigger=binding,
            expected_direction=payload.get("decision_direction"),
        )
        if marked and (not binding or not verified):
            return "suppressed", "signal_review_no_longer_current"
        if required and not verified:
            return "pending", "signal_review_receipt_pending"
    return None


def _send_attempt(sender, channel, payload):
    """Only known transport failures become delivery receipts. Programming errors reach the worker."""
    from openinvest.services.email_budget import EmailDeferred
    from openinvest.services.notifier import EmailDeliveryError

    retry_at = 0
    target = None
    try:
        result = sender(channel, payload)
    except EmailDeferred as exc:
        status, reason, retry_at = "deferred", type(exc).__name__, exc.retry_at
    except EmailDeliveryError as exc:
        status = "unknown" if getattr(exc, "delivery_uncertain", False) else "failed"
        reason = type(exc).__name__
    except (TimeoutError, ConnectionError) as exc:
        status, reason = "unknown", type(exc).__name__
    else:
        if isinstance(result, dict):
            status = result["status"]
            if status not in {"accepted", "failed", "unknown", "unavailable"} or (
                result["accepted"] is True
            ) != (status == "accepted"):
                raise ValueError("Invalid notification channel receipt")
            target = result.get("target") if status == "accepted" else None
        elif isinstance(result, (bool, str)) or result is None:
            status = "accepted" if result else "unavailable"
            target = result if isinstance(result, str) and result else None
        else:
            raise TypeError("Invalid notification channel response")
        reason = None if status == "accepted" else "channel_not_accepted_or_not_configured"
    if reason:
        log.warning(
            "notification_delivery_unsuccessful",
            extra={
                "notification_id": payload["notification_id"],
                "channel": channel,
                "delivery_status": status,
                "reason": reason,
            },
        )
    return status, target, reason, retry_at


def _opportunity_event_bound(database, queued, current):
    """Check the queued claim against the current qualified event and its public sources."""
    from openinvest.services.source_reporting import event_payload, source_fingerprint

    if not current or queued.get("event_id") != current.get("event_id"):
        return False
    ident = queued["event_id"]
    version = queued.get("_version_id")
    observation = queued.get("_backend_observation_id")
    if observation:
        support = database._reporting_support(ident) or {}
        if support.get("kind") != "backend_observation" or support.get("observation_id") != observation:
            return False
    elif type(version) is not int or version <= 0:
        return False
    if version is not None and current.get("_version_id") != version:
        return False

    expected = event_payload(current)
    prior = queued.get("revision_previous") or {}
    routed_symbols = event_payload(queued)["affected_symbols"]
    uses_prior = routed_symbols != expected["affected_symbols"] or prior.get("stance") == "risk"
    if uses_prior:
        # Revisions can route to both old and new symbols. Only the immediate
        # predecessor can add symbols or establish a correction of a high risk.
        if type(version) is not int:
            return False
        row = database.conn.execute(
            "SELECT id,payload_json FROM event_versions WHERE event_id=? AND id<? ORDER BY id DESC LIMIT 1",
            (ident, version),
        ).fetchone()
        prior_id = prior.get("_version_id")
        # Older revisions stored zero for the pre-update view. In that case
        # bind its exact facts to the independently selected, qualified predecessor.
        if not row or type(prior_id) is not int or not 0 <= prior_id <= row[0]:
            return False
        previous = json.loads(row[1])
        if prior_id and prior_id != row[0]:
            # Adding sources can append several versions with the same facts.
            # Resolve the caller's named predecessor too, never an arbitrary older ID.
            named = database.conn.execute(
                "SELECT payload_json FROM event_versions WHERE event_id=? AND id=?", (ident, prior_id)
            ).fetchone()
            if not named or event_payload(json.loads(named[0])) != event_payload(previous):
                return False
        if event_payload(previous) != event_payload(prior) or not database._reporting_allowed(
            previous, sources=previous.get("sources", []), support=previous.get("reporting_support")
        ):
            return False
        expected["affected_symbols"] = sorted(
            set(expected["affected_symbols"]) | set(previous["affected_symbols"])
        )
    if event_payload(queued) != expected:
        return False

    if not observation:
        # These material identities affect deduplication and must refer to the same content.
        for field in ("_analysis_cause_id", "_analysis_version_id"):
            if field in queued and queued[field] != current.get(field):
                return False
    captured = database.get_sources(ident)
    if not observation and not captured:
        return False
    return sorted(source_fingerprint(s) for s in queued.get("sources", [])) == sorted(
        source_fingerprint(s) for s in captured
    )


def _sealed_quality_message(store, payload):
    """Derive a public reason from a local decision seal, without copying model prose."""
    ident = payload.get("decision_id")
    if store is None or not isinstance(ident, str) or not re.fullmatch(r"[a-f0-9]{32}", ident):
        return None
    from openinvest.services.notification_signals import read_optional_notification_seal

    record = read_optional_notification_seal(
        store.root / ".evidence/decisions" / (ident + ".json"), id_field="decision_id"
    )
    if record is None:
        return None
    decision = record["payload"]
    if decision.get("origin") != "prospective" or (
        payload.get("context_id") and payload["context_id"] != decision.get("context_id")
    ):
        return None
    reason = _quality_reason(decision)
    symbol = decision.get("symbol")
    if reason and isinstance(symbol, str) and re.fullmatch(r"[A-Z0-9^][A-Z0-9.=:^-]{0,23}", symbol):
        return f"{symbol} {reason}"
    return reason


def _quality_reason(decision):
    verdict = decision["validated_proposal"]
    if verdict.get("decision_status") == "DATA_UNTRUSTED":
        if (
            decision.get("symbol") == "BOT-CNY-GOLD"
            and verdict.get("hold_reason") == "bound_bank_review_expired"
            and (decision.get("input_health") or {}).get("context_error")
            == "bound bank review window ended; prepare again with current evidence"
        ):
            return "本次台银自动复核超过原请求的有效窗口。"
        if "macro_input_unavailable" in ((decision.get("input_health") or {}).get("input_errors") or []):
            return "本轮缺少有效的宏观行情数据。"
        if verdict.get("hold_reason") == "provider_unavailable":
            return "模型服务暂时不可用，本轮未能完成分析。"
        return "行情、账户或来源证据未通过核验。"
    if verdict.get("decision_status") != "REVIEW_REQUIRED":
        return None
    review = verdict.get("reasoning_review") or {}
    validation = verdict.get("scenario_validation") or {}
    errors = {item.get("code") for item in validation.get("errors") or [] if isinstance(item, dict)
              and isinstance(item.get("code"), str)}
    if "scenario_unit_mismatch" in errors or "scenario_currency_mismatch" in errors:
        return "情景报价与持仓的计价单位或币种不一致。"
    citations = validation.get("market_citation_validation") or {}
    if citations.get("errors") or "market_citation_quote_not_in_source" in errors:
        return "行情引文与证据的绑定未通过核验。"
    if (
        review.get("contract_error")
        or verdict.get("qualification_reason") == "model_output_incomplete_or_invalid"
    ):
        return "该轮建议未通过结构检查。"
    status = review.get("status")
    issues = review.get("issues") or []
    if status in ("failed", "needs_review") and issues:
        if (review.get("checks") or {}).get("time_and_units") == "failed":
            return "独立复核发现时间或计量单位错误。"
        if any(issue.get("code") == "arithmetic_or_unit_error" for issue in issues):
            return "独立复核发现计算或计量单位问题。"
        return "独立复核发现论证问题。"
    if status == "unavailable":
        return "独立复核尚无有效回执。"
    if status == "invalid_response":
        if review.get("error") in ("review_note_scope", "review_note_basis"):
            return "独立复核的附注未通过格式或原文核验。"
        return "独立复核回执未通过格式或来源绑定核验。"
    if verdict.get("qualification_reason") == "account_execution_only":
        return "执行所需的账户资料尚未核实。"
    return None


def decision_quality_payload(payload, *, store=None):
    """Render a safe quality notice, including verified categories when available."""
    from openinvest.services.notifier import render_markdown_email

    reason = _sealed_quality_message(store, payload)
    message = reason + "当前没有可执行建议。" if reason else "委员会证据或执行资料待核，当前没有可执行建议。"
    result = {
        "subject": "openInvest 委员会质量提醒",
        "plain": message,
        "discord": message,
        "html": render_markdown_email(message, footer_label="Investment Committee", include_render_time=False),
        "decision_quality": True,
    }
    # Retain only routing identifiers, never persisted unverified message data.
    for name, length in (
        ("decision_id", 32),
        ("context_id", 32),
        ("notification_id", 64),
        ("supersedes_notification", 64),
    ):
        value = payload.get(name)
        if isinstance(value, str) and re.fullmatch("[a-f0-9]{" + str(length) + "}", value):
            result[name] = value
    if isinstance(payload.get("instance_environment_bound"), bool):
        result["instance_environment_bound"] = payload["instance_environment_bound"]
    return result


def validated_delivery_payload(store, payload, *, now=None):
    if payload.get("direction_only"):
        from openinvest.services.notification_signals import current_holder_notice

        binding = payload.get("direction_trigger")
        if isinstance(binding, dict) and binding:
            canonical = current_holder_notice(
                store, payload.get("decision_id"), payload.get("symbol"), now=now, expected_trigger=binding
            )
            if (
                canonical
                and all(payload.get(k) == v for k, v in canonical.items())
                and not (payload.keys() - canonical.keys() - {"notification_id", "instance_environment_bound"})
            ):
                return payload
        from openinvest.services.notifier import render_markdown_email

        message = "此前的持仓方向已失效或未通过当前核验。"
        return {
            "subject": "openInvest 持仓方向状态更新",
            "plain": message,
            "discord": message,
            "html": render_markdown_email(message, footer_label="Investment Committee"),
            "decision_quality": True,
        }
    if payload.get("decision_quality"):
        return decision_quality_payload(payload, store=store)
    if payload.get("decision_refs"):
        from openinvest.core.decision_evidence import current_decision

        if not all(
            (
                current_decision(
                    store.root,
                    {"decision_id": ref.get("decision_id")},
                    ref.get("symbol", ""),
                    purpose="display",
                )
                if ref.get("direction_only")
                else current_decision(
                    store.root, {"decision_id": ref.get("decision_id")}, ref.get("symbol", "")
                )
            )
            for ref in payload["decision_refs"]
        ):
            from openinvest.services.notifier import render_markdown_email

            message = "待发送日报中的委员会记录已失效或无法核验，原日报停止投递。请复核当前账户与来源。"
            return {
                **payload,
                "subject": "openInvest 日报状态需要复核",
                "plain": message,
                "discord": message,
                "html": render_markdown_email(message, footer_label="Investment Committee"),
                "decision_quality": True,
            }
    if payload.get("events"):
        from openinvest.db.event_store import EventStore
        from openinvest.services.source_reporting import reporting_exclusions

        events = payload["events"]
        excluded = reporting_exclusions(store.data_root)
        invalid = any("event:" + str(event.get("event_id")) in excluded for event in events)
        opportunity = bool(payload.get("opportunity_review"))
        requires_version = any(event.get("_version_id") for event in events)
        if not invalid and (opportunity or requires_version):
            path = store.data_root / "db/events.db"
            database = EventStore(str(path), readonly=True)
            try:
                database.conn.execute("BEGIN")
                for event in events:
                    current = database.get_event(event["event_id"])
                    if opportunity and not _opportunity_event_bound(database, event, current):
                        invalid = True
                        break
                    if event.get("_version_id") and (
                        not current or current.get("_version_id") != event["_version_id"]
                    ):
                        invalid = True
                        break
            finally:
                database.conn.close()
        if invalid:
            from openinvest.services.notifier import render_markdown_email

            message = "此前待发送的事件已更正、撤销或无法核验，原通知内容已停止使用。请复核最新来源；这里没有新的买卖建议。"
            return {
                **payload,
                "subject": "openInvest 事件状态需要复核",
                "plain": message,
                "discord": message,
                "html": render_markdown_email(message, footer_label="Evidence quality"),
                "decision_quality": True,
            }
    if payload.get("decision_id"):
        from openinvest.core.decision_evidence import current_decision

        if not current_decision(store.root, {"decision_id": payload["decision_id"]}, payload.get("symbol", "")):
            from openinvest.services.notifier import render_markdown_email

            message = f"{payload.get('symbol', '')} 此前的委员会记录已失效或未通过当前输入核验，请重新复核。这里没有新的可执行买卖建议。"
            return {
                **payload,
                "subject": "openInvest 建议状态需要复核",
                "plain": message,
                "discord": message,
                "html": render_markdown_email(message, footer_label="Investment Committee"),
                "decision_quality": True,
            }
    if payload.get("events"):
        if payload.get("account_snapshot_included") is not False:
            # Upgrade old queued emails too. No raw holding block survives a
            # budget delay, account revocation or a change of source basis.
            from openinvest.services.event_notifier import _build_markdown, _build_discord_text, _build_subject
            from openinvest.services.notifier import render_markdown_email

            base = os.getenv("INVEST_API_BASE_URL", "http://localhost:8765")
            md = _build_markdown(
                payload["events"], committee_task_id=None, api_base_url=base, holdings_snapshot={}
            )
            return {
                **payload,
                "subject": _build_subject(payload["events"]),
                "plain": md,
                "html": render_markdown_email(md),
                "discord": _build_discord_text(payload["events"], committee_task_id=None, api_base_url=base),
                "account_snapshot_included": False,
                "account_snapshot_downgraded": True,
            }
    return payload


def policy_enabled(policy: str) -> bool:
    if policy == "operations":
        from openinvest.core.config import load_config

        return bool(load_config(_force_reload=True).event.operational_alerts_enabled)
    if policy == "opportunity":
        from openinvest.core.config import load_config

        return load_config(_force_reload=True).event.email_mode == "daily_and_signals"
    if policy == "events":
        return os.getenv("INVEST_EVENT_ALERT", "0") == "1"
    if policy == "risk":
        from openinvest.core.config import load_config

        return bool(load_config(_force_reload=True).event.risk_alerts_enabled)
    return policy == "decision"  # non-HOLD or data-quality result only; ordinary HOLD stays quiet


def send_channel(channel: str, payload: dict) -> bool | str | dict:
    if payload.get("instance_environment_bound") is not True:
        return {
            "accepted": False,
            "status": "unavailable",
            "reason": "notification_instance_credentials_unverified",
        }
    if channel == "discord":
        from openinvest.services.discord_notify import send_discord_alert_receipt

        return send_discord_alert_receipt(payload["discord"], notification_id=payload.get("notification_id"))
    if channel == "email":
        from openinvest.services.notifier import send_email_html
        from openinvest.services.email_budget import urgent_identity

        return send_email_html(
            subject=payload["subject"],
            html_body=payload["html"],
            plain_body=payload["plain"],
            max_retries=1,
            notification_category=payload.get("_notification_category", "direct"),
            notification_id=payload.get("notification_id"),
            urgency_key=urgent_identity(payload),
            report_date=payload.get("report_date"),
        )
    raise ValueError("unsupported notification channel")
