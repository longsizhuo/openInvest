"""Immutable, request-bound inputs and decisions; historical gaps stay explicit."""

from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timezone, timedelta
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import re
import math
import tempfile
import uuid

from openinvest.core.evidence_eligibility import (
    EvidenceIntegrityError,
    EvidenceUnavailable,
    digest,
    read_sealed_record,
)
from openinvest.core.historical_decision import historical_native_reasoning
from openinvest.utils.read_only import connect_sqlite_reader, sqlite_reader


class BankReviewWindowExpired(EvidenceUnavailable):
    """The triggering bank-review request is no longer current."""


class JdGoldQuoteExpired(EvidenceUnavailable):
    """The public JD quote cited by this decision is no longer current."""


def reject_decision_context(verdict: dict, health: dict, error: Exception) -> None:
    """Keep the audit evidence while invalidating advice derived from the rejected context."""
    reason = "bound_bank_review_expired" if isinstance(error, BankReviewWindowExpired) else "context_changed"
    if isinstance(error, JdGoldQuoteExpired):
        reason = "jd_gold_quote_expired"
    verdict.setdefault("_original_verdict", verdict.get("verdict"))
    verdict.setdefault("_original_alloc", verdict.get("alloc_cny"))
    for key in (
        "holder_direction_display",
        "before_account_gate",
        "account_execution_unverified",
        "bank_reassessment_basis",
        "holder_direction",
    ):
        verdict.pop(key, None)
    verdict.update(
        verdict="UNCLEAR",
        alloc_cny=0,
        confidence=0.0,
        decision_status="DATA_UNTRUSTED",
        hold_reason=reason,
        qualification_reason=reason,
    )
    health.update(decision_status="DATA_UNTRUSTED", context_error=str(error))


def context_rejection_reason(verdict: dict) -> str | None:
    """Read a context failure even when older records retained an account-only reason."""
    reason = verdict.get("hold_reason")
    if verdict.get("decision_status") == "DATA_UNTRUSTED" and reason in (
        "context_changed",
        "bound_bank_review_expired",
        "jd_gold_quote_expired",
    ):
        return reason
    return None


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def market_snapshot(frame) -> dict:
    columns = [name for name in ("Open", "High", "Low", "Close", "Volume") if name in frame.columns]
    return {
        "columns": columns,
        "index": [str(value) for value in frame.index],
        "values": _plain(frame[columns].values.tolist()),
        "observed_by_analysis_at": utc_now().isoformat(),
        "fetch_failed": bool(frame.attrs.get("yf_fetch_failed", False)),
        "source_observation": _plain(frame.attrs.get("source_observation")),
    }


def enforce_input_health(verdict: dict, health: dict) -> None:
    reasons = []
    if health.get("price_fetch_failed") is True or health.get("has_df") is False:
        reasons.append("market_input_unavailable")
    if (health.get("market_source_observation") or {}).get("history_basis_qualified") is False:
        reasons.append("market_history_basis_unqualified")
    if health.get("macro_data_empty") is True:
        reasons.append("macro_input_unavailable")
    if "portfolio_summary" in health.get("empty_inputs", []):
        reasons.append("portfolio_input_unavailable")
    if health.get("worker_unavailable") and "worker_input_unavailable" not in reasons:
        reasons.append("worker_input_unavailable")
    if verdict.get("decision_status") == "DATA_UNTRUSTED" and not reasons:
        reasons.append(verdict.get("hold_reason") or "unqualified_input_or_output")
    if reasons:
        verdict.setdefault("_original_verdict", verdict.get("verdict"))
        verdict.setdefault("_original_alloc", verdict.get("alloc_cny"))
        no_proposal = verdict.get("proposal_available") is False
        if not no_proposal:
            verdict.setdefault(
                "raw_market_verdict",
                (verdict.get("_raw_proposal") or {}).get("verdict", verdict.get("_original_verdict")),
            )
        verdict.update(
            verdict="UNCLEAR",
            alloc_cny=0,
            confidence=0.0,
            decision_status="DATA_UNTRUSTED",
            hold_reason=verdict.get("hold_reason") if no_proposal else "incomplete_required_inputs",
        )
        health.update(decision_status="DATA_UNTRUSTED", input_errors=reasons)
    if not reasons and health.get("model_output_errors"):
        verdict.setdefault(
            "raw_market_verdict", (verdict.get("_raw_proposal") or {}).get("verdict", verdict.get("verdict"))
        )
        verdict.setdefault("_original_alloc", verdict.get("alloc_cny"))
        verdict.update(
            alloc_cny=0, decision_status="REVIEW_REQUIRED", qualification_reason="model_output_incomplete_or_invalid"
        )
        health["decision_status"] = "REVIEW_REQUIRED"
    from openinvest.core.holder_direction import (
        direction_projection,
        entry_quote_condition_declared,
        qualify_holder_direction,
    )

    prior_projection = direction_projection(verdict)  # Persistence runs health checks a second time.
    verdict.pop("holder_direction_display", None)
    account = health.get("ledger_evidence") or {}
    target = (account.get("holdings") or {}).get(health.get("target_symbol"), {})
    quantity = target.get("current_quantity", "client_recorded")
    position = health.get("position_facts") or {}
    exit_unverified = verdict.get("verdict") in ("TRIM", "SELL") and (
        account.get("status") == "unavailable"
        or quantity in ("estimated_or_proxy_unreconciled", "broker_observed_domain_unresolved")
        or str(quantity).startswith("balance_observation_")
    )
    entry_unverified = verdict.get("verdict") in ("BUY", "ACCUMULATE") and (
        account.get("status") == "unavailable" or account.get("allocation_cash_eligible") is False
    )
    # An unqualified native quote cannot support an order amount, including when a proxy price exists.
    quote_unverified = (
        bool(position)
        and verdict.get("verdict") in ("BUY", "ACCUMULATE", "TRIM", "SELL")
        and (position.get("quote") or {}).get("status") != "qualified"
    )
    hypothetical_order = health.get("hypothetical_holder") is True and verdict.get("verdict") in (
        "BUY",
        "ACCUMULATE",
        "TRIM",
        "SELL",
    )
    if not reasons and (
        exit_unverified
        or entry_unverified
        or quote_unverified
        or hypothetical_order
        or entry_quote_condition_declared(verdict)
    ):
        projection = None
        if not health.get("model_output_errors") and not health.get("cio_unclear"):
            before_account = verdict
            if prior_projection:
                # Persistence sees the account gate a second time. Verify the current evidence.
                before_account = {**verdict, "decision_status": verdict.get("before_account_gate")}
            projection = qualify_holder_direction(before_account, health)
            if projection:
                verdict["before_account_gate"] = before_account.get("decision_status", "READY")
        verdict.setdefault("_original_alloc", verdict.get("alloc_cny"))
        verdict.update(alloc_cny=0, decision_status="REVIEW_REQUIRED", account_execution_unverified=True)
        health.update(decision_status="REVIEW_REQUIRED", account_reconciliation_required=True)
        if projection:
            verdict.update(holder_direction_display=projection, qualification_reason="account_execution_only")

    if not reasons and bank_reassessment_declared(verdict):
        # The direction can explain a subsequent review. Suppress every active
        # action path until a separate decision evaluates the new posting.
        from openinvest.services.review_plans import _BANK_GOLD_SYMBOL, validate_plan

        required = verdict.get("reassessment_plan")
        raw = verdict.get("_raw_proposal") or {}
        basis = verdict.get("bank_reassessment_basis")
        symbol = health.get("target_symbol")
        try:
            valid_plan = symbol == _BANK_GOLD_SYMBOL and validate_plan(
                required, utc_now(), symbol, purpose="reassessment"
            )
        except EvidenceUnavailable:
            valid_plan = None
        if (
            not valid_plan
            or raw.get("reassessment_plan") != required
            or not bank_reassessment_direction_matches(verdict, symbol)
            or verdict.get("verdict") not in ("BUY", "ACCUMULATE", "TRIM", "SELL")
            or health.get("model_output_errors")
            or health.get("worker_unavailable")
            or health.get("cio_unclear")
            or (verdict.get("reasoning_review") or {}).get("status") != "passed"
        ):
            basis = None
        elif not basis:
            if _advice_passed(verdict):
                basis = "advice"
            elif direction_projection(verdict, personal_only=os.getenv("INVEST_TEST_ISOLATED") != "1"):
                basis = "holder"
            if basis and raw.get("verdict") != verdict.get("verdict"):
                verdict.setdefault("before_account_gate", verdict.get("decision_status"))
        verdict.setdefault("_original_alloc", verdict.get("alloc_cny"))
        verdict.update(alloc_cny=0, decision_status="REVIEW_REQUIRED", bank_reassessment_basis=basis)
        if basis:
            verdict["qualification_reason"] = "bank_posting_reassessment"
        elif verdict.get("qualification_reason") in (None, "bank_posting_reassessment", "account_execution_only"):
            verdict["qualification_reason"] = "bank_posting_reassessment_unqualified"
        verdict.pop("holder_direction_display", None)
        health["decision_status"] = "REVIEW_REQUIRED"


