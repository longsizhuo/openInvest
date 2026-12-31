from copy import deepcopy
from datetime import date, datetime, timedelta

import pytest

from openinvest.calc.bank_entry_evidence import (
    bank_pullback_recovery,
    format_bank_entry_evidence,
    format_bank_posting_clock,
    format_current_bank_entry_evidence,
    historical_bank_entry_evidence,
)


def test_bank_posting_clock_keeps_cutoff_and_exclusive_expiry_in_taipei():
    quote = {
        "observed_at": "2026-06-29T08:57:00+00:00",
        "received_at": "2026-06-29T08:58:00+00:00",
    }
    deadline = "2026-06-29T09:22:00+00:00"
    line = format_bank_posting_clock(quote, as_of="2026-06-29T17:00:01+08:00", valid_until=deadline)
    assert "received 2026-06-29T16:58:00+08:00" in line
    assert "analysis cutoff 2026-06-29T17:00:01+08:00" in line
    assert "expiry 2026-06-29T17:22:00+08:00 (exclusive)" in line
    assert "1319 seconds remain" in line
    assert "Expired at analysis cutoff" in format_bank_posting_clock(quote, as_of=deadline, valid_until=deadline)
    assert not format_bank_posting_clock(quote, as_of="2026-06-29T08:57:30+00:00", valid_until=deadline)
    assert not format_bank_posting_clock(quote, as_of="2026-06-29T17:00:01", valid_until=deadline)


@pytest.mark.parametrize(('bid', 'ask', 'recovered'), [
    ('699', '701', True),
    ('698.8', '701', False),
    ('698.7', '701.4', False),
    ('699.2', '700.8', False),
    ('701', '700.9', False),
])
def test_pullback_recovery_requires_both_quote_sides_to_rise(bid, ask, recovered):
    prior = [{'bid': '699', 'ask': '701'}, {'bid': '698.8', 'ask': '700.8'}]
    result = bank_pullback_recovery(prior, {'bid': bid, 'ask': ask})
    assert (result is not None) is recovered
    assert bank_pullback_recovery(prior[::-1], {'bid': bid, 'ask': ask}) is None


def test_rebound_can_overtake_pre_drop_posting_and_still_be_within_five_posting_range():
    rows = [
        {"date": f"2025-06-{day}", "bid": bid, "ask": ask}
        for day, bid, ask in (
            (16, "779.00", "789.00"), (17, "781.00", "791.00"), (18, "777.00", "787.00"),
            (19, "773.40", "783.20"), (20, "767.25", "777.00"), (23, "775.50", "785.35"),
        )
    ]
    evidence = historical_bank_entry_evidence(rows, as_of="2025-06-24T08:05:00+08:00")
    sides = evidence["previous_five_same_side_range"]
    assert sides["bank bid"]["relation"] == sides["bank ask"]["relation"] == "within"
    assert evidence["latest_pullback_recovery"]["bid_vs_before_pullback"] == 2.10
    assert evidence["latest_pullback_recovery"]["ask_vs_before_pullback"] == 2.15

    comparison = "bank bid +2.10000; bank ask +2.15000"
    assert comparison in format_bank_entry_evidence(evidence)
    current = {**rows[-1], "observed_at": "2025-06-23T19:57:00+08:00"}
    assert comparison in format_current_bank_entry_evidence(current, prior_completed=rows[:-1])
    assert comparison not in format_bank_entry_evidence(evidence, alongside_current=True)


def test_intraday_support_marks_subsequent_side_loss_without_inventing_observations():
    history = [{"bid": 700, "ask": 702}, {"bid": 696, "ask": 698}]
    postings = [
        {"observed_at": f"2025-06-23T{clock}:00+08:00", "bid": bid, "ask": ask}
        for clock, bid, ask in (("16:06", 695, 697), ("16:18", 697, 699), ("16:25", 696.2, 698.3),
                                ("16:40", 695.7, 698.1))
    ]
    brief = format_current_bank_entry_evidence(postings[-1], prior_completed=history, intraday_postings=postings)
    assert "First observed intraday two-sided recovery: 2025-06-23T16:18:00+08:00" in brief
    assert "16:25:00+08:00 retained both sides" in brief
    assert "retained both sides relative to the prior completed pullback" in brief
    assert "Next posting versus first observed intraday recovery (CNY/g): bank bid -0.80000; bank ask -0.70000." in brief
    assert "latest available intraday posting is at or below at least one level" in brief
    below_first = {**postings[-1], "bid": 696.1}
    pullback = format_current_bank_entry_evidence(
        below_first, prior_completed=history, intraday_postings=[*postings[:-1], below_first],
    )
    assert "The latest available intraday posting is above both levels of the prior completed pullback" in pullback
    assert (
        "Latest posting versus first observed intraday recovery at 2025-06-23T16:18:00+08:00 (CNY/g): "
        "bank bid -0.90000; bank ask -0.90000."
    ) in pullback
    lost = [*postings[:2], postings[-1]]
    assert "16:40:00+08:00 lost one or both sides" in format_current_bank_entry_evidence(
        postings[-1], prior_completed=history, intraday_postings=lost,
    )
    assert "First observed intraday" not in format_current_bank_entry_evidence(
        postings[1], prior_completed=history, intraday_postings=postings,
    )


