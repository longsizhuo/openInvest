"""Alpha158 parity, optional model isolation and signed price model acceptance."""
from copy import deepcopy
from datetime import timedelta
from hashlib import file_digest
from importlib.util import find_spec
import json
import os
import subprocess
import sys
from types import ModuleType, SimpleNamespace

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
import numpy as np
import pandas as pd
import pytest
from scipy.stats import rankdata

from openinvest.calc.alpha158 import WINDOWS, alpha158
from openinvest.calc.research_evaluation import (
    CHRONOS_REPO, CHRONOS_REVISION, HORIZONS, PRICE_MODELS, PRICE_TRIAL_BUDGET, price_model_qualified,
)
from openinvest.core import decision_evidence
from openinvest.core.committee import debate
from openinvest.core.evidence_eligibility import Eligibility, EvidenceUnavailable
from openinvest.core.runner import coordinator
from openinvest.services import action_plan, research_bundle, research_price_models, research_publisher
from tests.integrity_helpers import review_synthetic_release
from tests.test_committee_contract import _make_hold_cio_agent_factory
from tests.test_committee_research_bundle import account, direct
from tests.test_prepare_committee import _mock_world


def _bars():
    rng = np.random.default_rng(1018)
    dates = pd.bdate_range(end='2026-08-20T20:00:00Z', periods=440)
    close = np.round(100 * np.exp(rng.normal(0.0003, 0.015, len(dates)).cumsum()), 2)
    return pd.DataFrame({'close': close, 'open': close * 0.997, 'high': close * 1.019, 'low': close * 0.982,
                         'volume': rng.integers(5000, 60000, len(dates)), 'vwap': close * 1.002}, index=dates)


def test_alpha158_matches_qlib_default_factor_values_and_order():
    bars = _bars()
    bar_names = ['KMID', 'KLEN', 'KMID2', 'KUP', 'KUP2', 'KLOW', 'KLOW2', 'KSFT', 'KSFT2',
                 'OPEN0', 'HIGH0', 'LOW0', 'VWAP0']
    names = ('ROC MA STD BETA RSQR RESI MAX MIN QTLU QTLD RANK RSV IMAX IMIN IMXD CORR CORD '
             'CNTP CNTN CNTD SUMP SUMN SUMD VMA VSTD WVMA VSUMP VSUMN VSUMD').split()
    actual = alpha158(bars)
    assert list(actual.columns) == bar_names + [f'{name}{w}' for name in names for w in WINDOWS]
    assert len(actual.columns) == 158
    for window in WINDOWS:
        specs = bars.tail(window + 1)
        c, high, low, vol = (specs[name].to_numpy()[-window:] for name in ('close', 'high', 'low', 'volume'))
        mark, o, vwap = (float(bars[name].iat[-1]) for name in ('close', 'open', 'vwap'))
        dc, dv = np.diff(specs['close']), np.diff(specs['volume'])
        ratio = specs['close'].to_numpy()[1:] / specs['close'].to_numpy()[:-1]
        vratio = specs['volume'].to_numpy()[1:] / specs['volume'].to_numpy()[:-1]
        x = np.arange(1, window + 1)
        slope, intercept = np.polyfit(x, c, 1)
        vw = np.abs(ratio - 1) * vol
        cid, vid = np.abs(dc).sum() + 1e-12, np.abs(dv).sum() + 1e-12
        imax, imin = np.argmax(high) + 1, np.argmin(low) + 1
        expected = [
            specs['close'].iat[0] / mark, np.mean(c) / mark, np.std(c, ddof=1) / mark,
            slope / mark, np.corrcoef(x, c)[0, 1] ** 2, (mark - (slope * window + intercept)) / mark,
            high.max() / mark, low.min() / mark, np.quantile(c, 0.8) / mark, np.quantile(c, 0.2) / mark,
            rankdata(c)[-1] / window, (mark - low.min()) / (high.max() - low.min() + 1e-12),
            imax / window, imin / window, (imax - imin) / window,
            np.corrcoef(c, np.log1p(vol))[0, 1], np.corrcoef(ratio, np.log1p(vratio))[0, 1],
            (dc > 0).mean(), (dc < 0).mean(), ((dc > 0).sum() - (dc < 0).sum()) / window,
            dc[dc > 0].sum() / cid, -dc[dc < 0].sum() / cid, dc.sum() / cid,
            vol.mean() / (vol[-1] + 1e-12), vol.std(ddof=1) / (vol[-1] + 1e-12), vw.std(ddof=1) / (vw.mean() + 1e-12),
            dv[dv > 0].sum() / vid, -dv[dv < 0].sum() / vid, dv.sum() / vid,
        ]
        np.testing.assert_allclose(actual[[f'{n}{window}' for n in names]].iloc[-1], expected, atol=1e-9)
    h, low = bars['high'].iat[-1], bars['low'].iat[-1]
    body, width = mark - o, h - low
    top, bottom, shift = h - max(o, mark), min(o, mark) - low, 2 * mark - h - low
    expected_bar = [body / o, width / o, body / (width + 1e-12), top / o, top / (width + 1e-12),
                    bottom / o, bottom / (width + 1e-12), shift / o, shift / (width + 1e-12),
                    o / mark, h / mark, low / mark, vwap / mark]
    np.testing.assert_allclose(actual[bar_names].iloc[-1], expected_bar)
    pd.testing.assert_frame_equal(alpha158(bars.iloc[:-7]), actual.iloc[:-7], rtol=1e-10, atol=1e-10)
    close_only = alpha158(bars[['close']])
    assert close_only.notna().any().sum() == 75
    assert close_only[['KMID', 'VWAP0', 'MAX60', 'CORR20', 'WVMA20']].isna().all().all()


