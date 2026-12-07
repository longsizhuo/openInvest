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
    alpha158, market_metrics, portfolio_risk, regime, regime_probability, research_allocation, research_distribution,
    research_evaluation, risk_budget, signal_statistics, technical_signals, timeframe_analysis,
)
from openinvest.core import decision_evidence
from openinvest.core.config import RegimeConfig
from openinvest.core.evidence_eligibility import digest
from openinvest.core.memory_store import _atomic_write_text, _file_lock
from openinvest.services import research_bundle, research_price_models
from openinvest.services.research_bundle import (
    FEATURE_VERSION, ExecutionCosts, Id, ResearchEnvelope, ResearchPayload, Symbol, _Record, _unique_keys,
    canonical_payload_bytes, utc_instant,
)


PositivePrice = Annotated[float, Field(gt=0)]


class _Close(_Record):
    symbol: Symbol
    closed_at: str
    available_at: str
    close: PositivePrice
    open: PositivePrice | None = None
    high: PositivePrice | None = None
    low: PositivePrice | None = None
    vwap: PositivePrice | None = None
    volume: Annotated[float, Field(ge=0)] | None = None
    bid: PositivePrice | None = None
    ask: PositivePrice | None = None


class _Archive(_Record):
    universe_id: Id
    universe_version: Id
    universe_available_at: str
    symbols: Annotated[list[Symbol], Field(min_length=1)]
    currency: Annotated[str, Field(pattern=r'^[A-Z]{3}$')]
    price_basis: Literal['raw_close', 'adjusted_close']
    periods_per_year: Annotated[int, Field(gt=0)]
    observations: list[dict]
    execution: dict[Symbol, ExecutionCosts] | None = None


