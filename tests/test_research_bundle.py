from datetime import datetime
import json

import pytest

from openinvest.core.evidence_eligibility import Eligibility
from openinvest.services.research_bundle import FEATURE_VERSION, get_research_bundle, resolve_research_view

AS_OF = '2026-01-01T00:00:00Z'


@pytest.fixture(autouse=True)
def local_clock(monkeypatch):
    monkeypatch.setattr('openinvest.core.decision_evidence.utc_now', lambda: datetime.fromisoformat(AS_OF))


def authority(root):
    path = root / 'integrity/research_authority.json'
    return path, json.loads(path.read_text())


def test_purpose_specific_projection_and_offline_resolution(tmp_path, research_publication):
    ref = research_publication(tmp_path)
    (tmp_path / 'public-origin/public-us/v1.json').unlink()
    advice = resolve_research_view(ref, AS_OF, 'advice', root=tmp_path)
    assert advice['assets']['AAA'] == {'annualized_volatility': 0.3, 'target_weight': 0.6}
    assert not advice['shadow'] and 'factor_score' not in advice['fields']
    evaluation = resolve_research_view(ref, AS_OF, 'evaluate', root=tmp_path)
    assert evaluation['assets'] == advice['assets']
    assert evaluation['shadow'] == {'AAA': {'factor_score': 0.77}}
    audit = resolve_research_view(ref, AS_OF, 'audit', root=tmp_path)
    assert not audit['assets'] and audit['shadow']['AAA']['target_weight'] == 0.6
    with pytest.raises(ValueError, match='unknown research use'):
        resolve_research_view(ref, AS_OF, 'publish', root=tmp_path)


def test_download_requests_one_public_static_object(tmp_path, research_publication, monkeypatch):
    ref = research_publication(tmp_path)
    path, trust = authority(tmp_path)
    trust['origin'] = 'https://public.example/research'
    path.write_text(json.dumps(trust))
    raw = (tmp_path / 'public-origin/public-us/v1.json').read_bytes()
    calls = []

    def send(session, request, **kwargs):
        calls.append((request.method, request.url, dict(request.headers), request.body, kwargs))
        from types import SimpleNamespace
        return SimpleNamespace(status_code=200, content=raw)

    monkeypatch.setattr('requests.Session.send', send)
    netrc = tmp_path / 'test.netrc'
    netrc.write_text('machine public.example login test-account password test-password')
    monkeypatch.setenv('NETRC', str(netrc))
    monkeypatch.setenv('REQUESTS_CA_BUNDLE', str(tmp_path / 'publisher-ca.pem'))
    assert get_research_bundle('public-us', AS_OF, 'v1', root=tmp_path) == ref
    [(method, url, headers, body, transport)] = calls
    assert (method, url, headers, body) == ('GET', 'https://public.example/research/public-us/v1.json', {}, None)
    assert transport['allow_redirects'] is False and transport['verify'] == str(tmp_path / 'publisher-ca.pem')
    with pytest.raises(ValueError, match='unknown public universe'):
        get_research_bundle('AAA', AS_OF, 'v1', root=tmp_path)
    with pytest.raises(ValueError):
        get_research_bundle('public-us', AS_OF, '../v1', root=tmp_path)
    assert len(calls) == 1


def test_signed_version_pin_and_cached_integrity(tmp_path, research_publication):
    ref = research_publication(tmp_path)
    with pytest.raises(ValueError, match='immutable research bundle version conflict'):
        research_publication(tmp_path, price_basis='raw_close')
    assert resolve_research_view(ref, AS_OF, 'advice', root=tmp_path)['price_basis'] == 'adjusted_close'
    with pytest.raises(ValueError, match='reference digest'):
        resolve_research_view({**ref, 'sha256': '0' * 64}, AS_OF, 'evaluate', root=tmp_path)
    path = tmp_path / 'research_bundles/public-us/v1.json'
    envelope = json.loads(path.read_text())
    envelope['payload']['fields']['target_weight']['values']['AAA'] = 0.1
    path.write_text(json.dumps(envelope))
    with pytest.raises(ValueError, match='signature verification'):
        resolve_research_view(ref, AS_OF, 'audit', root=tmp_path)