def test_alpha158_ties_and_constant_mask():
    close = pd.Series([4., 6., 9., 9., 9., 9., 9.])
    factors = alpha158(pd.DataFrame({'close': close, 'high': close + 1, 'low': close - 1, 'volume': 100.}))
    assert factors['IMAX5'].iat[4] == 3 / 5
    assert factors['RANK5'].iat[-1] == 3 / 5
    assert np.isnan(factors['RSQR5'].iat[-1])
    assert factors['CORR5'].isna().all()


@pytest.mark.parametrize(('model', 'module'), [('chronos_bolt', 'chronos'), ('alpha158_lgbm', 'lightgbm')])
def test_missing_extra_publish_cli(model, module, tmp_path):
    if find_spec(module) is not None:
        pytest.skip('requires the installation without research-models')
    run = subprocess.run([sys.executable, '-m', 'openinvest.cli', 'research_bundle', 'publish', str(tmp_path / 'unused'),
                          '--as-of', '2026-08-21T00:00:00Z', '--version', 'v1', '--author', 'publisher',
                          '--expires-at', '2027-01-01T00:00:00Z', '--signing-key', str(tmp_path / 'unused.pem'),
                          '--output-dir', str(tmp_path / 'mirror'), '--model', model], capture_output=True, text=True)
    assert run.returncode == 1 and 'Traceback' not in run.stderr
    assert json.loads(run.stdout) == {'status': 'error', 'error': f'{model} requires the research-models extra. '
                                     'Run `uv sync --extra research-models` in the repository.'}
    assert not (tmp_path / 'mirror').exists()


@pytest.fixture
def stub_torch(monkeypatch):
    torch = ModuleType("torch")
    torch.cuda = SimpleNamespace(is_available=lambda: False)
    torch.float32 = np.float32
    monkeypatch.setitem(sys.modules, "torch", torch)

    def require(model, *modules):
        assert model == "chronos_bolt" and modules == ("chronos", "torch")

    monkeypatch.setattr(research_price_models, "_require", require)
    monkeypatch.setattr(research_price_models, "version", lambda name: "fixture")
    return torch


@pytest.mark.parametrize("explicit,env,available,resolved,checks_cuda", [
    (None, None, True, "cpu", False),
    ("cpu", "cuda", True, "cpu", False),
    ("cuda", "cpu", True, "cuda", True),
    ("auto", None, True, "cuda", True),
    ("auto", None, False, "cpu", True),
    (None, " AuTo ", True, "cuda", True),
    (None, " CUDA ", True, "cuda", True),
    (None, " cPu ", True, "cpu", False),
])
def test_chronos_device_resolution(explicit, env, available, resolved, checks_cuda, stub_torch, monkeypatch):
    if env is not None:
        monkeypatch.setenv("OPENINVEST_CHRONOS_DEVICE", env)
    checks = []

    def check_cuda():
        checks.append(True)
        return available

    monkeypatch.setattr(stub_torch.cuda, "is_available", check_cuda)
    models = research_price_models.PriceModels(("chronos_bolt",), device=explicit)
    assert models.chronos_device == models.provenance["chronos_bolt"]["device"] == resolved
    assert models.provenance["chronos_bolt"]["dtype"] == "float32"
    assert checks == ([True] if checks_cuda else [])


