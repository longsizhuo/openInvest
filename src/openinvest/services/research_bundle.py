"""Public, version-pinned research distribution and local point-in-time qualification.

A static publisher serves one Ed25519-signed JSON object per universe/version.
Only explicit downloads contact it. The local authority file pins the publisher,
compatible versions, current revocations and independently reviewed field grants.
"""
from __future__ import annotations

from datetime import datetime, timezone
from hashlib import sha256
import json
import math
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from pydantic import BaseModel, ConfigDict, Field, model_validator
import requests

from openinvest.core import decision_evidence
from openinvest.core.evaluation_protocol import timestamp
from openinvest.core.evidence_eligibility import Eligibility
from openinvest.core.memory_store import _atomic_write_text, _file_lock
from openinvest.paths import INVEST_ROOT

Id = Annotated[str, Field(pattern=r'^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$')]
Symbol = Annotated[str, Field(pattern=r'^[A-Z0-9^][A-Z0-9.:^=_/-]{0,63}$')]
Hash = Annotated[str, Field(pattern=r'^[0-9a-f]{64}$')]
Metric = Literal['annualized_volatility', 'factor_score', 'target_weight']

# Units and numerical domains belong to the consumer's schema, not the publisher.
METRICS = {
    'annualized_volatility': ('descriptive_risk', 'fraction_per_sqrt_year', 0, math.inf),
    'factor_score': ('predictive', 'normalized_score', -1, 1),
    'target_weight': ('predictive', 'fraction', 0, 1),
}


class _Record(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, allow_inf_nan=False)


class _Selector(_Record):
    universe_id: Id
    version: Id


class _Reference(_Selector):
    sha256: Hash


class _Field(_Record):
    kind: Literal['descriptive_risk', 'predictive']
    unit: str
    values: Annotated[dict[Symbol, float], Field(min_length=1)]


class _Payload(_Selector):
    schema_version: Annotated[int, Field(ge=1, le=1)]
    author: Id
    feature_version: Id
    universe_version: Id
    currency: Annotated[str, Field(pattern=r'^[A-Z]{3}$')]
    price_basis: Literal['raw_close', 'adjusted_close']
    training_cutoff: str
    data_available_at: str
    first_available_at: str
    effective_at: str
    expires_at: str
    rollback_version: Id | None
    protocol_sha256: Hash
    parent_hashes: Annotated[dict[Annotated[str, Field(pattern=r'^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$')], Hash], Field(min_length=1)]
    fields: Annotated[dict[Metric, _Field], Field(min_length=1)]

    @model_validator(mode='after')
    def check_semantics(self):
        times = [timestamp(value) for value in (self.training_cutoff, self.data_available_at,
                 self.first_available_at, self.effective_at, self.expires_at)]
        if times != sorted(times) or times[-2] == times[-1]:
            raise ValueError('invalid release chronology')
        if self.version == self.rollback_version:
            raise ValueError('rollback_version points to this release')
        for metric, field in self.fields.items():
            kind, unit, low, high = METRICS[metric]
            if (field.kind, field.unit) != (kind, unit) or not all(low <= v <= high for v in field.values.values()):
                raise ValueError(f'invalid kind, unit or value for {metric}')
            if metric == 'target_weight' and math.fsum(field.values.values()) > 1 + 1e-12:
                raise ValueError('total target_weight exceeds one')
        return self


class _Envelope(_Record):
    payload: dict
    signature: Annotated[str, Field(pattern=r'^[0-9a-f]{128}$')]


class _Approval(_Record):
    reviewed_at: str
    reviewers: dict[Literal['engineering', 'data', 'statistics'], Id]

    def covers(self, field: _Field, release: _Payload, as_of: datetime) -> bool:
        required = ('data',) if field.kind == 'descriptive_risk' else ('engineering', 'data', 'statistics')
        people = {self.reviewers.get(role) for role in required}
        return (timestamp(release.data_available_at) <= timestamp(self.reviewed_at) <= as_of
                and None not in people and release.author not in people
                and len(people) == len(required))


class _Authority(_Record):
    origin: str
    public_key: Hash  # Raw 32-byte Ed25519 public key, in hex.
    universes: dict[Id, Id]
    feature_version: Id
    revoked_sha256: list[Hash]
    approvals: dict[Hash, dict[Metric, _Approval]]


def _as_of(value: datetime | str) -> datetime:
    if isinstance(value, str):
        return timestamp(value)
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError('as_of requires an explicit timezone')
    return value.astimezone(timezone.utc)


def _authority(root: Path) -> _Authority:
    return _Authority.model_validate_json((root / 'integrity/research_authority.json').read_bytes())


def _unique_keys(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError('duplicate JSON key in research bundle')
    return result


def _verified(raw: bytes, selector: _Selector, authority: _Authority) -> tuple[_Payload, str]:
    envelope = _Envelope.model_validate(json.loads(raw.decode('utf-8'), object_pairs_hook=_unique_keys))
    canonical = json.dumps(envelope.payload, ensure_ascii=False, sort_keys=True, separators=(',', ':'),
                           allow_nan=False).encode()
    try:
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(authority.public_key)).verify(
            bytes.fromhex(envelope.signature), canonical)
    except InvalidSignature as exc:
        raise ValueError('research bundle signature verification failed') from exc
    payload = _Payload.model_validate(envelope.payload)
    if (payload.universe_id, payload.version) != (selector.universe_id, selector.version):
        raise ValueError('signed universe/version differs from requested bundle')
    return payload, sha256(canonical).hexdigest()