def test_duplicate_json_and_version_substitution(tmp_path, research_publication):
    ref = research_publication(tmp_path)
    released = tmp_path / 'public-origin/public-us/v1.json'
    released.with_name('v2.json').write_bytes(released.read_bytes())
    with pytest.raises(ValueError, match='signed universe/version'):
        get_research_bundle('public-us', AS_OF, 'v2', root=tmp_path)
    released.write_text(released.read_text().replace('"currency":', '"currency": "CAD", "currency":'))
    with pytest.raises(ValueError, match='duplicate JSON'):
        get_research_bundle('public-us', AS_OF, 'v1', root=tmp_path)
    assert resolve_research_view(ref, AS_OF, 'advice', root=tmp_path)['currency'] == 'USD'


@pytest.mark.parametrize(('at', 'status'), [
    ('2025-01-02T23:59:59Z', 'not_yet_available'), ('2025-01-03T00:00:00Z', 'not_yet_effective'),
    ('2025-01-04T08:00:00+08:00', 'available'), ('2035-01-04T00:00:00Z', 'expired'),
])
def test_temporal_boundaries(tmp_path, research_publication, at, status):
    ref = research_publication(tmp_path)
    view = resolve_research_view(ref, at, 'advice', root=tmp_path)
    if status == 'available':
        assert view['status'] == 'available' and view['assets']
    else:
        assert (view['status'], view['reason'], view['assets']) == ('unavailable', status, {})
    with pytest.raises(ValueError, match='timezone'):
        resolve_research_view(ref, '2026-01-01', 'evaluate', root=tmp_path)
    with pytest.raises(ValueError, match='not yet available'):
        get_research_bundle('public-us', '2025-01-01T01:00:00Z', 'v1', root=tmp_path)


def test_future_as_of_cannot_unlock_advice(tmp_path, research_publication):
    later = '2026-01-01T00:00:01Z'
    ref = research_publication(tmp_path, effective_at=later)
    assert resolve_research_view(ref, AS_OF, 'advice', root=tmp_path)['reason'] == 'not_yet_effective'
    view = resolve_research_view(ref, later, 'advice', root=tmp_path)
    assert view['reason'] == 'future_advice_as_of' and not view['assets']
    assert resolve_research_view(ref, later, 'evaluate', root=tmp_path)['assets']
    assert resolve_research_view(ref, later, 'audit', root=tmp_path)['shadow']


@pytest.mark.parametrize('failure', ['before_data', 'future_review', 'missing_role', 'not_independent', 'author_reviewed'])
def test_predictive_approval_is_independent_and_point_in_time(tmp_path, research_publication, failure):
    ref = research_publication(tmp_path)
    path, trust = authority(tmp_path)
    grant = trust['approvals'][ref['sha256']]['target_weight']
    if failure == 'before_data':
        grant['reviewed_at'] = '2022-01-01T00:00:00Z'
    elif failure == 'future_review':
        grant['reviewed_at'] = '2026-02-01T09:30:00+08:00'
    elif failure == 'missing_role':
        del grant['reviewers']['statistics']
    elif failure == 'not_independent':
        grant['reviewers']['statistics'] = grant['reviewers']['engineering']
    else:
        grant['reviewers']['data'] = 'research-publisher'
    path.write_text(json.dumps(trust))
    assert resolve_research_view(ref, AS_OF, 'advice', root=tmp_path)['assets']['AAA'] == {'annualized_volatility': 0.3}
    assert resolve_research_view(ref, AS_OF, 'evaluate', root=tmp_path)['shadow']['AAA']['target_weight'] == 0.6


def test_review_of_frozen_data_can_precede_public_release(tmp_path, research_publication):
    ref = research_publication(tmp_path)
    path, trust = authority(tmp_path)
    trust['approvals'][ref['sha256']]['target_weight']['reviewed_at'] = '2025-01-02T12:00:00Z'
    path.write_text(json.dumps(trust))
    assert resolve_research_view(ref, AS_OF, 'advice', root=tmp_path)['assets']['AAA']['target_weight'] == 0.6