def test_chronos_explicit_cuda_unavailable(stub_torch):
    with pytest.raises(research_price_models.ResearchModelsUnavailable, match="CUDA"):
        research_price_models.PriceModels(("chronos_bolt",), device="cuda")
    models = research_price_models.PriceModels(("internal_calibrated_regime",), device="cuda")
    assert "chronos_bolt" not in models.provenance


@pytest.mark.parametrize("explicit,env", [("invalid", "cpu"), (None, "invalid"), ("", "cuda")])
def test_chronos_invalid_device_rejected_without_loading_model(explicit, env, monkeypatch):
    monkeypatch.setenv("OPENINVEST_CHRONOS_DEVICE", env)
    with pytest.raises(ValueError, match="device must be cpu, cuda, or auto"):
        research_price_models.PriceModels(("internal_calibrated_regime",), device=explicit)


@pytest.mark.parametrize("device,batch_sizes", [("cuda", [32, 1]), ("cpu", [8, 8, 8, 8, 1])])
def test_chronos_batches_float32_and_moves_quantiles_to_cpu(device, batch_sizes, stub_torch, monkeypatch):
    loads, sizes, transfers = [], [], []

    class Quantiles:
        def __init__(self, values):
            self.values = values

        def detach(self):
            transfers.append("detach")
            return self

        def cpu(self):
            transfers.append("cpu")
            return self

        def numpy(self):
            transfers.append("numpy")
            return self.values

    class Pipeline:
        @classmethod
        def from_pretrained(cls, repo, **options):
            loads.append((repo, options))
            return cls()

        def predict_quantiles(self, contexts, *, prediction_length, quantile_levels):
            sizes.append(len(contexts))
            assert all(context.dtype == np.float32 for context in contexts)
            deciles = np.linspace(90, 110, len(quantile_levels), dtype=np.float32)
            grid = np.broadcast_to(deciles, (len(contexts), prediction_length, len(quantile_levels)))
            return Quantiles(grid), None

    monkeypatch.setattr(stub_torch.cuda, "is_available", lambda: True)
    stub_torch.tensor = np.asarray
    chronos = ModuleType("chronos")
    chronos.ChronosBoltPipeline = Pipeline
    monkeypatch.setitem(sys.modules, "chronos", chronos)
    close = _bars()["close"] * 0 + 100
    models = research_price_models.PriceModels(("chronos_bolt",), device=device)
    forecasts = models.chronos_quantiles_batch([(close, close.index, HORIZONS)] * 33)

    assert loads == [(CHRONOS_REPO, {"revision": CHRONOS_REVISION, "device_map": device, "dtype": stub_torch.float32,
                                     "use_safetensors": True, "token": False})]
    assert sizes == batch_sizes and transfers == ["detach", "cpu", "numpy"] * len(batch_sizes)
    assert len(forecasts) == 33 and all(set(row) == set(HORIZONS) for row in forecasts)
    assert forecasts[-1]["60d"]["p10"] == pytest.approx(-0.1)
    assert forecasts[-1]["60d"]["p90"] == pytest.approx(0.1)


