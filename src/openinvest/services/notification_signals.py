"""Resolve notification authority from sealed decisions, requests and delivery receipts."""

from __future__ import annotations

from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import os
import re
import sqlite3

from openinvest.core.evidence_eligibility import digest, read_sealed_record
from openinvest.services.bank_cost_opportunity import CATEGORY as BANK_COST_REVIEW


def _optional_record(path):
    """Absence is expected before a producer publishes; unreadable records are errors."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    record = json.loads(text)
    if not isinstance(record, dict):
        raise ValueError(f"Expected a notification record object: {path.name}")
    return record


def read_optional_notification_seal(path, *, id_field=None):
    """An absent decision or transcript can still be awaiting publication."""
    try:
        return read_sealed_record(path, id_field=id_field)
    except FileNotFoundError:
        return None


def _matches_event_version(store, event, version):
    from openinvest.services.source_reporting import event_payload

    path = store.data_root / "db/events.db"
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        row = db.execute(
            "SELECT payload_json FROM event_versions WHERE event_id=? AND id=?", (event["event_id"], version)
        ).fetchone()
    return row is not None and event_payload(json.loads(row[0])) == event_payload(event)


def _completed_plan_signal(db, ctx, binding, ack, request, notification_id, payload, now):
    from openinvest.services.agent_queue import _covers_plan_source

    symbol, request_id = binding["symbol"], binding["request_id"]
    source = {key: payload.get(key) for key in ("plan_scope", "plan_symbol", "plan_causes", "plan_bindings")}
    scope = db.execute("SELECT value FROM notification_meta WHERE key='scope'").fetchone()
    valid_until = payload["followup"].get("valid_until")
    if (
        payload.get("notification_id") != notification_id
        or not scope
        or source["plan_scope"] != scope[0]
        or source != binding.get("plan_source")
        or source != ack.get("plan_source")
        or not _covers_plan_source(source, symbol, ctx["inputs"].get("source_plan_bindings", ()))
        or not all(plan["plan_id"] in ctx.get("source_plan_states", {}) for plan in source["plan_bindings"])
        or (
            valid_until is not None
            and (type(valid_until) not in (int, float) or not now.timestamp() < valid_until)
        )
    ):
        return None

    if (
        request is None
        or request.get("plan_source") != source
        or request.get("queued_at") != binding["queued_at"]
        or request.get("valid_until") != valid_until
        or symbol not in request.get("symbols", [])
    ):
        return None
    return {
        "notification_id": notification_id,
        "request_id": request_id,
        "category": "plan_review",
        "plan_source": source,
    }


def _source_marked_request_ids(symbol, bindings, requests):
    durable_markers = {
        request.get("id")
        for request in requests
        if isinstance(request, dict) and "source_notification_id" in request
    }
    return {
        binding["request_id"]
        for binding in bindings
        if binding.get("symbol") == symbol
        and ("source_notification_id" in binding or binding.get("request_id") in durable_markers)
    }


def _completed_bank_cost_signal(store, binding, ack, request, notification_id, payload, now):
    from openinvest.services.bank_cost_opportunity import request_current
    from openinvest.services.review_plans import _BANK_GOLD_SYMBOL

    deadline = (payload.get("followup") or {}).get("valid_until")
    if (
        not request
        or binding["symbol"] != _BANK_GOLD_SYMBOL
        or request.get("symbols") != [_BANK_GOLD_SYMBOL]
        or request.get("event_ids") != []
        or binding.get("event_versions") != {}
        or "plan_source" in request
        or "plan_source" in binding
        or type(deadline) not in (int, float)
        or not now.timestamp() < deadline
        or not all(
            row.get("bank_cost_review") is True
            and row.get("valid_until") == deadline
            and row.get("source_notification_id") == notification_id
            for row in (binding, ack, request)
        )
        or not request_current(store, notification_id, now=now)
    ):
        return None
    return {
        "notification_id": notification_id,
        "request_id": binding["request_id"],
        "category": BANK_COST_REVIEW,
        "valid_until": deadline,
    }


def _completed_market_signal(
    store, context, binding, notification_id, payload, versions, category, exact_native
):
    """Match the queued witness, request and current event version to the same instrument."""
    from openinvest.services.source_reporting import NATIVE_BANK_WITNESS_KINDS

    symbol = binding["symbol"]
    ordinary = binding.get("market_signal_review") is True
    followup = payload["followup"]
    for event in payload.get("events", []):
        native = (event.get("_market_witness") or {}).get("kind") in NATIVE_BANK_WITNESS_KINDS
        if (exact_native and not native) or (ordinary and native):
            continue
        signal_category = category
        if exact_native or ordinary:
            # The channel policy can change the transport category.
            # The exact retained observation establishes the signal stance.
            signal_category = {"risk": "market_risk", "opportunity": "market_opportunity"}.get(
                event.get("stance")
            )
            if signal_category is None:
                continue
        stance = "risk" if signal_category == "market_risk" else "opportunity"
        eid = event.get("event_id")
        version = binding["event_versions"].get(eid)
        matches = symbol in event.get("affected_symbols", [])
        if ordinary:
            from openinvest.services.symbol_map import news_symbols_for
            routes = followup.get("event_symbols") or {}
            if routes and symbol not in routes.get(eid, []):
                continue
            aliases = {s.upper() for s in news_symbols_for(symbol)} | {symbol.upper()}
            matches = any(s.upper() in aliases for s in event.get("affected_symbols", []))
        if (
            type(version) is int
            and version > 0
            and version == context["source_event_versions"].get(eid)
            and version == versions.get(eid)
            and eid in followup.get("event_ids", [])
            and matches
            and event.get("stance") == stance
            and _matches_event_version(store, event, version)
        ):
            return {
                "notification_id": notification_id,
                "request_id": binding["request_id"],
                "event_id": eid,
                "event_version": version,
                "category": signal_category,
            }
    return None


def _completed_signal_trigger(store, decision, now, *, exact_request_ids=None, allow_private_cost=False):
    """Bind one actually completed market or plan review to this exact context."""
    from openinvest.services.agent_queue import COMMITTEE_TTL, _read

    symbol, ident, context_id = decision["symbol"], decision["decision_id"], decision.get("context_id")
    if not re.fullmatch(r"[a-f0-9]{32}", context_id or ""):
        return None
    context_record = read_sealed_record(store.root / ".evidence/contexts" / f"{context_id}.json", id_field="context_id")
    ctx = context_record["payload"]
    if ctx.get("symbol") != symbol or ctx.get("origin") != "prospective":
        return None
    bindings = ctx["inputs"].get("trigger_requests", [])
    if not bindings:
        return None
    prepared = datetime.fromisoformat(ctx["prepared_at"])
    completed = {
        r["request_id"]: r
        for r in _read("committee_completions.jsonl", store.root)
        if r.get("symbol") == symbol and r.get("decision_id") == ident and r.get("context_id") == context_id
    }
    if not completed:
        return None
    requests = _read("committees.jsonl", store.root)
    marked_ids = _source_marked_request_ids(symbol, bindings, requests)
    path = store.data_root / "db/notification_outbox.sqlite"
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        for binding in bindings:
            rid = binding.get("request_id")
            # A legacy completion cannot substitute for a marked cause, even
            # while its exact receipt is missing or its sources have expired.
            if (marked_ids and rid not in marked_ids) or (
                exact_request_ids is not None and rid not in exact_request_ids
            ):
                continue
            ack = completed.get(rid)
            if (
                binding.get("symbol") != symbol
                or not ack
                or any(
                    ack.get(k) != binding.get(k)
                    for k in ("queued_at", "event_versions", "source_notification_id", "market_signal_review", "valid_until")
                )
            ):
                continue
            queued = datetime.fromisoformat(binding["queued_at"])
            recorded = datetime.fromisoformat(decision["recorded_at"])
            if (
                not now - COMMITTEE_TTL
                <= queued
                <= prepared
                <= recorded
                <= datetime.fromisoformat(ack["completed_at"])
                <= now
            ):
                continue
            durable = [
                request for request in requests if isinstance(request, dict) and request.get("id") == rid
            ]
            marked = rid in marked_ids
            exact_source = exact_request_ids is not None or marked
            source_id = None
            request = durable[0] if len(durable) == 1 else None
            if request is not None:
                source = request.get("source_notification_id")
                if (
                    isinstance(source, str)
                    and re.fullmatch(r"[a-f0-9]{64}", source)
                    and symbol in request.get("symbols", [])
                    and request.get("queued_at") == binding["queued_at"]
                    and request.get("event_versions") == binding["event_versions"]
                    and ("source_notification_id" not in binding or source == binding["source_notification_id"])
                    and set(request.get("event_ids", [])) == set(binding["event_versions"])
                ):
                    source_id = source
            # Recover an unconfirmed private cost submission only through its
            # reserved symbol and exact, independently completed source request.
            records = db.execute(
                """
                SELECT n.id,n.category,n.payload,f.submitted_causes,f.status,n.created FROM notifications n
                JOIN followups f ON f.notification_id=n.id
                WHERE (n.category IN ('market_opportunity','market_risk','plan_review') OR (? AND n.category='event')
                       OR (? AND n.category=? AND n.policy='internal' AND f.status IN ('queued','unknown') AND n.id=?))
                  AND n.created<=?
                  AND (n.expires>? OR (n.id=? AND n.category IN ('market_opportunity','market_risk','event')
                       AND (json_type(n.payload,'$.followup.valid_until') IS NULL OR
                            (json_type(n.payload,'$.followup.valid_until') IN ('integer','real')
                             AND json_extract(n.payload,'$.followup.valid_until')>?))))
                  AND (((n.category NOT IN ('plan_review', ?) OR f.status='queued') AND EXISTS (
                          SELECT 1 FROM json_each(f.submitted) task WHERE task.key=? AND task.value=?))
                       OR (f.status='unknown' AND n.id=? AND EXISTS (
                          SELECT 1 FROM json_each(f.reserved) reservation WHERE reservation.value=?)))
                ORDER BY n.created,n.id
                """,
                (
                    exact_source,
                    allow_private_cost,
                    BANK_COST_REVIEW,
                    source_id,
                    queued.timestamp(),
                    now.timestamp(),
                    # A fresh, completed review has its own lifetime. The raw
                    # headline remains expired and cannot be sent again.
                    source_id if binding.get("market_signal_review") is True else None,
                    now.timestamp(),
                    BANK_COST_REVIEW,
                    symbol,
                    "queued:" + rid,
                    source_id,
                    symbol,
                ),
            )
            for notification_id, category, original, submitted, dispatch_status, created in records:
                payload, versions = json.loads(original), json.loads(submitted).get(symbol, {})
                followup = payload.get("followup") or {}
                if symbol not in followup.get("symbols", []):
                    continue
                if category == BANK_COST_REVIEW:
                    cost = _completed_bank_cost_signal(
                        store, binding, ack, request, notification_id, payload, now
                    )
                    if cost:
                        return cost
                    continue
                if ("valid_until" not in followup and binding.get("market_signal_review") is True
                        and notification_id == source_id and category in ("event", "market_opportunity", "market_risk")):
                    from openinvest.core.config import load_config
                    maximum = created + load_config(_force_reload=True).event.rag_window_days * 86400
                    deadline = binding.get("valid_until")
                    if type(deadline) not in (int, float) or not now.timestamp() < deadline <= maximum:
                        continue
                    followup = {**followup, "valid_until": deadline}
                if dispatch_status == "unknown" and notification_id == source_id:
                    # An HTTP response can be lost even when the exact queued
                    # request was later used in a sealed, completed decision.
                    valid_until = followup.get("valid_until")
                    if (
                        type(valid_until) not in (int, float)
                        or not now.timestamp() < valid_until
                        or request.get("valid_until") != valid_until
                    ):
                        continue
                    versions = request["event_versions"]
                ordinary = binding.get("market_signal_review") is True
                if ordinary and (not marked or not request or request.get("market_signal_review") is not True
                                 or category not in ("event", "market_risk", "market_opportunity")
                                 or request.get("valid_until") != binding.get("valid_until")):
                    continue
                exact_native = exact_source and category != "plan_review" and not ordinary
                if exact_source:
                    deadline = followup.get("valid_until")
                    if (
                        type(deadline) not in (int, float)
                        or not now.timestamp() < deadline
                        or (marked and notification_id != source_id)
                    ):
                        continue
                    if (exact_native or ordinary) and (
                        notification_id != source_id or request.get("valid_until") != deadline
                    ):
                        continue
                if category == "plan_review":
                    plan = _completed_plan_signal(db, ctx, binding, ack, request, notification_id, payload, now)
                    if plan:
                        return plan
                    continue
                market = _completed_market_signal(
                    store, ctx, binding, notification_id, payload, versions, category, exact_native
                )
                if market:
                    return market
    return None


def verified_signal_action(
    store, decision_id, symbol, *, now=None, expected_trigger=None, expected_direction=None
):
    """Return whether a sized action needs an exact signal receipt, and its current receipt."""
    from openinvest.core.decision_evidence import advice_qualified, current_decision
    from openinvest.services.agent_queue import _read

    required = False
    if not isinstance(decision_id, str) or not re.fullmatch(r"[a-f0-9]{32}", decision_id):
        return required, None
    evidence = store.root / ".evidence"
    sealed = read_optional_notification_seal(
        evidence / "decisions" / (decision_id + ".json"), id_field="decision_id"
    )
    if sealed is None:
        return required, None
    decision = sealed["payload"]
    final = decision["validated_proposal"]
    amount = final.get("alloc_cny")
    if (
        decision["symbol"] != symbol
        or decision.get("origin") != "prospective"
        or final.get("verdict") not in ("BUY", "ACCUMULATE", "TRIM", "SELL")
        or type(amount) not in (int, float)
        or amount == 0
        or not advice_qualified(final)
    ):
        return required, None
    context_id = decision.get("context_id")
    if not isinstance(context_id, str) or not re.fullmatch(r"[a-f0-9]{32}", context_id):
        return required, None
    sealed_context = read_sealed_record(evidence / "contexts" / (context_id + ".json"), id_field="context_id")
    context = sealed_context["payload"]
    if context["symbol"] != symbol:
        return required, None
    bindings = context["inputs"].get("trigger_requests") or []
    if not bindings:
        return required, None
    # Current dispatch writes source_notification_id for native market
    # observations and plans, but leaves ordinary requests unmarked.
    marked = _source_marked_request_ids(symbol, bindings, _read("committees.jsonl", store.root))
    exact = marked or {
        binding["request_id"]
        for binding in bindings
        if binding.get("symbol") == symbol and "plan_source" in binding
    }
    required = bool(exact)
    if not required or (expected_direction is not None and final.get("verdict") != expected_direction):
        return required, None
    trigger = _completed_signal_trigger(
        store, decision, now or datetime.now(timezone.utc), exact_request_ids=exact
    )
    if not trigger or not current_decision(store.root, {"decision_id": decision_id}, symbol):
        return required, None
    trigger["decision_sha256"] = sealed["sha256"]
    if expected_trigger is not None and trigger != expected_trigger:
        return required, None
    return required, trigger


def verified_signal_hold(store, decision_id, symbol, *, now=None, expected_trigger=None):
    """Return the audited signal binding, or None. Safe to recheck before actual delivery."""
    from openinvest.core.config import load_config
    from openinvest.core.decision_evidence import current_decision
    from openinvest.core.decision_ledger import parse_committee_text
    from openinvest.calc.symbols import safe_symbol

    now = now or datetime.now(timezone.utc)
    if not isinstance(decision_id, str) or not re.fullmatch(r"[a-f0-9]{32}", decision_id):
        return None
    if (load_config(_force_reload=True).event.email_mode != "daily_and_signals"
            and os.getenv("INVEST_DECISION_NOTICES_ONLY") != "1"):
        return None
    base = store.root / ".evidence"
    record = read_optional_notification_seal(base / "decisions" / f"{decision_id}.json", id_field="decision_id")
    if record is None:
        return None
    p = record["payload"]
    if (
        p.get("symbol") != symbol
        or p.get("origin") != "prospective"
        or p["validated_proposal"].get("verdict") != "HOLD"
    ):
        return None
    trigger = _completed_signal_trigger(store, p, now)
    if not trigger:
        return None
    trigger["decision_sha256"] = record["sha256"]
    if expected_trigger is not None and trigger != expected_trigger:
        return None
    transcript = read_optional_notification_seal(base / "transcripts" / f"{decision_id}.json")
    if transcript is None:
        return None
    text = transcript["payload"]["text"]
    parsed = parse_committee_text(text) or {}
    health = parsed.get("input_health") or {}
    if (
        health.get("decision_id") != decision_id
        or health.get("evidence_sha256") != record["sha256"]
        or parsed.get("verdict") != "HOLD"
    ):
        return None
    date = datetime.fromisoformat(parsed["run_at"]).date()
    committee = store.root / ".committee"
    name = safe_symbol(symbol) + ".md"
    try:
        active_text = (committee / date.isoformat() / name).read_text()
    except FileNotFoundError:
        return None  # The dated transcript has not been published.
    if active_text != text or (committee / (date + timedelta(days=1)).isoformat() / name).exists():
        return None
    return trigger if current_decision(store.root, health, symbol, transcript=text) else None


def current_holder_notice(store, decision_id, symbol, *, now=None, expected_trigger=None):
    """Build the current personal notice entirely from the sealed record at each channel attempt."""
    from openinvest.core.config import load_config
    from openinvest.core.decision_evidence import current_decision
    from openinvest.core.holder_direction import direction_projection, display_text
    from openinvest.paths import INVEST_ROOT
    from openinvest.services.notifier import render_markdown_email

    if not isinstance(decision_id, str) or not re.fullmatch(r"[a-f0-9]{32}", decision_id):
        return None
    record = read_optional_notification_seal(
        store.root / ".evidence/decisions" / (decision_id + ".json"), id_field="decision_id"
    )
    if record is None:
        return None
    p = record["payload"]
    if p.get("origin") != "prospective" or p["symbol"] != symbol:
        return None
    if not current_decision(store.root, {"decision_id": decision_id}, symbol, purpose="display"):
        return None
    final = p["validated_proposal"]
    if not direction_projection(final, personal_only=True):
        return None
    from openinvest.services.holder_direction_release import approved_release

    health = p.get("input_health") or {}
    if (
        health.get("entry") == "coordinator"
        or (final.get("reasoning_review") or {}).get("origin") != "backend_api"
    ):
        return None  # A client's self-reported CIO/verifier identity is not runtime proof.
    model = health.get("model")
    release = approved_release(store.data_root, symbol, final["verdict"], model)
    if not release:
        return None
    allow_private_cost = (
        store.data_root.resolve() == INVEST_ROOT.resolve()
        and load_config(_force_reload=True).event.email_mode == "daily_and_signals"
    )
    binding = _completed_signal_trigger(
        store, p, now or datetime.now(timezone.utc), allow_private_cost=allow_private_cost
    )
    if not binding or (expected_trigger is not None and binding != expected_trigger):
        return None
    plain = f"{symbol}　{display_text(final)}"
    subject = f"openInvest 持仓方向 — {symbol}"
    if binding["category"] == "plan_review":
        from openinvest.capabilities.committee.i18n import bilingual
        from openinvest.utils.market_observation import utc_time

        plans = binding["plan_source"]["plan_bindings"]
        purposes = {plan["purpose"] for plan in plans}
        labels = {
            "review": bilingual("机会计划", "Opportunity plan"),
            "risk": bilingual("风险计划", "Risk plan"),
            "reassessment": bilingual("重新评估计划", "Reassessment plan"),
        }
        detail = ", ".join(label for purpose, label in labels.items() if purpose in purposes)
        title = bilingual("计划复核完成", "Plan review complete")
        lines = [f"{symbol}　{title}" + (f" ({detail})" if detail else "")]
        ctx = read_sealed_record(
            store.root / ".evidence/contexts" / (p["context_id"] + ".json"), id_field="context_id"
        )
        snapshots = ctx["payload"].get("source_plan_snapshots", {})
        for plan in plans:
            trigger = snapshots.get(plan["plan_id"], {}).get("trigger_observation")
            if (
                not trigger
                or trigger.get("evidence_mode") != "live"
                or digest(trigger) != plan.get("trigger_observation_sha256")
            ):
                continue
            observed = utc_time((trigger.get("quote") or {}).get("observed_at"))
            if observed is not None:
                clock = observed.astimezone(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S UTC+8")
                posted = bilingual("触线报价时间", "Trigger quote time")
                lines.append(f"{labels[plan['purpose']]} · {posted} {clock}")
        plain = "\n".join([*lines, display_text(final)])
        subject = f"openInvest {bilingual('计划复核', 'Plan review')} — {symbol}"
    return {
        "subject": subject,
        "plain": plain,
        "discord": plain,
        "html": render_markdown_email(plain, footer_label="Investment Committee", include_render_time=False),
        "decision_id": decision_id,
        "context_id": p["context_id"],
        "symbol": symbol,
        "decision_direction": final["verdict"],
        "decision_quality": False,
        "direction_only": True,
        "direction_trigger": binding,
        "holder_release": release,
        "holder_release_model": model,
    }


def _sealed_records(directory, id_field=None):
    for path in directory.glob("*.json"):
        yield path.stem, read_sealed_record(path, id_field=id_field)["payload"]


def _plan_response_already_preserved(store, request):
    """A failure after a draft was saved belongs to the existing review flow."""
    from openinvest.services.agent_queue import _read

    rid, symbol = request["id"], request["symbols"][0]

    def bound(row):
        return (
            isinstance(row, dict)
            and row.get("request_id") == rid
            and row.get("symbol") == symbol
            and all(
                row.get(k) == request.get(k) for k in ("source_notification_id", "queued_at", "plan_source")
            )
        )

    if any(bound(row) for row in _read("committee_completions.jsonl", store.root)):
        return True
    evidence = store.root / ".evidence"
    contexts = {
        ident
        for ident, ctx in _sealed_records(evidence / "contexts", "context_id")
        if ctx.get("symbol") == symbol
        and any(bound(row) for row in (ctx.get("inputs") or {}).get("trigger_requests", []))
    }
    if not contexts:
        return False
    if any(
        row.get("request_id") == rid and row.get("symbol") == symbol and row.get("context_id") in contexts
        for row in _read("committee_reviews_pending.jsonl", store.root)
        if isinstance(row, dict)
    ):
        return True
    if any(
        ident in contexts and body.get("context_id") == ident and body.get("symbol") == symbol
        for ident, body in _sealed_records(evidence / "submissions")
    ):
        return True
    if any(
        body.get("context_id") in contexts and body.get("symbol") == symbol
        for _, body in _sealed_records(evidence / "decisions", "decision_id")
    ):
        return True
    return any(
        (body.get("request") or {}).get("sources", {}).get("analysis_context", {}).get("value") in contexts
        for _, body in _sealed_records(evidence / "reasoning/drafts")
    )


def current_plan_failure_notice(store, notification_id, *, now):
    """Require a confirmed backend task and an exact still-qualified plan cause."""
    from openinvest.services.agent_queue import _read
    from openinvest.services.notifier import render_markdown_email
    from openinvest.services.review_plans import plan_notice_current
    from openinvest.utils.market_observation import utc_time

    if not isinstance(notification_id, str) or not re.fullmatch(r"[a-f0-9]{64}", notification_id):
        return None
    path = store.data_root / "db/notification_outbox.sqlite"
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        row = db.execute(
            """SELECT n.payload,n.created,n.expires,f.task_id,f.submitted FROM notifications n
            JOIN followups f ON n.id=f.notification_id
            WHERE n.id=? AND n.category='plan_review' AND f.status='queued' AND n.expires>?""",
            (notification_id, now.timestamp()),
        ).fetchone()
        scope = db.execute("SELECT value FROM notification_meta WHERE key='scope'").fetchone()
    if not row or not scope:
        return None
    original, created, expires, task_id, submitted = row
    if not isinstance(task_id, str) or not re.fullmatch(r"[a-f0-9]{12}", task_id):
        return None
    payload = json.loads(original)
    followup = payload["followup"]
    symbol, deadline = payload["plan_symbol"], followup["valid_until"]
    if (
        payload.get("notification_id") != notification_id
        or payload.get("instance_environment_bound") is not True
        or payload.get("plan_scope") != scope[0]
        or followup.get("symbols") != [symbol]
        or followup.get("event_ids") != []
        or type(deadline) not in (int, float)
        or not now.timestamp() < deadline
        or not plan_notice_current(store, payload, scope=scope[0])
    ):
        return None
    submitted = json.loads(submitted)
    marker = submitted.get(symbol)
    if (
        set(submitted) != {symbol}
        or not isinstance(marker, str)
        or not re.fullmatch(r"queued:[a-f0-9]{24}", marker)
    ):
        return None
    rid = marker.removeprefix("queued:")
    requests = [q for q in _read("committees.jsonl", store.root) if isinstance(q, dict) and q.get("id") == rid]
    if len(requests) != 1:
        return None
    request = requests[0]
    scope_fields = ("plan_scope", "plan_symbol", "plan_causes", "plan_bindings")
    source = {key: payload[key] for key in scope_fields}
    queued = utc_time(request.get("queued_at"))
    if (
        request.get("source_notification_id") != notification_id
        or request.get("symbols") != [symbol]
        or request.get("event_ids") != []
        or request.get("event_versions") != {}
        or request.get("valid_until") != deadline
        or request.get("plan_source") != source
        or queued is None
        or not created <= queued.timestamp() < deadline
    ):
        return None

    task = _optional_record(store.root / ".committee" / task_id / "status.json")
    if task is None:
        return None  # A queued task may not have written its first status yet.
    if (
        task.get("task_id") != task_id
        or task.get("symbols") != [symbol]
        or task.get("status") != "error"
        or task.get("phase") != "error"
    ):
        return None
    started, running, ended = (utc_time(task.get(key)) for key in ("started_at", "running_at", "ended_at"))
    # Web API timestamps truncate seconds; the durable queue also retains microseconds.
    if (
        not (
            started
            and running
            and ended
            and queued.replace(microsecond=0) <= started <= running <= ended <= now
        )
        or ended.timestamp() >= deadline
        or _plan_response_already_preserved(store, request)
    ):
        return None
    message = "计划复核任务执行失败，未生成结论。当前没有可执行建议。"
    return {
        "subject": "openInvest 计划复核质量提醒",
        "plain": message,
        "discord": message,
        "html": render_markdown_email(message, footer_label="Investment Committee", include_render_time=False),
        "decision_quality": True,
        "plan_review_failure": {
            "source_notification_id": notification_id,
            "request_id": rid,
            "task_id": task_id,
            "symbol": symbol,
            "plan_source_sha256": digest(source),
            "ended_at": ended.isoformat(),
            "valid_until": min(expires, deadline),
        },
    }
