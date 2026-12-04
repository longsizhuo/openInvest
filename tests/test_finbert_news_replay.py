from datetime import date, datetime, timezone

import pytest

from openinvest.calc.signal_statistics import event_rank_ic_hac, rank_ic, trailing_excess
from scripts.research.finbert_news_replay import as_story, session_clocks


def test_event_ic_has_spearman_point_estimate_and_date_clustered_hac():
    signal = [-3, -2, 1, 1, 4, -1, 2]
    forward = [-0.06, 0.02, -0.01, 0.02, 0.04, 0.01, 0.02]
    days = [2, 2, 4, 5, 5, 7, 7]
    ic, hac = event_rank_ic_hac(signal, forward, days, lag=2)
    assert ic == pytest.approx(rank_ic(signal, forward))
    assert abs(hac - event_rank_ic_hac(signal, forward, days, lag=0)[1]) > 0.01
    assert event_rank_ic_hac(signal[::-1], forward[::-1], days[::-1], lag=2) == pytest.approx((ic, hac))


def test_same_horizon_excess_uses_only_matured_reference_pairs():
    closes = [100, 110, 121, 133.1]
    assert trailing_excess(closes, 100, 130, 2, lookback=2) == pytest.approx(0.09)
    with pytest.raises(ValueError, match="mature reference"):
        trailing_excess(closes[:-1], 100, 130, 2, lookback=2)


def test_archive_publisher_time_and_legacy_receipt_clocks_are_distinct():
    release = datetime(2026, 11, 9, 13, tzinfo=timezone.utc)
    acquired = datetime(2026, 11, 9, 14, tzinfo=timezone.utc)
    observed = datetime(2026, 11, 9, 15, tzinfo=timezone.utc)
    source = {"src_name": "rss:markets", "url": "https://example.test/news/1", "title": "Market news",
              "fetched_at": acquired.isoformat(), "published_at": release.isoformat(),
              "provenance_json": '{"collector_capture_id":"captured"}'}
    event = {"event_type": "macro", "affected_symbols": ["SPY"], "event_id": "market", "sources": [source],
             "stance": "neutral", "severity": 2}
    strict = as_story(event, observed, require_publication=True)
    legacy = as_story(event, observed, require_publication=False)
    assert strict.text.published_by == release
    assert legacy.text.published_by == acquired
    assert strict.text.available_at == legacy.text.available_at == observed
    source.pop("published_at")
    assert as_story(event, observed, require_publication=True) is None
    end, completed = session_clocks("GC=F", date(2026, 11, 9))
    assert end < completed