@pytest.mark.parametrize("bid, bid_change, spread_change", [
    (699, "+0.50000", "-1.00000"),
    (698.5, "+0.00000", "-0.50000"),
])
def test_intraday_bid_ask_and_spread_are_visible_without_recovery(bid, bid_change, spread_change):
    prior = [{"bid": 700, "ask": 703}, {"bid": 699, "ask": 702}]
    earlier = {"observed_at": "2025-06-23T16:06:00+08:00", "bid": 698.5, "ask": 701}
    current = {"observed_at": "2025-06-23T16:18:00+08:00", "bid": bid, "ask": 700.5}
    for completed in ((), prior):
        brief = format_current_bank_entry_evidence(current, prior_completed=completed,
                                                    intraday_postings=[earlier, current])
        assert "Previous intraday posting at 2025-06-23T16:06:00+08:00" in brief
        assert "bank bid 698.50000; bank ask 701.00000; observed spread 2.50000." in brief
        assert "Latest intraday posting at 2025-06-23T16:18:00+08:00" in brief
        assert (f"Latest minus previous intraday posting (CNY/g): bank bid {bid_change}; "
                f"bank ask -0.50000; spread {spread_change}.") in brief
        assert "First observed intraday two-sided recovery" not in brief
        assert (
            "bank bid " + bid_change + " vs 698.50000 at 2025-06-23T16:06:00+08:00; "
            "bank ask +0.00000 vs 700.50000 at 2025-06-23T16:18:00+08:00"
        ) in brief
        if bid == 698.5:
            assert ("Spread from the shared intraday low at 2025-06-23T16:18:00+08:00 to the latest posting (CNY/g): "
                    "2.00000 to 2.00000; change +0.00000.") in brief
        else:
            assert "The two sides reached their lows on different postings. Use the spread from a single posting." in brief
            assert "Spread from the shared intraday low" not in brief


def test_ask_changes_are_counted_only_on_observed_bid_increases():
    pairs = [(100, 105), (101, 106), (100, 104), (100, 103), (101, 103), (102, 102.5)]
    quotes = [{"observed_at": f"2026-06-01T16:{minute:02}:00+08:00", "bid": bid, "ask": ask}
              for minute, (bid, ask) in enumerate(pairs)]
    def render(rows):
        return format_current_bank_entry_evidence(rows[-1], intraday_postings=rows)

    assert ("Of 5 successive observed quote changes in this session, "
            "3 had a higher bid (ask also higher on 1, flat on 1, lower on 1).") in render(quotes)
    assert "0 had a higher bid (ask also higher on 0, flat on 0, lower on 0)" in render(quotes[1:4])
    assert "successive observed quote changes" not in render(quotes[:1])
    assert "successive observed quote changes" not in render(quotes[::-1])


def test_intraday_path_separates_completed_to_first_move_from_later_weakness():
    prior = [{"date": "2026-06-26", "bid": "1842.95", "ask": "1853.15"}]
    postings = [
        {"observed_at": f"2026-06-29T{clock}:00+08:00", "bid": bid, "ask": ask}
        for clock, bid, ask in (
            ("16:05", "1828.20", "1838.30"), ("16:13", "1827.15", "1837.25"),
            ("16:21", "1826.10", "1836.15"), ("16:48", "1827.60", "1837.65"),
            ("17:29", "1827.15", "1837.25"), ("18:04", "1827.10", "1837.20"),
            ("18:29", "1826.65", "1836.75"),
        )
    ]
    brief = format_current_bank_entry_evidence(postings[-1], prior_completed=prior, intraday_postings=postings)
    assert "Last completed posting 2026-06-26 to first posting in the intraday prefix" in brief
    assert "bank bid -14.75000; bank ask -14.85000; midpoint -14.80000" in brief
    assert "First to latest in the verified intraday prefix (7 postings" in brief
    assert "bank bid -1.55000; bank ask -1.55000; midpoint -1.55000" in brief
    assert "bank bid +0.55000 vs 1826.10000 at 2026-06-29T16:21:00+08:00" in brief
    assert "bank ask +0.60000 vs 1836.15000 at 2026-06-29T16:21:00+08:00" in brief
    assert ("Latest minus previous intraday posting (CNY/g): bank bid -0.45000; "
            "bank ask -0.45000; spread +0.00000.") in brief
    assert (
        "Spread from the shared intraday low at 2026-06-29T16:21:00+08:00 to the latest posting (CNY/g): "
        "10.05000 to 10.10000; change +0.05000."
    ) in brief
    same_day = [{**prior[0], "date": "2026-06-29"}]
    assert "Last completed posting" not in format_current_bank_entry_evidence(
        postings[-1], prior_completed=same_day, intraday_postings=postings,
    )