def bank_reassessment_declared(verdict: dict) -> bool:
    raw = verdict.get("_raw_proposal")
    return verdict.get("reassessment_plan") is not None or (
        isinstance(raw, dict) and raw.get("reassessment_plan") is not None
    )


def bank_reassessment_direction_matches(verdict, symbol):
    """A recorded defensive reduction can retain the same review-only premise."""
    from openinvest.services.review_plans import _BANK_GOLD_SYMBOL

    raw = (verdict.get("_raw_proposal") or {}).get("verdict")
    direction = verdict.get("verdict")
    return raw == direction or (
        symbol == _BANK_GOLD_SYMBOL
        and raw == verdict.get("_original_verdict") == "BUY"
        and direction == "ACCUMULATE"
        and verdict.get("_defense_downgrade") == "buy_to_accumulate"
        and verdict.get("constraint_reason") == "defense_buy_to_accumulate"
        and verdict.get("before_account_gate", verdict.get("decision_status")) == "CONSTRAINED"
    )


def _advice_passed(verdict: dict) -> bool:
    from openinvest.core.holder_direction import entry_quote_condition_declared

    return (
        verdict.get("decision_status", "READY") in ("READY", "CONSTRAINED")
        and verdict.get("verdict") not in (None, "UNCLEAR")
        and not entry_quote_condition_declared(verdict)
        and (verdict.get("reasoning_review") or {}).get("status") == "passed"
    )


def advice_qualified(verdict: dict) -> bool:
    return not bank_reassessment_declared(verdict) and _advice_passed(verdict)


def review_plan_parent_qualified(verdict: dict, purpose: str) -> bool:
    if bank_reassessment_declared(verdict):
        return (
            verdict.get("qualification_reason") == "bank_posting_reassessment"
            and verdict.get("decision_status") == "REVIEW_REQUIRED"
            and verdict.get("alloc_cny") == 0
            and (verdict.get("reasoning_review") or {}).get("status") == "passed"
            and (
                verdict.get("bank_reassessment_basis") == "advice"
                or (purpose == "reassessment" and verdict.get("bank_reassessment_basis") == "holder")
            )
        )
    return purpose != "reassessment" and advice_qualified(verdict)


def code_version() -> str:
    """Hash the actual installed code/prompts, including uncommitted local changes."""
    root = Path(__file__).resolve().parents[1]
    h = hashlib.sha256()
    for p in sorted(root.rglob("*")):
        if p.is_file() and p.suffix in (".py", ".md", ".yaml", ".yml", ".json"):
            h.update(str(p.relative_to(root)).encode())
            h.update(p.read_bytes())
    return h.hexdigest()


def config_snapshot() -> dict:
    from openinvest.core.config import load_config, get_locked
    from openinvest.utils.llm import get_llm_config_safe

    _, base_url, model, provider = get_llm_config_safe()
    return {
        "tunable": asdict(load_config(_force_reload=True)),
        "locked": [asdict(c) for c in get_locked()],
        "model_runtime": {
            "provider": provider,
            "model": model,
            "endpoint_sha256": hashlib.sha256(str(base_url).encode()).hexdigest(),
        },
        "legacy_env": {
            key: os.getenv(key)
            for key in (
                "INVEST_CIO_CONFIDENCE_CAP",
                "INVEST_ALLOC_AGGRESSIVENESS",
                "INVEST_CIO_THINKING",
                "INVEST_LLM_MAX_ATTEMPTS",
                "INVEST_LLM_BASE_DELAY",
                "INVEST_LLM_MAX_DELAY",
            )
        },
    }


def preparation_state(memory_root: Path) -> dict:
    owner = memory_root.parent if memory_root.name == "memory" else memory_root
    from openinvest.core.evidence_eligibility import context_authority_snapshot

    files = {}
    for relative in (
        "user.md",
        "strategy.md",
        "portfolio.md",
        "portfolio_history.jsonl",
        ".state/account_observation_heads.json",
        ".state/config_overrides.json",
    ):
        path = memory_root / relative
        if path.exists():
            st = path.stat()
            files["memory/" + relative] = (st.st_ino, st.st_mtime_ns, hashlib.sha256(path.read_bytes()).hexdigest())
        else:
            files["memory/" + relative] = None
    estimates = memory_root / ".evidence/tracking_estimates"
    files["tracking_estimate_receipts"] = {
        path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in sorted(estimates.glob("*.json"))
    }
    for kind in ("broker_fee_reports", "broker_fee_applications"):
        files[kind] = {
            path.name: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted((memory_root / ".evidence" / kind).glob("*.json"))
        }
    return {
        "files": files,
        "config": config_snapshot(),
        "code": code_version(),
        "context_authority": context_authority_snapshot(owner),
    }


def _write_once(path: Path, payload: dict) -> dict:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = _plain(payload)
    record = {"schema": 1, "sha256": digest(payload), "payload": payload}
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n", dir=path.parent, delete=False) as f:
            temporary = Path(f.name)
            json.dump(record, f, ensure_ascii=False, sort_keys=True, allow_nan=False)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.link(temporary, path)
    finally:
        if temporary:
            temporary.unlink(missing_ok=True)
    return record


def _plain(value):
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [_plain(v) for v in value]
    if hasattr(value, "item"):
        return _plain(value.item())
    if isinstance(value, float) and not math.isfinite(value):
        return None  # explicit unavailable numeric input, never a fabricated value
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if hasattr(value, "isoformat"):
        return value.isoformat()
    raise TypeError(f"unsupported evidence value: {type(value).__name__}")


def _validate_prior_decision(root: Path, payload: dict) -> None:
    """History may identify a previous proposal. Never treat a proposal as a fill."""
    ref = payload.get("inputs", {}).get("prior_decision_ref")
    if not ref:
        if "=== PREVIOUS COMMITTEE DIRECTION ===" in str(payload.get("inputs", {}).get("portfolio_summary", "")):
            raise EvidenceUnavailable("previous_decision_unbound")
        return
    if not isinstance(ref, dict) or not all(
        re.fullmatch(r"[0-9a-f]{32}", ref.get(key) or "") for key in ("decision_id", "context_id")
    ):
        raise EvidenceUnavailable("previous_decision_identity_invalid")
    decision_id, context_id = ref["decision_id"], ref["context_id"]
    from openinvest.core.evidence_eligibility import Eligibility

    owner = root.parent if root.name == "memory" else root
    if {"decision:" + decision_id, "context:" + context_id} & Eligibility(owner).excluded_ids():
        raise EvidenceUnavailable("previous_decision_revoked")
    record = read_sealed_record(root / ".evidence/decisions" / (decision_id + ".json"), id_field="decision_id")
    prior = record["payload"]
    if (
        record["sha256"] != ref.get("artifact_sha256")
        or prior["symbol"] != payload["symbol"]
        or prior["decision_id"] != decision_id
        or prior["context_id"] != context_id
        or ref.get("execution") != "unknown"
        or ref.get("direction") != prior["validated_proposal"].get("verdict")
        or ref.get("recorded_at") != prior.get("recorded_at")
    ):
        raise EvidenceUnavailable("previous_decision_seal_changed")
    if "historical_reasoning" in ref:
        expected = historical_native_reasoning(root, payload["symbol"], decision_id)
        if not expected or ref["historical_reasoning"] != expected:
            raise EvidenceUnavailable("previous_decision_reasoning_changed")


