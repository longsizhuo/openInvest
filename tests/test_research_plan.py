"""Whole-universe sizing under local account authority."""
import copy

import pytest

from openinvest.calc.research_plan import preview_constrained_plan


@pytest.fixture
def inputs():
    view = {'use': 'advice', 'status': 'available', 'as_of': '2026-06-11T12:00:00Z',
            'currency': 'USD', 'price_basis': 'raw_close',
            'assets': {'AAA': {'target_weight': 0.6, 'factor_score': 0.7},
                       'BBB': {'target_weight': 0.4}}}
    position = {'quote_qualified': True, 'history_basis_qualified': True,
                'history_price_basis': 'raw_close', 'currency': 'USD', 'price': 10,
                'units': 5, 'sellable_units': 5, 'lot_size': 1}
    account = {'observed_at': '2026-06-11T20:00:00+08:00', 'currency': 'USD', 'equity': 1000, 'available_cash': 500,
               'allocation_cash_eligible': True, 'fee_rate': 0,
               'positions': {'AAA': dict(position), 'BBB': dict(position)}}
    policy = {'cash_floor': 50, 'remaining_loss_budget': 100, 'stress_loss_fraction': 0.2,
              'prohibited_buys': [], 'prohibited_sells': [], 'execution_authorized': False}
    return view, account, policy


def test_whole_bundle_shares_cash_and_preserves_unmanaged_equity(inputs):
    view, account, policy = inputs
    view['assets']['SHADOW'] = {'annualized_volatility': 0.3}
    account['positions']['UNMANAGED'] = {'units': 20, 'price': 20}
    originals = copy.deepcopy(inputs)
    plan = preview_constrained_plan(*inputs)
    assert plan['decision_status'] == 'CONSTRAINED'
    assert plan['raw_market_proposal'] == {'AAA': 0.6, 'BBB': 0.4}
    assert set(plan['rows']) == {'AAA', 'BBB'}
    assert plan['allocatable_amount'] == 440
    assert plan['estimated_incremental_stress_loss'] == 88
    assert plan['rows']['AAA'] == {'market_action': 'BUY', 'amount': 270, 'units': 27,
                                   'feasible_weight': 0.32, 'execution_permitted': False,
                                   'constraints': ['available_cash_limit', 'lot_rounding']}
    assert plan['rows']['BBB']['feasible_weight'] == 0.22
    assert not plan['execution_permitted']
    assert inputs == originals
    assert preview_constrained_plan(*inputs) == plan


def test_fees_and_shared_loss_budget_precede_exact_lot_rounding(inputs):
    view, account, policy = inputs
    view['assets'] = {'AAA': {'target_weight': 1}}
    account['fee_rate'] = 0.01
    account['positions']['AAA']['lot_size'] = 3
    policy.update(remaining_loss_budget=20, execution_authorized=True)
    plan = preview_constrained_plan(*inputs)
    row = plan['rows']['AAA']
    assert row['amount'] == 90
    assert row['units'] == 9
    assert row['feasible_weight'] == pytest.approx(140 / 999.1)
    assert plan['estimated_incremental_stress_loss'] == pytest.approx(18.9)
    assert row['constraints'] == ['loss_budget_limit', 'lot_rounding']
    assert row['execution_permitted'] and plan['execution_permitted']


def test_qualified_proposal_survives_unknown_cash_and_does_not_block_sell(inputs):
    view, account, policy = inputs
    view['assets']['BBB']['target_weight'] = 0
    account['positions']['BBB']['sellable_units'] = 3
    account.update(allocation_cash_eligible=False, available_cash=None)
    policy['execution_authorized'] = True
    plan = preview_constrained_plan(*inputs)
    assert plan['decision_status'] == 'REVIEW_REQUIRED'
    assert plan['raw_market_proposal']['AAA'] == 0.6
    assert plan['allocatable_amount'] == 0
    assert plan['rows']['AAA']['market_action'] == 'BUY'
    assert plan['rows']['AAA']['constraints'] == ['allocation_cash_unverified']
    assert not plan['rows']['AAA']['execution_permitted']
    sell = plan['rows']['BBB']
    assert sell['market_action'] == 'SELL' and sell['units'] == 3
    assert sell['feasible_weight'] == 0.02
    assert sell['constraints'] == ['sellable_quantity_limit'] and sell['execution_permitted']


def test_no_buy_or_sell_when_prohibited(inputs):
    view, _, policy = inputs
    view['assets']['BBB']['target_weight'] = 0
    policy.update(prohibited_buys=['AAA'], prohibited_sells=['BBB'], execution_authorized=True)
    plan = preview_constrained_plan(*inputs)
    assert plan['rows']['AAA']['constraints'] == ['buy_prohibited']
    assert plan['rows']['BBB']['constraints'] == ['sell_prohibited']
    assert plan['allocatable_amount'] == 0 and not plan['execution_permitted']


@pytest.mark.parametrize('missing', ['remaining_loss_budget', 'stress_loss_fraction', 'cash_floor'])
def test_unknown_policy_does_not_become_an_unlimited_budget(inputs, missing):
    _, _, policy = inputs
    policy[missing] = None
    plan = preview_constrained_plan(*inputs)
    assert plan['decision_status'] == 'REVIEW_REQUIRED'
    assert plan['allocatable_amount'] == 0


