"""Public, version-pinned research distribution and local point-in-time qualification.

A static publisher serves one Ed25519-signed JSON object per universe/version.
Only explicit downloads contact it. The local authority file pins the publisher,
compatible versions, current revocations and independently reviewed field grants.
"""
from __future__ import annotations

from datetime import datetime
from hashlib import sha256
import json
import math
import os
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
import pandas as pd
from pydantic import BaseModel, ConfigDict, Field, model_validator
import requests

from openinvest.calc.alpha158 import BAR_FIELDS
from openinvest.calc.regime import RegimeType
from openinvest.calc.research_evaluation import (
    CHRONOS_CUTOFF_BOUND, CHRONOS_REPO, CHRONOS_REVISION, FORECAST_MODELS, PRICE_OOS_START, PRICE_TRIAL_BUDGET,
    RISK_MODELS, SIGNAL_FAMILIES, field_stage, fields_from_audit, fields_from_price_audit, price_model_qualified,
)
from openinvest.core import decision_evidence
from openinvest.core.evidence_eligibility import Eligibility
from openinvest.core.memory_store import _atomic_write_text, _file_lock
from openinvest.paths import INVEST_ROOT

Id = Annotated[str, Field(pattern=r'^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$')]
Symbol = Annotated[str, Field(pattern=r'^[A-Z0-9^][A-Z0-9.:^=_/-]{0,63}$')]
Hash = Annotated[str, Field(pattern=r'^[0-9a-f]{64}$')]
Metric = Literal['annualized_volatility', 'factor_score', 'target_weight', 'return_distribution']
FEATURE_VERSION = 'regime-risk-v2'
Horizon = Literal['5d', '20d', '60d']
FieldStage = Literal['shadow_only', 'advice_candidate']
Probability = Annotated[float, Field(ge=0, le=1)]
PriceModel = Literal['internal_calibrated_regime', 'sklearn_quantile', 'chronos_bolt', 'alpha158_lgbm']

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
    eligibility: dict[Symbol, FieldStage] | None = None


class _Quantiles(_Record):
    n: Annotated[int, Field(gt=0)]
    p10: float
    p50: float
    p90: float

    @model_validator(mode='after')
    def ordered_simple_returns(self):
        if not -1 <= self.p10 <= self.p50 <= self.p90:
            raise ValueError('invalid simple-return quantiles')
        return self


class _Distribution(_Record):
    regime: RegimeType
    windows: Annotated[dict[Horizon, _Quantiles], Field(min_length=3)]

    @model_validator(mode='after')
    def known_condition(self):
        if self.regime == 'unknown':
            raise ValueError('return distribution requires a known regime')
        return self


class _DistributionField(_Record):
    kind: Literal['predictive']
    unit: Literal['simple_return_fraction']
    values: Annotated[dict[Symbol, _Distribution], Field(min_length=1)]
    eligibility: dict[Symbol, FieldStage] | None = None


class _Forecast(_Quantiles):
    effective_n: Annotated[int, Field(gt=0)]
    p_below: Probability


class _Sample(_Record):
    eligible_n: Annotated[int, Field(ge=0)]
    n: Annotated[int, Field(ge=0)]
    first_origin: str | None
    last_origin: str | None
    last_outcome_available_at: str | None

    def check_cutoff(self, cutoff: pd.Timestamp):
        times = (self.first_origin, self.last_origin, self.last_outcome_available_at)
        if self.n > self.eligible_n or (self.n == 0 and any(time is not None for time in times)):
            raise ValueError('invalid OOS sample')
        if self.n and (None in times or not (
            utc_instant(times[0]) <= utc_instant(times[1]) < utc_instant(times[2]) <= cutoff
        )):
            raise ValueError('invalid OOS chronology')


class _Trial(_Record):
    sharpe: float | None
    skew: float | None
    kurtosis: float | None
    dsr: Probability | None
    rank_ic: Annotated[float, Field(ge=-1, le=1)] | None
    nw_hac_t: float | None


class _Statistics(_Record):
    n_trials: int
    sharpe_std_trials: Annotated[float, Field(ge=0)] | None
    nw_lags: Annotated[int, Field(ge=0)]
    trials: dict[str, _Trial]

    def check_models(self, names, *, budget=None):
        if self.n_trials != (len(names) if budget is None else budget) or self.trials.keys() != set(names):
            raise ValueError('incomplete OOS trial family')


