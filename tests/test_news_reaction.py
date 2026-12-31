"""Economic interpretation, source binding and point-in-time price/distribution joins."""
from copy import deepcopy
from datetime import datetime, timezone

import pytest

from openinvest.calc.news_reaction import ReleaseComparison, compare_news_reaction
from openinvest.core.runner.loaders import add_news_reaction


CLOCK = datetime(2026, 2, 27, 22, tzinfo=timezone.utc)
BAR = {"previous_session": "2026-02-26", "previous_close_by": "2026-02-26T21:00:00+00:00",
       "session": "2026-02-27", "closed_at": "2026-02-27T21:00:00+00:00", "previous_close": 100.,
       "close": 97., "currency": "USD", "price_basis": "adjusted_close"}
QUANTILES = {"n": 42, "p10": -.12, "p50": .08, "p90": .15}


def release(actual="-$1.00", consensus="-$1.00", guidance="$2.00", prior="$2.00"):
    return {"symbol": "AAA",
            "headline": {"metric": "eps", "actual": actual, "reference": consensus,
                         "quote": f"AAA reports a loss per share of {actual}, consensus {consensus}."},
            "guidance": {"metric": "eps", "actual": guidance, "reference": prior,
                         "quote": f"FY EPS guidance is {guidance}, prior guidance {prior}."}}


def report(comparison=None, **attrs):
    return {"symbol": "AAA", "published_at": "2026-02-27T15:40:00+00:00",
            "acquired_at": "2026-02-27T15:41:00+00:00", "version_observed_at": "2026-02-27T15:42:00+00:00",
            "source_id": "source-1", "event_id": "event-1", "event_type": "earnings",
            "comparison": comparison or release(), **attrs}


def research():
    return {"status": "available", "use": "advice", "symbol": "AAA", "price_basis": "adjusted_close",
            "as_of": CLOCK.isoformat(), "effective_at": "2026-01-01T00:00:00Z", "expires_at": "2027-01-01T00:00:00Z",
            "currency": "USD", "bundle_ref": {"sha256": "a" * 64},
            "parameters": {"return_distribution": {"value": {"regime": "range_bound",
                           "windows": {h: dict(QUANTILES) for h in ("5d", "20d", "60d")}}}}}


def assess(rows, **changes):
    return compare_news_reaction("AAA", rows, {**BAR, **changes}, research(), CLOCK)


def test_headline_loss_already_expected_and_short_close_threshold():
    result = assess([report()])
    assert result["classification"] == "contrarian_tranche_review"
    assert result["price_reaction"]["return_fraction"] == -.03
    assert result["reports"][0]["actual_minus_consensus"] == 0
    assert result["reports"][0]["guidance_minus_previous"] == 0
    assert result["research_distribution"]["calendar_days"]["60d"] == QUANTILES
    assert assess([report()], close=97.01)["classification"] == "inconclusive"


def test_guidance_cut_overrides_good_headline_and_other_positive_releases():
    worse = report(release(actual="-$0.80", guidance="$1.60"))
    result = assess([report(), worse])
    assert result["classification"] == "fundamental_deterioration"
    assert result["reports"][1]["actual_minus_consensus"] == .2
    assert result["reports"][1]["guidance_minus_previous"] == -.4
    assert assess([report(release(actual="-$1.20", guidance="$2.10"))])["classification"] == "contrarian_tranche_review"
    assert assess([report(release(actual="-$1.20"))])["classification"] == "inconclusive"


def test_macro_in_line_is_a_conditional_review_without_issuer_direction():
    cpi = {"symbol": "AAA", "headline": {"metric": "inflation_rate", "actual": "3.2%", "reference": "3.2%",
                                        "quote": "CPI came in at 3.2%, consensus 3.2%."}}
    row = report(cpi, event_type="macro")
    result = assess([row])
    assert result["classification"] == "contrarian_tranche_review"
    assert result["fundamental_evidence"] == "issuer_impact_unknown"
    assert result["macro_in_line_with_consensus"]
    assert assess([row, {**report(), "comparison": None}])["classification"] == "inconclusive"
    cpi["headline"].update(actual="3.4%", quote="CPI came in at 3.4%, consensus 3.2%.")
    assert assess([row])["classification"] == "inconclusive"


@pytest.mark.parametrize("changes", [{"currency": "EUR"}, {"price_basis": "raw_close"}, {"status": "unavailable"},
                                     {"symbol": "BBB"}, {"use": "audit"}, {"as_of": "2027-01-01T00:00:00Z"},
                                     {"parameters": {}}, {"expires_at": CLOCK.isoformat()}])
def test_only_current_signed_advice_projection_in_same_units_qualifies(changes):
    view = {**research(), **changes}
    result = compare_news_reaction("AAA", [report()], BAR, view, CLOCK)
    assert result["classification"] == "inconclusive"
    assert result["research_distribution"] is None