def test_legacy_c4_publisher_predictions_are_evaluation_only(tmp_path, research_publication):
    ref = research_publication(tmp_path, feature_version='regime-risk-v1', schema_version=2,
                               input_as_of='2025-01-02T12:00:00Z')
    path, trust = authority(tmp_path)
    trust['feature_version'] = 'regime-risk-v1'
    path.write_text(json.dumps(trust))
    assert resolve_research_view(ref, AS_OF, 'advice', root=tmp_path)['assets'] == {
        'AAA': {'annualized_volatility': 0.3},
        'BBB': {'annualized_volatility': 0.2},
    }
    assert resolve_research_view(ref, AS_OF, 'evaluate', root=tmp_path)['shadow']['AAA']['target_weight'] == 0.6


@pytest.mark.parametrize('revocation', ['bundle', 'parent', 'protocol', 'ledger_parent'])
def test_revocations_apply_even_to_rollbacks(tmp_path, research_publication, revocation):
    v1 = research_publication(tmp_path)
    v2 = research_publication(tmp_path, version='v2', rollback_version='v1')
    assert resolve_research_view(v2, AS_OF, 'advice', root=tmp_path)['rollback_version'] == 'v1'
    view = resolve_research_view(v1, AS_OF, 'advice', root=tmp_path)
    if revocation == 'ledger_parent':
        Eligibility(tmp_path).revoke('test:dataset', 'withdrawn')
    else:
        path, trust = authority(tmp_path)
        trust['revoked_sha256'] = [{'bundle': v1['sha256'], 'parent': view['parent_hashes']['test:dataset'],
                                   'protocol': view['protocol_sha256']}[revocation]]
        path.write_text(json.dumps(trust))
    view = resolve_research_view(v1, AS_OF, 'advice', root=tmp_path)
    assert (view['status'], view['reason'], view['assets']) == ('unavailable', 'revoked', {})


@pytest.mark.parametrize('change', [
    {'schema_version': 2, 'feature_version': FEATURE_VERSION, 'input_as_of': '2025-01-02T12:00:00Z'},
    {'schema_version': 3, 'feature_version': FEATURE_VERSION, 'input_as_of': '2025-01-02T12:00:00Z'},
    {'schema_version': 2}, {'schema_version': 2, 'input_as_of': '2025-01-01T12:00:00Z'},
    {'input_as_of': '2025-01-02T12:00:00Z'}, {'schema_version': True}, {'schema_version': 1.0}, {'effective_at': '2020-01-01T00:00:00Z'},
    {'training_cutoff': '2025-01-05T00:00:00Z'},
    {'data_available_at': '2029-01-01T00:00:00Z'},
    {'fields': {'target_weight': {'kind': 'descriptive_risk', 'unit': 'fraction', 'values': {'AAA': 0.3}}}},
    {'fields': {'factor_score': {'kind': 'predictive', 'unit': 'normalized_score', 'values': {'AAA': True}}}},
    {'fields': {'target_weight': {'kind': 'predictive', 'unit': 'fraction', 'values': {'AAA': 0.8, 'BBB': 0.3}}}},
    {'executable_script': 'pass'}, {'fields': {}}, {'rollback_version': 'v1'}, {'parent_hashes': {}},
])
def test_malformed_signed_releases_are_rejected(tmp_path, research_publication, change):
    with pytest.raises(ValueError):
        research_publication(tmp_path, **change)
    assert not (tmp_path / 'research_bundles/public-us/v1.json').exists()


@pytest.mark.parametrize('field', ['feature_version', 'universe_version'])
def test_incompatible_release_is_a_disabled_optional_input(tmp_path, research_publication, field):
    ref = research_publication(tmp_path, **{field: 'unsupported'})
    view = resolve_research_view(ref, AS_OF, 'evaluate', root=tmp_path)
    assert view['reason'] == 'incompatible_version' and not view['shadow'] and not view['assets']