class _Calibration(_Record):
    coverage: Probability
    brier: Probability
    pinball_loss: Annotated[float, Field(ge=0)]


class _ForecastModel(_Record):
    forecast: _Forecast | None
    calibration: _Calibration | None


class _ForecastWindow(_Record):
    models: dict[str, _ForecastModel]
    sample: _Sample
    statistics: _Statistics
    regime_path: dict[str, str | float | int] | None

    def check_models(self):
        self.statistics.check_models((*FORECAST_MODELS, *SIGNAL_FAMILIES))
        if (self.models.keys() != set(FORECAST_MODELS)
                or any((item.calibration is not None) != bool(self.sample.n) for item in self.models.values())
                or (self.models['blend'].forecast is not None
                    and any(self.models[name].forecast is None for name in ('calibrated_regime', 'technical_quantile')))):
            raise ValueError('incomplete OOS forecast comparison')


class _Technical(_Record):
    metrics: dict[str, float | int | None]
    timeframe_returns: dict[str, float | None]
    positions: dict[str, Probability | None]


class _AssetResearch(_Record):
    regime: RegimeType
    technical: _Technical
    windows: Annotated[dict[Horizon, _ForecastWindow], Field(min_length=3)]


class _RiskModel(_Record):
    covariance: list[list[float]]
    weights: dict[Symbol, Probability]
    annualized_volatility: dict[Symbol, Annotated[float, Field(ge=0)]]
    oos_variance_mse: Annotated[float, Field(ge=0)] | None


class _AllocationResearch(_Record):
    symbols: list[Symbol]
    training_intervals: Annotated[int, Field(ge=2)]
    ledoit_wolf_shrinkage: Probability
    models: dict[str, _RiskModel]
    sample: _Sample
    statistics: _Statistics


class _ResearchAudit(_Record):
    use: Literal['evaluate']
    assets: dict[Symbol, _AssetResearch]
    allocation: _AllocationResearch


class ExecutionCosts(_Record):
    basis: Literal['close_fee_schedule', 'quoted_fee_schedule', 'quoted_spread_only']
    buy_fee_rate: Annotated[float, Field(ge=0, lt=1)]
    sell_fee_rate: Annotated[float, Field(ge=0, lt=1)]
    source: Annotated[str, Field(min_length=1)]

    @model_validator(mode='after')
    def spread_scenario(self):
        if self.basis == 'quoted_spread_only' and (self.buy_fee_rate or self.sell_fee_rate):
            raise ValueError('a spread-only scenario excludes any off-quote fee')
        return self


class _PriceForecast(_Quantiles):
    effective_n: Annotated[int, Field(gt=0)] | None
    p_below: Probability
    rank_score: float
    session_step: Annotated[int, Field(gt=0, le=64)] | None = None


class _PriceModelResult(_Record):
    forecast: _PriceForecast | None
    calibration: _Calibration | None
    mean_active_return: float | None
    stage: FieldStage


class _PriceWindow(_Record):
    models: dict[str, _PriceModelResult]
    sample: _Sample
    statistics: _Statistics

    def check_models(self, selected, execution):
        names = ('unconditional', *selected)
        self.statistics.check_models((*names, *SIGNAL_FAMILIES), budget=PRICE_TRIAL_BUDGET)
        if self.models.keys() != set(names):
            raise ValueError('incomplete price model comparison')
        if any((item.calibration is not None) != bool(self.sample.n)
               or (item.mean_active_return is not None) != bool(self.sample.n) for item in self.models.values()):
            raise ValueError('price model metrics must cover the paired sample')
        window = self.model_dump()
        for name, result in self.models.items():
            forecast = result.forecast
            if forecast is not None and ((forecast.session_step is not None) != (name == 'chronos_bolt')
                                         or (forecast.effective_n is None) != (name == 'chronos_bolt')):
                raise ValueError('invalid price model forecast support')
            passed = name != 'unconditional' and price_model_qualified(
                window, name, costs_known=execution.basis != 'quoted_spread_only',
            )
            if result.stage != field_stage(passed):
                raise ValueError('price model stage does not match its OOS audit')


class _PriceAssetResearch(_Record):
    regime: RegimeType
    bar_fields: list[Literal['open', 'high', 'low', 'vwap', 'volume']]
    execution: ExecutionCosts
    windows: Annotated[dict[Horizon, _PriceWindow], Field(min_length=3)]