def _validate_context_references(memory_root: Path, payload: dict, *, own_successor_decision_id=None) -> None:
    """Current decisions recheck the exact referenced sources and sealed plans."""
    owner = memory_root.parent if memory_root.name == "memory" else memory_root
    _validate_prior_decision(memory_root, payload)
    quote = payload.get("inputs", {}).get("native_bank_quote")
    if quote is not None:
        from openinvest.core.memory_store import MemoryStore
        from openinvest.services.review_plans import _native_bank_observations

        _native_bank_observations(
            MemoryStore(memory_root), payload["symbol"], quote, now=payload["prepared_at"], evidence_mode="live"
        )
    if not payload.get("source_event_lineage_captured", True):
        raise EvidenceUnavailable("source_event_lineage_missing")
    if not payload.get("source_plan_lineage_captured", True):
        raise EvidenceUnavailable("source_plan_lineage_missing")
    versions = payload.get("source_event_versions", {})
    if not isinstance(versions, dict):
        raise EvidenceUnavailable("invalid_source_event_versions")
    if versions:
        from openinvest.db.event_store import EventStore
        from openinvest.services.source_reporting import event_version_binding

        path = owner / "db/events.db"
        if not path.exists():
            raise EvidenceUnavailable("referenced_source_database_missing")
        index = EventStore(str(path), readonly=True)
        try:
            for eid, version in versions.items():
                if not event_version_binding(index, eid, version)["allowed"]:
                    raise EvidenceUnavailable("referenced_source_changed_or_unqualified")
        finally:
            index.conn.close()
    expected_states = payload.get("source_plan_states")
    if expected_states is not None and expected_states != _capture_plan_states(
        memory_root, payload, own_successor_decision_id=own_successor_decision_id
    ):
        raise EvidenceUnavailable("referenced_plan_changed_after_prepare")
    refs = payload.get("inputs", {}).get("source_plan_refs", [])
    if not isinstance(refs, list) or len(refs) > 16:
        raise EvidenceUnavailable("invalid_source_plan_refs")
    if refs:
        from openinvest.core.memory_store import MemoryStore
        from openinvest.services.review_plans import plan_qualification

        store = MemoryStore(memory_root)
        for ref in refs:
            ident = ref.get("plan_id")
            if not re.fullmatch(r"[a-f0-9]{32}", ident or ""):
                raise EvidenceUnavailable("invalid_source_plan_id")
            record = read_sealed_record(memory_root / ".evidence/review_plans" / f"{ident}.json", id_field="plan_id")
            if record.get("sha256") != ref.get("artifact_sha256"):
                raise EvidenceUnavailable("referenced_plan_seal_changed")
            plan = record["payload"]
            if not plan_qualification(store, payload["symbol"], plan, purpose=plan["purpose"])["allowed"]:
                raise EvidenceUnavailable("referenced_plan_parent_unqualified")


def _capture_plan_states(
    memory_root: Path, payload: dict, *, frozen_states=None, own_successor_decision_id=None
) -> dict:
    inputs = payload.get("inputs", {})
    refs = inputs.get("source_plan_refs", [])
    rendered_bindings = inputs.get("source_plan_bindings")
    if not isinstance(refs, list) or len(refs) > 16:
        raise EvidenceUnavailable("invalid_source_plan_refs")
    if rendered_bindings is not None and (
        not isinstance(rendered_bindings, list) or len(rendered_bindings) != len(refs)
    ):
        raise EvidenceUnavailable("invalid_rendered_plan_bindings")
    if not refs:
        return {}
    from openinvest.core.memory_store import MemoryStore
    from openinvest.services.review_plans import (
        _key,
        _notice_binding,
        _plan_payload,
        canonical_spec,
        plan_qualification,
    )

    store = MemoryStore(memory_root)
    result = {}
    for ref in refs:
        ident = ref.get("plan_id")
        if not re.fullmatch(r"[a-f0-9]{32}", ident or ""):
            raise EvidenceUnavailable("invalid_source_plan_id")
        envelope = read_sealed_record(memory_root / ".evidence/review_plans" / f"{ident}.json", id_field="plan_id")
        if envelope.get("sha256") != ref.get("artifact_sha256"):
            raise EvidenceUnavailable("referenced_plan_seal_changed")
        original = envelope["payload"]
        symbol, purpose = payload["symbol"], original["purpose"]
        if "parent_reasoning_sha256" in ref:
            reasoning = historical_native_reasoning(memory_root, symbol, original.get("evidence_id"))
            if reasoning is None or digest(reasoning) != ref["parent_reasoning_sha256"]:
                raise EvidenceUnavailable("plan_parent_reasoning_changed")
        current = store.state_get(_key(symbol, purpose)) or {}
        if current.get("plan_id") != ident:
            frozen = payload.get("source_plan_snapshots", {}).get(ident)
            # Submission still requires the live plan. Only a published decision
            # can recheck the plan it consumed after registering its own replacement.
            if (
                not own_successor_decision_id
                or not isinstance(frozen, dict)
                or current.get("state") != "active"
                or current.get("evidence_id") != own_successor_decision_id
                or current.get("replaces_plan_id") != ident
                or not plan_qualification(store, symbol, current, purpose=purpose)["allowed"]
            ):
                raise EvidenceUnavailable("referenced_plan_changed_during_preparation")
            current = {**original, **frozen}
        if current.get("state") == "retired_audit_only" or digest(canonical_spec(current["spec"])) != digest(
            canonical_spec(original["spec"])
        ):
            raise EvidenceUnavailable("referenced_plan_changed_during_preparation")
        if rendered_bindings is not None and _notice_binding(current) not in rendered_bindings:
            # A trigger after rendering cannot be substituted into the frozen
            # proof for a prompt that only showed an active plan.
            raise EvidenceUnavailable("rendered_plan_changed_during_preparation")
        material = {**_plan_payload(current), "spec": canonical_spec(current["spec"]), "state": current.get("state")}
        snapshot = {"state": current.get("state"), "changed_at": current.get("changed_at")}
        if frozen_states is not None or ident in payload.get("source_plan_snapshots", {}):
            material["changed_at"] = snapshot["changed_at"]
        if "trigger_observation" in current:
            qualification = plan_qualification(store, symbol, current, purpose=purpose)
            if not qualification["allowed"]:
                raise EvidenceUnavailable("referenced_plan_trigger_unqualified")
            material["trigger_observation"] = current["trigger_observation"]
            snapshot["trigger_observation"] = current["trigger_observation"]
        if frozen_states is not None:
            frozen_states[ident] = snapshot
        result[ident] = digest(material)
    return result


def _referenced_audit_records(owner: Path, payload: dict) -> dict:
    """Preserve existence/negative lineage of used automatic audit records."""
    from openinvest.core.evidence_eligibility import Eligibility, source_artifact_ids, _inert_auto_audit

    gate = Eligibility(owner)
    gate.excluded_ids()
    path = owner / "integrity/eligibility.json"
    registry = json.loads(path.read_text()).get("artifacts", {}) if path.exists() else {}
    versions = payload.get("source_event_versions", {})
    ids = set()
    if versions:
        database = owner / "db/events.db"
        connection = connect_sqlite_reader(database)
        try:
            for eid, version in versions.items():
                ids.add("event:" + eid)
                row = connection.execute(
                    "SELECT payload_json FROM event_versions WHERE event_id=? AND id=?", (eid, version)
                ).fetchone()
                if not row:
                    raise ValueError("referenced_event_version_missing")
                event = json.loads(row[0])
                from openinvest.services.source_reporting import metadata

                for source in event.get("sources", []):
                    ids.update(
                        source_artifact_ids(
                            metadata(source) if "provenance_json" in source else source.get("raw_meta") or {}
                        )
                    )
                support = event.get("reporting_support") or {}
                if support.get("observation_id"):
                    ids.add("backend_observation:" + support["observation_id"])
        finally:
            connection.close()
    # Snapshot dependencies of the actually retained source, not all unrelated
    # registry rows. Additional negative ancestry is checked by the full closure.
    pending = list(ids)
    seen = set()
    while pending:
        ident = pending.pop()
        if ident in seen:
            continue
        seen.add(ident)
        value = registry.get(ident)
        if value and not ident.startswith("event:"):
            pending.extend(value.get("parents", []))
    return {
        ident: registry[ident] for ident in seen if ident in registry and _inert_auto_audit(ident, registry[ident])
    }