def _release(tmp_path, monkeypatch, selected):
    bars = _bars()
    archive = {'universe_id': 'public-us', 'universe_version': 'u1',
               'universe_available_at': '2026-08-09T00:00:00Z', 'symbols': ['SAMPLE'], 'currency': 'USD',
               'price_basis': 'raw_close', 'periods_per_year': 252,
               'execution': {'SAMPLE': {'basis': 'close_fee_schedule', 'buy_fee_rate': 0.001,
                                        'sell_fee_rate': 0.002, 'source': 'synthetic fee schedule'}},
               'observations': [dict(symbol='SAMPLE', closed_at=at.isoformat(),
                                     available_at=(at + timedelta(minutes=1)).isoformat(), **row.to_dict())
                                for at, row in bars.iterrows()]}
    key = Ed25519PrivateKey.generate()
    keyfile, source, mirror = (tmp_path / name for name in ('publisher.pem', 'source.json', 'mirror'))
    keyfile.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                         serialization.NoEncryption()))
    clock = pd.Timestamp('2026-08-22T00:00:00Z').to_pydatetime()
    monkeypatch.setattr(decision_evidence, 'utc_now', lambda: clock)

    def publish():
        source.write_text(json.dumps(archive), newline="\n")
        return research_publisher.publish_research_bundle(
            source, models=selected, as_of='2026-08-21T00:00:00Z', version='v1', author='publisher',
            expires_at=(clock + timedelta(days=2)).isoformat(), signing_key=keyfile, output_dir=mirror,
        )

    ref = publish()
    release = mirror / 'public-us/v1.json'
    return archive, key, clock, publish, ref, release


def test_signed_price_comparison_rejects_wrong_stage_and_is_point_in_time(tmp_path, monkeypatch):
    chosen = ('sklearn_quantile', 'internal_calibrated_regime')
    archive, key, clock, publish, ref, release = _release(tmp_path, monkeypatch, chosen)
    payload = json.loads(release.read_bytes())['payload']
    audit = payload['research_audit']
    assert payload['schema_version'] == 4
    assert audit['selected_models'] == list(chosen)
    asset = audit['assets']['SAMPLE']
    for h in HORIZONS:
        window = asset['windows'][h]
        assert window['statistics']['n_trials'] == PRICE_TRIAL_BUDGET
        assert window['models'][chosen[0]]['stage'] == 'shadow_only'
        quantiles = payload['fields']['return_distribution']['values']['SAMPLE']['windows'][h]
        assert all(window['models'][chosen[0]]['forecast'][name] == value for name, value in quantiles.items())
    assert 0 < asset['windows']['5d']['sample']['n'] < 30
    archive['observations'].append({**archive['observations'][80], 'available_at': '2026-08-21T00:00:00.000000001Z',
                                    'close': 999.0, 'volume': 90000000.0})
    assert publish() == ref

    data_root = tmp_path / 'consumer'
    review_synthetic_release(data_root, release.parents[1], key.public_key().public_bytes_raw().hex(), payload,
                             payload['fields'], feature_version=research_bundle.FEATURE_VERSION)
    assert research_bundle.get_research_bundle('public-us', clock, 'v1', root=data_root) == ref
    evaluated = research_bundle.resolve_research_view(ref, clock, 'evaluate', root=data_root)
    assert evaluated['research_audit']['selected_models'] == list(chosen)
    assert set(evaluated['shadow']['SAMPLE']) >= {'return_distribution'}
    advice = research_bundle.resolve_research_view(ref, clock, 'advice', root=data_root)
    assert 'return_distribution' not in advice['assets']['SAMPLE']

    altered = deepcopy(payload)
    altered['research_audit']['assets']['SAMPLE']['windows']['5d']['models'][chosen[0]]['stage'] = 'advice_candidate'
    with pytest.raises(ValueError, match='stage does not match'):
        research_bundle.ResearchPayload.model_validate(altered)
    altered = deepcopy(payload)
    altered['research_audit']['assets']['SAMPLE']['windows']['5d']['sample']['first_origin'] = '2025-06-30T20:00:00Z'
    with pytest.raises(ValueError, match='predates the clean OOS window'):
        research_bundle.ResearchPayload.model_validate(altered)


def test_price_gate_requires_calibration_dsr_hac_sample_and_known_costs():
    name = 'alpha158_lgbm'
    window = {'sample': {'eligible_n': 40, 'n': 38}, 'statistics': {'trials': {
        name: {'dsr': 0.97, 'rank_ic': 0.15, 'nw_hac_t': 2.1},
    }}, 'models': {name: {'forecast': {'effective_n': 25}, 'calibration': {'coverage': 0.8, 'brier': 0.18}},
                   'unconditional': {'calibration': {'brier': 0.21}}}}
    assert price_model_qualified(window, name, costs_known=True)
    assert not price_model_qualified(window, name, costs_known=False)
    for section, key, value in ((window['sample'], 'n', 31),
                                (window['statistics']['trials'][name], 'nw_hac_t', 2.0),
                                (window['statistics']['trials'][name], 'rank_ic', 0.0),
                                (window['statistics']['trials'][name], 'dsr', 0.95),
                                (window['models'][name]['calibration'], 'coverage', 0.74),
                                (window['models'][name]['calibration'], 'brier', 0.209)):
        old = section[key]
        section[key] = value
        assert not price_model_qualified(window, name, costs_known=True)
        section[key] = old