def research_protocol(*, periods_per_year: int, models: research_price_models.PriceModels | None = None) -> dict:
    """The public methodology bound to the release and independently eligible for review."""
    distribution, evaluation, allocation = research_distribution, research_evaluation, research_allocation
    modules = (distribution, evaluation, allocation, regime_probability, regime, market_metrics, timeframe_analysis,
               technical_signals, signal_statistics, portfolio_risk, risk_budget, research_bundle)
    protocol = {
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
    if models is not None:
        protocol['price_model_comparison'] = {
            'selected_models': list(models.selected), 'provenance': models.provenance,
            'first_oos_origin': evaluation.PRICE_OOS_START, 'trials_budget': evaluation.PRICE_TRIAL_BUDGET,
            'refit': 'each_scored_first_print', 'entry': 'next_close_strictly_after_origin',
            'outcome': 'first_session_on_or_after_calendar_target', 'sample': 'paired_nonoverlapping',
            'terminal_return_base': 'last_origin_close_in_outcome_vintage',
            'trade': 'next_ask_plus_buy_fee_to_exit_bid_less_sell_fee; close_if_fee_schedule',
            'exposure': 'one_minus_downside_probability', 'DSR_baseline': 'matched_mean_exposure_same_net_round_trip',
            'IC_signal': 'lambdarank_for_alpha158; exposure_for_other_price_models',
            'Brier_baseline': 'walk_forward_unconditional_on_same_observations',
        }
        protocol['implementations'].update({
            module.__name__: sha256(Path(module.__file__).read_bytes()).hexdigest()
            for module in (alpha158, research_price_models)
        })
        if 'chronos_bolt' in models.selected:
            protocol['price_model_comparison']['descriptive_risk'] = {
                'model': 'chronos_bolt', 'interval_quantiles': [0.1, 0.9],
                'calibration': 'paired_realized_coverage_and_brier',
                'availability': 'signed_audit_with_nonzero_interval_and_mature_outcomes',
                'use': 'read_only_risk_display',
            }
    return protocol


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
    eligible = {}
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
        if ((row.bid is None) != (row.ask is None)) or (row.bid is not None and row.bid > row.ask):
            raise ValueError('bid and ask must be supplied together and noncrossed')
        if row.high is not None and row.low is not None and row.high < row.low:
            raise ValueError('high precedes low in a price bar')
        key = (row.symbol, closed, available)
        if key in eligible:
            raise ValueError(f'duplicate observation vintage for {row.symbol} at {closed.isoformat()}')
        eligible[key] = {**row.model_dump(exclude_none=True), 'closed_at': closed.isoformat(),
                         'available_at': available.isoformat()}

    missing = members.difference(symbol for symbol, _, _ in eligible)
    if missing:
        raise ValueError(f'no closes available at as_of for {sorted(missing)}')
    return {
        **source.model_dump(exclude={'observations'}, exclude_none=True),
        'as_of': at.isoformat(), 'universe_available_at': universe_at.isoformat(), 'symbols': sorted(members),
        'observations': [eligible[key] for key in sorted(eligible)],
    }


def _price_research(bars, *, as_of, universe_at, models, parameters, execution):
    if execution is None or execution.keys() != set(bars['symbol']):
        raise ValueError('price model archives require an explicit execution cost scenario for each symbol')
    assets, tapes = {}, {}
    for symbol, frame in bars.groupby('symbol', sort=True):
        comparison = research_price_models.compare_price_models(
            models, symbol, frame, as_of=as_of, start_at=universe_at,
            thresholds=parameters['regime_thresholds'], periods_per_year=parameters['periods_per_year'],
            execution=execution[symbol],
        )
        assets[symbol] = comparison.audit()
        tapes[symbol] = frame.sort_values(['closed_at', 'available_at']).set_index('closed_at')
    closes = {symbol: research_evaluation.closes_as_of(tape, as_of) for symbol, tape in tapes.items()}
    start = max(universe_at.ceil('D'), min(close.index[0] for close in closes.values()).normalize()
                + pd.Timedelta(days=research_distribution.OOS_WARMUP_DAYS))
    origins = pd.date_range(start, as_of, freq=f'{research_distribution.REFIT_DAYS}D', inclusive='left')
    allocation = research_allocation.research_allocation(
        tapes, closes, origins, shrinkage=parameters['shrinkage'], periods_per_year=parameters['periods_per_year'],
        allow_unaligned=True,
    )
    audit = {'use': 'evaluate', 'selected_models': list(models.selected), 'model_provenance': models.provenance,
             'assets': assets, 'allocation': allocation}
    return {'fields': research_evaluation.fields_from_price_audit(audit), 'research_audit': audit}


def publish_research_bundle(
    archive: Path, *, as_of: str, version: str, author: str, expires_at: str, signing_key: Path, output_dir: Path,
    models: list[str] | tuple[str, ...] | None = None,
) -> dict:
    """Sign a versioned static object. A retry must reproduce the original signed release."""
    at = utc_instant(as_of)
    if at > decision_evidence.utc_now():
        raise ValueError('publisher as_of is in the future')
    version = TypeAdapter(Id).validate_python(version)
    selected = research_price_models.PriceModels(models) if models is not None else None
    snapshot = build_research_snapshot(archive, as_of=as_of)
    bars = pd.DataFrame(snapshot['observations'])
    for column in ('closed_at', 'available_at'):
        bars[column] = pd.to_datetime(bars[column], format='ISO8601', utc=True)
    universe_available_at = utc_instant(snapshot['universe_available_at'])
    data_available = max(universe_available_at, bars['available_at'].max())
    source_hash = digest(snapshot)
    protocol = research_protocol(periods_per_year=snapshot['periods_per_year'], models=selected)
    if selected is None:
        research = research_distribution.compute_research_fields(
            bars, as_of=at, universe_available_at=universe_available_at, **protocol['parameters'],
        )
    else:
        research = _price_research(bars, as_of=at, universe_at=universe_available_at, models=selected,
                                   parameters=protocol['parameters'], execution=snapshot.get('execution'))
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
            schema_version=3 if selected is None else 4, universe_id=universe_id, version=version, author=author,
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
