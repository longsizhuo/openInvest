from copy import deepcopy
from datetime import UTC, datetime, timedelta
import json

import pandas as pd
import pytest
from yfinance.exceptions import YFRateLimitError

from openinvest.services import portfolio_risk as risk


NOW = datetime(2026, 7, 14, 22, tzinfo=UTC)


def _iso(day, hour=20):
    return datetime(2026, 7, day, hour, tzinfo=UTC).isoformat()


def _series(symbol, ccy, rows):
    return {'symbol': symbol, 'provider': 'yfinance', 'basis': 'adjusted_close',
            'valuation_basis': 'split_adjusted_close', 'timezone': 'America/New_York', 'unit': 'share',
            'currency': ccy, 'received_at': NOW.isoformat(), 'schedule_received_at': NOW.isoformat(),
            'closes': rows}


def _snapshot():
    rows = {_iso(i): [100.0, 100.0] for i in (6, 7, 8, 9, 10, 13, 14)}
    # A completed daily close can differ from the ex-dividend account valuation price.
    cad = deepcopy(rows)
    cad[_iso(7)] = [105.0, 103.0]
    rates = dict.fromkeys(rows, 0.8)
    rates[_iso(7)] = 0.72
    return {'as_of': NOW.isoformat(), 'start': _iso(1), 'base_currency': 'USD',
            'assets': {'US': _series('US', 'USD', rows), 'CA': _series('CA', 'CAD', cad),
                       'CASH:CAD': {'symbol': 'CASH:CAD', 'currency': 'CAD', 'basis': 'currency_unit'}},
            'fx': {'CAD': {'symbol': 'CADUSD=X', 'unit': 'CAD', 'currency': 'USD', 'basis': 'fx_rate',
                           'received_at': NOW.isoformat(), 'rates': rates}}}


def _align(snapshot, *, frequency='daily'):
    return risk.align_return_panel(snapshot, frequency=frequency, min_observations=2)


def test_exact_utc_legs_full_universe_replay_and_native_valuation():
    snap = _snapshot()
    snap['assets']['CA']['closes'][_iso(14)] = [101.0, 97.0]
    result = _align(snap)
    assert result['status'] == 'ok'
    assert result['panel']['assets'] == ['US', 'CA', 'CASH:CAD']
    assert result['panel']['returns'][0] == pytest.approx([0.0, 105 * .72 / (100 * .8) - 1, -.1])
    assert result['valuation_at'] == _iso(14)
    assert result['valuation']['CA'] == {'price': 97.0, 'currency': 'CAD', 'fx': .8}
    assert result['valuation']['CASH:CAD'] == {'price': 1.0, 'currency': 'CAD', 'fx': .8}
    assert _align(json.loads(json.dumps(result['snapshot']))) == result


def test_no_weekend_suspension_or_fx_gap_bridging():
    snap = _snapshot()
    del snap['assets']['US']['closes'][_iso(8)]
    del snap['fx']['CAD']['rates'][_iso(10)]
    result = _align(snap)
    assert result['panel']['intervals'] == [(_iso(6), _iso(7)), (_iso(13), _iso(14))]
    assert result['coverage']['assets']['CA']['eligible_endpoints'] == 6


def test_monday_mark_is_available_even_without_a_24h_predecessor():
    snap = _snapshot()
    del snap['assets']['US']['closes'][_iso(14)]
    result = _align(snap)
    assert result['panel']['intervals'][-1][1] == _iso(10)
    assert result['valuation_at'] == _iso(13)


def test_different_closes_on_same_day_cannot_be_joined():
    snap = _snapshot()
    snap['assets']['US']['closes'] = {k.replace('20:00', '08:00'): v
                                      for k, v in snap['assets']['US']['closes'].items()}
    result = _align(snap)
    assert result['status'] == 'insufficient_coverage'
    assert result['coverage']['common_endpoints'] == 0
    assert result['panel']['returns'] == []
    assert result['panel']['assets'] == ['US', 'CA', 'CASH:CAD']
    assert 'valuation' not in result


@pytest.mark.parametrize(('change', 'reason'), [
    ('late_vintage', 'observation_unavailable_as_of'), ('raw', 'inconsistent_price_basis'),
    ('late_schedule', 'session_schedule_unavailable_as_of'), ('inverted_pair', 'fx_native_contract_unverified'),
])
def test_ineligible_price_fx_and_publication_leave_full_coverage_gap(change, reason):
    snap = _snapshot()
    source = snap['assets']['CA']
    if change == 'raw':
        source['basis'] = 'raw_close'
    elif change == 'late_schedule':
        source['schedule_received_at'] = (NOW + timedelta(seconds=1)).isoformat()
    elif change == 'inverted_pair':
        snap['fx']['CAD'].update(unit='USD', currency='CAD')
    else:
        source['received_at'] = (NOW + timedelta(seconds=1)).isoformat()
    result = _align(snap)
    assert result['status'] == 'insufficient_coverage'
    assert result['coverage']['assets']['CA']['reason'] == reason


def test_weekly_means_only_predefined_nonoverlapping_friday_to_friday_pairs():
    snap = _snapshot()
    dates = pd.date_range('2026-06-01T20:00Z', '2026-07-14T20:00Z', freq='D')
    snap['assets'] = {'US': _series('US', 'USD', {stamp.isoformat(): [100, 100] for stamp in dates})}
    snap['start'] = dates[0].isoformat()
    # No close on this Friday. A Thursday or following Monday cannot replace it.
    del snap['assets']['US']['closes']['2026-06-19T20:00:00+00:00']
    result = _align(snap, frequency='weekly')
    assert result['status'] == 'ok'
    assert result['panel']['intervals'] == [
        ('2026-06-05T20:00:00+00:00', '2026-06-12T20:00:00+00:00'),
        ('2026-06-26T20:00:00+00:00', '2026-07-03T20:00:00+00:00'),
        ('2026-07-03T20:00:00+00:00', '2026-07-10T20:00:00+00:00')]
    assert result['valuation_at'] == _iso(14)