@pytest.mark.parametrize("earlier_override", [
    {"observed_at": "2025-06-22T16:06:00+08:00"},
    {"observed_at": "2025-06-23T16:06:00"},
    {"observed_at": "2025-06-23T16:18:00+08:00"},
    {"observed_at": "2025-06-23T16:19:00+08:00"},
    {"observed_at": None},
    {"bid": 702},
])
def test_invalid_intraday_prefix_does_not_supply_a_price_comparison(earlier_override):
    prior = [{"bid": 700, "ask": 703}, {"bid": 699, "ask": 702}]
    earlier = {"observed_at": "2025-06-23T16:06:00+08:00", "bid": 698.5, "ask": 701, **earlier_override}
    current = {"observed_at": "2025-06-23T16:18:00+08:00", "bid": 700, "ask": 703}
    for postings in ([earlier, current], [current], [earlier]):
        brief = format_current_bank_entry_evidence(current, prior_completed=prior, intraday_postings=postings)
        assert "Latest minus previous intraday posting" not in brief
        assert "First to latest in the verified intraday prefix" not in brief
        assert "lowest observed posting in this prefix" not in brief


def test_break_even_bid_uses_ask_and_two_actual_fee_sides():
    rows = [
        {"day": "2021-11-01", "bid": 369.00, "ask": 374.00},
        {"day": "2021-11-02", "bid": 364.95, "ask": 370.35},
    ]
    no_fee = historical_bank_entry_evidence(rows, as_of="2021-11-03T08:05:00+08:00", fee_bps_per_side=0)
    assert no_fee["breakeven_sale_bid_at_current_ask"] == pytest.approx(370.35)
    assert no_fee["highest_bid_shortfall"] == pytest.approx(1.35)
    assert no_fee["required_bid_change_pct"] == pytest.approx((370.35 / 364.95 - 1) * 100)
    assert no_fee["matched_history"]["median_pct"] is None
    assert no_fee["previous_five_same_side_range"] is None
    memo = format_bank_entry_evidence(no_fee)
    assert "break-even future bank bid" in memo
    assert "Highest previously observed bid" not in memo
    with_fee = historical_bank_entry_evidence(rows, as_of="2021-11-03T08:05:00+08:00", fee_bps_per_side=5)
    assert with_fee["breakeven_sale_bid_at_current_ask"] == pytest.approx(370.35 * 1.0005 / .9995)


@pytest.mark.parametrize("latest_ask, ratio", [(412, .75), (408, None)])
def test_latest_completed_move_uses_its_spread_without_matured_path_outcomes(latest_ask, ratio):
    rows = [
        {"date": "2025-01-02", "bid": 400, "ask": 402},
        {"date": "2025-01-03", "bid": 406, "ask": 408},
        {"date": "2025-01-06", "bid": 408, "ask": latest_ask},
    ]
    evidence = historical_bank_entry_evidence(rows, as_of="2025-01-07T08:05:00+08:00")
    assert evidence["historical_observations"] == 0
    assert evidence["one_posting_move_in_spreads"] == {
        "latest_completed": ratio,
        "matched_origin_max": None,
        "matched_origin_positive_spread_count": 0,
    }
    formatted = format_bank_entry_evidence(evidence)
    if ratio is None:
        assert "latest completed posting has zero observed spread" in formatted
    else:
        assert "0.750 times the latest posting's observed bid-ask spread" in formatted
    assert "Too few selected sign-matched origins" in formatted


def test_maximum_move_uses_only_matured_matched_origins_with_their_own_positive_spreads():
    start = date(2025, 1, 1)
    midpoints = [400 + i for i in range(24)]
    midpoints[6] = 399  # A sampled origin with the opposite direction and a larger move.
    midpoints[21:] = [460, 461, 462]  # A larger move without a matured path at its origin.
    spreads = {6: 1, 12: 0, 18: .5, 23: 4}
    rows = []
    for i, midpoint in enumerate(midpoints):
        half_spread = spreads.get(i, 2) / 2
        rows.append({"day": (start + timedelta(days=i)).isoformat(),
                     "bid": midpoint - half_spread, "ask": midpoint + half_spread})
    evidence = historical_bank_entry_evidence(rows, as_of="2025-01-25T08:05:00+08:00")
    assert evidence["historical_observations"] == 3
    assert evidence["matched_history"]["observations"] == 2
    assert evidence["matched_paths"] is None
    assert evidence["one_posting_move_in_spreads"] == {
        "latest_completed": .25,
        "matched_origin_max": 2.0,
        "matched_origin_positive_spread_count": 1,
    }
    formatted = format_bank_entry_evidence(evidence)
    assert "2.000 times its own observed spread, using 1 of 2 origins" in formatted