class _PriceResearchAudit(_Record):
    use: Literal['evaluate']
    selected_models: Annotated[list[PriceModel], Field(min_length=1)]
    model_provenance: dict[PriceModel, dict]
    assets: Annotated[dict[Symbol, _PriceAssetResearch], Field(min_length=1)]
    allocation: _AllocationResearch | None

    def check_provenance(self, cutoff):
        names = set(self.selected_models)
        if len(names) != len(self.selected_models) or self.model_provenance.keys() != names:
            raise ValueError('price model provenance must cover the distinct requested models')
        if 'chronos_bolt' in names:
            card = self.model_provenance['chronos_bolt']
            if ((card.get('weights'), card.get('revision'), card.get('pretraining_cutoff_upper_bound'))
                    != (CHRONOS_REPO, CHRONOS_REVISION, CHRONOS_CUTOFF_BOUND)
                    or cutoff <= utc_instant(CHRONOS_CUTOFF_BOUND)):
                raise ValueError('invalid Chronos-Bolt checkpoint or pretraining cutoff')

    def descriptive_risk(self) -> dict:
        if 'chronos_bolt' not in self.selected_models:
            return {}
        assets = {}
        for symbol, asset in self.assets.items():
            windows = {}
            for horizon, window in asset.windows.items():
                result = window.models['chronos_bolt']
                forecast, calibration = result.forecast, result.calibration
                if forecast is None or calibration is None or forecast.p10 == forecast.p90:
                    continue
                windows[horizon] = {
                    'p10': forecast.p10, 'p90': forecast.p90, 'session_step': forecast.session_step,
                    'oos_n': window.sample.n, 'coverage': calibration.coverage, 'brier': calibration.brier,
                    'last_outcome_available_at': window.sample.last_outcome_available_at,
                }
            if windows:
                assets[symbol] = {
                    'kind': 'descriptive_risk', 'model': 'Chronos-Bolt', 'unit': 'simple_return_fraction',
                    'nominal_coverage': 0.8, 'windows': windows,
                }
        return assets


class ResearchPayload(_Selector):
    schema_version: Annotated[int, Field(ge=1, le=4)]
    author: Id
    feature_version: Id
    universe_version: Id
    currency: Annotated[str, Field(pattern=r'^[A-Z]{3}$')]
    price_basis: Literal['raw_close', 'adjusted_close']
    training_cutoff: str
    data_available_at: str
    input_as_of: str | None = None
    first_available_at: str
    effective_at: str
    expires_at: str
    rollback_version: Id | None
    protocol_sha256: Hash
    parent_hashes: Annotated[dict[Annotated[str, Field(pattern=r'^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$')], Hash], Field(min_length=1)]
    fields: Annotated[dict[Metric, _Field | _DistributionField], Field(min_length=1)]
    research_audit: _ResearchAudit | _PriceResearchAudit | None = None

    @model_validator(mode='after')
    def check_semantics(self):
        times = [utc_instant(value) for value in (self.training_cutoff, self.data_available_at,
                 self.first_available_at, self.effective_at, self.expires_at)]
        if self.schema_version >= 2:
            if self.input_as_of is None:
                raise ValueError('research schema v2 and later require input_as_of')
            times.insert(2, utc_instant(self.input_as_of))
        elif 'input_as_of' in self.model_fields_set or 'return_distribution' in self.fields:
            raise ValueError('input_as_of and return distributions require research schema v2')
        if times != sorted(times) or times[-2] == times[-1]:
            raise ValueError('invalid release chronology')
        if self.version == self.rollback_version:
            raise ValueError('rollback_version points to this release')
        for metric, field in self.fields.items():
            if isinstance(field, _DistributionField) != (metric == 'return_distribution'):
                raise ValueError(f'invalid field structure for {metric}')
            if isinstance(field, _DistributionField):
                continue
            kind, unit, low, high = METRICS[metric]
            if (field.kind, field.unit) != (kind, unit) or not all(low <= v <= high for v in field.values.values()):
                raise ValueError(f'invalid kind, unit or value for {metric}')
            if metric == 'target_weight' and math.fsum(field.values.values()) > 1 + 1e-12:
                raise ValueError('total target_weight exceeds one')
        if self.schema_version >= 3:
            audit_type = _ResearchAudit if self.schema_version == 3 else _PriceResearchAudit
            if self.feature_version != FEATURE_VERSION or not isinstance(self.research_audit, audit_type):
                raise ValueError('unified research requires the matching schema and OOS audit')
            self._check_oos_audit()
        elif (self.feature_version == FEATURE_VERSION or self.research_audit is not None
              or any(field.eligibility is not None for field in self.fields.values())):
            raise ValueError('OOS audit and field eligibility require research schema v3')
        return self

    def _check_oos_audit(self):
        audit = self.research_audit
        cutoff = utc_instant(self.input_as_of)
        allocation = audit.allocation
        if allocation is not None:
            if allocation.symbols != sorted(audit.assets) or allocation.models.keys() != set(RISK_MODELS):
                raise ValueError('incomplete unified research comparison')
            allocation.sample.check_cutoff(cutoff)
            allocation.statistics.check_models(RISK_MODELS)
            if any(model.weights.keys() != audit.assets.keys() or model.annualized_volatility.keys() != audit.assets.keys()
                   for model in allocation.models.values()):
                raise ValueError('allocation audit does not cover the declared universe')

        if isinstance(audit, _PriceResearchAudit):
            audit.check_provenance(cutoff)
            for asset in audit.assets.values():
                if asset.bar_fields != [name for name in BAR_FIELDS if name in asset.bar_fields]:
                    raise ValueError('invalid Alpha158 input fields')
                for window in asset.windows.values():
                    sample = window.sample
                    sample.check_cutoff(cutoff)
                    if sample.n and utc_instant(sample.first_origin) < utc_instant(PRICE_OOS_START):
                        raise ValueError('price evaluation predates the clean OOS window')
                    window.check_models(audit.selected_models, asset.execution)
            expected = fields_from_price_audit(audit.model_dump())
        else:
            for asset in audit.assets.values():
                for window in asset.windows.values():
                    window.sample.check_cutoff(cutoff)
                    window.check_models()
            expected = fields_from_audit(audit.model_dump())
        if self.model_dump(include={'fields'}, exclude_unset=True)['fields'] != expected:
            raise ValueError('research fields do not match their OOS audit')


