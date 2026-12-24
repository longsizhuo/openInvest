"""A signed research release, real sealed decisions and a captured native market vintage."""
from datetime import UTC, datetime, timedelta

import pytest

from openinvest.core import decision_evidence, memory_store
from openinvest.core.committee.evidence import research_for_symbol
from openinvest.services import action_plan
from openinvest.services.portfolio_risk import align_return_panel
from openinvest.services.research_bundle import resolve_research_view
from tests.integrity_helpers import bind_cached_transcript
from tests.test_committee_contract import _seed_minimal_memory
from tests.test_run_committee_cached import PERSIST_MD


@pytest.fixture
def account(tmp_path, monkeypatch, research_publication):
    now = datetime(2026, 5, 8, 22, tzinfo=UTC)
    monkeypatch.setattr(decision_evidence, 'utc_now', lambda: now)
    monkeypatch.setattr(memory_store, 'MEMORY_ROOT', tmp_path / 'memory')
    store = memory_store.MemoryStore()
    _seed_minimal_memory(store.root)
    fields = {'currency': 'USD', 'cash_floor': 170, 'remaining_loss_budget': 70, 'stress_loss_fraction': 0.2,
              'prohibited_buys': [], 'prohibited_sells': [],
              'fee_rates': {'AAA': {'buy': 0.025, 'sell': 0.005}, 'BBB': {'buy': 0.03, 'sell': 0.01}}}
    managed = [{'symbol': s, 'max_single_invest_cny': 1000} for s in ('AAA', 'BBB')]
    store.update_fields('strategy', target_assets=managed, target_allocation_stock=0.9,
                        target_allocation_cash=0.1, action_plan_policy=fields)
    store.update_fields('portfolio', cash={'USD': 500}, holdings=[
        {'symbol': s, 'units': q, 'kind': 'equity', 'unit_label': 'share', 'cost_currency': 'USD',
         'lot_size': 5, 'sellable_units': q} for s, q in (('AAA', 10), ('BBB', 20))])
    ref = research_publication(tmp_path)
    view = resolve_research_view(ref, now, 'advice', root=tmp_path)

    def seal(s, verdict, amount):
        text = (PERSIST_MD.replace('AAPL', s).replace('ACCUMULATE', verdict).replace('2026-10-17', '2026-05-08')
                .replace('CNY**: 1000', f'USD**: {amount}'))
        bind_cached_transcript(store.root, s, text, research_view=research_for_symbol(view, s))

    seal('AAA', 'BUY', 308)
    seal('BBB', 'TRIM', -100)
    market = {'as_of': now.isoformat(), 'start': (now - timedelta(days=30)).isoformat(),
              'base_currency': 'USD', 'fx': {}, 'assets': {}}
    dates = [(now - timedelta(days=20-i, hours=1)).isoformat() for i in range(21)]
    for s, price in (('AAA', 10), ('BBB', 20)):
        prices = [price + (i % 3 if s == 'AAA' else i % 4) for i in range(20)] + [price]
        market['assets'][s] = {'symbol': s, 'currency': 'USD', 'basis': 'adjusted_close',
            'valuation_basis': 'split_adjusted_close', 'received_at': now.isoformat(), 'instrument_type': 'EQUITY',
            'schedule_received_at': now.isoformat(), 'closes': {day: [p, p] for day, p in zip(dates, prices)}}
    monkeypatch.setattr(action_plan, 'load_return_panel', lambda *_: align_return_panel(market, frequency='daily', min_observations=20))
    return store, seal, market


def test_same_receipt_and_risk_for_actual_rounded_plan(account):
    store, _, _ = account
    originals = {p: p.read_bytes() for p in store.data_root.rglob('*') if p.is_file()}
    result = action_plan.build_action_plan()
    assert result['status'] == 'constrained', result
    a, b = result['rows']
    assert (a['action'], a['units'], a['amount'], a['fee']) == ('BUY', 30, 300, 7.5)
    assert (b['action'], b['units'], b['amount'], b['fee']) == ('SELL', 5, 100, 1)
    assert '金额上限' in a['reason']
    assert a['committee']['calibration'] == '样本不足（n=0）'
    assert result['totals']['cash_after'] == 291.5
    assert result['totals']['total_value_after'] == 991.5
    risk = result['risk']
    assert sum(risk['contribution_change'].values()) == pytest.approx(risk['volatility_change'])
    assert sum(risk['after']['contributions'].values()) == pytest.approx(risk['after']['volatility'])
    receipt = action_plan.resolve_plan_receipt(a['committee']['decision_id'], a['plan_ref'])
    assert receipt['units'] == 30 and receipt['fee'] == 7.5 and receipt['opening_units'] == 10
    assert receipt['valuation_at'] < receipt['presented_at']
    with pytest.raises(ValueError, match='刷新'):
        action_plan.resolve_plan_receipt(a['committee']['decision_id'], b['plan_ref'])
    assert originals == {p: p.read_bytes() for p in store.data_root.rglob('*') if p.is_file()}


