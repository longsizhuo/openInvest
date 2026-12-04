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

from openinvest.calc import (
    market_metrics, portfolio_risk, regime, regime_probability, research_allocation, research_distribution,
    research_evaluation, risk_budget, signal_statistics, technical_signals, timeframe_analysis,
)
from openinvest.core import decision_evidence
from openinvest.core.config import RegimeConfig
from openinvest.core.evidence_eligibility import digest
from openinvest.core.memory_store import _atomic_write_text, _file_lock
from openinvest.services import research_bundle
from openinvest.services.research_bundle import (
    FEATURE_VERSION, Id, ResearchEnvelope, ResearchPayload, Symbol, _Record, _unique_keys, canonical_payload_bytes, utc_instant,
)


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
    distribution, evaluation, allocation = research_distribution, research_evaluation, research_allocation
    modules = (distribution, evaluation, allocation, regime_probability, regime, market_metrics, timeframe_analysis,
               technical_signals, signal_statistics, portfolio_risk, risk_budget, research_bundle)
    return {
        'feature_version': FEATURE_VERSION,
        'calendar_horizons': list(evaluation.HORIZONS),
        'return_quantiles': list(evaluation.QUANTILES),
        'condition': 'latest_close_regime',
        'regime_calibration': {**distribution.CALIBRATION, 'effective_n': 'n_div_calendar_window_heuristic'},
        'technical_signals': distribution.SIGNAL_PARAMETERS,
        'technical_timeframes': list(distribution.TECHNICAL_TIMEFRAMES),
        'external_forecast': {'quantiles': 'sklearn.QuantileRegressor(highs)', 'alpha': distribution.QUANTILE_ALPHA,
                              'probability': 'sklearn.LogisticRegression(lbfgs)',
                              'direction_min_per_class': distribution.DIRECTION_MIN_PER_CLASS,
                              'feature_scaling': 'training_only_standard_scaler'},
        'forecast_fusion': 'equal_weight_calibrated_regime_and_technical_quantiles_and_probabilities',
        'covariance_intervals': 'common_exact_24h',
        'covariance_fusion': 'equal_weight_diagonal_shrinkage_and_sklearn_LedoitWolf',
        'risk_budget': 'equal_euler_variance_shares',
        'walk_forward': {
            'warmup_days': distribution.OOS_WARMUP_DAYS, 'refit_days': distribution.REFIT_DAYS,
            'training_bars': distribution.TRAINING_BARS, 'min_training_labels': distribution.TRAINING_LABELS,
            'training_intervals': allocation.TRAINING_INTERVALS, 'min_training_intervals': allocation.MIN_TRAINING_INTERVALS,
            'training_vintage': 'latest_at_each_origin',
            'outcome_vintage': 'latest_when_all_required_outcome_legs_first_available',
            'sample': 'paired_nonoverlapping', 'entry': 'strictly_after_origin',
            'forecast_benchmark': 'matched_mean_exposure_and_as_of_unconditional_brier',
            'allocation_benchmark': 'equal_weight_exact_24h_return',
            'cost_per_side': evaluation.COST_PER_SIDE,
        },
        'statistical_gates': {
            'min_oos': evaluation.MIN_OOS, 'min_oos_completeness': evaluation.MIN_OOS_COMPLETENESS,
            'min_conditional_effective_n': evaluation.MIN_CONDITIONAL_EFFECTIVE_N,
            'coverage_range': list(evaluation.COVERAGE_RANGE), 'min_brier_skill': evaluation.MIN_BRIER_SKILL,
            'dsr_gt': evaluation.MIN_DSR, 'nw_hac_t_gt': evaluation.MIN_HAC_T, 'rank_ic_gt': 0,
        },
        'parameters': {'regime_thresholds': asdict(RegimeConfig()), 'periods_per_year': periods_per_year, 'shrinkage': 0.1},
        'implementations': {**{m.__name__: sha256(Path(m.__file__).read_bytes()).hexdigest() for m in modules},
                            __name__: sha256(Path(__file__).read_bytes()).hexdigest()},
        'packages': {p: package_version(p) for p in ('numpy', 'pandas', 'scipy', 'scikit-learn', 'statsmodels')},
    }


def build_research_snapshot(archive: Path, *, as_of: str) -> dict:
    """Return the signed parent preimage, including all vintages visible at as_of."""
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

    vintages = set()
    for symbol, closed, available, _ in eligible:
        key = (symbol, closed, available)
        if key in vintages:
            raise ValueError(f'duplicate observation vintage for {symbol} at {closed.isoformat()}')
        vintages.add(key)
    missing = members.difference(symbol for symbol, _, _ in vintages)
    if missing:
        raise ValueError(f'no closes available at as_of for {sorted(missing)}')
    return {
        **source.model_dump(exclude={'observations'}),
        'as_of': at.isoformat(), 'universe_available_at': universe_at.isoformat(), 'symbols': sorted(members),
        'observations': [
            {'symbol': symbol, 'closed_at': closed.isoformat(), 'available_at': available.isoformat(), 'close': price}
            for symbol, closed, available, price in sorted(eligible)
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
    for column in ('closed_at', 'available_at'):
        bars[column] = pd.to_datetime(bars[column], format='ISO8601', utc=True)
    universe_available_at = utc_instant(snapshot['universe_available_at'])
    data_available = max(universe_available_at, bars['available_at'].max())
    source_hash = digest(snapshot)
    protocol = research_protocol(periods_per_year=snapshot['periods_per_year'])
    research = research_distribution.compute_research_fields(
        bars, as_of=at, universe_available_at=universe_available_at, **protocol['parameters'],
    )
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
            schema_version=3, universe_id=universe_id, version=version, author=author,
            universe_version=snapshot['universe_version'], currency=snapshot['currency'], price_basis=snapshot['price_basis'],
            feature_version=FEATURE_VERSION, training_cutoff=bars['closed_at'].max().isoformat(),
            data_available_at=data_available.isoformat(), input_as_of=snapshot['as_of'],
            first_available_at=first, effective_at=first, expires_at=utc_instant(expires_at).isoformat(),
            rollback_version=None, protocol_sha256=digest(protocol),
            parent_hashes={f'public_closes:{source_hash}': source_hash}, **research,
        ).model_dump(exclude_unset=True)
        canonical = canonical_payload_bytes(payload)
        envelope = canonical_payload_bytes({'payload': payload, 'signature': key.sign(canonical).hex()})
        if existing is None:
            _atomic_write_text(path, envelope.decode() + '\n')
        elif canonical_payload_bytes(existing.model_dump()) != envelope:
            raise ValueError('immutable research bundle version conflict')
    return {'universe_id': universe_id, 'version': version, 'sha256': sha256(canonical).hexdigest()}
