"""Verify and queue plan-review notifications against their current decision and plan."""

from __future__ import annotations

import json
import os
import re

from openinvest.core.evidence_eligibility import (
    EvidenceIntegrityError,
    EvidenceUnavailable,
    digest,
    read_sealed_record,
)
from openinvest.services.review_plan_conditions import _BANK_GOLD_SYMBOL, _uses_fx_reference
from openinvest.utils.read_only import sqlite_reader, storage_is_read_only


def _next_posting_already_reviewed(store, symbol, record):
    """An independent, current decision can cover this exact native bank cause."""
    from openinvest.services.review_plans import _notice_binding

    spec = record.get("spec")
    if (
        symbol != _BANK_GOLD_SYMBOL
        or record.get("purpose") not in ("review", "reassessment")
        or record.get("state") != "triggered"
        or not isinstance(spec, dict)
        or spec.get("next_bank_posting") is not True
    ):
        return False
    from openinvest.core.decision_evidence import (
        _read_order,
        _sequence_path,
        _validate_context_references,
        advice_qualified,
        bank_reassessment_declared,
        code_version,
    )
    from openinvest.core.evidence_eligibility import Eligibility
    from openinvest.core.holder_direction import direction_projection
    from openinvest.utils.market_observation import native_bank_posting_deadline, utc_time

    try:
        root = store.root / ".evidence"
        order_path = _sequence_path(store.root, symbol)
        head = _read_order(order_path).get("head") or {}
        ident = head.get("decision_id")
        if (
            head.get("eligible") is not True
            or not re.fullmatch(r"[a-f0-9]{32}", ident or "")
            or ident == record.get("evidence_id")
        ):
            return False
        envelope = read_sealed_record(root / "decisions" / f"{ident}.json", id_field="decision_id")
        decision = envelope["payload"]
        final = decision["validated_proposal"]
        origin = decision.get("origin")
        if (
            decision["decision_id"] != ident
            or decision["symbol"] != symbol
            or (origin != "prospective" and not (origin == "synthetic" and os.getenv("INVEST_TEST_ISOLATED") == "1"))
            or bank_reassessment_declared(final)
            or not (advice_qualified(final) or direction_projection(final, personal_only=True))
        ):
            return False
        health = decision.get("input_health") or {}
        if health.get("decision_status") == "DATA_UNTRUSTED" or any(
            health.get(key) for key in ("input_errors", "model_output_errors", "worker_unavailable", "cio_unclear")
        ):
            return False
        cid = decision["context_id"]
        if not re.fullmatch(r"[a-f0-9]{32}", cid or ""):
            return False
        envelope = read_sealed_record(root / "contexts" / f"{cid}.json", id_field="context_id")
        context = envelope["payload"]
        if context["context_id"] != cid or context["symbol"] != symbol or context.get("origin") != origin:
            return False
        inputs = context["inputs"]
        binding = _notice_binding(record)
        snapshot = context.get("source_plan_snapshots", {}).get(record["plan_id"]) or {}
        if (
            binding not in inputs.get("source_plan_bindings", [])
            or snapshot.get("state") != "triggered"
            or snapshot.get("trigger_observation") != record["trigger_observation"]
        ):
            return False
        if any(
            request.get("symbol") == symbol and binding in (request.get("plan_source") or {}).get("plan_bindings", [])
            for request in inputs.get("trigger_requests", [])
        ):
            return False  # The originating request owns its completion and notice.
        quote = inputs.get("native_bank_quote")
        if quote is None:
            return False
        trigger = record["trigger_observation"]["quote"]
        seen_at, triggered_at = utc_time(quote["observed_at"]), utc_time(trigger["observed_at"])
        prepared_at, recorded_at = utc_time(context["prepared_at"]), utc_time(decision["recorded_at"])
        if (
            not seen_at
            or not triggered_at
            or not prepared_at
            or not recorded_at
            or seen_at < triggered_at
            or (seen_at == triggered_at and quote != trigger)
            or not prepared_at <= recorded_at < native_bank_posting_deadline(seen_at)
        ):
            return False
        if (
            context["code_version"] != decision["code_version"]
            or decision["code_version"] != code_version()
            or {"decision:" + ident, "context:" + cid} & Eligibility(store.data_root).excluded_ids()
        ):
            return False
        transcript = read_sealed_record(root / "transcripts" / f"{ident}.json")
        if (root / "transcripts" / f"{ident}.md").read_text() != transcript["payload"]["text"]:
            raise EvidenceIntegrityError("decision transcript integrity check failed")
        # The exact citation, native quote approval and frozen plan are rechecked
        # without querying the pending queue that called this helper.
        _validate_context_references(store.root, context, own_successor_decision_id=ident)
        return _read_order(order_path).get("head") == head
    except (FileNotFoundError, EvidenceUnavailable):
        return False


