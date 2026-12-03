"""Real publication and offline consumption with an isolated synthetic market and account."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
import json
import math
import os
import subprocess
import sys

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
import pandas as pd
import pytest

from openinvest import cli
from openinvest.core import decision_evidence
from openinvest.core.committee import debate
from openinvest.core.evidence_eligibility import digest
from openinvest.core.runner import coordinator
from openinvest.services import research_bundle, research_publisher
from tests.integrity_helpers import review_synthetic_release
from tests.test_committee_contract import _make_hold_cio_agent_factory
from tests.test_committee_research_bundle import CLOCK, account, direct
from tests.test_prepare_committee import _mock_world

CUTOFF = '2026-01-30T00:00:00Z'


@pytest.fixture
def market(tmp_path, monkeypatch, capfd):
    observations = []
    sessions = pd.bdate_range(end='2026-01-29T21:00:00Z', periods=320)
    for i, instant in enumerate(sessions):
        for symbol, level, slope, amplitude in [('AAA', 100, 0.08, 0.9), ('BBB', 40, 0.04, 0.3)]:
            observations.append({
                'symbol': symbol, 'closed_at': instant.isoformat(),
                'available_at': (instant + timedelta(minutes=10)).isoformat(),
                'close': level + slope * i + amplitude * math.sin(i * 0.6),
            })
    archive = {
        'universe_id': 'public-us', 'universe_version': 'u1', 'universe_available_at': '2024-01-01T00:00:00Z',
        'symbols': ['AAA', 'BBB'], 'currency': 'USD', 'price_basis': 'raw_close', 'periods_per_year': 252, 'observations': observations,
    }
    key = Ed25519PrivateKey.generate()
    keyfile = tmp_path / 'publisher.pem'
    keyfile.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                          serialization.NoEncryption()))
    monkeypatch.setattr(decision_evidence, 'utc_now', lambda: CLOCK)

    def publish(origin):
        path = tmp_path / 'public-history.json'
        path.write_text(json.dumps(archive))
        args = cli.build_parser().parse_args([
            'research_bundle', 'publish', str(path), '--output-dir', str(origin),
            '--signing-key', str(keyfile), '--as-of', CUTOFF, '--author', 'test-publisher',
            '--version', 'v1', '--expires-at', (CLOCK + timedelta(days=7)).isoformat(),
        ])
        args.func(args)
        return json.loads(capfd.readouterr().out)

    return archive, key.public_key().public_bytes_raw().hex(), publish


def test_cutoff_excludes_future_closes_and_late_revisions(market, tmp_path, monkeypatch):
    archive, _, publish = market
    expected = publish(tmp_path / 'past')
    rows = archive['observations']
    last_eligible_bbb = rows[-1]
    # The revision concerns an old close but first reached the archive after the cutoff.
    rows.extend([{**rows[-2], 'available_at': '2026-01-30T00:00:00.000000001Z', 'close': 99999.0},
                 {**rows[-1], 'closed_at': '2026-01-30T21:00:00Z',
                  'available_at': '2026-01-30T21:05:00Z', 'close': 78000.0}])
    assert publish(tmp_path / 'extended') == expected
    release = 'public-us/v1.json'
    assert (tmp_path / 'extended' / release).read_bytes() == (tmp_path / 'past' / release).read_bytes()
    monkeypatch.setattr(decision_evidence, 'utc_now', lambda: CLOCK + timedelta(days=1))
    assert publish(tmp_path / 'past') == expected

    last_eligible_bbb['close'] *= 1.01
    assert publish(tmp_path / 'corrected') != expected
    frozen = json.loads((tmp_path / 'past' / release).read_text())['payload']
    corrected = json.loads((tmp_path / 'corrected' / release).read_text())['payload']
    assert corrected['fields'] != frozen['fields'] and corrected['parent_hashes'] != frozen['parent_hashes']
    with pytest.raises(ValueError, match='immutable'):
        publish(tmp_path / 'past')
    assert (tmp_path / 'extended' / release).read_bytes() == (tmp_path / 'past' / release).read_bytes()


def test_membership_and_exact_revision_cutoffs(market, tmp_path):
    archive, _, _ = market
    first = archive['observations'][0]
    updated = {**first, 'close': first['close'] * 1.05, 'available_at': CUTOFF}
    archive['observations'].insert(0, updated)  # Newest eligible revision may appear first in the file.
    path = tmp_path / 'history.json'
    path.write_text(json.dumps(archive))
    snapshot = research_publisher.build_research_snapshot(path, as_of=CUTOFF)
    assert snapshot['observations'][0]['close'] == updated['close']
    assert len(snapshot['observations']) == len(archive['observations']) - 1
    archive['universe_available_at'] = '2026-01-30T00:00:00.000000001Z'
    path.write_text(json.dumps(archive))
    with pytest.raises(ValueError, match='universe membership'):
        research_publisher.build_research_snapshot(path, as_of=CUTOFF)


def test_concurrent_retries_and_corrupt_origin(market, tmp_path):
    archive, _, _ = market
    source = tmp_path / 'concurrent-closes.json'
    source.write_text(json.dumps(archive))
    origin = tmp_path / 'origin'

    def release(author):
        return research_publisher.publish_research_bundle(
            source, version='v1', as_of=CUTOFF, author=author, output_dir=origin,
            signing_key=tmp_path / 'publisher.pem', expires_at=(CLOCK + timedelta(days=7)).isoformat(),
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        attempts = [pool.submit(release, author) for author in ('first', 'second')]
    assert sum(attempt.exception() is None for attempt in attempts) == 1
    loser = next(attempt for attempt in attempts if attempt.exception())
    with pytest.raises(ValueError, match='immutable'):
        loser.result()
    path = origin / 'public-us/v1.json'
    published = json.loads(path.read_bytes())
    author = published['payload']['author']
    winner = next(attempt for attempt in attempts if not attempt.exception())
    assert release(author) == winner.result()
    assert datetime.fromisoformat(published['payload']['first_available_at']) == CLOCK > datetime.fromisoformat(CUTOFF)
    published['payload']['first_available_at'] = CUTOFF
    path.write_text(json.dumps(published))
    with pytest.raises(ValueError, match='immutable'):
        release(author)
    path.write_text('null')
    with pytest.raises(ValueError):
        release(author)
    assert path.read_text() == 'null'


def test_signed_publication_to_both_committee_paths_and_constrained_plan(market, account, tmp_path, monkeypatch):
    archive, public_key, publish = market
    origin = tmp_path / 'origin'
    ref = publish(origin)
    file = origin / 'public-us/v1.json'
    raw = file.read_bytes()
    payload = json.loads(raw)['payload']
    assert datetime.fromisoformat(payload['first_available_at']) == CLOCK
    assert datetime.fromisoformat(payload['training_cutoff']) == datetime.fromisoformat(archive['observations'][-1]['closed_at'])
    assert datetime.fromisoformat(payload['data_available_at']) == datetime.fromisoformat(archive['observations'][-1]['available_at'])
    assert payload['schema_version'] == 2 and payload['price_basis'] == 'raw_close'
    assert datetime.fromisoformat(payload['input_as_of']) == datetime.fromisoformat(CUTOFF)
    snapshot = research_publisher.build_research_snapshot(tmp_path / 'public-history.json', as_of=CUTOFF)
    source_digest = digest(snapshot)
    assert payload['parent_hashes'] == {f'public_closes:{source_digest}': source_digest}
    assert payload['protocol_sha256'] == digest(research_publisher.research_protocol(periods_per_year=252))
    assert set(payload['fields']) == {'return_distribution', 'annualized_volatility', 'target_weight'}
    review_synthetic_release(account.data_root, origin, public_key, payload, ['annualized_volatility'],
                             feature_version='regime-risk-v1')

    def consumer_cli(*args):
        result = subprocess.run(
            [sys.executable, '-m', 'openinvest.cli', 'research_bundle', *map(str, args), '--as-of', CLOCK.isoformat()],
            env={**os.environ, 'INVEST_HOME': str(account.data_root)}, check=True, capture_output=True, text=True,
        )
        return json.loads(result.stdout)

    with pytest.raises(ValueError, match='not yet available'):
        research_bundle.get_research_bundle('public-us', CUTOFF, 'v1', root=account.data_root)
    tampered = json.loads(raw)
    tampered['payload']['fields']['return_distribution']['values']['AAA']['windows']['5d']['n'] += 1
    file.write_text(json.dumps(tampered))
    with pytest.raises(ValueError, match='signature verification'):
        research_bundle.get_research_bundle('public-us', CLOCK, 'v1', root=account.data_root)
    assert not (account.data_root / 'research_bundles/public-us/v1.json').exists()
    file.write_bytes(raw)
    assert consumer_cli('get', 'public-us', 'v1') == ref
    file.unlink()  # All remaining consumers must resolve the immutable cache.

    evaluation = research_bundle.resolve_research_view(ref, CLOCK, 'evaluate', root=account.data_root)
    assert set(evaluation['assets']['AAA']) == {'annualized_volatility'}
    assert evaluation['shadow']['AAA']['return_distribution'] == payload['fields']['return_distribution']['values']['AAA']
    review_synthetic_release(account.data_root, origin, public_key, payload, payload['fields'],
                             feature_version='regime-risk-v1')

    monkeypatch.setattr(debate, '_create_agent', _make_hold_cio_agent_factory({}))
    row = direct(['AAA'], ref)['AAA']
    brief = coordinator.prepare_committee_brief('AAA', research_bundle_ref=ref)
    assert row['research_view'] == brief['research_view']
    assert brief['research_view']['input_as_of'] == payload['input_as_of']
    parameters = row['research_view']['parameters']
    assert parameters == {name: {'kind': field['kind'], 'unit': field['unit'], 'value': field['values']['AAA']}
                          for name, field in payload['fields'].items()}
    assert set(parameters['return_distribution']['value']['windows']) == {'5d', '20d', '60d'}
    assert parameters['annualized_volatility']['value'] > 0

    def save(name, content):
        path = tmp_path / name
        path.write_text(json.dumps(content))
        return path

    position = {'price': 10, 'currency': 'USD', 'quote_qualified': True, 'history_basis_qualified': True,
                'history_price_basis': 'raw_close', 'units': 0, 'sellable_units': 0, 'lot_size': 1}
    snapshot = save('account.json', {
        'currency': 'USD', 'observed_at': CLOCK.isoformat(), 'equity': 10000, 'available_cash': 10000,
        'allocation_cash_eligible': True, 'fee_rate': 0, 'positions': {'AAA': position, 'BBB': position},
    })
    policy = save('policy.json', {'cash_floor': 100, 'remaining_loss_budget': 25, 'stress_loss_fraction': 0.25,
                                  'prohibited_buys': ['BBB'], 'prohibited_sells': [], 'execution_authorized': True})
    ref_file = save('ref.json', ref)
    plan = consumer_cli('preview', ref_file, snapshot, policy)
    assert plan['raw_market_proposal'] == payload['fields']['target_weight']['values']
    assert plan['decision_status'] == 'CONSTRAINED' and plan['execution_permitted']
    assert plan['rows']['AAA']['units'] == 10 and 'loss_budget_limit' in plan['rows']['AAA']['constraints']
    assert plan['rows']['BBB']['units'] == 0 and 'buy_prohibited' in plan['rows']['BBB']['constraints']
    assert plan['allocatable_amount'] == 100 and plan['estimated_incremental_stress_loss'] == 25

    review_synthetic_release(account.data_root, origin, public_key, payload, ['annualized_volatility'],
                             feature_version='regime-risk-v1')
    denied_plan = consumer_cli('preview', ref_file, snapshot, policy)
    assert denied_plan['decision_status'] == 'NO_PROPOSAL' and not denied_plan['rows']
    assert denied_plan['allocatable_amount'] == 0 and not denied_plan['execution_permitted']
