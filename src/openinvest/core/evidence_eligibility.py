"""Content-bound eligibility for derived evidence, shared by every reader.

Missing provenance is not a wrong prediction. Unknown, synthetic and revoked
artifacts remain inspectable for audit, but cannot silently enter advice or
learning. The registry is administrative state, never an LLM output field.
"""
from __future__ import annotations

import hashlib
import json
import re
from collections import deque
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from datetime import datetime
from typing import Any, Collection, Iterable, Mapping

USES = frozenset({"advice", "learn", "evaluate", "publish"})
_MODEL_SCOPE = ContextVar("evidence_model_scope", default=None)


class EvidenceUnavailable(ValueError):
    """An expected eligibility rejection: evidence is absent, revoked, superseded or stale."""


class EvidenceIntegrityError(ValueError):
    """A governance failure must not masquerade as a valid empty retrieval."""


@contextmanager
def model_scope(model_era: str):
    token = _MODEL_SCOPE.set(model_era.strip().lower())
    try:
        yield
    finally:
        _MODEL_SCOPE.reset(token)


def runtime_scope() -> dict:
    from openinvest.core.decision_evidence import code_version, config_snapshot
    from openinvest.utils.llm import get_llm_config_safe, reasoning_by_agent
    model = _MODEL_SCOPE.get()
    if model is None:
        model = "agent:unknown" if reasoning_by_agent() else f"direct:{get_llm_config_safe()[2] or 'unknown'}"
    return {"code_version": code_version(), "config_sha256": digest(config_snapshot()), "model_era": model.lower()}


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def read_sealed_record(path: Path, *, payload_key: str = "payload", id_field: str | None = None) -> dict:
    """Read a stored hash envelope. Missing files and OS failures retain their original exceptions."""
    try:
        record = json.loads(path.read_bytes())
    except (ValueError, RecursionError) as exc:
        raise EvidenceIntegrityError(f"invalid sealed evidence encoding: {path.name}") from exc
    if not isinstance(record, dict) or not isinstance(record.get(payload_key), dict):
        raise EvidenceIntegrityError(f"invalid sealed evidence envelope: {path.name}")
    try:
        actual = digest(record[payload_key])
    except (ValueError, RecursionError) as exc:
        raise EvidenceIntegrityError(f"invalid sealed evidence payload: {path.name}") from exc
    if actual != record.get("sha256"):
        raise EvidenceIntegrityError(f"evidence integrity check failed: {path.name}")
    if id_field is not None and record[payload_key].get(id_field) != path.stem:
        raise EvidenceIntegrityError(f"sealed evidence identity mismatch: {path.name}")
    return record


def insight_payload(slug: str, metadata: Mapping[str, Any], body: str) -> dict:
    """Canonical content shared by MD and SQLite; score/timestamps are not provenance."""
    return {
        "kind": "insight", "slug": slug, "asset": metadata.get("asset"),
        "title": metadata.get("title", body.strip().splitlines()[0].lstrip("# ") if body.strip() else slug),
        "body": body.strip(), "hit_rate": metadata.get("hit_rate"),
        "sample_count": metadata.get("sample_count", metadata.get("count")),
        "source_score": metadata.get("source_score", metadata.get("score")),
    }


def candidate_payload(candidate: Mapping[str, Any]) -> dict:
    return {k: v for k, v in candidate.items() if k not in {"score", "legacy_score_gate_passed"}}


def source_artifact_ids(metadata: Mapping[str, Any]) -> set[str]:
    return {prefix + str(metadata[key]) for key, prefix in (
        ("source_snapshot_id", "source_snapshot:"),
        ("source_observation_id", "source_observation:"),
        ("response_sha256", "source_response:"),
        ("response_capture_id", "source_capture:"),
        ("collector_code_sha256", "collector_version:"),
        ("collector_capture_id", "adapter_capture:"),
    ) if metadata.get(key)}