def test_completed_paths_measure_next_ask_and_fifth_bid_once():
    start = date(2021, 1, 1)
    rows = [
        {"date": (start + timedelta(days=i)).isoformat(), "bid": 400+i, "ask": 405+i}
        for i in range(42)
    ]
    evidence = historical_bank_entry_evidence(rows, as_of="2021-03-01T00:05:00+00:00", fee_bps_per_side=0)
    # Each path's future bid is one below the next ask, despite a rising midpoint.
    assert evidence["historical_observations"] == 6
    assert evidence["matched_history"]["observations"] == 6
    assert evidence["matched_history"]["positive"] == 0
    assert evidence["matched_history"]["median_pct"] < 0
    assert evidence["matched_paths"]["midpoint"]["positive"] == 6
    assert evidence["matched_paths"]["add"]["positive"] == 0
    assert evidence["matched_paths"]["reduce"]["positive"] == 0
    assert "matched_nonoverlapping_paths" not in evidence
    assert "next recorded ask and fifth recorded bid" in format_bank_entry_evidence(evidence)
    current_context = format_bank_entry_evidence(evidence, alongside_current=True)
    assert "These matches condition only on completed-session directions." in current_context
    assert "For a current intraday repair, use them as background" in current_context
    assert "first and second later completed sessions" in current_context
    assert "The fifth completed session supplies the terminal bank bid" in current_context
    assert "can be within the current session" in current_context


def test_sampling_offset_can_reverse_matched_net_add_without_changing_primary_paths():
    from openinvest.core.committee.scenarios import market_citation_catalog, validate_market_citations

    start = date(2021, 1, 1)
    rows = []
    for index in range(42):
        bid = 4000 + 17 * index + (50 if index % 6 == 1 else 0)
        rows.append({"date": (start + timedelta(days=index)).isoformat(), "bid": bid, "ask": bid + 60})
    evidence = historical_bank_entry_evidence(rows, as_of="2021-03-01T08:05:00+08:00")
    offsets = evidence["matched_add_by_offset"]
    assert [row["observations"] for row in offsets] == [6, 6, 5, 5, 0, 5]
    assert offsets[0]["median_pct"] == evidence["matched_paths"]["add"]["median_pct"] < 0
    assert offsets[4]["median_pct"] is None
    assert all(offsets[i]["median_pct"] > 0 for i in (1, 2, 3, 5))
    brief = format_bank_entry_evidence(evidence)
    options = evidence["matched_nonoverlapping_paths"]
    assert [options[order]["observations"] for order in ("recent", "earliest")] == [6, 6]
    assert "Sampling offsets disagree on the sign" in brief
    assert "Recent-first (6 matched non-overlapping paths)" in brief
    assert "Earliest-first (6 matched non-overlapping paths)" in brief
    assert "The fixed sampling start has too few matches" not in brief
    line = next(row for row in brief.splitlines() if row.startswith("Shifting the sampling start"))
    assert "5 of 6 offsets" in line and "4 are positive" in line
    assert validate_market_citations([{"citation_id": "offsets", "source_id": "market", "source_quote": line}],
                                     market_sources=market_citation_catalog({"market_data": brief}))["status"] == "bound"
    legacy = {key: value for key, value in evidence.items() if key != "matched_add_by_offset"}
    assert "Shifting the sampling start" not in format_bank_entry_evidence(legacy)


@pytest.mark.parametrize("bid_step", [-1, 0, 1])
def test_fifth_session_bid_forecast_reference_keeps_the_origin_side_and_counts_ties(bid_step):
    from statistics import median

    start = date(2025, 1, 1)
    rows = [{"date": (start + timedelta(days=i)).isoformat(), "bid": 100 + bid_step * i, "ask": 160 + 3 * i}
            for i in range(42)]
    evidence = historical_bank_entry_evidence(rows, as_of="2025-03-01T08:05:00+08:00", fee_bps_per_side=5)
    origins = range(6, 37, 6)
    changes = [100 * (rows[i+5]["bid"] - rows[i]["bid"]) / rows[i]["bid"] for i in origins]
    for group in ("all_paths", "matched_paths"):
        paths = evidence[group]
        assert paths["midpoint"]["positive"] == 6
        assert paths["add"]["negative"] == 6
        assert paths["bid_change"] == {"positive": 6 if bid_step > 0 else 0,
                                       "negative": 6 if bid_step < 0 else 0,
                                       "median_pct": pytest.approx(median(changes))}
    text = format_bank_entry_evidence(evidence)
    assert text.count("from origin closing bank bid to the fifth later closing bank bid") == 2
    if bid_step == 0:
        assert "0 rose, 0 fell, 6 were unchanged" in text
    for group in ("all_paths", "matched_paths"):
        del evidence[group]["bid_change"]
    assert "fifth later closing bank bid" not in format_bank_entry_evidence(evidence)