def _download(origin: str, relative: str) -> bytes:
    if Path(origin).is_absolute():
        return (Path(origin) / relative).read_bytes()
    url = urlsplit(origin)
    if url.scheme != 'https' or not url.hostname or url.username is not None or url.query or url.fragment:
        raise ValueError('research origin must be a public HTTPS base URL or absolute mirror directory')
    # Preparing the public GET directly keeps local .netrc identities and session cookies off the wire.
    request = requests.Request('GET', f'{origin.rstrip("/")}/{relative}').prepare()
    with requests.Session() as session:
        transport = session.merge_environment_settings(request.url, {}, None, None, None)
        response = session.send(request, timeout=15, allow_redirects=False, **transport)
    if response.status_code != 200:
        raise ValueError(f'research bundle GET returned HTTP {response.status_code}')
    return response.content


def get_research_bundle(universe_id: str, as_of: datetime | str, version: str, *, root: Path = INVEST_ROOT) -> dict:
    """Fetch the whole public release into the local immutable cache and return its pinned reference."""
    at = _as_of(as_of)
    selector = _Selector(universe_id=universe_id, version=version)
    authority = _authority(root)
    if universe_id not in authority.universes:
        raise ValueError('unknown public universe')
    relative = f'{universe_id}/{version}.json'
    raw = _download(authority.origin, relative)
    payload, content_hash = _verified(raw, selector, authority)
    if at < timestamp(payload.first_available_at):
        raise ValueError('research bundle was not yet available at as_of')
    path = root / 'research_bundles' / relative
    with _file_lock(path):
        if path.exists():
            _, pinned_hash = _verified(path.read_bytes(), selector, authority)
            if content_hash != pinned_hash:
                raise ValueError('immutable research bundle version conflict')
        else:
            _atomic_write_text(path, raw.decode('utf-8'))
    return {**selector.model_dump(), 'sha256': content_hash}


def resolve_research_view(bundle_ref: dict, as_of: datetime | str, use: str, *, root: Path = INVEST_ROOT) -> dict:
    """Re-read local integrity and eligibility for every use; never contact the publisher."""
    if use not in {'audit', 'evaluate', 'advice'}:
        raise ValueError('unknown research use')
    at = _as_of(as_of)
    ref = _Reference.model_validate(bundle_ref)
    authority = _authority(root)
    path = root / 'research_bundles' / ref.universe_id / f'{ref.version}.json'
    payload, content_hash = _verified(path.read_bytes(), ref, authority)
    if ref.sha256 != content_hash:
        raise ValueError('research bundle reference digest mismatch')
    view = {**payload.model_dump(exclude={'fields', 'author', 'schema_version', 'universe_id', 'version'}),
            'bundle_ref': ref.model_dump(), 'as_of': at.isoformat(), 'use': use, 'status': 'available',
            'assets': {}, 'fields': {}, 'shadow': {}}
    evidence = Eligibility(root)
    denied = evidence.excluded_ids()
    protocol_id = f'research_protocol:{payload.protocol_sha256}'
    hashes = {content_hash, payload.protocol_sha256, *payload.parent_hashes.values()}
    if (hashes.intersection(authority.revoked_sha256) or hashes.intersection(denied)
            or denied.intersection(payload.parent_hashes) or protocol_id in denied or f'research_bundle:{content_hash}' in denied):
        reason = 'revoked'
    elif authority.universes.get(ref.universe_id) != payload.universe_version or authority.feature_version != payload.feature_version:
        reason = 'incompatible_version'
    elif at < timestamp(payload.first_available_at):
        reason = 'not_yet_available'
    elif at < timestamp(payload.effective_at):
        reason = 'not_yet_effective'
    elif at >= timestamp(payload.expires_at):
        reason = 'expired'
    elif use == 'advice' and at > decision_evidence.utc_now():
        reason = 'future_advice_as_of'
    elif use != 'audit' and not evidence.allows_digests(
        [(protocol_id, payload.protocol_sha256), *payload.parent_hashes.items()], use,
        as_of=at, excluded_hashes=set(authority.revoked_sha256),
    ):
        reason = 'parent_unqualified'
    else:
        reason = None
    if reason:
        return {**view, 'status': 'unavailable', 'reason': reason}

    grants = authority.approvals.get(content_hash, {})
    for metric, field in payload.fields.items():
        grant = grants.get(metric)
        approved = grant is not None and grant.covers(field, payload, at)
        if use == 'advice' and not approved:
            continue
        values = view['assets'] if approved and use != 'audit' else view['shadow']
        view['fields'][metric] = {'kind': field.kind, 'unit': field.unit}
        for symbol, number in field.values.items():
            values.setdefault(symbol, {})[metric] = number
    return view
