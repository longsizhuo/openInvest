from datetime import timedelta
import os

import pandas as pd
import pytest

from openinvest.calc.news_reaction import SentimentProbabilities, compare_sentiment_reaction
from openinvest.core.committee.evidence import news_reaction_context
from openinvest.core.runner import event_brief
from openinvest.core.runner.loaders import add_news_reaction
from openinvest.services import finbert_sentiment as finbert
from tests.test_news_reaction import CLOCK, closing_frame


NEGATIVE = SentimentProbabilities(0.02, 0.96, 0.02)
INTACT = [88.0] * 100 + [101.0] * 18 + [100.0, 97.0]


@pytest.mark.parametrize(("closes", "sentiment", "cut", "classification", "side"), [
    (INTACT, NEGATIVE, False, "contrarian_candidate", 1),
    (INTACT[:-1] + [101.0], NEGATIVE, False, "contrarian_candidate", 1),
    (INTACT[:-1] + [83.0], NEGATIVE, False, "bearish_breakdown", -1),
    (INTACT[:-1] + [99.0], NEGATIVE, False, "unconfirmed_bearish", 0),
    (INTACT, SentimentProbabilities(0.10, 0.70, 0.20), False, "unconfirmed_bearish", 0),
    (INTACT, NEGATIVE, True, "guidance_cut", -1),
    (INTACT, SentimentProbabilities(0.30, 0.10, 0.60), False, "neutral_tone", 0),
])
def test_market_reaction_uses_tone_and_completed_trend(closes, sentiment, cut, classification, side):
    result = compare_sentiment_reaction(sentiment, closes, guidance_cut=cut)
    assert result["classification"] == classification
    assert result["score"] == pytest.approx(side * abs(sentiment.directional_score))


def test_unknown_trend_and_future_news_never_trigger_model_loading(monkeypatch):
    assert compare_sentiment_reaction(NEGATIVE, INTACT[:-1]) is None
    assert compare_sentiment_reaction(NEGATIVE, [float("nan"), *INTACT[1:]]) is None
    with pytest.raises(ValueError, match="sum to one"):
        SentimentProbabilities(0.30, 0.80, 0.02)
    monkeypatch.setattr(finbert, "_load_model", lambda *args: pytest.fail("ineligible items loaded weights"))
    later = CLOCK + timedelta(seconds=1)
    assert finbert.score_news([
        finbert.NewsText("Future publisher date", "", later, later),
        finbert.NewsText("Future event revision", "", CLOCK, later),
        finbert.NewsText("  ", "", CLOCK, CLOCK),
    ], as_of=CLOCK) == [None, None, None]
    with pytest.raises(ValueError, match="aware cutoff"):
        finbert.score_news([], as_of=CLOCK.replace(tzinfo=None))


def source(**overrides):
    return {"src_name": "rss:financial_news", "title": "The company faces major losses after demand collapsed",
            "snippet": "The company suffered a sharp decline in profit.",
            "published_at": "2026-02-27T15:40:00+00:00", "fetched_at": "2026-02-27T15:41:00+00:00",
            "reporting_evidence": {"allowed": True, "source_id": "article-1"}, **overrides}


def event(**overrides):
    return {"event_id": "valid", "event_type": "earnings", "_version_id": 11,
            "revision_observed_at": "2026-02-27T15:42:00+00:00", "ts": "2026-02-27T15:40:00+00:00",
            "affected_symbols": ["AAA"], "stance": "risk", "severity": "high", "sources": [source()], **overrides}