def test_break_even_premium_compares_prior_paths_and_quote_on_the_same_bid_basis():
    from openinvest.core.committee.scenarios import market_citation_catalog, validate_market_citations

    start = date(2021, 1, 1)
    rows = [
        {"date": (start + timedelta(days=i)).isoformat(), "bid": 400 + i, "ask": 405 + i}
        for i in range(42)
    ]
    def evaluate(fee):
        return historical_bank_entry_evidence(rows, as_of="2021-03-01T00:05:00+00:00", fee_bps_per_side=fee)

    evidence = evaluate(0)
    lower, middle, upper = evidence["matched_paths"]["break_even_ask_premium_quartiles_pct"]
    assert 0 < lower < middle < upper < evidence["ask_premium_over_bid_pct"]
    assert middle == pytest.approx(200 * (1 / 419 + 1 / 425))
    assert evidence["ask_premium_over_bid_pct"] == pytest.approx(500 / 441)
    fee_quartiles = evaluate(5)["matched_paths"]["break_even_ask_premium_quartiles_pct"]
    assert all(less < more for less, more in zip(fee_quartiles, (lower, middle, upper), strict=True))

    brief = format_bank_entry_evidence(evidence)
    observation = next(line for line in brief.splitlines() if "historical break-even ask premium" in line)
    citations = [{"citation_id": "entry_premium", "source_id": "market", "source_quote": observation}]
    assert validate_market_citations(
        citations, market_sources=market_citation_catalog({"market_data": brief})
    )["status"] == "bound"


def test_same_matured_paths_distinguish_partial_reduce_without_buyback():
    from openinvest.core.committee.scenarios import market_citation_catalog, validate_market_citations

    start = date(2021, 1, 1)
    rows = [{"date": (start + timedelta(days=i)).isoformat(), "bid": 450-i, "ask": 455-i}
            for i in range(42)]
    evidence = historical_bank_entry_evidence(rows, as_of="2021-03-01T00:05:00+00:00", fee_bps_per_side=0)
    paths = evidence["matched_paths"]
    assert paths["midpoint"]["negative"] == paths["reduce"]["positive"] == 6
    assert paths["add"]["positive"] == 0
    brief = format_bank_entry_evidence(evidence)
    assert "reducing beat keeping exposure 6 times" in brief
    assert "without buying back" in brief
    observation = next(line for line in brief.splitlines() if line.startswith("Matching earlier paths"))
    citations = [{"citation_id": "paths", "source_id": "market", "source_quote": observation}]
    validated = validate_market_citations(citations, market_sources=market_citation_catalog({"market_data": brief}))
    assert validated["status"] == "bound"


def test_premium_cites_the_same_dated_posting_for_both_sides():
    from openinvest.core.committee.scenarios import market_citation_catalog, validate_market_citations

    rows = [{"date": "2024-10-23", "bid": 626.40, "ask": 634.85},
            {"date": "2024-10-24", "bid": 622.05, "ask": 630.45}]
    result = historical_bank_entry_evidence(rows, as_of="2024-10-25T08:05:00+08:00")
    stamp = "2024-10-25T16:20:00+08:00"
    for label, text in (("2024-10-24", format_bank_entry_evidence(result)),
                        (stamp, format_current_bank_entry_evidence({**rows[-1], "observed_at": stamp}))):
        line = f"For the {label} posting, the ask premium uses its own sides: (630.45000 - 622.05000) / 622.05000 = +1.350%."
        assert line in text
        assert validate_market_citations([{"citation_id": "dated_premium", "source_id": "market", "source_quote": line}],
                                         market_sources=market_citation_catalog({"market_data": text}))["status"] == "bound"


def test_completed_midpoint_rise_can_precede_a_negative_posting_to_fifth_path():
    from openinvest.core.committee.scenarios import market_citation_catalog, validate_market_citations

    start = date(2021, 1, 1)
    rows = []
    for i in range(42):
        bid = 400 + i + (9 if i % 6 == 1 else 0)
        rows.append({"date": (start + timedelta(days=i)).isoformat(), "bid": bid, "ask": bid + 5})
    evidence = historical_bank_entry_evidence(rows, as_of="2021-03-01T08:05:00+08:00", fee_bps_per_side=0)
    paths = evidence["all_paths"]
    assert paths["midpoint"]["positive"] == paths["before_next_quote"]["positive"] == 6
    assert paths["after_next_quote"]["negative"] == paths["reversal_after_next_quote"] == 6
    assert paths["add"]["negative"] == paths["reduce"]["positive"] == 6
    median_inverse = (1 / 420.5 + 1 / 426.5) / 2
    assert paths["before_next_quote"]["median_pct"] == pytest.approx(1000 * median_inverse)
    assert paths["after_next_quote"]["median_pct"] == pytest.approx(-500 * median_inverse)
    brief = format_bank_entry_evidence(evidence)
    observation = next(line for line in brief.splitlines() if "midpoint to the next posting" in line)
    assert "From that posting to the fifth: 0 rose, 6 fell" in observation
    citations = [{"citation_id": "execution_interval", "source_id": "market", "source_quote": observation}]
    assert validate_market_citations(
        citations, market_sources=market_citation_catalog({"market_data": brief})
    )["status"] == "bound"