@pytest.mark.parametrize(('patch', 'reason'), [
    ({'history_basis_qualified': False}, 'history_price_basis_unqualified'),
    ({'history_price_basis': 'adjusted_close'}, 'history_price_basis_unqualified'),
    ({'quote_qualified': False}, 'native_quote_unverified'),
    ({'price': None}, 'native_quote_unverified'),
    ({'currency': 'CNY'}, 'quote_currency_mismatch'),
])
def test_untrusted_required_market_inputs_preserve_proposed_weights(inputs, patch, reason):
    _, account, _ = inputs
    account['positions']['AAA'].update(patch)
    plan = preview_constrained_plan(*inputs)
    assert plan['decision_status'] == 'DATA_UNTRUSTED' and plan['data_status'] == 'UNCLEAR'
    assert plan['raw_market_proposal'] == {'AAA': 0.6, 'BBB': 0.4}
    assert plan['constraints'] == [f'AAA:{reason}']
    assert not plan['rows'] and not plan['execution_permitted']


def test_missing_quantity_is_distinct_from_unheld(inputs):
    _, account, _ = inputs
    account['positions']['AAA']['units'] = None
    account['positions']['BBB']['units'] = 0
    plan = preview_constrained_plan(*inputs)
    assert plan['decision_status'] == 'REVIEW_REQUIRED'
    assert plan['rows']['AAA']['feasible_weight'] is None
    assert plan['rows']['AAA']['constraints'] == ['holding_quantity_unverified']
    assert plan['rows']['BBB']['market_action'] == 'BUY' and plan['allocatable_amount'] == 400


def test_unverified_sellable_quantity_and_lot(inputs):
    view, account, _ = inputs
    view['assets']['BBB']['target_weight'] = 0
    account['positions']['BBB']['sellable_units'] = 6
    account['positions']['AAA']['lot_size'] = None
    plan = preview_constrained_plan(*inputs)
    assert plan['rows']['BBB']['constraints'] == ['sellable_quantity_unverified']
    assert plan['rows']['AAA']['constraints'] == ['lot_size_unverified']
    assert plan['decision_status'] == 'REVIEW_REQUIRED' and not plan['execution_permitted']


def test_sales_cannot_fund_buys_before_settlement(inputs):
    view, account, policy = inputs
    view['assets']['BBB']['target_weight'] = 0
    account.update(available_cash=30)
    policy.update(cash_floor=30)
    plan = preview_constrained_plan(*inputs)
    assert plan['rows']['BBB']['amount'] == 50
    assert plan['allocatable_amount'] == 0
    assert plan['rows']['AAA']['constraints'] == ['available_cash_limit']


@pytest.mark.parametrize(('status', 'assets', 'expected'), [
    ('unavailable', {'AAA': {'target_weight': 0.6}}, 'RESEARCH_UNAVAILABLE'),
    ('available', {'AAA': {'factor_score': 1}}, 'NO_PROPOSAL'),
])
def test_absent_or_shadow_weights_produce_no_exposure(status, assets, expected):
    view = {'use': 'advice', 'status': status, 'assets': assets, 'reason': 'expired'}
    plan = preview_constrained_plan(view, {}, {})
    assert plan['decision_status'] == expected and not plan['raw_market_proposal']
    assert plan['constraints'] == (['expired'] if status == 'unavailable' else [])
    assert plan['allocatable_amount'] == 0


@pytest.mark.parametrize('use', ['audit', 'evaluate'])
def test_sizing_rejects_non_advice_projection(inputs, use):
    inputs[0]['use'] = use
    with pytest.raises(ValueError, match='advice'):
        preview_constrained_plan(*inputs)


def test_inconsistent_local_balances_cannot_size(inputs):
    inputs[1]['equity'] = 90
    plan = preview_constrained_plan(*inputs)
    assert plan['constraints'] == ['balances_exceed_account_equity']
    assert plan['decision_status'] == 'REVIEW_REQUIRED' and plan['allocatable_amount'] == 0


def test_fully_feasible_fractional_lot_does_not_lose_a_lot_to_binary_roundoff(inputs):
    view, account, policy = inputs
    view['assets'] = {'AAA': {'target_weight': 0.29}, 'BBB': {'target_weight': 0.5}}
    account.update(equity=100, available_cash=50)
    account['positions']['AAA'].update(units=0, price=0.1, lot_size=0.1)
    policy.update(cash_floor=0, execution_authorized=True)
    plan = preview_constrained_plan(*inputs)
    assert plan['decision_status'] == 'READY'
    assert plan['rows']['BBB']['market_action'] == 'HOLD'
    assert plan['rows']['AAA']['units'] == 290
    assert plan['rows']['AAA']['feasible_weight'] == 0.29
    assert plan['rows']['AAA']['execution_permitted'] and not plan['rows']['BBB']['execution_permitted']


@pytest.mark.parametrize(('observed_at', 'constraint'), [
    (None, 'account_snapshot_observation_time_unknown'),
    ('2026-06-11T12:00:01Z', 'account_snapshot_not_yet_available'),
])
def test_account_evidence_must_be_known_at_research_as_of(inputs, observed_at, constraint):
    inputs[1]['observed_at'] = observed_at
    plan = preview_constrained_plan(*inputs)
    assert plan['raw_market_proposal'] == {'AAA': 0.6, 'BBB': 0.4}
    assert plan['decision_status'] == 'REVIEW_REQUIRED' and plan['constraints'] == [constraint]
    assert plan['allocatable_amount'] == 0 and not plan['execution_permitted']


def test_ambiguous_snapshot_timezone_is_rejected(inputs):
    inputs[1]['observed_at'] = '2026-06-11T12:00:00'
    with pytest.raises(ValueError, match='explicit timezone'):
        preview_constrained_plan(*inputs)