class ResearchEnvelope(_Record):
    payload: dict
    signature: Annotated[str, Field(pattern=r'^[0-9a-f]{128}$')]

    @classmethod
    def from_bytes(cls, raw: bytes) -> ResearchEnvelope:
        return cls.model_validate(json.loads(raw.decode('utf-8'), object_pairs_hook=_unique_keys))


class _Approval(_Record):
    reviewed_at: str
    reviewers: dict[Literal['engineering', 'data', 'statistics'], Id]

    def covers(self, field: _Field | _DistributionField, release: ResearchPayload, as_of: datetime) -> bool:
        required = ('data',) if field.kind == 'descriptive_risk' else ('engineering', 'data', 'statistics')
        people = {self.reviewers.get(role) for role in required}
        return (utc_instant(release.data_available_at) <= utc_instant(self.reviewed_at) <= as_of
                and None not in people and release.author not in people
                and len(people) == len(required))


class _Authority(_Record):
    origin: str
    public_key: Hash  # Raw 32-byte Ed25519 public key, in hex.
    universes: dict[Id, Id]
    feature_version: Id
    revoked_sha256: list[Hash]
    approvals: dict[Hash, dict[Metric, _Approval]]


def utc_instant(value: datetime | str) -> pd.Timestamp:
    """Keep the archive's precision when checking availability, expiry and review times."""
    instant = pd.Timestamp(value)
    if instant.tzinfo is None:
        raise ValueError('research timestamps require an explicit timezone')
    return instant.tz_convert('UTC')


def _authority(root: Path) -> _Authority:
    return _Authority.model_validate_json((root / 'integrity/research_authority.json').read_bytes())


def _unique_keys(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError('duplicate JSON key in research bundle')
    return result


def canonical_payload_bytes(payload: dict) -> bytes:
    """Canonical UTF-8 bytes shared by the Ed25519 signature and SHA-256 reference."""
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(',', ':'),
                      allow_nan=False).encode()


