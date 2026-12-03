"""Build an immutable, signed local mirror release from a point-in-time public close archive."""
from __future__ import annotations

from dataclasses import asdict
from hashlib import sha256
from importlib.metadata import version as package_version
import json
from pathlib import Path
from typing import Annotated, Literal

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import load_pem_private_key
import pandas as pd
from pydantic import Field, TypeAdapter

from openinvest.calc import market_metrics, portfolio_risk, regime, regime_probability, research_distribution, risk_budget
from openinvest.core import decision_evidence
from openinvest.core.config import RegimeConfig
from openinvest.core.evidence_eligibility import digest
from openinvest.core.memory_store import _atomic_write_text, _file_lock
from openinvest.services.research_bundle import (
    Id, ResearchEnvelope, ResearchPayload, Symbol, _Record, _unique_keys, canonical_payload_bytes, utc_instant,
)


FEATURE_VERSION = 'regime-risk-v1'


class _Close(_Record):
    symbol: Symbol
    closed_at: str
    available_at: str
    close: Annotated[float, Field(gt=0)]


class _Archive(_Record):
    universe_id: Id
    universe_version: Id
    universe_available_at: str
    symbols: Annotated[list[Symbol], Field(min_length=1)]
    currency: Annotated[str, Field(pattern=r'^[A-Z]{3}$')]
    price_basis: Literal['raw_close', 'adjusted_close']
    periods_per_year: Annotated[int, Field(gt=0)]
    observations: list[dict]


def research_protocol(*, periods_per_year: int) -> dict:
    """The public methodology bound to the release and independently eligible for review."""
    modules = (research_distribution, regime_probability, regime, market_metrics, portfolio_risk, risk_budget)
    return {
        'feature_version': FEATURE_VERSION,
        'calendar_horizons': list(research_distribution.HORIZONS),
        'return_quantiles': [0.1, 0.5, 0.9],
        'condition': 'latest_close_regime',
        'covariance_intervals': 'common_exact_24h',
        'risk_budget': 'equal_euler_variance_shares',
        'parameters': {'regime_thresholds': asdict(RegimeConfig()), 'periods_per_year': periods_per_year, 'shrinkage': 0.1},
        'implementations': {m.__name__: sha256(Path(m.__file__).read_bytes()).hexdigest() for m in modules},
        'packages': {p: package_version(p) for p in ('numpy', 'pandas')},
    }


def build_research_snapshot(archive: Path, *, as_of: str) -> dict:
    """Return the exact JSON preimage of the signed public_closes parent digest."""
    source = _Archive.model_validate(json.loads(archive.read_bytes(), object_pairs_hook=_unique_keys))
    at = utc_instant(as_of)
    universe_at = utc_instant(source.universe_available_at)
    if universe_at > at:
        raise ValueError('universe membership was not available at as_of')
    members = set(source.symbols)
    if len(members) != len(source.symbols):
        raise ValueError('duplicate public universe member')
    # The revision's availability controls selection even when it corrects an old close.
    eligible = []
    for observation in source.observations:
        available = utc_instant(observation['available_at'])
        if available > at:
            continue
        row = _Close.model_validate(observation)
        closed = utc_instant(row.closed_at)
        if available < closed:
            raise ValueError('close available_at precedes closed_at')
        if row.symbol not in members:
            raise ValueError(f'{row.symbol} outside declared public universe')
        eligible.append((row.symbol, closed, available, row.close))

    latest = {}
    for symbol, closed, available, price in sorted(eligible):
        key = (symbol, closed)
        if key in latest and latest[key][0] == available:
            raise ValueError(f'duplicate observation vintage for {symbol} at {closed.isoformat()}')
        latest[key] = (available, price)
    missing = members.difference(symbol for symbol, _ in latest)
    if missing:
        raise ValueError(f'no closes available at as_of for {sorted(missing)}')
    return {
        **source.model_dump(exclude={'observations'}),
        'as_of': at.isoformat(), 'universe_available_at': universe_at.isoformat(), 'symbols': sorted(members),
        'observations': [
            {'symbol': symbol, 'closed_at': closed.isoformat(), 'available_at': available.isoformat(), 'close': price}
            for (symbol, closed), (available, price) in latest.items()
        ],
    }


def publish_research_bundle(
    archive: Path, *, as_of: str, version: str, author: str, expires_at: str, signing_key: Path, output_dir: Path,
) -> dict:
    """Sign a versioned static object. A retry must reproduce the original signed release."""
    at = utc_instant(as_of)
    if at > decision_evidence.utc_now():
        raise ValueError('publisher as_of is in the future')
    version = TypeAdapter(Id).validate_python(version)
    snapshot = build_research_snapshot(archive, as_of=as_of)
    bars = pd.DataFrame(snapshot['observations'])
    bars.index = pd.to_datetime(bars['closed_at'], format='ISO8601', utc=True)
    closes = {symbol: group['close'] for symbol, group in bars.groupby('symbol')}
    # All snapshot timestamps have already been normalized to UTC.
    data_available = max(snapshot['universe_available_at'], bars['available_at'].max())
    source_hash = digest(snapshot)
    protocol = research_protocol(periods_per_year=snapshot['periods_per_year'])
    fields = research_distribution.compute_research_fields(closes, **protocol['parameters'])
    key = load_pem_private_key(signing_key.read_bytes(), password=None)
    if not isinstance(key, Ed25519PrivateKey):
        raise ValueError('an Ed25519 signing key is required')

    universe_id = snapshot['universe_id']
    path = output_dir / universe_id / f'{version}.json'
    with _file_lock(path):
        existing = ResearchEnvelope.from_bytes(path.read_bytes()) if path.exists() else None
        # Preserve the original availability on retry. Re-signing the reconstructed
        # content below checks both that instant and all inputs against the old signature.
        first = existing.payload['first_available_at'] if existing else decision_evidence.utc_now().isoformat()
        payload = ResearchPayload(
            schema_version=2, universe_id=universe_id, version=version, author=author,
            universe_version=snapshot['universe_version'], currency=snapshot['currency'], price_basis=snapshot['price_basis'],
            feature_version=FEATURE_VERSION, training_cutoff=bars.index.max().isoformat(),
            data_available_at=data_available, input_as_of=snapshot['as_of'],
            first_available_at=first, effective_at=first, expires_at=utc_instant(expires_at).isoformat(),
            rollback_version=None, protocol_sha256=digest(protocol),
            parent_hashes={f'public_closes:{source_hash}': source_hash}, fields=fields,
        ).model_dump()
        canonical = canonical_payload_bytes(payload)
        envelope = canonical_payload_bytes({'payload': payload, 'signature': key.sign(canonical).hex()})
        if existing is None:
            _atomic_write_text(path, envelope.decode() + '\n')
        elif canonical_payload_bytes(existing.model_dump()) != envelope:
            raise ValueError('immutable research bundle version conflict')
    return {'universe_id': universe_id, 'version': version, 'sha256': sha256(canonical).hexdigest()}