def _check_referenced_audits(owner: Path, expected: dict, *, policy=None) -> None:
    if not isinstance(expected, dict):
        raise EvidenceUnavailable("invalid_referenced_audits")
    if not expected:
        return
    if policy is None:
        path = owner / "integrity/eligibility.json"
        state = json.loads(path.read_text()).get("artifacts", {}) if path.exists() else {}
    else:
        if policy.root != owner.resolve():
            raise ValueError("audit policy belongs to a different ledger")
        state = policy.snapshot[0] if policy.snapshot is not None else {}
    for ident, before in expected.items():
        now = state.get(ident)
        if not isinstance(now, dict) or not set(before.get("parents", [])) <= set(now.get("parents", [])):
            raise EvidenceUnavailable("referenced_audit_lineage_removed")
        if not ident.startswith("event:") and now.get("sha256") != before.get("sha256"):
            raise EvidenceUnavailable("referenced_source_snapshot_changed")


def _sequence_path(root, symbol):
    return Path(root) / ".evidence" / "analysis_order" / (digest(symbol) + ".json")


def _read_order(path):
    if not path.exists():
        return {"next": 0}
    envelope = read_sealed_record(path, payload_key="state")
    state = envelope["state"]
    if (
        type(state.get("next")) is not int
        or state["next"] < 0
        or ("head" in state and not isinstance(state["head"], dict))
    ):
        raise EvidenceIntegrityError("analysis_order_integrity_failure")
    return state


def _save_order(path, state):
    from openinvest.core.memory_store import _atomic_write_text

    _atomic_write_text(path, json.dumps({"state": state, "sha256": digest(state)}))


def _next_generation(root, symbol):
    from openinvest.core.memory_store import _file_lock

    path = _sequence_path(root, symbol)
    with _file_lock(path):
        state = _read_order(path)
        state["next"] += 1
        _save_order(path, state)
        return state["next"]


def _publish_generation(root, symbol, context_id, decision_id, eligible):
    from openinvest.core.memory_store import _file_lock

    if not isinstance(context_id, str) or not re.fullmatch(r"[a-f0-9]{32}", context_id):
        return
    path = Path(root) / ".evidence/contexts" / (context_id + ".json")
    if not path.exists():
        return  # Legacy/diagnostic calls without a prepared context cannot replace a current decision.
    envelope = read_sealed_record(path, id_field="context_id")
    context = envelope["payload"]
    if context["symbol"] != symbol:
        raise ValueError("invalid_decision_generation_context")
    generation = context.get("analysis_generation")
    if generation is None:
        return
    key = digest(
        {
            k: context.get(k)
            for k in (
                "inputs",
                "account_evidence_fingerprint",
                "source_event_versions",
                "documents",
                "context_authority",
                "source_plan_states",
                "referenced_audit_records",
                "config_sha256",
                "code_version",
            )
        }
    )
    path = _sequence_path(root, symbol)
    with _file_lock(path):
        state = _read_order(path)
        if type(generation) is not int or not 0 < generation <= state["next"]:
            raise ValueError("invalid_analysis_generation")
        head = state.get("head") or {}
        if generation < head.get("generation", 0):
            return
        if not eligible and head.get("eligible") and head.get("inputs") == key:
            head["generation"] = (
                generation  # An unsuccessful retry of identical facts does not invalidate a sound result.
            )
        else:
            head = {"generation": generation, "decision_id": decision_id, "inputs": key, "eligible": eligible}
        state["head"] = head
        _save_order(path, state)


def _check_bound_native_request_deadlines(inputs, symbol, clock, memory_root):
    from openinvest.services.review_plans import _BANK_GOLD_SYMBOL

    if symbol != _BANK_GOLD_SYMBOL:
        return
    for request in inputs.get("trigger_requests", ()):
        if "valid_until" not in request:
            continue
        deadline = request["valid_until"]
        if type(deadline) not in (int, float) or not math.isfinite(deadline) or request.get("symbol") != symbol:
            raise EvidenceUnavailable("bound bank review deadline unverified; prepare again")
        if clock.timestamp() >= deadline:
            raise BankReviewWindowExpired("bound bank review window ended; prepare again with current evidence")
        if request.get("bank_cost_review") is True:
            from openinvest.core.memory_store import MemoryStore
            from openinvest.services.bank_cost_opportunity import request_current
            from openinvest.services.position_facts import qualified_bank_entry_cost

            if not request_current(
                MemoryStore(memory_root), request.get("source_notification_id"), now=clock
            ) or not qualified_bank_entry_cost(
                inputs.get("position_facts") or {}, inputs.get("market_reference") or {}
            ):
                raise EvidenceUnavailable("bound bank cost review no longer has qualified evidence; prepare again")


def prepare_context(
    memory_root: Path, symbol: str, inputs: dict, *, model: str = "unknown", expected_state: dict | None = None
) -> dict:
    owner = memory_root.parent if memory_root.name == "memory" else memory_root
    if (owner / "integrity/restore_pending.json").exists():
        raise ValueError("DATA_UNTRUSTED: restored financial state requires reconciliation")
    if expected_state is not None:
        from openinvest.core.evidence_eligibility import context_authority_compatible

        current_state = preparation_state(memory_root)
        if any(
            current_state[key] != expected_state.get(key) for key in ("files", "config", "code")
        ) or not context_authority_compatible(
            owner,
            expected_state.get("context_authority") or {},
            current_state["context_authority"],
            native_bank_quote=inputs.get("native_bank_quote"),
        ):
            raise ValueError("DATA_UNTRUSTED: inputs or eligibility changed during preparation; prepare again")
    from openinvest.services.agent_queue import pending_committee_items

    covered = {r["request_id"] for r in inputs.get("trigger_requests", [])}
    if any(
        set(group["request_ids"]) - covered
        for group in pending_committee_items(memory_root=memory_root)
        if group["symbol"] == symbol
    ):
        raise ValueError("DATA_UNTRUSTED: pending risk causes are not covered by these inputs; prepare again")
    context_id = uuid.uuid4().hex
    config = config_snapshot()
    from openinvest.services.ledger_evidence import store_source_status
    from openinvest.core.memory_store import MemoryStore

    ledger_evidence = store_source_status(MemoryStore(Path(memory_root)))
    from openinvest.core.evidence_eligibility import context_authority_snapshot

    payload = {
        "context_id": context_id,
        "symbol": symbol,
        "prepared_at": utc_now().isoformat(),
        "code_version": code_version(),
        "config": config,
        "config_sha256": digest(config),
        "declared_model": model,
        "inputs": _plain(inputs),
        "source_event_versions": dict(getattr(inputs.get("event_brief"), "event_versions", {})),
        "source_event_lineage_captured": hasattr(inputs.get("event_brief"), "event_versions")
        or not inputs.get("event_brief"),
        "source_plan_lineage_captured": "=== EXISTING REVIEW PLAN ==="
        not in str(inputs.get("portfolio_summary") or "")
        or bool(inputs.get("source_plan_refs")),
        "account_evidence_fingerprint": ledger_evidence.get("content_sha256"),
        "origin": "synthetic" if os.getenv("INVEST_TEST_ISOLATED") == "1" else "prospective",
        "availability_evidence": "captured_before_inference",
        "historical_vintage_reconstructed": False,
        "eligibility_version": _eligibility_version(
            owner
        ),  # raw forensic/legacy version; not the context authority test
        "context_authority": context_authority_snapshot(owner),
        "documents": {
            name: (Path(memory_root) / f"{name}.md").read_text()
            for name in ("user", "strategy", "portfolio")
            if (Path(memory_root) / f"{name}.md").exists()
        },
    }
    prepared_at = datetime.fromisoformat(payload["prepared_at"])
    _check_bound_native_request_deadlines(inputs, symbol, prepared_at, memory_root)
    _validate_native_bank_close(memory_root, symbol, inputs, prepared_at)
    _validate_jd_gold_market_quote(inputs, symbol, prepared_at)
    # Capture may include explicitly unbound reports for analysis/audit. It
    # never grants current advice: load_context enforces all references before
    # a decision can be persisted/reused as qualified.
    payload["analysis_generation"] = _next_generation(memory_root, symbol)
    plan_snapshots = {}
    payload["source_plan_states"] = _capture_plan_states(Path(memory_root), payload, frozen_states=plan_snapshots)
    if plan_snapshots:
        payload["source_plan_snapshots"] = plan_snapshots
    payload["referenced_audit_records"] = _referenced_audit_records(owner, payload)
    _write_once(Path(memory_root) / ".evidence/contexts" / f"{context_id}.json", payload)
    return payload


