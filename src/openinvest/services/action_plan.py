"""Read the latest qualified, single-currency portfolio action plan. No order or LLM calls."""
from __future__ import annotations

from datetime import timedelta
from fractions import Fraction

from pydantic import ValidationError

from openinvest.calc.portfolio_risk import estimate_covariance, risk_contributions
from openinvest.calc.rebalance import infer_lot_size, settle_rounded_orders
from openinvest.calc.research_plan import preview_constrained_plan
from openinvest.calc.risk_budget import solve_risk_budget
from openinvest.core import decision_evidence, memory_store
from openinvest.core.config import load_config
from openinvest.core.portfolio_manager import PortfolioManager
from openinvest.core.schemas import ActionPlanPolicy
from openinvest.jobs.review_calc import confidence_display
from openinvest.jobs.verdict_review import load_confidence_lookup
from openinvest.services.chronos_cache import lookup_chronos_risk
from openinvest.services.ledger_evidence import account_source_status
from openinvest.services.portfolio_risk import load_return_panel
from openinvest.services.research_bundle import resolve_research_view, utc_instant
from openinvest.utils.portfolio_summary import balance_field_qualified, holding_source_grade

_REASONS = {
    'buy_prohibited': '买入方向受限', 'sell_prohibited': '卖出方向受限',
    'sellable_quantity_unverified': '请确认券商显示的可卖数量', 'sellable_quantity_limit': '受可卖数量限制',
    'lot_size_unverified': '请确认券商的每手数量', 'lot_rounding': '已向下取整到完整交易单位',
    'fee_rate_unknown': '请确认该方向含全部费用的券商费率',
    'available_cash_limit': '只能使用保留现金以外的可用余额', 'loss_budget_limit': '受新增持仓损失预算限制',
    'committee_amount_limit': '受委员会本次建议金额上限限制', 'risk_budget_limit': '受组合风险预算限制',
    'allocation_cash_unverified': '可用现金待核实', 'cash_floor_unknown': '请设置须保留的现金金额',
    'loss_budget_or_stress_unknown': '请确认可承受的新增损失金额和压力情景跌幅',
    'holding_quantity_unverified': '持仓数量待核实',
}
_MISSING = {'fee_rate_unknown', 'sellable_quantity_unverified', 'lot_size_unverified',
            'allocation_cash_unverified', 'cash_floor_unknown', 'loss_budget_or_stress_unknown',
            'holding_quantity_unverified'}


def _blocked(reason, currency=None):
    return {'status': 'blocked', 'summary': '暂缓操作。' + reason, 'constraints': [reason],
            'currency': currency, 'rows': [], 'risk': None, 'totals': None}


def _row_reason(symbol, decision, direction, policy, research_target):
    if research_target is None:
        return '研究包没有获准用于此标的的目标权重。'
    if decision is None:
        return '请先取得与本研究包绑定、仍有效的委员会结论。'
    if direction == 'HOLD':
        return None
    if symbol in policy['prohibited_buys' if direction == 'BUY' else 'prohibited_sells']:
        return '你的交易限制禁止' + ('买入。' if direction == 'BUY' else '卖出。')
    proposal = decision['validated_proposal']
    verdict = proposal['verdict']
    if verdict == 'HOLD':
        return '委员会建议维持仓位，本次不交易。'
    if verdict not in (('BUY', 'ACCUMULATE') if direction == 'BUY' else ('SELL', 'TRIM')):
        return '委员会方向与研究配置不一致，需复核后再操作。'
    if not proposal.get('alloc_cny'):
        return '委员会未给出可执行的交易金额。'
    return None