class Eligibility:
    def __init__(self, root: Path, *, consent_checker=None):
        self.root = Path(root)
        self.directory = self.root / "integrity"
        self.consent_checker = consent_checker

    def excluded_ids(self) -> set[str]:
        """Exclusions also apply to raw SQL/vector recall and survive DB restore."""
        path = self.directory / "exclusions.jsonl"
        if not path.exists() and not (self.directory / "eligibility.json").exists():
            return set()
        try:
            rows = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
            if any(not isinstance(row,dict) or not isinstance(row.get("artifact_id"),str) or not row["artifact_id"] for row in rows):
                raise ValueError("invalid exclusion row")
            excluded = {row["artifact_id"] for row in rows}
            if any(not isinstance(key, str) or not key for key in excluded):
                raise ValueError("invalid exclusion id")
            registry_path = self.directory / "eligibility.json"
            registry = json.loads(registry_path.read_text()) if registry_path.exists() else {"schema":1,"artifacts":{}}
            if not isinstance(registry,dict) or registry.get("schema") != 1 or not isinstance(registry.get("artifacts"),dict):
                raise ValueError("invalid eligibility registry structure")
            artifacts = registry["artifacts"]
            children = {}
            for key, value in artifacts.items():
                if (not isinstance(key,str) or not key or not isinstance(value,dict)
                        or not isinstance(value.get("parents",[]),list)
                        or any(not isinstance(parent,str) or not parent for parent in value.get("parents",[]))):
                    raise ValueError("invalid parent lineage structure")
                if value.get("deleted") is True or value.get("research_participation")=="revoked":
                    excluded.add(key)
                for parent in value.get('parents',[]):
                    children.setdefault(parent,[]).append(key)
            pending = deque(excluded)
            while pending:
                for child in children.get(pending.popleft(),()):
                    if child not in excluded:
                        excluded.add(child)
                        pending.append(child)
            return excluded
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as e:
            raise EvidenceIntegrityError("DATA_UNTRUSTED: exclusion ledger unavailable") from e

    def _state(self) -> tuple[dict, set[str]]:
        """Reload revocations on every read, including after an old DB restore."""
        registry = json.loads((self.directory / "eligibility.json").read_text())
        if registry.get("schema") != 1 or not isinstance(registry.get("artifacts"), dict):
            raise ValueError("invalid eligibility registry")
        exclusions = self.directory / "exclusions.jsonl"
        revoked = set()
        # Registry explicitly requires its exclusion ledger; missing is not empty.
        if not exclusions.exists():
            raise ValueError("missing exclusion ledger")
        for line in exclusions.read_text().splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            if not isinstance(row.get("artifact_id"), str) or not row["artifact_id"]:
                raise ValueError("invalid exclusion record")
            revoked.add(row["artifact_id"])
        return registry["artifacts"], revoked

    def allows(self, artifact_id: str, payload: Any, use: str) -> bool:
        if use == "audit":
            return True
        try:
            expected_hash = digest(payload)
        except (ValueError, TypeError, RecursionError):
            return False
        return self.allows_digests([(artifact_id, expected_hash)], use)

    def allows_digest(self, artifact_id: str, content_sha256: str, use: str) -> bool:
        """Validate a previously sealed source hash with the same rules as a batch."""
        if use == "audit":
            return True
        if not isinstance(content_sha256, str) or len(content_sha256) != 64:
            return False
        return self.allows_digests([(artifact_id, content_sha256)], use)

    def allows_digests(self, references: Iterable[tuple[str, str]], use: str, *, as_of: datetime | None = None,
                       excluded_hashes: Collection[str] = (), excluded_ids: Collection[str] = ()) -> bool:
        """Qualify content references and ancestors against the same current registry and exclusions."""
        if use == "audit":
            return True
        if use not in USES:
            return False
        try:
            artifacts, revoked = self._state()
            revoked = revoked.union(excluded_ids)

            def check(key: str, expected_hash: str, visiting: set[str]) -> bool:
                if key in revoked or expected_hash in revoked or key in visiting or expected_hash in excluded_hashes:
                    return False
                record = artifacts.get(key)
                if not isinstance(record, dict):
                    return False
                allowed=record.get("allowed_uses")
                if not isinstance(allowed,list) or any(not isinstance(value,str) or value not in (USES|{"audit"}) for value in allowed):
                    return False
                if (record.get("source_validity") != "valid"
                        or record.get("origin") not in ("prospective", "verified_point_in_time", "derived")
                        or use not in record.get("allowed_uses", [])
                        or not record.get("review_id") or not record.get("reviewed_at")
                        or record.get("deleted") or record.get("research_participation") == "revoked"
                        or not isinstance(record.get("sha256"), str)
                        or len(record["sha256"]) != 64):
                    return False
                if record.get("hosted") and record.get("research_participation") != "active":
                    return False
                if record.get("hosted") and (self.consent_checker is None or not self.consent_checker(record)):
                    return False
                if as_of is not None and datetime.fromisoformat(record["reviewed_at"]) > as_of:
                    return False
                if record["sha256"] != expected_hash:
                    return False
                if use == "advice" and (key.startswith("insight:") or key == "derived:confidence_lookup" or record.get("scope")):
                    current_scope=runtime_scope()
                    model=current_scope.get("model_era","").partition(":")[2]
                    if model in ("","unknown","none") or record.get("scope") != current_scope:
                        return False
                # Outcomes deliberately do not select eligibility: valid wrong
                # predictions are essential negative samples.
                parents = record.get("parents")
                if not isinstance(parents, list):
                    return False
                hashes = record.get("parent_hashes", {})
                if parents and (not isinstance(hashes, dict) or set(hashes) != set(parents)):
                    return False
                if parents and any(not isinstance(value,str) or len(value)!=64 or any(c not in "0123456789abcdef" for c in value) for value in hashes.values()):
                    return False
                if record.get("origin") == "derived" and not parents:
                    return False
                return all(isinstance(parent, str) and check(parent, hashes.get(parent), visiting | {key})
                           for parent in parents)

            return all(check(key, expected_hash, set()) for key, expected_hash in references)
        except (OSError, ValueError, TypeError, KeyError, RecursionError):
            return False

    def allows_insight(self, slug: str, metadata: Mapping[str, Any], body: str,
                       use: str = "advice") -> bool:
        return self.allows(f"insight:{slug}", insight_payload(slug, metadata, body), use)

    def revoke(self, artifact_id: str, reason: str) -> None:
        """Append-only exclusions live outside the replaceable DB/memory trees."""
        from datetime import datetime, timezone
        from openinvest.core.memory_store import append_jsonl, _file_lock
        self.directory.mkdir(parents=True, exist_ok=True)
        with _file_lock(self.directory / "governance"):
            append_jsonl(self.directory / "exclusions.jsonl", {
                "artifact_id": artifact_id, "reason": reason,
                "recorded_at": datetime.now(timezone.utc).isoformat(),
            })

    def record_audit_lineage(self, artifact_id: str, payload: Any, parents: set[str]) -> None:
        """Record negative lineage without granting source, advice or learning approval."""
        self.record_audit_lineages([(artifact_id, payload, parents)])

    def record_audit_lineages(self, entries: Iterable[tuple[str, Any, set[str]]]) -> None:
        """Publish one acquisition batch under the existing governance locks."""
        from openinvest.core.memory_store import _file_lock, _atomic_write_text

        prepared = [(key, digest(payload), parents) for key, payload, parents in entries]
        if not prepared:
            return
        self.directory.mkdir(parents=True, exist_ok=True)
        path = self.directory / "eligibility.json"
        with _file_lock(self.directory / "governance"), _file_lock(path):
            exclusions = self.directory / "exclusions.jsonl"
            if not exclusions.exists():
                if path.exists():
                    raise EvidenceIntegrityError("DATA_UNTRUSTED: missing exclusion ledger")
                exclusions.touch()
            artifacts, _ = self._state() if path.exists() else ({}, set())
            changed = False
            for key, fingerprint, parents in prepared:
                previous = artifacts.get(key, {})
                lineage = sorted(set(previous.get("parents", [])) | (parents - {key}))
                if previous.get("sha256") == fingerprint and previous.get("parents") == lineage:
                    continue
                artifacts[key] = {
                    **previous, "sha256": fingerprint, "parents": lineage, "origin": "unverified",
                    "source_validity": "pending_review", "allowed_uses": ["audit"],
                }
                changed = True
            if changed:
                _atomic_write_text(path, json.dumps({"schema": 1, "artifacts": artifacts}, ensure_ascii=False))

    def derive(self, artifact_id: str, payload: Any, parents: dict[str, Any]) -> None:
        """Publish a deterministic projection only from explicitly reviewed parents."""
        from datetime import datetime, timezone
        from openinvest.core.memory_store import _file_lock, _atomic_write_text
        if not parents or not all(self.allows(key, value, "publish") for key, value in parents.items()):
            raise ValueError("unqualified publication parents")
        path = self.directory / "eligibility.json"
        with _file_lock(self.directory / "governance"), _file_lock(path):
            artifacts, revoked = self._state()
            if artifact_id in revoked or any(key in revoked for key in parents):
                raise ValueError("publication was revoked")
            if any(artifacts[key]["sha256"] != digest(value) for key, value in parents.items()):
                raise ValueError("publication parent changed during validation")
            uses = set.intersection(*(set(artifacts[key]["allowed_uses"]) for key in parents))
            artifacts[artifact_id] = {
                "sha256": digest(payload), "source_validity": "valid", "origin": "derived",
                "judgment_outcome": "not_inferred_from_profit", "allowed_uses": sorted(uses),
                "parents": list(parents), "review_id": "derived:" + digest([artifacts[key]["review_id"] for key in parents]),
                "parent_hashes": {key: digest(value) for key, value in parents.items()},
                "reviewed_at": datetime.now(timezone.utc).isoformat(),
            }
            scopes = [artifacts[key].get("scope") for key in parents]
            if scopes and scopes[0] and all(scope == scopes[0] for scope in scopes):
                artifacts[artifact_id]["scope"] = scopes[0]
            _atomic_write_text(path, json.dumps({"schema": 1, "artifacts": artifacts}, ensure_ascii=False, indent=2))