def _eligibility_version(owner: Path) -> dict:
    return {
        name: hashlib.sha256((owner / "integrity" / name).read_bytes()).hexdigest()
        if (owner / "integrity" / name).exists()
        else None
        for name in ("eligibility.json", "exclusions.jsonl")
    }


def _validate_native_bank_tape(
    memory_root: Path, tape_id: str, symbol: str, valid_until: datetime, *, as_of, holiday_candidate_id=None
) -> dict:
    """Recheck the exact loaded bank tape, even if a later authority snapshot agrees."""
    from openinvest.core.evidence_eligibility import Eligibility

    owner = memory_root.parent if memory_root.name == "memory" else memory_root
    try:
        tape = json.loads((owner / "integrity/native-bank-tape.json").read_text())
        matches = (
            tape["symbol"] == symbol.upper()
            and tape_id == "native_bank_tape:" + digest(tape)
            and datetime.fromisoformat(tape["valid_until"]) == valid_until
        )
    except FileNotFoundError as exc:
        raise EvidenceUnavailable("referenced_bank_tape_changed_or_unqualified; prepare again") from exc
    if not matches or not Eligibility(owner).allows(tape_id, tape, "advice"):
        raise EvidenceUnavailable("referenced_bank_tape_changed_or_unqualified; prepare again")
    if "holiday_bridge" in tape or holiday_candidate_id is not None:
        from openinvest.core.memory_store import MemoryStore
        from openinvest.services.native_bank_tape import verified_holiday_bridge

        if (
            holiday_candidate_id is None
            or verified_holiday_bridge(MemoryStore(memory_root), tape, as_of) != holiday_candidate_id
        ):
            raise EvidenceUnavailable("referenced_bank_holiday_bridge_changed_or_unqualified; prepare again")
    return tape


def _validate_native_bank_close(memory_root, symbol, inputs, prepared_at, *, tape=None):
    reference = inputs.get("market_reference")
    if not isinstance(reference, dict):
        return
    from openinvest.services.review_plans import _BANK_GOLD_SYMBOL
    from openinvest.utils.market_observation import utc_time

    proof = reference.get("native_bank_close_proof")
    observed = utc_time(reference.get("asof"))
    taipei = timezone(timedelta(hours=8))
    completed_today = (
        symbol.upper() == _BANK_GOLD_SYMBOL
        and observed is not None
        and reference.get("freshness") == "completed_session_reference"
        and observed.astimezone(taipei).date() == prepared_at.astimezone(taipei).date()
    )
    if proof is None and not completed_today:
        return
    if (
        not completed_today
        or not isinstance(proof, str)
        or not re.fullmatch(r"[a-f0-9]{64}", proof)
        or inputs.get("native_bank_quote") is not None
        or reference.get("is_fresh") is not False
        or reference.get("scope") != "market_snapshot_not_position_quote"
    ):
        raise EvidenceUnavailable("same-day bank close reference is unverified; prepare again")
    from openinvest.core.memory_store import MemoryStore
    from openinvest.services.native_bank_tape import verified_same_day_close

    if tape is None:
        expiry = utc_time(inputs.get("native_bank_tape_valid_until"))
        tape = _validate_native_bank_tape(
            memory_root,
            inputs.get("native_bank_tape_id"),
            symbol,
            expiry,
            as_of=prepared_at,
            holiday_candidate_id=inputs.get("native_bank_holiday_candidate_id"),
        )
    last = tape["quotes"][-1]
    midpoint = (Decimal(str(last["bid"])) + Decimal(str(last["ask"]))) / 2
    if (
        observed != utc_time(last["observed_at"])
        or reference.get("price") != float(midpoint)
        or verified_same_day_close(MemoryStore(Path(memory_root)), tape, prepared_at) != proof
    ):
        raise EvidenceUnavailable("same-day bank close proof changed or unqualified; prepare again")


def _validate_jd_gold_market_quote(inputs, symbol, prepared_at):
    quote = inputs.get("jd_gold_market_quote")
    if quote is None:
        return
    from openinvest.services.jd_gold_quote import PRODUCT, jd_gold_quote_brief, validate_jd_gold_quote

    asset = inputs.get("asset") or inputs.get("target")
    market = inputs.get("market_data")
    if (
        symbol != "GC=F"
        or not isinstance(asset, dict)
        or asset.get("gold_review_product") != PRODUCT
        or not isinstance(market, str)
        or validate_jd_gold_quote(quote, as_of=prepared_at) is None
        or jd_gold_quote_brief(quote) not in market
    ):
        raise EvidenceUnavailable("JD public gold observation or its market rendering is unverified")


def _decision_jd_quote_deadline(context, verdict):
    """Identify a market citation whose sealed source requires the fresh JD posting."""
    inputs = context["inputs"]
    quote = inputs.get("jd_gold_market_quote")
    if quote is None:
        return None
    from openinvest.services.jd_gold_quote import MAX_QUOTE_AGE, jd_gold_current_source_text, jd_gold_quote_brief

    market = inputs["market_data"]
    source_sha256 = hashlib.sha256(market.encode()).hexdigest()
    brief = jd_gold_quote_brief(quote)
    remaining_sources = market.split(brief)
    current_spans = []
    for source in filter(None, jd_gold_current_source_text(quote)):
        start = brief.index(source)
        current_spans.append((start, start + len(source)))
    receipt = (verdict.get("scenario_validation") or {}).get("market_citation_validation") or {}
    if receipt.get("status") != "bound" or receipt.get("context_ref") != context["context_id"]:
        return None
    for citation in receipt.get("citations", []):
        excerpt = citation.get("source_quote")
        if (
            citation.get("source_id") == "market"
            and citation.get("context_ref") == context["context_id"]
            and citation.get("source_sha256") == source_sha256
            and isinstance(excerpt, str)
            and excerpt
            and excerpt in brief
            and all(excerpt not in source for source in remaining_sources)
        ):
            for match in re.finditer(re.escape(excerpt), brief):
                if any(match.start() < end and match.end() > start for start, end in current_spans):
                    return datetime.fromisoformat(quote["observed_at"]) + MAX_QUOTE_AGE
    return None


_ANY_RESEARCH_BUNDLE = object()