def plan_notice_current(store, payload, *, scope=None, now=None):
    """Check a queued plan's account, identity, current state and sealed evidence."""
    from openinvest.services.review_plans import _key, _notice_binding, _next_bank_review_deadline, plan_qualification

    if not isinstance(payload, dict):
        return False
    if "plan_causes" not in payload:
        return True
    symbol = payload.get("plan_symbol")
    bindings = payload.get("plan_bindings")
    if not isinstance(symbol, str) or not symbol or not isinstance(bindings, list) or not bindings:
        return False
    if scope is None:
        # Queued host work may be inspected without opening a writable outbox.
        path = (store.data_root / "db/notification_outbox.sqlite").resolve()
        with sqlite_reader(path) as db:
            if db is None or (storage_is_read_only() and not db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='notification_meta'"
            ).fetchone()):
                return False
            row = db.execute("SELECT value FROM notification_meta WHERE key='scope'").fetchone()
            if row is None:
                raise ValueError("notification_outbox_scope_missing")
            scope = row[0]
    if not scope or payload.get("plan_scope") != scope:
        return False
    expected = []
    next_posting = False
    for binding in bindings:
        purpose = binding["purpose"]
        current = store.state_get(_key(symbol, purpose)) or {}
        if (
            current.get("symbol") != symbol
            or current.get("purpose") != purpose
            or current.get("state") not in ("triggered", "expired")
            or (current.get("trigger_observation") or {}).get("evidence_mode") == "research"
            or binding != _notice_binding(current)
        ):
            return False
        if not plan_qualification(store, symbol, current, purpose=purpose)["allowed"]:
            return False
        if current["spec"].get("next_bank_posting") is True:
            next_posting = True
            if current["state"] != "triggered" or (
                now is not None
                and now >= _next_bank_review_deadline(current["spec"], current["trigger_observation"]["quote"])
            ):
                return False
            if _next_posting_already_reviewed(store, symbol, current):
                return False
        expected.append([current["plan_id"], current["state"]])
    followup = payload.get("followup")
    if followup is not None and (
        not isinstance(followup, dict)
        or (followup.get("next_bank_posting") is True) != next_posting
        or (next_posting and followup.get("revisions") != [symbol])
    ):
        return False
    return sorted(expected) == sorted(list(pair) for pair in payload["plan_causes"])


def _enqueue_plan_reviews(box, symbol, qualified, deadline, now, *, next_posting=False):
    from openinvest.services.review_plans import _notice_binding, _GOLD_HOLDER_MARKET

    from openinvest.services.notifier import render_markdown_email

    causes = sorted((r["plan_id"], r["state"]) for r in qualified)
    if next_posting:
        message = f"{symbol} 已收到计划建立后的台银双边挂牌，系统将在报价有效期内重新分析。\n"
    else:
        message = f"{symbol} 已有复核计划达到条件或到期，需要用当前信息重新检查。旧计划及条件已保留，不自动移动目标，也不授权下单。\n"
    message += "\n".join(f"计划 {ident}：{state}" for ident, state in causes)
    payload = {
        "subject": f"openInvest 计划需要复核 — {symbol}",
        "plain": message,
        "discord": message,
        "html": render_markdown_email(message, footer_label="Review plan"),
        "plan_causes": causes,
        "plan_scope": box.scope,
        "plan_symbol": symbol,
        "plan_bindings": [_notice_binding(r) for r in qualified],
        "followup": {
            "symbols": [symbol],
            "event_ids": [],
            "reason": "existing_generated_plans_require_fresh_review",
            "valid_until": deadline.timestamp(),
        },
    }
    if next_posting:
        payload["followup"].update(next_bank_posting=True, revisions=[symbol])
    lifetime = {"lifetime_seconds": (deadline - now).total_seconds()} if next_posting else {}
    # An automatic next-posting cause runs the follow-up without asking the holder to do it.
    reference_review = all(
        _uses_fx_reference(record["spec"]) or record.get("review_scope") == _GOLD_HOLDER_MARKET for record in qualified
    )
    policy = "internal" if next_posting or reference_review else "decision"
    return box.enqueue(
        "plan-review:" + symbol + ":" + digest(causes),
        payload,
        category="plan_review",
        policy=policy,
        now=now,
        **lifetime,
    )