def test_both_horizons_must_support_the_review():
    view = research()
    view["parameters"]["return_distribution"]["value"]["windows"]["60d"]["p50"] = -0.02
    assert compare_news_reaction("AAA", [report()], BAR, view, CLOCK)["classification"] == "inconclusive"


@pytest.mark.parametrize("changes", [{"symbol": "BBB"}, {"published_at": BAR["previous_close_by"]},
                                     {"published_at": "2026-02-27T21:00:01Z"}, {"acquired_at": "2027-01-01T00:00:00Z"},
                                     {"version_observed_at": "2027-01-01T00:00:00Z"}])
def test_publication_acquisition_and_version_cannot_look_ahead(changes):
    assert assess([report(**changes)]) is None
    assert assess([report()], closed_at="2027-01-01T00:00:00Z") is None


def test_comparison_rejects_inverted_roles_substrings_mixed_scale_and_reused_quotes():
    valid = release(actual="-$0.80", guidance="$2.10")
    for key in ("headline", "guidance"):
        swapped = deepcopy(valid)
        swapped[key]["actual"], swapped[key]["reference"] = swapped[key]["reference"], swapped[key]["actual"]
        with pytest.raises(ValueError, match="amount in the source quote"):
            ReleaseComparison.model_validate(swapped)
    fake = deepcopy(valid)
    fake["headline"]["actual"] = "-$0.8"
    with pytest.raises(ValueError, match="verbatim"):
        ReleaseComparison.model_validate(fake)
    mixed = release("$1 million", "$2 billion")
    with pytest.raises(ValueError, match="units and scale"):
        ReleaseComparison.model_validate(mixed)
    duplicated = {**valid, "guidance": valid["headline"]}
    with pytest.raises(ValueError, match="separate evidence"):
        ReleaseComparison.model_validate(duplicated)


def closing_frame():
    import pandas as pd
    index = pd.date_range("2026-02-26", periods=2)
    frame = pd.DataFrame({"Close": [100., 97.]}, index=index)
    frame.attrs["source_observation"] = {
        "contract": "openinvest.market_observation.v1", "interval": "1d", "provider": "yfinance",
        "provider_symbol": "AAA", "symbol": "AAA", "exchange_timezone": "America/New_York",
        "received_at": "2026-02-27T21:10:00+00:00", "session_date": BAR["session"],
        "fetch_status": "ok", "latest_price_observed": True, "price_basis": "adjusted_close", "currency": "USD",
        "history_basis_qualified": True, "latest_bar_completed": True, "bar_asof": str(index[-1]),
        "daily_close_pair": {BAR["previous_session"]: 100., BAR["session"]: 97.},
        "completed_session_dates": [BAR["previous_session"], BAR["session"]],
        "completion_ends": {BAR["session"]: BAR["closed_at"], BAR["previous_session"]: BAR["previous_close_by"]},
    }
    return frame


def test_only_two_completed_comparable_closes_and_no_raw_news_in_market():
    from openinvest.core.runner.event_format import EventBrief
    brief = EventBrief("raw event", release_reports=[report()])
    frame = closing_frame()
    market, result = add_news_reaction("MARKET", "AAA", frame, brief, research(), CLOCK)
    from openinvest.core.committee.evidence import news_reaction_context
    from openinvest.core.committee.scenarios import market_citation_catalog, validate_market_citations
    assessment = news_reaction_context(result)
    assert result["classification"] in assessment and BAR["session"] in market
    assert release()["headline"]["quote"] not in market
    catalog = market_citation_catalog({"market_data": market})
    for opinion in (result["classification"], "可复核反向小额分批配置"):
        assert opinion in assessment
        citation = {"citation_id": "opinion", "source_id": "market", "source_quote": opinion}
        verdict = validate_market_citations([citation], market_sources=catalog)
        assert [err["code"] for err in verdict["errors"]] == ["market_citation_quote_not_in_source"]
    for attrs in ({"latest_bar_completed": False}, {"latest_price_observed": False},
                  {"history_basis_qualified": False}, {"fetch_status": "failed"}, {"provider_symbol": "BBB"},
                  {"daily_close_pair": None}, {"daily_close_pair": {BAR["previous_session"]: 94., BAR["session"]: 97.}},
                  {"received_at": "2027-01-01T00:00:00Z"}):
        bad = frame.copy()
        bad.attrs["source_observation"] = {**frame.attrs["source_observation"], **attrs}
        assert add_news_reaction("MARKET", "AAA", bad, brief, research(), CLOCK) == ("MARKET", None)
    assert add_news_reaction("MARKET", "AAA", frame, str(brief), research(), CLOCK) == ("MARKET", None)