def load_context(
    memory_root: Path,
    context_id: str,
    symbol: str,
    *,
    now: datetime | None = None,
    max_age: timedelta = timedelta(hours=6),
    allow_new_requests: bool = False,
    _own_successor_decision_id: str | None = None,
    expected_research_bundle_ref=_ANY_RESEARCH_BUNDLE,
) -> dict:
    if not re.fullmatch(r"[a-f0-9]{32}", context_id or ""):
        raise EvidenceUnavailable("missing or invalid context_id; prepare the committee first")
    path = Path(memory_root) / ".evidence/contexts" / f"{context_id}.json"
    record = read_sealed_record(path, id_field="context_id")
    payload = record["payload"]
    clock = now or utc_now()
    age = clock - datetime.fromisoformat(payload["prepared_at"])
    if payload["context_id"] != context_id or payload["symbol"] != symbol or age < timedelta(0) or age > max_age:
        raise EvidenceUnavailable("context expired or belongs to another request")
    inputs = payload["inputs"]
    _check_bound_native_request_deadlines(inputs, symbol, clock, memory_root)
    quote = inputs.get("native_bank_quote")
    if quote is not None:
        from openinvest.utils.market_observation import native_bank_posting_deadline

        observed = quote.get("observed_at") if isinstance(quote, dict) else None
        if clock >= native_bank_posting_deadline(observed):
            raise EvidenceUnavailable("live bank quote window ended; prepare again with current evidence")
    tape_id = inputs.get("native_bank_tape_id")
    holiday_candidate_id = inputs.get("native_bank_holiday_candidate_id")
    has_tape_ref = (
        tape_id is not None
        or inputs.get("native_bank_tape_valid_until") is not None
        or holiday_candidate_id is not None
    )
    if has_tape_ref:
        expiry = inputs.get("native_bank_tape_valid_until")
        if expiry is None:
            raise EvidenceUnavailable("bank quote evidence expiry unverified; prepare again")
        if not isinstance(expiry, str):
            raise EvidenceIntegrityError("sealed bank tape expiry must be an ISO-8601 timestamp")
        try:
            valid_until = datetime.fromisoformat(expiry)
        except ValueError as exc:
            raise EvidenceIntegrityError("sealed bank tape expiry must be an ISO-8601 timestamp") from exc
        if valid_until.utcoffset() is None:
            raise EvidenceIntegrityError("sealed bank tape expiry requires a timezone")
        if clock >= valid_until:
            raise EvidenceUnavailable("bank quote evidence expired; prepare again")
    if digest(payload["config"]) != digest(config_snapshot()):
        raise EvidenceUnavailable("configuration changed after prepare; prepare again")
    if payload["code_version"] != code_version():
        raise EvidenceUnavailable("decision code changed after prepare; prepare again")
    owner = memory_root.parent if memory_root.name == "memory" else memory_root
    research = payload["inputs"].get("research_view")
    expected_ref_supplied = expected_research_bundle_ref is not _ANY_RESEARCH_BUNDLE
    if expected_ref_supplied and expected_research_bundle_ref != (research or {}).get("bundle_ref"):
        raise EvidenceUnavailable("research bundle does not match the requested context")
    risk = (research or {}).get("descriptive_risk")
    if research is not None and research["bundle_ref"] is None:
        from openinvest.services.chronos_cache import CHRONOS_CACHE_SOURCE

        # The interval is frozen with the committee context. It carries no bundle rights.
        if (research.get("source") != CHRONOS_CACHE_SOURCE or research.get("symbol") != symbol
                or research.get("trade_authorized") is not False or research["parameters"] != {}):
            raise EvidenceIntegrityError("shared descriptive risk cannot carry research authority")
    elif research is not None and (research["parameters"] or risk or expected_ref_supplied):
        from openinvest.core.committee.evidence import research_for_symbol
        from openinvest.services.research_bundle import resolve_research_view

        # Latest authority must still qualify the original point in time and the
        # submission. A corrected review date cannot retroactively justify a prompt.
        cutoffs = [clock]
        prepared_as_of = datetime.fromisoformat(research["as_of"])
        if (research["parameters"] or risk) and prepared_as_of != clock:
            cutoffs.insert(0, prepared_as_of)
        for cutoff in cutoffs:
            current = research_for_symbol(
                resolve_research_view(research["bundle_ref"], cutoff, "advice", root=owner), symbol
            )
            if any(current["parameters"].get(key) != field for key, field in research["parameters"].items()):
                raise EvidenceUnavailable("research parameters expired or lost eligibility after prepare")
            if risk and current.get("descriptive_risk") != risk:
                raise EvidenceUnavailable("descriptive risk expired or lost source eligibility after prepare")
        # A fresh request also needs any newly qualified fields.
        if expected_ref_supplied and any(
            current.get(key) != research.get(key) for key in ("parameters", "descriptive_risk", "status", "reason")
        ):
            raise EvidenceUnavailable("research view changed since the cached decision")
    if "context_authority" in payload:
        from openinvest.core.evidence_eligibility import context_authority_compatible, context_authority_snapshot

        referenced_ids = {
            parent
            for record in payload.get("referenced_audit_records", {}).values()
            for parent in record.get("parents", [])
        }
        for record in payload.get("source_plan_snapshots", {}).values():
            quote = (record.get("trigger_observation") or {}).get("quote")
            if isinstance(quote, dict):
                referenced_ids.add("native_bank_quote:" + digest(quote))
        if not context_authority_compatible(
            owner,
            payload["context_authority"],
            context_authority_snapshot(owner),
            native_bank_quote=inputs.get("native_bank_quote"),
            referenced_ids=referenced_ids,
        ):
            raise EvidenceUnavailable("evidence authority changed after prepare; prepare again")
        _check_referenced_audits(owner, payload.get("referenced_audit_records", {}))
    elif payload.get("eligibility_version") != _eligibility_version(owner):
        raise EvidenceUnavailable("evidence eligibility changed after prepare; prepare again")
    prepared_at = datetime.fromisoformat(payload["prepared_at"])
    tape = (
        _validate_native_bank_tape(
            memory_root, tape_id, symbol, valid_until, as_of=prepared_at, holiday_candidate_id=holiday_candidate_id
        )
        if has_tape_ref
        else None
    )
    _validate_native_bank_close(memory_root, symbol, inputs, prepared_at, tape=tape)
    _validate_jd_gold_market_quote(inputs, symbol, datetime.fromisoformat(payload["prepared_at"]))
    if inputs.get("native_bank_intraday_quotes") is not None:
        from openinvest.core.memory_store import MemoryStore
        from openinvest.services.native_bank_capture import validate_published_bank_prefix

        validate_published_bank_prefix(MemoryStore(Path(memory_root)), inputs, as_of=payload["prepared_at"])
    _validate_context_references(Path(memory_root), payload, own_successor_decision_id=_own_successor_decision_id)
    if (owner / "integrity/restore_pending.json").exists():
        raise EvidenceUnavailable("restored financial state requires reconciliation")
    for name, content in payload.get("documents", {}).items():
        if (Path(memory_root) / f"{name}.md").read_text() != content:
            raise EvidenceUnavailable("portfolio or user constraints changed after prepare; prepare again")
    from openinvest.services.ledger_evidence import store_source_status
    from openinvest.core.memory_store import MemoryStore

    ledger_evidence = store_source_status(MemoryStore(Path(memory_root)))
    if (
        payload.get("account_evidence_fingerprint") is None
        or ledger_evidence.get("content_sha256") is None
        or payload.get("account_evidence_fingerprint") != ledger_evidence.get("content_sha256")
    ):
        raise EvidenceUnavailable("account evidence changed after prepare; prepare again")
    from openinvest.services.agent_queue import pending_committee_items

    prepared = datetime.fromisoformat(payload["prepared_at"])
    for group in pending_committee_items(memory_root=memory_root):
        if (
            not allow_new_requests
            and group["symbol"] == symbol
            and any(datetime.fromisoformat(r["queued_at"]) > prepared for r in group["requests"])
        ):
            raise EvidenceUnavailable("new risk request arrived after prepare; prepare fresh inputs")
    return payload


def _bank_decision_clocks(inputs, final, completed_at):
    """Seal the clock of each proposed review against the exact prepared posting."""
    from openinvest.calc.decision_clock import DecisionClock
    from openinvest.utils.market_observation import native_bank_posting_deadline, utc_time

    quote = inputs["native_bank_quote"]
    published = datetime.fromisoformat(quote["observed_at"])
    received = datetime.fromisoformat(quote["received_at"])
    quote_expiry = native_bank_posting_deadline(published)
    evaluation = inputs.get("forecast_evaluation") or {}
    assessment = final.get("market_assessment")
    endpoint = None
    if isinstance(assessment, dict) and evaluation and assessment.get("forecast_target") == evaluation["target"]:
        endpoint = utc_time(evaluation.get("forecast_endpoint"))
    reviews = {name: utc_time(plan.get("expires_at"))
               for name in ("review_plan", "risk_review_plan", "reassessment_plan")
               if isinstance(plan := final.get(name), dict) and plan}
    # Even an assessment without a review plan retains its original quote clock.
    return {name: DecisionClock(source_published_at=published, system_visible_at=received,
                                decision_completed_at=completed_at, quote_expires_at=quote_expiry,
                                review_expires_at=expiry, forecast_endpoint=endpoint).as_dict()
            for name, expiry in (reviews or {"market_assessment": None}).items()}