_AUTO_AUDIT_PREFIXES = ('event:', 'source_snapshot:', 'backend_observation:')
_AUTO_AUDIT_KEYS = {'sha256', 'parents', 'origin', 'source_validity', 'allowed_uses'}


def _inert_auto_audit(key, record):
    return (key.startswith(_AUTO_AUDIT_PREFIXES) and set(record) == _AUTO_AUDIT_KEYS
            and record.get('origin') == 'unverified' and record.get('source_validity') == 'pending_review'
            and record.get('allowed_uses') == ['audit']
            and isinstance(record.get('sha256'), str) and len(record['sha256']) == 64
            and all(c in '0123456789abcdef' for c in record['sha256']))


def context_authority_snapshot(root: Path) -> dict:
    """Version effective rights, not routine acquisition/audit activity.

    Compute the negative closure on the complete graph before omitting inert
    auto-audit records. Other artifact schemas and all permission-bearing or
    withdrawn records remain fully versioned. Learning publication continues
    to use its separate, unchanged consent/version contract.
    """
    from openinvest.core.memory_store import _file_lock
    root = Path(root); gate = Eligibility(root)
    registry = gate.directory / 'eligibility.json'; exclusions = gate.directory / 'exclusions.jsonl'
    if not registry.exists() and not exclusions.exists():
        return {'schema': 'context_authority_v1', 'artifacts': {}, 'denied': []}
    with _file_lock(gate.directory / 'governance'):
        denied = gate.excluded_ids()  # validates the complete graph, including audit parents
        state = json.loads(registry.read_text()) if registry.exists() else {'artifacts': {}}
        artifacts = {key: value for key, value in state['artifacts'].items()
                     if key in denied or not _inert_auto_audit(key, value)}
    return {'schema': 'context_authority_v1', 'artifacts': artifacts, 'denied': sorted(denied)}