@pytest.fixture
def chronos_release(account, tmp_path, monkeypatch):
    monkeypatch.setattr(research_price_models, "_require", lambda *args: None)
    monkeypatch.setattr(research_price_models, "version", lambda name: "test")

    def quantiles(self, close, dates, horizons):
        steps = {"5d": 3, "20d": 14, "60d": 42}
        return {h: {"n": len(close), "effective_n": None, "p10": -0.05, "p50": 0.01, "p90": 0.07,
                    "p_below": 0.4, "session_step": steps[h]} for h in horizons}

    monkeypatch.setattr(research_price_models.PriceModels, "_chronos_quantiles", quantiles)
    _, key, clock, _, ref, release = _release(tmp_path, monkeypatch, ("chronos_bolt",))
    payload = json.loads(release.read_bytes())["payload"]
    review_synthetic_release(account.data_root, release.parents[1], key.public_key().public_bytes_raw().hex(),
                             payload, ("return_distribution",), feature_version=research_bundle.FEATURE_VERSION)
    assert research_bundle.get_research_bundle("public-us", clock, "v1", root=account.data_root) == ref
    return ref, clock, payload


def test_chronos_risk_displays_with_qualified_sources_and_shadow_forecast(account, chronos_release, monkeypatch):
    ref, clock, payload = chronos_release
    view = research_bundle.resolve_research_view(ref, clock, "advice", root=account.data_root)
    assert view["status"] == "available" and not view["assets"]
    interval = view["descriptive_risk"]["SAMPLE"]
    assert interval["kind"] == "descriptive_risk" and interval["nominal_coverage"] == 0.8
    assert set(interval["windows"]) == {"5d"}
    window = payload["research_audit"]["assets"]["SAMPLE"]["windows"]["5d"]
    assert interval["windows"]["5d"] == {
        "p10": -0.05, "p90": 0.07, "session_step": 3, "oos_n": window["sample"]["n"],
        "coverage": window["models"]["chronos_bolt"]["calibration"]["coverage"],
        "brier": window["models"]["chronos_bolt"]["calibration"]["brier"],
        "last_outcome_available_at": window["sample"]["last_outcome_available_at"],
    }
    assert window["models"]["chronos_bolt"]["stage"] == "shadow_only"
    for cutoff in (clock - timedelta(seconds=1), clock + timedelta(days=2)):
        assert "descriptive_risk" not in research_bundle.resolve_research_view(
            ref, cutoff, "evaluate", root=account.data_root,
        )

    account.update_fields("strategy", target_assets=[{"symbol": "SAMPLE"}])
    prompts = {}
    monkeypatch.setattr(debate, "_create_agent", _make_hold_cio_agent_factory(prompts))
    row = direct(["SAMPLE"], ref)["SAMPLE"]
    brief = coordinator.prepare_committee_brief("SAMPLE", research_bundle_ref=ref)
    assert row["research_view"] == brief["research_view"]
    assert row["research_view"]["descriptive_risk"] == interval and not row["research_view"]["parameters"]
    for prompt in (prompts["cio"], brief["prompts"]["cio"]):
        assert "CHRONOS-BOLT DESCRIPTIVE RISK" in prompt
        assert "QUALIFIED PUBLIC RESEARCH PARAMETERS" not in prompt
    plan = action_plan.build_action_plan()
    assert plan["status"] == "blocked" and plan["rows"] == []
    assert "-5.00% 至 +7.00%" in plan["descriptive_risk"]["SAMPLE"]["windows"]["5d"]["summary"]

    authority = account.data_root / "integrity/research_authority.json"
    trust = json.loads(authority.read_text())
    trust["revoked_sha256"].append(ref["sha256"])
    authority.write_text(json.dumps(trust), newline="\n")
    assert "descriptive_risk" not in action_plan.build_action_plan()