@pytest.mark.parametrize('change', ['unknown', 'digest_changed', 'future_review', 'permission_lost',
                                     'parent_changed', 'ancestor_hash_revoked', 'ancestor_hash_withdrawn_in_ledger'])
def test_signed_grant_cannot_override_current_evidence_lineage(tmp_path, research_publication, change):
    ref = research_publication(tmp_path)
    path = tmp_path / 'integrity/eligibility.json'
    registry = json.loads(path.read_text())
    records = registry['artifacts']
    record = records['test:dataset']
    if change == 'unknown':
        del records['test:dataset']
    elif change == 'digest_changed':
        record['sha256'] = 'f' * 64
    elif change == 'future_review':
        record['reviewed_at'] = '2026-01-01T00:00:01Z'
    elif change == 'permission_lost':
        record['allowed_uses'] = ['evaluate']
    elif change == 'parent_changed':
        records['source:price'] = {**record, 'sha256': 'b' * 64}
        record.update(origin='derived', parents=['source:price'], parent_hashes={'source:price': 'a' * 64})
    else:
        records['source:price'] = {**record, 'sha256': 'b' * 64}
        record.update(origin='derived', parents=['source:price'], parent_hashes={'source:price': 'b' * 64})
        if change == 'ancestor_hash_withdrawn_in_ledger':
            Eligibility(tmp_path).revoke('b' * 64, 'ancestor content withdrawn')
        else:
            config, trust = authority(tmp_path)
            trust['revoked_sha256'].append('b' * 64)
            config.write_text(json.dumps(trust))
    path.write_text(json.dumps(registry))
    view = resolve_research_view(ref, AS_OF, 'advice', root=tmp_path)
    assert view['reason'] == 'parent_unqualified' and not view['assets']
    if change == 'permission_lost':
        assert resolve_research_view(ref, AS_OF, 'evaluate', root=tmp_path)['status'] == 'available'
    assert resolve_research_view(ref, AS_OF, 'audit', root=tmp_path)['shadow']


@pytest.mark.parametrize(('path', 'bad_value'), [
    ('kind', 'descriptive_risk'), ('unit', 'percent'), ('values.AAA.regime', 'unknown'),
    ('values.AAA.windows', {}), ('values.AAA.windows.61d', {}),
    ('values.AAA.windows.5d.p10', 0.02), ('values.AAA.windows.20d.p10', -1.01),
    ('values.AAA.windows.20d.n', 0), ('values.AAA.windows.60d.n', 1.5), ('values.AAA', 0.5),
])
def test_malformed_signed_conditional_distributions_are_rejected(tmp_path, research_publication, path, bad_value):
    windows = {h: {'n': 12, 'p10': -0.02, 'p50': 0.01, 'p90': 0.03} for h in ('5d', '20d', '60d')}
    field = {'kind': 'predictive', 'unit': 'simple_return_fraction',
             'values': {'AAA': {'regime': 'range_bound', 'windows': windows}}}
    target = field
    *parents, key = path.split('.')
    for parent in parents:
        target = target[parent]
    target[key] = bad_value
    with pytest.raises(ValueError):
        research_publication(tmp_path, schema_version=2, input_as_of='2025-01-02T00:00:00Z',
                             fields={'return_distribution': field})
    assert not (tmp_path / 'research_bundles/public-us/v1.json').exists()


def test_shared_research_grants_respect_ledger_exclusions(tmp_path, research_publication, monkeypatch):
    public, ledger = tmp_path / 'public', tmp_path / 'ledger'
    ref = research_publication(public)
    monkeypatch.setenv("INVEST_PUBLIC_RESEARCH_ROOT", str(public))
    assert get_research_bundle('public-us', AS_OF, 'v1', root=ledger) == ref
    assert resolve_research_view(ref, AS_OF, 'advice', root=ledger)['status'] == 'available'
    assert not (ledger / 'integrity/eligibility.json').exists()
    Eligibility(ledger).revoke('test:dataset', 'ledger-specific exclusion')
    assert resolve_research_view(ref, AS_OF, 'advice', root=ledger)['reason'] == 'revoked'
    assert resolve_research_view(ref, AS_OF, 'advice', root=public)['status'] == 'available'
