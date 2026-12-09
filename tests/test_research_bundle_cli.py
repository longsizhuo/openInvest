"""Run the signed-bundle workflow through the same entry points as a local agent."""
import argparse
import json
import os
import subprocess
import sys

import pytest

from openinvest import cli, remote_dispatch
from tests.test_run_committee_cached import PERSIST_MD, _cli_env


def test_cli_fetch_resolve_and_preview(tmp_path, research_publication):
    ref = research_publication(tmp_path)
    env = {**os.environ, 'INVEST_HOME': str(tmp_path)}
    as_of = '2026-02-01T00:00:00Z'

    def run(*args):
        command = [sys.executable, '-m', 'openinvest.cli', 'research_bundle', *args, '--as-of', as_of]
        result = subprocess.run(command, env=env, capture_output=True, text=True, check=True)
        return json.loads(result.stdout)

    downloaded = run('get', ref['universe_id'], ref['version'])
    assert downloaded == ref
    ref_file = tmp_path / 'ref.json'
    ref_file.write_text(json.dumps(downloaded))
    view = run('resolve', ref_file, '--use', 'evaluate')
    assert view['shadow']['AAA'] == {'factor_score': 0.77}

    account = tmp_path / 'account.json'
    position = {'currency': 'USD', 'price': 10, 'quote_qualified': True,
                'history_basis_qualified': True, 'history_price_basis': 'adjusted_close',
                'units': 0, 'sellable_units': 0, 'lot_size': 1}
    account.write_text(json.dumps({
        'currency': 'USD', 'equity': 1000, 'fee_rate': 0, 'available_cash': 1000, 'observed_at': as_of,
        'allocation_cash_eligible': False, 'positions': {'AAA': position, 'BBB': position},
    }))
    policy = tmp_path / 'policy.json'
    policy.write_text(json.dumps({'cash_floor': 100, 'remaining_loss_budget': 300, 'stress_loss_fraction': 0.2,
                                  'prohibited_buys': [], 'prohibited_sells': [], 'execution_authorized': False}))
    plan = run('preview', ref_file, account, policy)
    assert plan['raw_market_proposal'] == {'AAA': 0.6, 'BBB': 0.3}
    assert plan['decision_status'] == 'REVIEW_REQUIRED'
    assert plan['allocatable_amount'] == 0 and not plan['execution_permitted']
    assert 'allocation_cash_unverified' in plan['rows']['AAA']['constraints']


def test_local_ref_reaches_both_cli_runners_despite_same_day_cache(tmp_path, monkeypatch, capfd):
    _cli_env(monkeypatch, tmp_path, PERSIST_MD)
    ref = {'universe_id': 'public-us', 'version': 'v1', 'sha256': 'a' * 64}
    path = tmp_path / 'ref.json'
    path.write_text(json.dumps(ref))
    calls = []
    receipt = {'context_id': 'synthetic', 'research_view': {'bundle_ref': ref, 'status': 'unavailable', 'reason': 'expired'}}

    def prepare(symbol, **options):
        calls.append(options['research_bundle_ref'])
        return {**receipt, 'asset': symbol}

    def run(**options):
        calls.append(options['research_bundle_ref'])
        return {'asset_committees': {'AAPL': {'input_health': receipt, 'verdict': {
            'verdict': 'HOLD', 'alloc_cny': 0, 'confidence': 0.5, 'reasoning_review': {'status': 'passed'},
        }}}}

    monkeypatch.setattr('openinvest.core.committee_runner.prepare_committee_brief', prepare)
    monkeypatch.setattr('openinvest.core.committee_runner.run_committee_session', run)
    for command in ('prepare_committee', 'run_committee'):
        args = cli.build_parser().parse_args([command, 'AAPL', '--research-bundle-ref', str(path)])
        args.func(args)
        response = json.loads(capfd.readouterr().out)
        assert response.get('status') != 'cached'
        assert {key: response[key] for key in receipt} == receipt
    assert calls == [ref, ref]


@pytest.mark.parametrize('command', ['run_committee', 'prepare_committee'])
def test_legacy_remote_cannot_drop_asked_for_bundle(tmp_path, monkeypatch, command):
    monkeypatch.setattr(remote_dispatch, '_request', lambda *a, **kw: pytest.fail('unexpected remote request'))
    with pytest.raises(SystemExit):
        remote_dispatch.maybe_dispatch_remote(argparse.Namespace(cmd=command, research_bundle_ref=tmp_path / 'ref'))
    assert not remote_dispatch.maybe_dispatch_remote(argparse.Namespace(cmd='research_bundle'))


def test_cli_and_mcp_cache_return_the_original_research_receipt(tmp_path, research_publication, monkeypatch, capfd):
    from openinvest.core.committee.evidence import research_for_symbol
    from openinvest.core.decision_evidence import utc_now
    from openinvest.core.decision_ledger import parse_committee_text
    from openinvest.services.research_bundle import resolve_research_view
    from tests.integrity_helpers import bind_cached_transcript
    from tests.test_run_committee_cached import _call_mcp

    _, transcript = _cli_env(monkeypatch, tmp_path, PERSIST_MD)
    monkeypatch.setattr('openinvest.core.memory_store.MEMORY_ROOT', tmp_path / 'memory')
    ref = research_publication(tmp_path, expires_at='2025-05-01T12:00:00Z')
    view = research_for_symbol(resolve_research_view(ref, utc_now(), 'advice', root=tmp_path), 'AAPL')
    assert view['reason'] == 'expired'
    sealed = bind_cached_transcript(tmp_path / 'memory', 'AAPL', PERSIST_MD, research_view=view)
    transcript.write_text(sealed)
    ref_file = tmp_path / 'ref.json'
    ref_file.write_text(json.dumps(ref))
    args = cli.build_parser().parse_args(['run_committee', 'AAPL', '--research-bundle-ref', str(ref_file)])
    args.func(args)
    local = json.loads(capfd.readouterr().out)
    assert local['status'] == 'cached'
    result = _call_mcp({'symbol': 'AAPL', 'research_bundle_ref': ref})
    assert not result.isError
    mcp = result.structuredContent['result']
    assert mcp['cached']
    expected_context = parse_committee_text(sealed)['input_health']['context_id']
    for response in (local, mcp):
        assert response['context_id'] == expected_context and response['research_view'] == view