def _verified(raw: bytes, selector: _Selector, authority: _Authority) -> tuple[ResearchPayload, str]:
    envelope = ResearchEnvelope.from_bytes(raw)
    canonical = canonical_payload_bytes(envelope.payload)
    try:
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(authority.public_key)).verify(
            bytes.fromhex(envelope.signature), canonical)
    except InvalidSignature as exc:
        raise ValueError('research bundle signature verification failed') from exc
    payload = ResearchPayload.model_validate(envelope.payload)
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
    at = utc_instant(as_of)
    selector = _Selector(universe_id=universe_id, version=version)
    authority = _authority(Path(os.environ.get("INVEST_PUBLIC_RESEARCH_ROOT", root)))
    if universe_id not in authority.universes:
        raise ValueError('unknown public universe')
    relative = f'{universe_id}/{version}.json'
    raw = _download(authority.origin, relative)
    payload, content_hash = _verified(raw, selector, authority)
    if at < utc_instant(payload.first_available_at):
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
    at = utc_instant(as_of)
    ref = _Reference.model_validate(bundle_ref)
    authority_root = Path(os.environ.get("INVEST_PUBLIC_RESEARCH_ROOT", root))
    authority = _authority(authority_root)
    path = root / 'research_bundles' / ref.universe_id / f'{ref.version}.json'
    payload, content_hash = _verified(path.read_bytes(), ref, authority)
    if ref.sha256 != content_hash:
        raise ValueError('research bundle reference digest mismatch')
    view = {**payload.model_dump(exclude_unset=True, exclude={
                'fields', 'author', 'schema_version', 'universe_id', 'version', 'research_audit',
            }),
            'bundle_ref': ref.model_dump(), 'as_of': at.isoformat(), 'use': use, 'status': 'available',
            'assets': {}, 'fields': {}, 'shadow': {}}
    evidence = Eligibility(authority_root)
    local_denied = Eligibility(root).excluded_ids() if root != authority_root else set()
    denied = evidence.excluded_ids() | local_denied
    protocol_id = f'research_protocol:{payload.protocol_sha256}'
    hashes = {content_hash, payload.protocol_sha256, *payload.parent_hashes.values()}
    if (hashes.intersection(authority.revoked_sha256) or hashes.intersection(denied)
            or denied.intersection(payload.parent_hashes) or protocol_id in denied or f'research_bundle:{content_hash}' in denied):
        reason = 'revoked'
    elif authority.universes.get(ref.universe_id) != payload.universe_version or authority.feature_version != payload.feature_version:
        reason = 'incompatible_version'
    elif at < utc_instant(payload.first_available_at):
        reason = 'not_yet_available'
    elif at < utc_instant(payload.effective_at):
        reason = 'not_yet_effective'
    elif at >= utc_instant(payload.expires_at):
        reason = 'expired'
    elif use == 'advice' and at > decision_evidence.utc_now():
        reason = 'future_advice_as_of'
    else:
        reason = None
    if reason:
        return {**view, 'status': 'unavailable', 'reason': reason}

    if use != 'audit' and not evidence.allows_digests(
        [(protocol_id, payload.protocol_sha256), *payload.parent_hashes.items()], use,
        as_of=at, excluded_hashes=set(authority.revoked_sha256), excluded_ids=local_denied,
    ):
        return {**view, 'status': 'unavailable', 'reason': 'parent_unqualified'}

    # Source qualification applies before display. Forecast promotion applies
    # separately to the predictive fields below.
    if use != 'audit' and isinstance(payload.research_audit, _PriceResearchAudit):
        if descriptive := payload.research_audit.descriptive_risk():
            view['descriptive_risk'] = descriptive
    if use != 'advice' and payload.research_audit is not None:
        view['research_audit'] = payload.research_audit.model_dump()
    grants = authority.approvals.get(content_hash, {})
    for metric, field in payload.fields.items():
        grant = grants.get(metric)
        approved = grant is not None and grant.covers(field, payload, at)
        metadata = {'kind': field.kind, 'unit': field.unit}
        if use != 'advice' and field.eligibility is not None:
            metadata['eligibility'] = field.eligibility
        for symbol, value in field.model_dump()['values'].items():
            qualified = approved
            if field.eligibility is not None:
                qualified = approved and field.eligibility[symbol] == 'advice_candidate'
            elif payload.feature_version == 'regime-risk-v1' and field.kind == 'predictive':
                qualified = False
            if use == 'advice' and not qualified:
                continue
            bucket = 'assets' if qualified and use != 'audit' else 'shadow'
            view['fields'][metric] = metadata
            view[bucket].setdefault(symbol, {})[metric] = value
    return view