def test_committee_hold_and_conflicting_direction(account):
    _, seal, _ = account
    seal('AAA', 'HOLD', 0)
    seal('BBB', 'BUY', 50)
    result = action_plan.build_action_plan()
    a, b = result['rows']
    assert result['status'] == 'blocked'
    assert (a['action'], a['units'], a['fee']) == ('HOLD', 0, 0)
    assert a['plan_receipt']['action'] == 'HOLD'
    assert b['action'] == 'BLOCKED' and b['units'] is None and 'plan_ref' not in b
    assert '方向' in b['reason']


def test_stale_or_incomplete_market_does_not_emit_trades(account):
    _, _, market = account
    market['assets']['AAA']['closes'] = {}
    result = action_plan.build_action_plan()
    assert result['status'] == 'blocked' and not result['rows']
    assert result['risk'] is None and result['totals'] is None


def test_optional_risk_budget_limits_lots_and_reports_remaining_gap(account):
    store, seal, _ = account
    policy = store.read('strategy').get('action_plan_policy')
    policy['risk_budgets'] = {'AAA': 0.01, 'BBB': 0.99}
    store.update_fields('strategy', action_plan_policy=policy)
    seal('AAA', 'BUY', 308)
    seal('BBB', 'TRIM', -100)
    result = action_plan.build_action_plan()
    budget = result['risk']['budget']
    a, b = result['rows']
    assert a['units'] < 30 and '组合风险预算' in a['reason']
    assert b['units'] == 0 and '组合风险预算' in b['reason']
    assert budget['after_share_gap']['AAA'] == pytest.approx(result['risk']['after']['shares']['AAA'] - .01)


@pytest.mark.parametrize('change,expected', [('zero', 'BUY'), ('unknown_sale', 'BLOCKED'), ('frozen', 'HOLD'),
                                           ('absent_fee', 'BLOCKED'), ('foreign_policy', 'blocked')])
def test_account_and_fee_limits_before_projection(account, change, expected):
    store, seal, _ = account
    holdings = store.read('portfolio').get('holdings')
    policy = store.read('strategy').get('action_plan_policy')
    if change == 'zero':
        holdings[0].update(units=0, sellable_units=0)
    elif change == 'foreign_policy':
        policy['currency'] = 'CNY'
    elif change == 'absent_fee':
        del policy['fee_rates']['BBB']
    else:
        del holdings[1]['sellable_units']
        if change == 'frozen':
            holdings[1]['frozen_units'] = holdings[1]['units']
    store.update_fields('portfolio', holdings=holdings)
    store.update_fields('strategy', action_plan_policy=policy)
    seal('AAA', 'BUY', 308)
    seal('BBB', 'TRIM', -100)
    result = action_plan.build_action_plan()
    if change == 'foreign_policy':
        assert result['status'] == expected and result['totals'] is None
        return
    a, b = result['rows']
    if change == 'zero':
        assert a['action'] == expected and a['plan_receipt']['opening_units'] == 0 and a['units'] > 0, result
    else:
        assert b['action'] == expected
        if expected == 'BLOCKED':
            assert b['units'] is None and b['fee'] is None and 'plan_receipt' not in b


def test_buy_fees_within_committee_cash_amount_and_position_observation_expires(account):
    store, seal, _ = account
    holdings = store.read('portfolio').get('holdings')
    holdings[1]['position_limits_observation'] = {'observed_at': '2026-05-07T21:59:59Z', 'opening_units': 20}
    store.update_fields('portfolio', holdings=holdings)
    seal('AAA', 'BUY', 306)
    seal('BBB', 'TRIM', -100)
    a, b = action_plan.build_action_plan()['rows']
    assert (a['units'], a['amount'], a['fee']) == (25, 250, 6.25)
    assert b['units'] is None and b['action'] == 'BLOCKED' and '可卖数量' in b['reason']


def test_uncovered_watchlist_symbol_is_visible_without_blocking_qualified_trades(account):
    store, seal, _ = account
    targets = store.read('strategy').get('target_assets')
    store.update_fields('strategy', target_assets=[*targets, {'symbol': 'CCC', 'max_single_invest_cny': 1000}])
    seal('AAA', 'BUY', 308)
    seal('BBB', 'TRIM', -100)
    plan = action_plan.build_action_plan()
    a, b, c = plan['rows']
    assert (a['units'], b['units']) == (30, 5)
    assert c['symbol'] == 'CCC' and c['action'] == 'BLOCKED' and c['units'] is None and c['price'] is None
    assert '获准' in c['reason'] and 'plan_ref' not in c
    assert any('CCC' in msg for msg in plan['constraints'])