def build_action_plan(*, research_bundle_ref: dict | None = None) -> dict:
    """Use the account's current research-bound decisions and explicitly configured broker costs.

    strategy.action_plan_policy uses the research preview cash/loss/prohibition fields
    and fee_rates[symbol] = {buy, sell}, the broker's all-in proportional rates.
    A non-proportional or unknown charge cannot be represented by an assumed fee rate.
    """
    if not all((memory_store.MEMORY_ROOT / name).is_file() for name in ('user.md', 'strategy.md', 'portfolio.md')):
        return _blocked('请先初始化账户，记录你的持仓、现金和跟踪标的。')
    pm = PortfolioManager()
    managed = {a['symbol']: a for a in pm.strategy.get('target_assets', [])}
    holdings = {h['symbol']: h for h in pm.holdings if not h.get('is_tracking_only')}
    decisions = {s: decision_evidence.current_plan_decision(pm.store.root, s) for s in managed}
    plan = _build_trade_plan(pm, decisions, research_bundle_ref)
    symbols = dict.fromkeys([*managed, *holdings])
    now = decision_evidence.utc_now()
    if research_bundle_ref is not None:
        view = resolve_research_view(research_bundle_ref, now, 'advice', root=pm.store.data_root)
        signed = dict.fromkeys(symbols, view)
    else:
        refs = {s: ref for s in symbols if (ref := decision_evidence.latest_plan_research_ref(pm.store.root, s))}
        views = {sha: resolve_research_view(ref, now, 'advice', root=pm.store.data_root)
                 for sha, ref in {ref['sha256']: ref for ref in refs.values()}.items()}
        signed = {s: views[ref['sha256']] for s, ref in refs.items()}

    risk, statuses = {}, {}
    allow_on_demand = True
    for symbol in symbols:
        if symbol in signed:
            view = signed[symbol]
            if interval := view.get('descriptive_risk', {}).get(symbol):
                risk[symbol] = _risk_display(view, interval)
            continue
        kind = (managed.get(symbol) or {}).get('kind') or (holdings.get(symbol) or {}).get('kind')
        lookup = lookup_chronos_risk(symbol, kind=kind, allow_on_demand=allow_on_demand)
        statuses[symbol] = lookup.summary()
        if lookup.status in ('warmed', 'negative_cached', 'unavailable'):
            allow_on_demand = False
        if view := lookup.research_view(symbol):
            risk[symbol] = _risk_display(view, view['descriptive_risk'])
    if risk:
        plan['descriptive_risk'] = risk
    if statuses:
        plan['descriptive_risk_status'] = statuses
    return plan


def _risk_display(view, interval):
    windows = {}
    for horizon, window in interval['windows'].items():
        coverage, samples = window.get('coverage'), window.get('oos_n')
        sample = (f"过去同期限的 {samples} 次检验中，实际涨跌落在区间内的比例为 {coverage:.0%}。"
                  if type(coverage) in (int, float) and samples is not None else "同期限暂无可用的历史检验样本。")
        step = window.get('session_step')
        estimate = f"（模型按 {step} 个交易日估算）" if step is not None else ""
        windows[horizon] = {
            **window,
            'summary': f"约 {horizon[:-1]} 个日历天{estimate}，"
                       f"收盘涨跌幅的参考范围是 {window['p10']:+.2%} 至 {window['p90']:+.2%}。"
                       + sample,
        }
    return {
        **interval, 'windows': windows, 'bundle_ref': view['bundle_ref'], 'input_as_of': view['input_as_of'],
        'currency': view['currency'], 'price_basis': view['price_basis'],
        **({key: view[key] for key in ('trade_authorized', 'parameters')} if view['bundle_ref'] is None else {}),
        'summary': 'Chronos-Bolt 提供收盘涨跌幅的波动参考。实际走势可能超出范围。这个区间不生成交易指令。',
    }