def test_unquantified_same_window_risk_requires_versioned_source_and_same_asset():
    from openinvest.core.runner.event_format import format_event_brief
    common = {"stance": "risk", "severity": "high", "revision_observed_at": "2026-02-27T15:42:00+00:00",
              "affected_symbols": ["AAA"], "_version_id": 2,
              "sources": [{"src_name": "sina:152", "published_at": "2026-02-27T15:40:00+00:00",
                           "fetched_at": "2026-02-27T15:41:00+00:00", "title": "Production halted",
                           "reporting_evidence": {"allowed": True, "source_id": "origin-2"}}]}
    risk = {**common, "event_id": "halt", "event_type": "regulatory", "one_line_claim": "Production halted"}

    def classify(event):
        brief = format_event_brief([event], max_corroboration=0)
        return assess([report(), *getattr(brief, "release_reports", ())])

    assert classify(risk)["classification"] == "inconclusive"
    for changes in ({"affected_symbols": ["BBB"]}, {"_version_id": 0}, {"event_type": "price_action"},
                    {"sources": [{**common["sources"][0], "reporting_evidence": {"allowed": False}}]}):
        assert classify({**risk, **changes})["classification"] == "contrarian_tranche_review"


def test_extraction_revision_does_not_reuse_or_resurrect_an_old_comparison(tmp_path):
    from openinvest.db.event_store import EventStore
    from openinvest.services.event_normalizer import _parse_events_json
    from openinvest.services.news_sources import RawNewsItem
    from tests.integrity_helpers import approve_event_reporting
    import json

    db = EventStore(str(tmp_path / "db/events.db"))
    fields = release()
    source = RawNewsItem(src_name="sina:152", url="https://example.test/q1", title=fields["headline"]["quote"],
                         snippet=fields["guidance"]["quote"], published_at=CLOCK.isoformat())
    raw = {"idx": 0, "one_line_claim": "AAA disclosed a loss", "severity": "high", "stance": "risk",
           "ts": CLOCK.isoformat(), "event_type": "earnings", "affected_symbols": ["AAA"],
           "release_comparison": fields}
    [normalized] = _parse_events_json(json.dumps({"events": [raw]}), expected_size=1, offset=0)
    unreviewed = db.write_news_observation(normalized.event, source)
    eid = unreviewed["blocked_event_id"]
    assert unreviewed["audit_only"] and db.get_event(eid) is None
    approve_event_reporting(db, eid)
    before = db.get_event(eid)
    assert before["release_comparison"] == fields
    corrupt = {**normalized.event, "release_comparison": release(guidance="$1.25")}
    with pytest.raises(ValueError, match="missing from bound source"):
        db.write_news_observation(corrupt, source)
    assert db.get_event(eid) == before
    revision = {**normalized.event, "one_line_claim": "AAA withdraws outlook"}
    del revision["release_comparison"]
    db.upsert_event({**revision, "event_id": eid}, revision=True)
    assert "release_comparison" not in db.get_event(eid, purpose="audit")
    assert db.get_event(eid) is None
    snapshot = db.conn.execute("SELECT payload_json FROM event_versions WHERE id=?", (before["_version_id"],)).fetchone()
    assert json.loads(snapshot[0])["release_comparison"] == fields
    db.conn.close()


def test_bad_optional_model_extraction_keeps_first_order_risk_and_reports_rejection(monkeypatch):
    from openinvest.services import event_normalizer as normalizer
    from openinvest.services.news_sources import RawNewsItem
    raw = RawNewsItem("sina:152", "Issuer cuts guidance", "https://example.test/q1", "Issuer cuts guidance")
    event = {"idx": 0, "one_line_claim": raw.title, "stance": "risk", "severity": "high", "event_type": "earnings",
             "affected_symbols": ["AAA"], "release_comparison": release()}
    monkeypatch.setattr(normalizer, "_call_flash_batch", lambda *a, **k: [normalizer._sanitize_event(event, offset=0)])
    stats = {}
    [result] = normalizer.normalize([raw], api_key="mock", skip_embedding=True, stats=stats)
    assert result.event["stance"] == "risk" and result.event["severity"] == "high"
    assert "release_comparison" not in result.event
    assert stats["rejected_release_comparisons"] == 1


def test_unsigned_loss_magnitudes_do_not_reverse_the_surprise():
    with pytest.raises(ValueError, match="explicit signed amounts"):
        ReleaseComparison.model_validate(release(actual="$1.20", consensus="$1.00"))


def test_subsequent_announcement_requires_new_price_evidence():
    later = report(published_at="2026-02-27T21:01:00Z", acquired_at="2026-02-27T21:02:00Z",
                   version_observed_at="2026-02-27T21:03:00Z")
    assert assess([later]) is None
    result = assess([report(), later])
    assert result["classification"] == "inconclusive"
    assert result["reports"][1]["interpretation"] == "subsequent_release_awaiting_completed_close"