def test_rising_fifth_midpoint_can_hide_a_bid_dip_and_spread_exposure():
    from openinvest.core.committee.scenarios import market_citation_catalog, validate_market_citations

    start = date(2021, 1, 1)
    rows = []
    for i in range(42):
        bid = 400 + i - (10 if i % 6 == 3 else 0)
        rows.append({"date": (start + timedelta(days=i)).isoformat(), "bid": bid, "ask": bid + 5})
    evidence = historical_bank_entry_evidence(rows, as_of="2021-03-01T08:05:00+08:00", fee_bps_per_side=0)
    paths = evidence["matched_paths"]
    median_inverse = (1 / 420.5 + 1 / 426.5) / 2
    # All five-session endpoints improve, but the bid three postings after
    # the decision is eight below the first bid and thirteen below the ask.
    assert paths["rising_midpoint_with_bid_dip"] == paths["midpoint"]["positive"] == 6
    assert paths["interim_bid_dips"] == paths["bid_reclaims_after_interim_dip"] == 6
    assert paths["reduce"]["positive"] == 0
    assert paths["retain_low"]["negative"] == paths["add_low"]["negative"] == 6
    assert paths["retain_low"]["median_pct"] == pytest.approx(-800 * median_inverse)
    assert paths["add_low"]["median_pct"] == pytest.approx(-1300 * median_inverse)

    fee = historical_bank_entry_evidence(rows, as_of="2021-03-01T08:05:00+08:00", fee_bps_per_side=100)
    assert fee["matched_paths"]["retain_low"]["median_pct"] == pytest.approx(-800 * .99 * median_inverse)
    assert fee["matched_paths"]["add_low"]["median_pct"] < paths["add_low"]["median_pct"]

    brief = format_bank_entry_evidence(evidence)
    observation = next(line for line in brief.splitlines() if "interim posted bids" in line)
    assert "In 6 paths the bid dipped and the fifth midpoint still rose" in observation
    formulas = next(line for line in brief.splitlines() if "Median interim difference for retaining exposure" in line)
    assert f"(lowest posted bid minus first subsequent bid): {paths['retain_low']['median_pct']:+.3f}% of each path's decision-time midpoint." in formulas
    assert f"(lowest posted bid minus first subsequent ask): {paths['add_low']['median_pct']:+.3f}% of each path's decision-time midpoint." in formulas
    assert (
        "Both interim comparisons use the same lowest bank bid per path. The later bank bid moves by the same amount per gram "
        "for both exposures. The ask-based comparison also includes the entry spread and any supplied entry charges."
    ) in brief.splitlines()
    assert (
        "These interim differences measure each exposure from its own entry-side reference. "
        "The terminal comparison measures performance relative to holding."
    ) in brief.splitlines()
    assert (
        "The historical minimum uses only the final bank bid of each completed session. Historical intraday lows are unknown."
    ) in brief.splitlines()
    citations = [{"citation_id": "interim", "source_id": "market", "source_quote": observation},
                 {"citation_id": "interim-formulas", "source_id": "market", "source_quote": formulas}]
    validated = validate_market_citations(citations, market_sources=market_citation_catalog({"market_data": brief}))
    assert validated["status"] == "bound"


def test_same_side_bid_reclaim_is_independent_of_midpoint_and_requires_an_earlier_dip():

    start = date(2021, 1, 1)
    rows = []
    for index in range(42):
        block, posting = divmod(index, 6)
        bid = 400 + index
        spread = 5
        if posting == 3 and block in (1, 2, 3, 4):
            bid -= 10
        if posting == 5:
            if block == 2:
                bid = 401 + 6 * block  # Returning exactly to the first bid counts.
            elif block in (1, 4, 5):
                bid = 400 + 6 * block  # Still below the first bid, despite the midpoint rising.
                spread = 9
        rows.append({"date": (start + timedelta(days=index)).isoformat(), "bid": bid, "ask": bid + spread})

    evidence = historical_bank_entry_evidence(rows, as_of="2021-03-01T08:05:00+08:00")
    paths = evidence["all_paths"]
    assert paths["midpoint"]["positive"] == 6
    assert paths["rising_midpoint_with_bid_dip"] == 5  # Includes the path with a dip only at the fifth bid.
    assert paths["interim_bid_dips"] == 4
    assert paths["bid_reclaims_after_interim_dip"] == 2

    # Show the pooled evidence explicitly even if the matched history is populated.
    report = format_bank_entry_evidence({**evidence, "matched_paths": None})
    assert "of 4 paths with a bank bid below the first bid in sessions two through four, 2" in report
    assert "A rise in the fifth midpoint alone does not establish" in report

    legacy = deepcopy(evidence)
    for key in ("matched_paths", "all_paths"):
        if legacy[key] is not None:
            del legacy[key]["interim_bid_dips"]
            del legacy[key]["bid_reclaims_after_interim_dip"]
    legacy_report = format_bank_entry_evidence({**legacy, "matched_paths": None})
    assert "In 5 paths the bid dipped and the fifth midpoint still rose" in legacy_report
    assert "same-side bank bid recovery" not in legacy_report