def test_shared_brief_uses_only_source_and_version_available_by_as_of(monkeypatch):
    later = (CLOCK + timedelta(seconds=1)).isoformat()
    events = [event(), event(event_id="future-version", revision_observed_at=later),
              event(event_id="future-publication", sources=[source(published_at=later, fetched_at=later)]),
              event(event_id="untrusted", sources=[source(reporting_evidence={"allowed": False})]),
              event(event_id="unverified-search", sources=[source(src_name="ddgs:example.com")])]
    monkeypatch.setenv("INVEST_EVENT_FINBERT_ENABLED", "true")
    monkeypatch.setattr(event_brief, "_recall_events", lambda *args, **kwargs: events)

    def score(items, *, as_of):
        [item] = items
        assert item.title == source()["title"] and item.summary == source()["snippet"]
        assert item.published_by < item.available_at < as_of == CLOCK
        return [finbert.SentimentPrediction(finbert.ENGLISH, NEGATIVE)]

    monkeypatch.setattr(finbert, "score_news", score)
    brief = event_brief.resolve_event_brief_multi(["AAA"], as_of=CLOCK)
    [record] = brief.finbert_reports
    assert record["event_id"] == "valid" and record["event_version"] == 11 and record["source_id"] == "article-1"
    assert record["revision"] == finbert.ENGLISH.revision and record["polarity"] == pytest.approx(-0.94)
    assert brief.count("金融新闻文本情绪") == 1

    class Store:
        def source_reporting_summary(self):
            return {"current_unqualified_events": 1}

    retained = event_brief._with_source_quality(brief, store=Store())
    assert retained.finbert_reports == brief.finbert_reports


@pytest.mark.skipif(os.environ.get("OPENINVEST_FINBERT_TEST_WEIGHTS") != "1", reason="requires cached FinBERT checkpoints")
def test_two_real_checkpoints_and_committee_reaction_work_offline(monkeypatch):
    samples = [
        ("Profits jumped 40 percent, beating estimates.", finbert.ENGLISH, "positive"),
        (source()["title"], finbert.ENGLISH, "negative"),
        ("The company will report results on Friday.", finbert.ENGLISH, "neutral"),
        ("公司营业收入大幅增长，盈利超出市场预期。", finbert.CHINESE, "positive"),
        ("公司由于需求疲软而大幅下调全年盈利预期。", finbert.CHINESE, "negative"),
        ("公司将于星期五公布年度结果。", finbert.CHINESE, "neutral"),
    ]
    items = [finbert.NewsText(text, "", CLOCK, CLOCK) for text, _, _ in samples]
    predictions = finbert.score_news(items, as_of=CLOCK, batch_size=2)
    for prediction, (_, revision, label) in zip(predictions, samples, strict=True):
        result = prediction.as_dict()
        probabilities = result["probabilities"]
        assert prediction.model == revision
        assert sum(probabilities.values()) == pytest.approx(1, abs=1e-6)
        assert max(probabilities, key=probabilities.get) == label
        assert result["confidence"] == probabilities[label]

    monkeypatch.setenv("INVEST_EVENT_FINBERT_ENABLED", "true")
    monkeypatch.setattr(event_brief, "_recall_events", lambda *args, **kwargs: [event()])
    brief = event_brief.resolve_event_brief_multi(["AAA"], as_of=CLOCK)
    frame = closing_frame().reindex(pd.bdate_range(end="2026-02-27", periods=120))
    frame["Close"] = INTACT
    market, reaction = add_news_reaction("MARKET", "AAA", frame, brief, None, CLOCK)
    [assessment] = reaction["finbert"]
    assert assessment["classification"] == "contrarian_candidate" and assessment["score"] > 0
    assert assessment["model_id"] == "ProsusAI/finbert"
    assert "contrarian_candidate" in news_reaction_context(reaction)
    assert "completed_close_pair" in market and assessment["model_id"] not in market

    after_close = source(published_at="2026-02-27T21:05:00+00:00", fetched_at="2026-02-27T21:06:00+00:00")
    monkeypatch.setattr(event_brief, "_recall_events", lambda *args, **kwargs: [event(sources=[after_close])])
    late_brief = event_brief.resolve_event_brief_multi(["AAA"], as_of=CLOCK)
    assert len(late_brief.finbert_reports) == 1
    assert add_news_reaction("MARKET", "AAA", frame, late_brief, None, CLOCK) == ("MARKET", None)
