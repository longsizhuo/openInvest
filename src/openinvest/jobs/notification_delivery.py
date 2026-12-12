"""Reconcile completed decisions and retry pending notification channels."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from openinvest.services.source_reporting import reporting_batch
from openinvest.core.evidence_eligibility import EvidenceIntegrityError, read_sealed_record
from openinvest.core.memory_store import MemoryStore
from openinvest.services.bank_cost_opportunity import CATEGORY as BANK_COST_REVIEW
from openinvest.services.notification_outbox import NotificationOutbox


from openinvest.services.analysis_dispatch import dispatch_followups
from openinvest.services.notification_signals import (
    _completed_signal_trigger as _completed_signal_trigger,
    current_holder_notice,
    current_plan_failure_notice,
    read_optional_notification_seal,
    verified_signal_action,
    verified_signal_hold,
)


def _hold_explanation(proposal):
    reason = proposal.get("hold_reason")
    reasons = {
        "wait_for_edge": "等待更明确的入场依据",
        "maintain_position": "维持当前敞口",
        "user_constraint": "当前账户约束限制了调整",
        "wait_for_entry_quote": "等待符合入场条件的银行报价",
        "wait_for_market_evidence": "等待新的市场证据",
    }
    assessment = proposal.get("market_assessment") or {}
    detail = assessment.get("support") if isinstance(assessment, dict) else None
    counterevidence = None
    alternatives = proposal.get("alternatives")
    if (
        reason in ("wait_for_entry_quote", "wait_for_market_evidence")
        and isinstance(alternatives, list)
        and (proposal.get("reasoning_review") or {}).get("status") == "passed"
    ):
        holds = [
            option
            for option in alternatives
            if isinstance(option, dict) and option.get("kind") == "HOLD_EXISTING"
        ]
        if len(holds) == 1:
            support = holds[0].get("support")
            if isinstance(support, str) and support.strip():
                detail = support
            counterevidence = holds[0].get("counterevidence")
    lines = [
        reasons.get(reason) or (str(reason) if reason and reason != "unspecified" else "记录未注明维持理由")
    ]
    if isinstance(detail, str) and detail.strip():
        lines.append(detail.strip()[:500])
    if isinstance(counterevidence, str) and counterevidence.strip():
        lines.append(counterevidence.strip()[:500])
    return "。".join(lines)


def reconcile_plan_failures(store, outbox, *, now):
    with outbox.connection() as db:
        rows = db.execute(
            """SELECT n.id FROM notifications n JOIN followups f ON n.id=f.notification_id
            WHERE n.category='plan_review' AND n.expires>? AND f.status='queued' AND f.task_id IS NOT NULL""",
            (now.timestamp(),),
        ).fetchall()
    queued = 0
    for row in rows:
        notice = current_plan_failure_notice(store, row["id"], now=now)
        if not notice:
            continue
        binding = notice["plan_review_failure"]
        outbox.enqueue(
            f"plan-review-failed:{row['id']}:{binding['request_id']}",
            notice,
            category="decision_quality",
            policy="decision",
            now=now,
            lifetime_seconds=binding["valid_until"] - now.timestamp(),
        )
        queued += 1
    return queued


def reconcile_decisions(store, outbox, *, now):
    queued = 0

    def activation(previous):
        since = previous or (now - timedelta(minutes=5)).isoformat()
        return since, since

    since = datetime.fromisoformat(store.state_update("notification_activation", activation))
    for path in (store.root / ".evidence/decisions").glob("*.json"):
        try:
            record = read_sealed_record(path, id_field="decision_id")
            p = record["payload"]
            if p["origin"] != "prospective":
                continue
            recorded = datetime.fromisoformat(p["recorded_at"])
            if not max(since, now - timedelta(days=1)) <= recorded <= now:
                continue
            # The decision is committed before its transcript; wait for completion.
            transcript = store.root / ".evidence/transcripts" / path.name
            if read_optional_notification_seal(transcript) is None:
                continue
        except (EvidenceIntegrityError, KeyError) as exc:
            error_type = type(exc).__name__
            store.state_update(
                "notification_reconcile_errors",
                lambda old: ({**(old or {}), path.name: error_type}, None),
            )
            raise
        final = p["validated_proposal"]
        from openinvest.core.holder_direction import direction_projection

        if direction_projection(final):
            notice = current_holder_notice(store, p["decision_id"], p["symbol"], now=now)
            if notice:
                trigger = notice["direction_trigger"]
                options = {"policy": "decision"}
                if trigger["category"] == BANK_COST_REVIEW:
                    from openinvest.utils.market_observation import utc_time

                    market_expiry = utc_time(final["holder_direction_display"]["market_valid_until"])
                    if market_expiry is None:
                        continue
                    deadline = min(trigger["valid_until"], market_expiry.timestamp())
                    if now.timestamp() >= deadline:
                        continue
                    options.update(policy="opportunity", lifetime_seconds=deadline - recorded.timestamp())
                outbox.enqueue(
                    "decision:" + p["decision_id"], notice, category="committee_result", now=recorded, **options
                )
                queued += 1
            continue
        verdict = str(final.get("verdict") or "UNCLEAR").upper()
        quality = final.get("decision_status") in ("DATA_UNTRUSTED", "REVIEW_REQUIRED") or verdict == "UNCLEAR"
        trigger = None
        action_trigger = None
        requires_trigger = False
        if verdict != "HOLD" and not quality:
            requires_trigger, action_trigger = verified_signal_action(
                store, p["decision_id"], p["symbol"], now=now
            )
            if requires_trigger and not action_trigger:
                continue  # Do not consume the successful notice identity while waiting for a receipt.
        if verdict == "HOLD" and not quality:
            trigger = verified_signal_hold(store, p["decision_id"], p["symbol"], now=now)
            if not trigger or trigger["decision_sha256"] != record["sha256"]:
                continue
        from openinvest.core.decision_evidence import current_decision

        if not quality and not trigger and not current_decision(store.root, {"decision_id": p["decision_id"]}, p["symbol"]):
            if requires_trigger:
                continue
            quality = True
        if quality:
            from openinvest.services.notification_outbox import decision_quality_payload

            notice = decision_quality_payload(
                {"decision_id": p["decision_id"], "context_id": p.get("context_id")}, store=store,
            )
            outbox.enqueue(
                "decision:" + p["decision_id"], notice, category="decision_quality", policy="decision", now=recorded,
            )
            queued += 1
            continue
        symbol = p["symbol"]
        message = f"{symbol} 委员会结果：{verdict}。这是建议，不代表已下单。"
        reason = (p.get("raw_proposal") or {}).get("cio_memo")
        if trigger or action_trigger:
            subject = {"market_risk": "风险信号", "market_opportunity": "机会信号", "plan_review": "计划"}
            signal = subject[(trigger or action_trigger)["category"]]
            if trigger:
                message = f"{symbol} {signal}复核完成，本次结论为维持（HOLD）。"
                reason = "维持理由：" + _hold_explanation(final)
            else:
                message = f"{symbol} {signal}复核完成，本次建议：{verdict}。这是建议，不代表已下单。"
        plain = f"{message}\n\n分析记录：{recorded.isoformat()}\n{str(reason or '')[:3500]}\n\n决策编号：{p['decision_id']}"
        from openinvest.services.notifier import render_markdown_email

        payload = {
            "subject": f"openInvest 委员会结果 — {symbol}",
            "plain": plain,
            "html": render_markdown_email(plain, footer_label="Investment Committee"),
            "discord": plain[:1800],
            "decision_id": p["decision_id"],
            "context_id": p.get("context_id"),
            "symbol": symbol,
            "decision_direction": verdict,
            "decision_quality": False,
        }
        if trigger:
            payload.update(reviewed_signal_hold=True, reviewed_signal_trigger=trigger)
        if action_trigger:
            payload.update(reviewed_signal_action=True, reviewed_signal_trigger=action_trigger)
        outbox.enqueue(
            "decision:" + p["decision_id"],
            payload,
            category="committee_result",
            policy="decision",
            now=recorded,
        )
        queued += 1
    return queued


@reporting_batch()
def run(*, store=None, now=None):
    store = store or MemoryStore()
    if (store.data_root / "integrity/restore_pending.json").exists():
        return {"status": "blocked", "reason": "restore_pending"}
    outbox = NotificationOutbox(store)
    now = now or datetime.now(timezone.utc)
    from openinvest.services.email_budget import queue_daily_fallback

    queue_daily_fallback(outbox, now=now)
    try:
        queued = reconcile_decisions(store, outbox, now=now)
        failed_plans = reconcile_plan_failures(store, outbox, now=now)
    finally:
        receipts = outbox.flush(now=now)
    dispatch_followups(outbox, now=now)
    counts = outbox.status_counts()
    return {
        "status": "ok",
        "eligible_decisions": queued,
        "failed_plan_reviews": failed_plans,
        "channel_states": counts,
        "processed": len(receipts),
        "accepted_by_channel": sum(r["accepted"] for r in receipts),
        "accepted_notifications": sum(r["accepted"] for r in receipts),
        "accepted_channels": sum(c["status"] == "accepted" for r in receipts for c in r["channels"].values()),
        "pending_channels": sum(
            v for k, v in counts.items() if k not in ("accepted", "expired", "suppressed", "disabled")
        ),
    }