@pytest.mark.parametrize(("ask", "ask_relation"), [("381.95", "above"), ("379.15", "within")])
def test_current_bank_bid_is_compared_to_prior_bids_and_not_midpoints(ask, ask_relation):
    prices = [("369.90", "375.35"), ("371", "376.50"), ("371.90", "377.35"),
              ("372", "377.50"), ("373.65", "379.15"), ("376.20", ask)]
    rows = [{"date": f"2025-01-{day:02d}", "bid": bid, "ask": price}
            for day, (bid, price) in enumerate(prices, start=1)]
    evidence = historical_bank_entry_evidence(rows, as_of="2025-01-07T08:05:00+08:00")
    sides = evidence["previous_five_same_side_range"]
    assert sides["bank bid"] == {"current": 376.20, "low": 369.90, "high": 373.65, "relation": "above"}
    assert sides["midpoint"]["high"] == 376.40
    assert sides["midpoint"]["relation"] == "above"
    assert sides["bank ask"]["relation"] == ask_relation
    assert "bank bid 376.20000 is above its own prior range 369.90000 to 373.65000" in format_bank_entry_evidence(evidence)


@pytest.mark.parametrize("rows", [
    [{"date": "2023-05-13", "bid": 420, "ask": 425}],
    [{"date": "2023-05-12", "bid": 420, "ask": 410}],
    [{"date": "2023-05-12", "bid": False, "ask": 425}],
    [{"date": "2023-05-12", "bid": 400, "ask": 425}, {"date": "2023-05-12", "bid": 419, "ask": 425}],
])
def test_invalid_or_same_day_information_fails_closed(rows):
    with pytest.raises(ValueError):
        historical_bank_entry_evidence(rows, as_of="2023-05-13T08:05:00+08:00")


def _disjoint_example(half_spread, *, reverse=False):
    levels = [110, 100, 101, 102, 103, 104] * 6 + [110]
    if reverse:
        levels = [200-level for level in levels]
    return [{"date": (date(2025, 1, 1) + timedelta(days=n)).isoformat(),
             "bid": level-half_spread, "ask": level+half_spread} for n, level in enumerate(levels)]


@pytest.mark.parametrize(("spread", "reverse", "add_wins", "add_pct", "reduce_wins", "reduce_pct"), [
    (0.25, False, 5, 100*3.5/110, 0, -100*4/110),
    (3, False, 0, -100*2/110, 0, -100*4/110),
    (0.25, True, 0, -100*4.5/90, 5, 100*4/90),
])
def test_sparse_fixed_phase_can_use_five_disjoint_direction_matches(spread, reverse, add_wins, add_pct, reduce_wins, reduce_pct):
    rows = _disjoint_example(spread, reverse=reverse)
    actual = historical_bank_entry_evidence(rows, as_of="2025-02-07T08:05:00+08:00")
    assert actual["matched_paths"] is None and actual["matched_history"]["observations"] == 0
    supplement = actual["matched_nonoverlapping_paths"]
    assert set(supplement) == {"recent", "earliest"}
    for evidence in supplement.values():
        assert evidence["observations"] == 5
        assert evidence["add"] == {"positive": add_wins, "median_pct": pytest.approx(add_pct)}
        assert evidence["reduce"] == {"positive": reduce_wins, "median_pct": pytest.approx(reduce_pct)}
    rendered = format_bank_entry_evidence(actual)
    assert "Too few matched paths for a signal-specific comparison." not in rendered
    assert "Recent-first (5 matched non-overlapping paths)" in rendered
    assert "Earliest-first (5 matched non-overlapping paths)" in rendered
    assert "Recent-first matched paths (5), fixed one-posting delay" in rendered
    assert "Earliest-first matched paths (5), fixed one-posting delay" in rendered
    assert "origin midpoint" in rendered and "may share historical observations" in rendered
    assert "Too few matched paths for a signal-specific comparison." in format_bank_entry_evidence({
        key: value for key, value in actual.items() if key != "matched_nonoverlapping_paths"})