def context_authority_compatible(root: Path, before: dict, after: dict, *,
                                 native_bank_quote=None, referenced_ids=()) -> bool:
    """Allow unrelated new local quote grants without masking authority changes."""
    if before == after:
        return True
    if (not isinstance(native_bank_quote, dict)
            or before.get("schema") != "context_authority_v1"
            or after.get("schema") != before["schema"]
            or before.get("denied") != after.get("denied")):
        return False
    from openinvest.services.review_plans import _BANK_GOLD_SOURCE, _BANK_GOLD_SYMBOL

    if (native_bank_quote.get("source_id") != _BANK_GOLD_SOURCE
            or native_bank_quote.get("symbol") != _BANK_GOLD_SYMBOL or native_bank_quote.get("origin") != "live"):
        return False
    current, previous = after["artifacts"], before["artifacts"]
    quote_id = "native_bank_quote:" + digest(native_bank_quote)
    if quote_id not in previous or any(current.get(key) != record for key, record in previous.items()):
        return False
    new_ids = current.keys() - previous.keys()
    if not new_ids or new_ids & set(referenced_ids):
        return False
    gate = Eligibility(root)
    for key in new_ids:
        match = re.fullmatch(r"native_bank_quote:([a-f0-9]{64})", key)
        record = current[key]
        if (not match or record.get("origin") not in ("prospective", "verified_point_in_time")
                or record.get("hosted") or record.get("parents") != [] or record.get("scope")
                or not gate.allows_digest(key, match[1], "advice")):
            return False
    # A separately granted receipt may enter the live pointer during this
    # interval. An actual new posting still warrants rereading the market.
    path = gate.directory / "native-bank-quote.json"
    try:
        if not path.exists():
            return True
        from datetime import datetime, timezone
        from openinvest.utils.market_observation import utc_time

        live = json.loads(path.read_text())
        if not isinstance(live, dict):
            return False
        recorded_posting = {key: value for key, value in native_bank_quote.items() if key != "received_at"}
        current_posting = {key: value for key, value in live.items() if key != "received_at"}
        observed, received = utc_time(live.get("observed_at")), utc_time(live.get("received_at"))
        return (current_posting == recorded_posting and observed is not None and received is not None
                and observed <= received <= datetime.now(timezone.utc)
                and gate.allows("native_bank_quote:" + digest(live), live, "advice"))
    except (OSError, ValueError, TypeError):
        return False