def _build_trade_plan(pm, decisions, research_bundle_ref=None):
    refs = {ref['sha256']: ref for d in decisions.values() if d and (view := d['input_health'].get('research_view'))
            and view['status'] == 'available' and (ref := view['bundle_ref']) is not None}
    if not refs:
        return _blocked('请先用当前有效的研究包召开委员会，取得与你的账户绑定的结论。')
    if len(refs) != 1:
        return _blocked('各标的采用了不同版本的研究包，请用同一版本重新评估。')
    ref = next(iter(refs.values()))
    if research_bundle_ref is not None and ref != research_bundle_ref:
        return _blocked('请用本次指定的研究包重新召开委员会，取得与该版本绑定的结论。')
    view = resolve_research_view(ref, decision_evidence.utc_now(), 'advice', root=pm.store.data_root)
    currency = view['currency']
    if view['status'] != 'available':
        return _blocked('研究包已失效或尚未获准用于此刻的建议，请更新研究包。', currency)
    if view['price_basis'] != 'adjusted_close':
        return _blocked('研究包的历史价格口径与组合风险使用的复权收盘价不一致。', currency)
    covered = {s for s in decisions if 'target_weight' in view['assets'].get(s, {})}
    if not covered:
        return _blocked('研究包缺少获准用于当前策略的目标仓位。', currency)
    policy = pm.strategy.get('action_plan_policy')
    if policy is None:
        return _blocked('请在方案设置中确认要保留的现金、可承受的新增损失、交易限制和券商费率。', currency)
    try:
        policy = ActionPlanPolicy.model_validate(policy).model_dump()
    except ValidationError as exc:
        fields = '、'.join('.'.join(map(str, e['loc'])) for e in exc.errors())
        return _blocked(f'方案设置未通过核对，请检查 {fields}。收费须为已确认的全包比例。', currency)
    evidence = account_source_status(pm)
    if evidence.get('ledger_domain') not in ('client_reported', 'broker_live') or not evidence['allocation_cash_eligible']:
        return _blocked('请先核实真实账户的现金、费用和持仓来源。')
    if pm.pending_fund_orders():
        return _blocked('账户有未结算基金订单，请等待结算后重新核对资金和仓位。')

    holdings = {h['symbol']: h for h in pm.holdings if h['symbol'] in covered or
                (not h.get('is_tracking_only') and h['units'] > 0)}
    missing = [s for s in sorted(covered) if s not in holdings or holdings[s].get('is_tracking_only')]
    if missing:
        return _blocked('请确认以下标的的实际持仓数量，空仓请记录为零：' + '、'.join(missing))
    for s, h in holdings.items():
        grade = holding_source_grade(evidence, s)
        if not balance_field_qualified(grade, 'current_quantity') or not grade.get('valuation_unit_mapping', {}).get('qualified'):
            return _blocked(f'{s} 的持仓数量或计价单位待核实。')
    if policy.get('currency') != currency:
        return _blocked(f'请按研究包币种 {currency} 确认现金保留额、损失预算和费用。', currency)
    balances = pm.cash
    if (currency not in balances or balances[currency] < 0 or any(c != currency and amt for c, amt in balances.items())
            or any(h['cost_currency'] != currency for h in holdings.values())):
        return _blocked(f'本研究包按 {currency} 计价，需要同币种的完整持仓和非负可用现金。', currency)
    market = load_return_panel(holdings, currency)
    if market['status'] != 'ok':
        return {**_blocked('原生报价缺失，或共同收盘区间不足，暂时无法复核组合波动。', currency),
                'coverage': market['coverage']}
    now = decision_evidence.utc_now()
    if now - utc_instant(market['valuation_at']) > timedelta(days=load_config().staleness.hard_abort_stale_days):
        return _blocked('最近的共同收盘价已过期，请更新行情再查看。', currency)
    view = resolve_research_view(ref, now, 'advice', root=pm.store.data_root)
    if view['status'] != 'available':
        return _blocked('取得行情期间研究包已失效，请刷新方案。', currency)
    if covered != {s for s in decisions if 'target_weight' in view['assets'].get(s, {})}:
        return _blocked('取得行情期间研究目标的授权已变更，请刷新方案。', currency)
    for s, d in decisions.items():
        if d and ((d['input_health'].get('research_view') or {}).get('bundle_ref') != ref or not
                  decision_evidence.current_decision(pm.store.root, d, s, expected_research_bundle_ref=ref)):
            decisions[s] = None
    return _sized_view(view, decisions, holdings, balances[currency], market, policy, now,
                       pm.strategy.get('target_allocation_cash'))