def _enqueue_ordinary_plan_reviews(box, symbol, plans, now):
    from openinvest.services.review_plans import _key, _GOLD_HOLDER_MARKET

    from openinvest.utils.market_observation import utc_time

    causes = {(record["plan_id"], record["state"]) for record, _ in plans}
    lower_bounds = []
    for record, _ in plans:
        quote = (record.get("trigger_observation") or {}).get("quote")
        if quote:
            lower_bounds.append(utc_time(quote["received_at"]))
        elif record["state"] == "expired":
            lower_bounds.append(utc_time(record["spec"]["expires_at"]))
        else:
            # Legacy scalar triggers can update changed_at after queuing.
            lower_bounds.append(utc_time(record.get("created_at")))
    earliest = min(lower_bounds).timestamp() if all(lower_bounds) else None
    # Keep existing per-cause claims and their original receipts. A revoked
    # joint receipt with no possible delivery/submission can release the other
    # plan only after its sibling was actually replaced.
    with box.connection() as db:
        rows = db.execute(
            """
            SELECT n.id, n.payload, json_extract(cause.value, '$[0]') AS plan_id,
                   json_extract(cause.value, '$[1]') AS state,
                   (json_array_length(n.payload, '$.plan_causes') > 1
                    AND f.status='revoked' AND f.task_id IS NULL
                    AND f.submitted='{}' AND f.reserved='[]'
                    AND 2 = (
                        SELECT COUNT(*) FROM deliveries d WHERE d.notification_id=n.id AND (
                            (d.attempts=0 AND d.status IN ('disabled','expired'))
                            OR (d.attempts=1 AND d.status='suppressed' AND d.last_error='plan_no_longer_current')
                        )
                    )) AS joint_never_sent
            FROM notifications n
            LEFT JOIN followups f ON f.notification_id=n.id
            JOIN json_each(n.payload, '$.plan_causes') cause
            WHERE n.category='plan_review' AND cause.type='array'
              AND json_extract(n.payload, '$.plan_scope')=?
              AND json_extract(n.payload, '$.plan_symbol')=?
              AND (? IS NULL OR n.created>=?)
            ORDER BY n.created, n.id
        """,
            (box.scope, symbol, earliest, earliest),
        )
        prior = {}
        for row in rows:
            cause = (row["plan_id"], row["state"])
            if cause not in causes or cause in prior:
                continue
            if row["joint_never_sent"]:
                bindings = json.loads(row["payload"]).get("plan_bindings", [])
                if any(
                    (box.store.state_get(_key(symbol, binding["purpose"])) or {}).get("replaces_plan_id")
                    == binding["plan_id"]
                    for binding in bindings
                ):
                    continue
            prior[cause] = row["id"]

    observations = {}
    for record, deadline in plans:
        if (record["plan_id"], record["state"]) not in prior:
            trigger = record.get("trigger_observation") or {}
            quote = trigger.get("quote")
            if _uses_fx_reference(record.get("spec")) or record.get("review_scope") == _GOLD_HOLDER_MARKET:
                # An OR plan can be satisfied by another observed condition.
                # Two such events at different times are separate causes.
                observation = (
                    "gold_reference_plan",
                    digest(trigger.get("reference") or trigger or record.get("changed_at")),
                )
            else:
                observation = digest(quote) if quote else None
            observations.setdefault(observation, []).append((record, deadline))
    result = next(reversed(prior.values()), None)
    for group in observations.values():
        records, deadlines = zip(*group)
        result = _enqueue_plan_reviews(box, symbol, records, min(deadlines), now)
    return result


def queue_plan_reviews(store, symbol, records, *, now=None):
    """Generated plans stay out of news RAG; notify and review, never trade."""
    from openinvest.services.review_plans import _now, _next_bank_review_deadline, plan_qualification

    from openinvest.core.memory_store import _file_lock
    from openinvest.services.agent_queue import COMMITTEE_TTL
    from openinvest.services.notification_outbox import NotificationOutbox
    from openinvest.utils.market_observation import utc_time

    now = _now(now)
    ordinary, next_posting = [], []
    for record in records:
        if not record or record.get("state") not in ("triggered", "expired"):
            continue
        trigger = record.get("trigger_observation") or {}
        spec = record.get("spec")
        if not isinstance(spec, dict):
            continue
        is_next = spec.get("next_bank_posting") is True
        if trigger.get("evidence_mode") == "research" or (is_next and record["state"] != "triggered"):
            continue
        changed = utc_time(record.get("changed_at"))
        if (
            changed is None
            or not changed <= now < changed + COMMITTEE_TTL
            or not plan_qualification(store, symbol, record, purpose=record.get("purpose", "review"))["allowed"]
        ):
            continue
        deadline = changed + COMMITTEE_TTL
        if is_next:
            deadline = min(deadline, _next_bank_review_deadline(spec, trigger["quote"]))
            if now < deadline and not _next_posting_already_reviewed(store, symbol, record):
                next_posting.append((record, deadline))
        else:
            ordinary.append((record, deadline))
    if not ordinary and not next_posting:
        return None
    with _file_lock(store.data_root / "db/plan-review-causes"):
        box = NotificationOutbox(store)
        result = _enqueue_ordinary_plan_reviews(box, symbol, ordinary, now) if ordinary else None
        # A short-lived posting must not shorten a simultaneous risk plan's window.
        for posting, deadline in next_posting:
            notification_id = _enqueue_plan_reviews(box, symbol, [posting], deadline, now, next_posting=True)
            result = result or notification_id
        return result