def record_decision(
    memory_root: Path,
    symbol: str,
    raw: dict,
    final: dict,
    health: dict,
    *,
    context_id: str | None = None,
    historical: bool = False,
    defer_generation: bool = False,
    prepared_context: dict | None = None,
) -> dict:
    recorded_at = utc_now()
    final.pop("jd_gold_quote_valid_until", None)
    if prepared_context is not None and not historical:
        try:
            _check_bound_native_request_deadlines(prepared_context["inputs"], symbol, recorded_at, memory_root)
            jd_deadline = _decision_jd_quote_deadline(prepared_context, final)
            if jd_deadline is not None:
                if recorded_at > jd_deadline:
                    raise JdGoldQuoteExpired("Cited JD public gold quote expired; prepare again with current evidence")
                final["jd_gold_quote_valid_until"] = jd_deadline.isoformat()
        except EvidenceUnavailable as exc:
            reject_decision_context(final, health, exc)
    decision_id = uuid.uuid4().hex
    payload = {
        "decision_id": decision_id,
        "symbol": symbol,
        "recorded_at": recorded_at.isoformat(),
        "historical": historical,
        "origin": "synthetic"
        if os.getenv("INVEST_TEST_ISOLATED") == "1"
        else ("retrospective" if historical else "prospective"),
        "context_id": context_id,
        "raw_proposal": raw,
        "validated_proposal": final,
        "input_health": health,
        "code_version": code_version(),
        "config": config_snapshot(),
        "execution": "unknown",
        "judgment_outcome": "unmatured",
        "source_validity": "pending_review",
        "allowed_uses": ["audit"],
    }
    if prepared_context is not None and prepared_context["inputs"].get("native_bank_quote") is not None:
        payload["decision_clocks"] = _bank_decision_clocks(prepared_context["inputs"], final, recorded_at)
    record = _write_once(Path(memory_root) / ".evidence/decisions" / f"{decision_id}.json", payload)
    if not historical and not defer_generation:
        _activate_sealed_decision(memory_root, record)
    return {
        "decision_id": decision_id,
        "evidence_sha256": record["sha256"],
        "context_id": context_id,
        "code_version": payload["code_version"],
    }


def _activate_sealed_decision(root, record):
    from openinvest.core.holder_direction import direction_projection

    payload = record["payload"]
    final = payload["validated_proposal"]
    _publish_generation(
        root,
        payload["symbol"],
        payload.get("context_id"),
        payload["decision_id"],
        bool(
            advice_qualified(final)
            or direction_projection(final, personal_only=True)
            or review_plan_parent_qualified(final, "reassessment")
        ),
    )


def seal_decision_transcript(root, evidence, text, *, publish):
    """Finish both immutable artifacts before activating a decision for readers."""
    did = evidence["decision_id"]
    if not re.fullmatch("[a-f0-9]{32}", did):
        raise ValueError("invalid_decision_id")
    record = read_sealed_record(root / ".evidence/decisions" / (did + ".json"), id_field="decision_id")
    if record["payload"].get("decision_id") != did or record["sha256"] != evidence["evidence_sha256"]:
        raise ValueError("decision_transcript_binding_failed")
    path = root / ".evidence/transcripts" / (did + ".md")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8", newline="\n") as stream:
        stream.write(text)
        stream.flush()
        os.fsync(stream.fileno())
    _write_once(path.with_suffix(".json"), {"text": text})
    if publish:
        _activate_sealed_decision(root, record)
    return path


def _pending_risk_status(memory_root: Path, symbol: str, context: dict, *, now=None) -> str:
    """Recheck exact, unpublished downside causes that have yet to reach the request queue."""
    from contextlib import closing

    from openinvest.core.memory_store import MemoryStore
    from openinvest.db.event_store import EventStore
    from openinvest.services.notification_outbox import _opportunity_event_bound
    from openinvest.services.review_plans import plan_notice_current

    store = MemoryStore(memory_root)
    outbox = store.data_root / "db/notification_outbox.sqlite"
    if not outbox.exists():
        return "clear"
    now = (now or utc_now()).timestamp()
    event_path = store.data_root / "db/events.db"
    inputs = context["inputs"]
    covered_plans = inputs.get("source_plan_bindings") or []
    covered_events = context.get("source_event_versions") or {}
    market_risks = []
    with sqlite_reader(outbox) as db:
        if db is None:
            return "clear"
        rows = db.execute(
            """
            SELECT n.id, n.category, n.payload
            FROM notifications n JOIN followups f ON f.notification_id=n.id
            WHERE n.category IN ('market_risk', 'plan_review') AND n.created<=? AND n.expires>?
              AND f.status IN ('pending', 'preparing', 'dispatching', 'verification_required', 'unknown')
        """,
            (now, now),
        ).fetchall()
    for ident, category, raw in rows:
        payload = json.loads(raw)
        followup = payload.get("followup") or {}
        if ident != payload.get("notification_id") or symbol not in followup.get("symbols", []):
            continue
        deadline = followup.get("valid_until")
        if deadline is not None and (type(deadline) not in (int, float) or deadline <= now):
            continue
        if category == "plan_review":
            if (
                payload.get("plan_symbol") == symbol
                and payload.get("plan_causes")
                and any(
                    plan.get("purpose") == "risk" and plan not in covered_plans
                    for plan in payload.get("plan_bindings", [])
                )
                and plan_notice_current(store, payload)
            ):
                return "qualified_unaddressed"
            continue
        routes = followup.get("event_symbols") or {}
        for event in payload.get("events", []):
            event_id = event.get("event_id")
            if (
                event_id in followup.get("event_ids", [])
                and event.get("stance") == "risk"
                and (symbol in routes.get(event_id, []) if routes else symbol in event.get("affected_symbols", []))
            ):
                market_risks.append(event)

    if market_risks:
        if not event_path.exists():
            return "unavailable"
        index = EventStore(str(event_path), readonly=True)
        try:
            index.conn.execute("BEGIN")
            for event in market_risks:
                current = index.get_event_with_sources(event["event_id"])
                if current is None and index.get_event(event["event_id"], purpose="audit") is None:
                    return "unavailable"  # A routed event may still be awaiting initial indexing.
                if (
                    current
                    and type(current.get("_version_id")) is int
                    and current["_version_id"] > 0
                    and covered_events.get(event["event_id"]) != current["_version_id"]
                    and _opportunity_event_bound(index, event, current)
                ):
                    return "qualified_unaddressed"
        finally:
            index.conn.close()
    return "clear"