def _sized_view(view, decisions, holdings, cash, market, policy, now, target_cash_fraction):
    from openinvest.calc.user_alpha import make_plan_receipt

    ccy = view['currency']
    positions, values = {}, {}
    for s, h in holdings.items():
        mark = market['valuation'][s]
        if mark['currency'] != ccy or mark['fx'] != 1:
            return _blocked('原生报价的币种与研究包不一致，请先核实结算币种。', ccy)
        units = h['units']
        values[s] = units * mark['price']
        lot = h.get('lot_size')
        if lot is None:
            inferred, note = infer_lot_size(s, h['kind'])
            source = market['snapshot']['assets'][s]
            known_lot = (s.endswith(('.SS', '.SZ', '.BJ')) or
                         source.get('timezone') == 'America/New_York' and source['instrument_type'] in ('EQUITY', 'ETF'))
            if known_lot and not note:
                lot = inferred
        sellable = h.get('sellable_units')
        observation = h.get('position_limits_observation')
        if observation is not None and (observation['opening_units'] != units or not
                timedelta(0) <= now - utc_instant(observation['observed_at']) <= timedelta(days=1)):
            sellable = None
        elif sellable is None and h.get('frozen_units') is not None:
            sellable = units - h['frozen_units']
        positions[s] = {'units': units, 'sellable_units': sellable, 'price': mark['price'], 'lot_size': lot,
                        'currency': ccy, 'quote_qualified': True, 'history_basis_qualified': True,
                        'history_price_basis': market['snapshot']['assets'][s]['basis']}
    # Match the research sizer's exact decimal-balance check, including fractional holdings.
    balance = sum((Fraction(str(p['units'])) * Fraction(str(p['price'])) for p in positions.values()),
                  start=Fraction(str(cash)))
    equity = float(balance)
    if equity <= 0:
        return _blocked('账户尚无可估值的资产，请核对持仓和现金。', ccy)
    if target_cash_fraction is not None and policy.get('cash_floor') is not None:
        policy = {**policy, 'cash_floor': max(policy['cash_floor'], target_cash_fraction * equity)}
    # Keep the signed targets intact. Authority and the committee's amount may
    # narrow each proposed trade; neither may originate a trade or reverse it.
    caps, reasons, risk_caps = {}, {}, {}
    assets = {s: view['assets'].get(s, {}) for s in decisions}
    all_crypto = all(h['instrument_type'] == 'CRYPTOCURRENCY' for h in market['snapshot']['assets'].values())
    covariance = estimate_covariance(market['panel'], {
        'frequency': 'daily', 'periods_per_year': 365 if all_crypto else 252, 'shrinkage': 0.})
    budget = None
    budgets = policy.get('risk_budgets')
    if budgets is not None:
        if set(budgets) != set(values):
            return _blocked('风险预算需覆盖每个实际持仓和方案标的。请核对标的和各自的风险份额。', ccy)
        if any(budgets[s] > 0 and covariance['matrix'][i][i] == 0 for i, s in enumerate(covariance['assets'])):
            return _blocked('共同收盘区间内有标的价格未波动，无法验证为它分配的正风险预算。', ccy)
        budget = solve_risk_budget(covariance, budgets, {})
        if not budget['converged']:
            return _blocked('本次数据无法满足各标的的风险预算，请复核预算份额。', ccy)
        # The risk-budget solver allocates the risky sleeve, never the cash reserve.
        exposure = min(1., sum(assets.get(s, {}).get('target_weight', v / equity) for s, v in values.items()))
    no_buy, no_sell = set(policy['prohibited_buys']), set(policy['prohibited_sells'])
    lookup = load_confidence_lookup()
    committees = {}
    for s, d in decisions.items():
        goal = assets[s].get('target_weight')
        delta = goal * equity - values[s] if goal is not None else 0
        side = 'BUY' if delta > 0 else 'SELL' if delta < 0 else 'HOLD'
        reason = _row_reason(s, d, side, policy, goal)
        if d:
            proposal = d['validated_proposal']
            committees[s] = {'decision_id': d['decision_id'], 'context_id': d['context_id'],
                             'verdict': proposal['verdict'], 'calibration': confidence_display(proposal, lookup, with_raw=False)}
            if side != 'HOLD' and not reason:
                amount = proposal['alloc_cny']
                if proposal.get('alloc_currency') != ccy or (amount > 0) != (side == 'BUY'):
                    reason = '委员会金额的币种或方向与所需交易不符，请核实。'
                else:
                    caps[s] = abs(amount)
                    if budget:
                        gap = budget['weights'][s] * equity * exposure - values[s]
                        risk_caps[s] = max(gap if side == 'BUY' else -gap, 0.)
        if reason:
            reasons[s] = reason
            no_buy.add(s)
            no_sell.add(s)

    fees = policy.get('fee_rates', {})
    preview = preview_constrained_plan({**view, 'assets': assets}, {
        'currency': ccy, 'equity': balance, 'available_cash': cash, 'fee_rates': fees, 'positions': positions,
        'observed_at': view['as_of'], 'allocation_cash_eligible': True,
    }, {**policy, 'trade_amount_caps': caps, 'risk_value_caps': risk_caps,
        'prohibited_buys': sorted(no_buy), 'prohibited_sells': sorted(no_sell)})
    if preview['constraints']:
        return _blocked('研究与账户数据未通过复核：' + '、'.join(preview['constraints']), ccy)
    rows, constraints = [], []
    for s, d in decisions.items():
        p = positions.get(s, {})
        row = preview['rows'].get(s)
        known_hold = d is not None and d['validated_proposal']['verdict'] == 'HOLD' and 'target_weight' in assets[s]
        reason = reasons.get(s)
        flags = row['constraints'] if row else []
        blocked = bool((reason and not known_hold) or _MISSING.intersection(flags))
        units = None if blocked else row['units']
        action = 'BLOCKED' if blocked else row['market_action'] if units else 'HOLD'
        amount = None if blocked else units * p['price']
        fee = None if blocked else (amount * fees[s][action.lower()] if units else 0.)
        goal = assets[s].get('target_weight')
        why = reason or (f'当前仓位占 {values[s] / equity:.1%}，研究目标为 {goal:.1%}。' if goal is not None else '')
        if not reason:
            why += '，'.join(_REASONS[k] for k in flags)
            if action == 'HOLD' and not flags:
                why += '当前仓位已达到目标，本次维持原状。'
        if blocked or reason or flags:
            constraints.append(f'{s}：{why}')
        item = {'symbol': s, 'action': action, 'units': units, 'price': p.get('price'), 'lot_size': p.get('lot_size'),
                'amount': amount, 'fee': fee, 'reason': why, 'committee': committees.get(s)}
        if not blocked:
            source = market['snapshot']['assets'][s]
            receipt = make_plan_receipt(decision_id=d['decision_id'], context_id=d['context_id'], symbol=s,
                action=action, opening_units=p['units'], units=units, price=p['price'], fee=fee, currency=ccy,
                valuation_at=market['valuation_at'], presented_at=now.isoformat(), instrument_type=source['instrument_type'],
                price_basis=source['valuation_basis'], buy_fee_rate=fees.get(s, {}).get('buy'),
                sell_fee_rate=fees.get(s, {}).get('sell'), bundle_ref=view['bundle_ref'])
            item.update(plan_receipt=receipt, plan_ref=receipt['plan_ref'])
        rows.append(item)
    after_values, totals = settle_rounded_orders(rows, values, cash, equity)
    before = risk_contributions({s: v / equity for s, v in values.items()}, covariance)
    after = risk_contributions({s: v / totals['total_value_after'] for s, v in after_values.items()}, covariance)
    risk = {'before': before, 'after': after, 'volatility_change': after['volatility'] - before['volatility'],
            'contribution_change': {s: after['contributions'][s] - before['contributions'][s] for s in values},
            'valuation_at': market['valuation_at'], 'observations': covariance['n_samples']}
    if budget:
        risk['budget'] = {'shares': budgets, 'sleeve_weights': budget['weights'],
                          'after_share_gap': {s: v - budgets[s] if v is not None else None
                                              for s, v in after['shares'].items()}}
    trades = sum(r['action'] in ('BUY', 'SELL') for r in rows)
    if trades:
        status = 'constrained' if constraints else 'ready'
        summary = f'本次可考虑 {trades} 笔交易，按最近共同收盘价和已确认费率估算，合计费用 {totals["fees"]:,.2f} {ccy}。'
    else:
        status = 'blocked' if any(r['action'] == 'BLOCKED' for r in rows) else 'hold'
        summary = '暂缓操作，请核对列出的原因。' if status == 'blocked' else '本次维持现有仓位，无需交易。'
    return {'status': status, 'summary': summary, 'currency': ccy, 'rows': rows, 'risk': risk,
            'constraints': constraints, 'totals': totals, 'bundle_ref': view['bundle_ref'],
            'evaluation_method': '登记后，计分板用首个完整交易日的收盘价模拟同样数量的交易。'
                                 '若买价高于本页参考价，或卖价低于参考价，该笔系统建议不计分。'}


def resolve_plan_receipt(decision_id: str, plan_ref: str) -> dict:
    for row in build_action_plan()['rows']:
        receipt = row.get('plan_receipt')
        if receipt and receipt['decision_id'] == decision_id and receipt['plan_ref'] == plan_ref:
            return receipt
    raise ValueError('方案已变化或无法核验，请刷新方案后再登记。')