def test_disjoint_fallback_cannot_mature_using_the_future_or_a_preclose_receipt():
    rows = _disjoint_example(0.25)
    cutoff = "2025-02-06T20:05:00+08:00"
    receipt = datetime.fromisoformat("2025-02-06T20:03:00+08:00")
    rows[-1]["received_at"] = receipt.isoformat()
    with pytest.raises(ValueError):
        historical_bank_entry_evidence(rows, as_of=cutoff)
    evidence = historical_bank_entry_evidence(rows, as_of=cutoff, verified_close_received_at=receipt)
    assert evidence["matched_nonoverlapping_paths"]["recent"]["observations"] == 5
    future = {"date": "2025-02-07", "bid": 999, "ask": 1000}
    with pytest.raises(ValueError):
        historical_bank_entry_evidence([*rows, future], as_of=cutoff, verified_close_received_at=receipt)
    preclose = datetime.fromisoformat("2025-02-06T19:59:00+08:00")
    rows[-1]["received_at"] = preclose.isoformat()
    with pytest.raises(ValueError, match="same-day bank close receipt"):
        historical_bank_entry_evidence(rows, as_of=cutoff, verified_close_received_at=preclose)


def test_disjoint_fallback_cannot_count_shared_endpoints():
    from openinvest.calc.bank_entry_evidence import _disjoint_matches

    same_horizon = [(origin, -origin, origin) for origin in (13, 12, 7, 6, 1, 0)]
    for newest, expected in ((True, [13, 7, 1]), (False, [0, 6, 12])):
        assert [origin for origin, *_ in _disjoint_matches(same_horizon, newest_first=newest)] == expected
    touching = [(origin, 0, 0) for origin in (15, 10, 5, 0)]
    assert len(_disjoint_matches(touching, newest_first=True)) == 2
    assert len(_disjoint_matches(touching, newest_first=False)) == 2


def test_unspecified_fee_does_not_claim_total_executable_charges():
    evidence = historical_bank_entry_evidence([{"date":"2023-05-12","bid":420,"ask":425}], as_of="2023-05-13T00:05:00+00:00")
    assert "additional charges unknown" in format_bank_entry_evidence(evidence)


def test_cash_and_book_cost_without_a_native_mark_do_not_certify_pnl():
    from openinvest.services.position_facts import position_facts_context
    facts = {"quote": {"status": "unknown"}, "cost": {"status": "qualified", "value": 500}}
    assert "The current account mark and unrealized PnL are unknown." in position_facts_context(facts)
    assert "supports a conditional estimate" in position_facts_context(facts)


def test_prepared_bank_quote_cannot_be_submitted_after_feed_expiry(tmp_path):
    from datetime import datetime
    from openinvest.core.decision_evidence import load_context, prepare_context
    root = tmp_path / "memory"
    now = datetime.now().astimezone()
    expiry = now + timedelta(minutes=5)
    context = prepare_context(root, "BOT-CNY-GOLD", {
        "native_bank_tape_id": "native_bank_tape:" + "a"*64,
        "native_bank_tape_valid_until": expiry.isoformat(),
    })
    with pytest.raises(ValueError, match="bank quote evidence expired"):
        load_context(root, context["context_id"], "BOT-CNY-GOLD", now=expiry)


def test_postponing_an_increment_keeps_the_original_fifth_bid_and_both_entry_sides():
    # Six matured, nonoverlapping paths share the flat midpoint sign.
    # Changing the spread lets the later ask be better, worse, or identical.
    from openinvest.core.committee.scenarios import market_citation_catalog, validate_market_citations

    start = date(2025, 1, 1)
    rows = []
    first_spreads = [10, 12, 5, 10, 5, 5]
    second_spreads = [5, 12, 10, 10, 7, 5]
    for i in range(42):
        block, slot = divmod(i, 6)
        half = (first_spreads[block-1] if block and slot == 1 else
                second_spreads[block-1] if block and slot == 2 else 1)
        rows.append({"day": (start+timedelta(days=i)).isoformat(), "bid": 1000-half, "ask": 1000+half})
    evidence = historical_bank_entry_evidence(rows, as_of="2025-03-01T08:05:00+08:00", fee_bps_per_side=100)
    paths = evidence["matched_paths"]
    assert evidence["matched_history"]["observations"] == 6
    # Common endpoint is 999 * .99. Both entries pay ask * 1.01, exactly once.
    assert paths["delayed_add"]["median_pct"] == pytest.approx((999*.99-1008.5*1.01)/10)
    diff = paths["delay_minus_first"]
    assert (diff["positive"], diff["negative"]) == (1, 2)
    assert diff["median_pct"] == 0
    lines = format_bank_entry_evidence(evidence).splitlines()
    line = next(line for line in lines if "fixed one-posting delay" in line)
    assert "1 better, 2 worse, 3 tied" in line
    assert validate_market_citations([{"citation_id": "entry_delay", "source_id": "market", "source_quote": line}],
                                    market_sources=market_citation_catalog({"market_data": "\n".join(lines)}))["status"] == "bound"
    legacy = deepcopy(evidence)
    for group in ("all_paths", "matched_paths"):
        for key in ("delayed_add", "delay_minus_first"):
            legacy[group].pop(key)
    assert "fixed one-posting delay" not in format_bank_entry_evidence(legacy)