def current_decision(
    memory_root: Path,
    health: dict,
    symbol: str,
    *,
    verdict: dict | None = None,
    expected_model: str | None = None,
    transcript: str | None = None,
    allow_pending_requests: bool = False,
    purpose: str = "execution",
    expected_context: str | None = None,
    expected_research_bundle_ref=_ANY_RESEARCH_BUNDLE,
) -> bool:
    """A historical record is readable, but only bound current inputs qualify as a cache."""
    try:
        decision_id = health.get("decision_id", "")
        if not isinstance(decision_id, str) or not re.fullmatch(r"[a-f0-9]{32}", decision_id):
            return False
        record = read_sealed_record(
            memory_root / ".evidence/decisions" / f"{decision_id}.json", id_field="decision_id"
        )
        payload = record["payload"]
        if (
            payload["symbol"] != symbol
            or payload.get("decision_id") != decision_id
            or (expected_context is not None and payload.get("context_id") != expected_context)
            or purpose not in ("execution", "display", "completion", "prior_context")
        ):
            return False
        final = payload["validated_proposal"]
        from openinvest.core.holder_direction import direction_projection, native_entry_quote_condition

        projection = (
            direction_projection(final, personal_only=True)
            if purpose in ("display", "completion", "prior_context")
            else None
        )
        projected = bool(projection)
        pending_reassessment = purpose in ("completion", "prior_context") and review_plan_parent_qualified(
            final, "reassessment"
        )
        bank_entry_direction = projected and "entry_cost_condition" in projection
        if projected and purpose != "prior_context":
            from openinvest.utils.market_observation import utc_time

            expiry = utc_time(final["holder_direction_display"].get("market_valid_until"))
            if expiry is None or utc_now() > expiry:
                return False
        if not (advice_qualified(final) or projected or pending_reassessment):
            return False
        input_health = payload.get("input_health") or {}
        if (
            final.get("decision_status") == "DATA_UNTRUSTED"
            or (final.get("decision_status") == "REVIEW_REQUIRED" and not (projected or pending_reassessment))
            or final.get("verdict") == "UNCLEAR"
            or input_health.get("decision_status") == "DATA_UNTRUSTED"
            or input_health.get("worker_unavailable")
            or input_health.get("input_errors")
            or input_health.get("cio_unclear")
        ):
            return False
        sealed_text = read_sealed_record(memory_root / ".evidence/transcripts" / f"{decision_id}.json")
        canonical_text = sealed_text["payload"]["text"]
        if (memory_root / ".evidence/transcripts" / f"{decision_id}.md").read_text() != canonical_text:
            raise EvidenceIntegrityError("decision transcript integrity check failed")
        if transcript is not None and transcript != canonical_text:
            return False
        if verdict is not None and "cio_memo" in verdict:
            from openinvest.core.decision_ledger import parse_committee_text

            if verdict["cio_memo"] != parse_committee_text(canonical_text).get("cio_memo"):
                return False
        if purpose == "prior_context":
            original = read_sealed_record(
                memory_root / ".evidence/contexts" / (payload["context_id"] + ".json"), id_field="context_id"
            )
            # Check the prior record for lineage only, without reviving it as current advice.
            context = load_context(
                memory_root,
                payload["context_id"],
                symbol,
                now=datetime.fromisoformat(original["payload"]["prepared_at"]),
                allow_new_requests=True,
                _own_successor_decision_id=decision_id,
                expected_research_bundle_ref=expected_research_bundle_ref,
            )
        else:
            now = utc_now()
            context = load_context(
                memory_root,
                payload["context_id"],
                symbol,
                now=now,
                _own_successor_decision_id=decision_id,
                expected_research_bundle_ref=expected_research_bundle_ref,
            )
            jd_deadline = _decision_jd_quote_deadline(context, final)
            if jd_deadline is not None and now > jd_deadline:
                return False
        entry_ask_cap = entry_book_cost = None
        if projected and "entry_quote_condition" in projection:
            inputs = context["inputs"]
            posting, market = inputs.get("native_bank_quote"), inputs.get("market_reference")
            if posting != input_health.get("native_bank_quote") or market != input_health.get("market_reference"):
                return False
            expected = native_entry_quote_condition(posting, market, cutoff=context["prepared_at"])
            if expected is None or expected != projection["entry_quote_condition"]:
                return False
            entry_ask_cap = expected["ask"]
        if bank_entry_direction:
            from openinvest.services.position_facts import bank_entry_cost_from_posting
            from openinvest.utils.market_observation import native_bank_posting_deadline, utc_time

            inputs = context["inputs"]
            position, market = inputs.get("position_facts"), inputs.get("market_reference")
            posting = inputs.get("native_bank_quote")
            if (
                not isinstance(position, dict)
                or not isinstance(market, dict)
                or not isinstance(posting, dict)
                or position != input_health.get("position_facts")
                or market != input_health.get("market_reference")
                or context.get("account_evidence_fingerprint")
                != (input_health.get("ledger_evidence") or {}).get("content_sha256")
            ):
                return False
            comparison = bank_entry_cost_from_posting(position, posting, market)
            observed = utc_time(posting.get("observed_at"))
            if (
                not comparison
                or comparison.get("pre_fee_relation") != "below"
                or comparison != position.get("bank_entry_cost")
                or observed is None
                or utc_time(projection.get("market_valid_until")) != native_bank_posting_deadline(observed)
            ):
                return False
            entry_book_cost = Decimal(str(position["cost"]["value"]))
        if purpose == "display" and (entry_ask_cap is not None or entry_book_cost is not None):
            from openinvest.core.memory_store import MemoryStore
            from openinvest.services.review_plans import NativeBankQuoteUnavailable, load_approved_native_bank_quote
            from openinvest.utils.market_observation import utc_time

            try:
                latest = load_approved_native_bank_quote(MemoryStore(memory_root), symbol, now=now)
            except (FileNotFoundError, NativeBankQuoteUnavailable):
                latest = None  # Only a qualified newer posting can invalidate the sealed observation.
            if latest is not None:
                if utc_time(latest["observed_at"]) >= utc_time(posting["observed_at"]):
                    latest_ask = latest["ask"]
                    if entry_ask_cap is not None and latest_ask > entry_ask_cap:
                        return False
                    if entry_book_cost is not None and Decimal(str(latest_ask)) >= entry_book_cost:
                        return False
        head = _read_order(_sequence_path(memory_root, symbol)).get("head")
        if (head and head.get("decision_id") != decision_id) or (
            context.get("analysis_generation") is not None and not head
        ):
            return False
        if not allow_pending_requests:
            from openinvest.services.agent_queue import pending_committee_items

            covered = {r["request_id"] for r in context["inputs"].get("trigger_requests", [])}
            if any(
                set(group["request_ids"]) - covered
                for group in pending_committee_items(memory_root=memory_root)
                if group["symbol"] == symbol
            ):
                return False
            amount = final.get("alloc_cny")
            sized_action = (
                final.get("verdict") in ("BUY", "ACCUMULATE", "TRIM", "SELL")
                and type(amount) in (int, float)
                and amount != 0
            )
            strict_risk_check = sized_action or bank_entry_direction
            projected_addition = projected and final.get("verdict") in ("BUY", "ACCUMULATE")
            if strict_risk_check or projected_addition:
                risk_status = _pending_risk_status(memory_root, symbol, context)
                if risk_status == "qualified_unaddressed" or (strict_risk_check and risk_status != "clear"):
                    return False
        if expected_model and context.get("declared_model") != expected_model:
            return False
        if verdict is not None:
            for key in set(payload["validated_proposal"]) & set(verdict):
                actual, expected = verdict.get(key), payload["validated_proposal"].get(key)
                if key == "confidence" and isinstance(expected, (int, float)) and actual == round(expected, 2):
                    continue
                if actual != expected:
                    return False
        return True
    except (FileNotFoundError, EvidenceUnavailable):
        return False


def current_plan_decision(memory_root, symbol):
    """Read the execution-qualified head and its sealed research binding."""
    head = _read_order(_sequence_path(memory_root, symbol)).get("head") or {}
    if not current_decision(memory_root, head, symbol):
        return None
    return read_sealed_record(memory_root / ".evidence/decisions" / (head["decision_id"] + ".json"),
                              id_field="decision_id")["payload"]


def latest_plan_research_ref(memory_root, symbol):
    """Read the latest sealed research binding for risk display, independent of advice."""
    head = _read_order(_sequence_path(memory_root, symbol)).get("head")
    if not head:
        return None
    decision = read_sealed_record(memory_root / ".evidence/decisions" / (head["decision_id"] + ".json"),
                                  id_field="decision_id")["payload"]
    context = read_sealed_record(memory_root / ".evidence/contexts" / (decision["context_id"] + ".json"),
                                 id_field="context_id")["payload"]
    if decision["symbol"] != symbol or context["symbol"] != symbol:
        raise EvidenceIntegrityError("action plan research binding belongs to a different symbol")
    research = context["inputs"].get("research_view")
    return research["bundle_ref"] if research else None


def latest_display_decision(memory_root, symbol, *, for_continuation=False):
    """Current, account-scoped facts for continuing a previous analysis."""
    head = _read_order(_sequence_path(memory_root, symbol)).get("head") or {}
    did = head.get("decision_id")
    if not current_decision(
        memory_root,
        {"decision_id": did},
        symbol,
        purpose="prior_context" if for_continuation else "display",
        allow_pending_requests=for_continuation,
    ):
        return None
    record = read_sealed_record(Path(memory_root) / ".evidence/decisions" / (did + ".json"), id_field="decision_id")
    payload = record["payload"]
    final = payload["validated_proposal"]
    result = {
        "decision_id": did,
        "context_id": payload["context_id"],
        "direction": final["verdict"],
        "execution": "unknown",
        "artifact_sha256": record["sha256"],
        "recorded_at": payload["recorded_at"],
    }
    if bank_reassessment_declared(final):
        result["direction_status"] = "awaiting_bank_posting_reassessment"
    if for_continuation and symbol != "GC=F":
        reasoning = historical_native_reasoning(Path(memory_root), symbol, did)
        if reasoning:
            result["historical_reasoning"] = reasoning
    return result


def publish_current_file(root, symbol, decision_id, path, text, *, archive=None):
    """Late workers can finish their immutable evidence without replacing newer public files."""
    from openinvest.core.memory_store import _file_lock, _atomic_write_text

    order = _sequence_path(root, symbol)
    with _file_lock(order):
        head = _read_order(order).get("head")
        if head and head.get("decision_id") != decision_id:
            return False
        if archive:
            archive(path)
        _atomic_write_text(path, text)
        return True