def test_capture_daily_vintage_schedule_volume_and_hourly_fx(monkeypatch):
    local_days = pd.date_range('2026-07-06', periods=5, tz='America/New_York')
    class Ticker:
        def __init__(self, symbol):
            self.symbol = symbol

        def history(self, *, interval, **kw):
            assert kw['auto_adjust'] is False
            if self.symbol == 'CADUSD=X':
                self.history_metadata = {'symbol': self.symbol, 'currency': 'USD', 'instrumentType': 'CURRENCY',
                                         'exchangeTimezoneName': 'Europe/London'}
                dates = pd.date_range('2026-07-06T18:00Z', '2026-07-10T22:00Z', freq='h')
                return pd.DataFrame({'Close': .75}, index=dates)
            self.history_metadata = {'symbol': self.symbol, 'currency': 'CAD', 'instrumentType': 'ETF',
                                     'exchangeTimezoneName': 'America/New_York',
                                     # Provider last trade is before Friday's close.
                                     'regularMarketTime': _iso(10, 17)}
            if interval == '1d':
                return pd.DataFrame({'Adj Close': [10., 11., 12., 13., 14.], 'Close': 9.0,
                                     'Volume': [10, 10, 10, 0, 10]}, index=local_days)
            self.history_metadata['tradingPeriods'] = pd.DataFrame({
                'start': local_days + pd.Timedelta(hours=9, minutes=30), 'end': local_days + pd.Timedelta(hours=16)})
            return pd.DataFrame({'Close': 1.0}, index=local_days)

    monkeypatch.setattr(risk.yf, 'Ticker', Ticker)
    monkeypatch.setattr(risk, '_now', lambda: NOW)
    result = risk.load_return_panel({'XYZ': {}, 'CASH:CAD': {}}, 'USD', lookback_days=20, min_observations=2)
    assert result['status'] == 'ok'
    assert result['panel']['intervals'] == [(_iso(6), _iso(7)), (_iso(7), _iso(8))]
    assert result['panel']['returns'][1] == pytest.approx([12 / 11 - 1, 0])
    assert result['valuation']['XYZ'] == {'price': 9., 'currency': 'CAD', 'fx': .75}
    assert result['snapshot']['assets']['XYZ']['unit'] == 'share'
    mismatch = risk.load_return_panel({'XYZ': {'unit_label': 'oz'}}, 'USD')
    assert mismatch['coverage']['assets']['XYZ']['reason'] == 'holding_and_native_scale_mismatch'


def test_failed_price_and_fx_fetch_preserve_affected_assets(monkeypatch):
    class Offline:
        def __init__(self, symbol):
            pass

        def history(self, **kwargs):
            raise YFRateLimitError()

    monkeypatch.setattr(risk.yf, 'Ticker', Offline)
    result = risk.load_return_panel({'ABC': {}, 'CASH:EUR': {}}, 'USD')
    assert result['coverage']['assets']['ABC']['reason'] == '1d_history_YFRateLimitError'
    assert result['coverage']['assets']['CASH:EUR']['reason'] == '1h_history_YFRateLimitError'


def test_overnight_bar_uses_own_session_end_and_original_capture(monkeypatch):
    days = pd.date_range('2026-07-10', periods=5, tz='UTC')
    capture = datetime(2026, 7, 14, 2, tzinfo=UTC)

    class Crypto:
        def __init__(self, symbol):
            self.history_metadata = {'symbol': symbol, 'currency': 'USD', 'instrumentType': 'CRYPTOCURRENCY',
                                     'exchangeTimezoneName': 'UTC', 'regularMarketTime': capture}

        def history(self, *, interval, **kw):
            if interval == '1d':
                return pd.DataFrame({'Close': [10, 20, 30, 40, 50], 'Adj Close': [10, 20, 30, 40, 50],
                                     'Volume': 100}, index=days)
            self.history_metadata['tradingPeriods'] = pd.DataFrame({'start': days, 'end': days + pd.Timedelta(days=1)})
            return pd.DataFrame({'Close': 1.0}, index=days)

    monkeypatch.setattr(risk.yf, 'Ticker', Crypto)
    monkeypatch.setattr(risk, '_now', lambda: capture)
    result = risk.load_return_panel({'BTC-USD': {}}, 'USD', lookback_days=10, min_observations=2)
    assert result['valuation_at'] == _iso(14, 0)
    assert result['valuation']['BTC-USD']['price'] == 40.0  # July 13 session
    assert result['panel']['intervals'][0] == (_iso(11, 0), _iso(12, 0))
    assert result['snapshot']['assets']['BTC-USD']['instrument_type'] == 'CRYPTOCURRENCY'


def test_unqualified_fund_and_gold_remain_in_universe_without_proxy_prices():
    result = risk.load_return_panel({'FUND:000001': {}, 'BANK_GOLD': {'proxy_kind': 'gold_cny_per_gram'}},
                                    'CNY')
    assert result['status'] == 'insufficient_coverage'
    assert result['panel']['assets'] == ['FUND:000001', 'BANK_GOLD']
    detail = result['coverage']['assets']
    assert detail['FUND:000001']['reason'] == 'nav_valuation_and_publication_time_unverified'
    assert detail['BANK_GOLD']['reason'] == 'proxy_is_not_native_position_quote'