@pytest.mark.parametrize("withdrawal", ["publisher_hash", "local_hash"])
def test_chronos_risk_rejects_revoked_ancestor(account, chronos_release, withdrawal):
    ref, clock, payload = chronos_release
    root = account.data_root
    registry = root / "integrity/eligibility.json"
    snapshot = json.loads(registry.read_text())
    records = snapshot["artifacts"]
    parent_id, = payload["parent_hashes"]
    parent = records[parent_id]
    raw_id, archive_id = "source:raw_closes", "source:close_archive"
    raw_hash, archive_hash = "a" * 64, "b" * 64
    records[raw_id] = {**parent, "sha256": raw_hash}
    records[archive_id] = {**parent, "sha256": archive_hash, "origin": "derived",
                           "parents": [raw_id], "parent_hashes": {raw_id: raw_hash}}
    parent.update(origin="derived", parents=[archive_id], parent_hashes={archive_id: archive_hash})
    registry.write_text(json.dumps(snapshot), newline="\n")

    account.update_fields("strategy", target_assets=[{"symbol": "SAMPLE"}])
    brief = coordinator.prepare_committee_brief("SAMPLE", research_bundle_ref=ref)
    assert brief["research_view"]["descriptive_risk"] and not brief["research_view"]["parameters"]

    if withdrawal == "publisher_hash":
        authority = root / "integrity/research_authority.json"
        trust = json.loads(authority.read_text())
        trust["revoked_sha256"].append(raw_hash)
        authority.write_text(json.dumps(trust), newline="\n")
    else:
        Eligibility(root).revoke(raw_hash, "upstream closing prices withdrawn")

    for use in ("evaluate", "advice"):
        view = research_bundle.resolve_research_view(ref, clock, use, root=root)
        assert view["reason"] == "parent_unqualified"
        assert "descriptive_risk" not in view
    with pytest.raises(EvidenceUnavailable, match="descriptive risk expired or lost source eligibility"):
        decision_evidence.load_context(account.root, brief["context_id"], "SAMPLE")


def test_real_optional_models_sign_and_publish_offline(tmp_path, monkeypatch):
    if os.environ.get('OPENINVEST_TEST_CHRONOS') != '1':
        pytest.skip('requires the research-models extra and the pinned Hugging Face snapshot in HF_HUB_CACHE')
    import torch
    from huggingface_hub import try_to_load_from_cache

    monkeypatch.setenv('HF_HUB_OFFLINE', '1')
    weights = try_to_load_from_cache(CHRONOS_REPO, 'model.safetensors', revision=CHRONOS_REVISION)
    assert isinstance(weights, str), 'prime HF_HUB_CACHE with the pinned official checkpoint'
    with open(weights, 'rb') as model_file:
        assert file_digest(model_file, 'sha256').hexdigest() == '06a6a19bbe74bc10a9cd193bd4bf2bf638ae07f7e0d51653ae7ab8ea968a21dd'
    assert torch.version.cuda is None

    _, key, _, _, _, release = _release(tmp_path, monkeypatch, PRICE_MODELS)
    envelope = research_bundle.ResearchEnvelope.from_bytes(release.read_bytes())
    key.public_key().verify(bytes.fromhex(envelope.signature), research_bundle.canonical_payload_bytes(envelope.payload))
    payload = research_bundle.ResearchPayload.model_validate(envelope.payload)
    audit = payload.research_audit
    assert audit.model_provenance['chronos_bolt']['revision'] == CHRONOS_REVISION
    assert audit.model_provenance['alpha158_lgbm']['objectives'] == ['quantile', 'binary', 'lambdarank']
    windows = audit.assets['SAMPLE'].windows
    dates = _bars().index.normalize()
    for h, window in windows.items():
        chrono = window.models['chronos_bolt'].forecast
        lightgbm = window.models['alpha158_lgbm'].forecast
        assert chrono.n == len(dates) and 1 < chrono.session_step <= int(h[:-1])
        assert chrono.p10 < chrono.p50 < chrono.p90
        assert chrono.effective_n is None
        assert lightgbm.n == sum(dates[60:] + pd.Timedelta(h) <= dates[-1])
        assert lightgbm.p10 < lightgbm.p90 and np.isfinite(lightgbm.rank_score)
    assert windows['5d'].models['chronos_bolt'].calibration.brier >= 0
    assert windows['5d'].models['alpha158_lgbm'].calibration.pinball_loss > 0
