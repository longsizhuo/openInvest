"""Descriptive two-sided price evidence for a single CNY/g bank product."""

from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
from itertools import pairwise
from statistics import median, quantiles

from openinvest.calc.cashflow import CashflowLeg, Posting, compare_to_hold
from openinvest.calc.decision_clock import posting_seconds_remaining

_BANK_ZONE = timezone(timedelta(hours=8))
_HORIZON = 5
_MIN_MATCHED = 5
_UNIT = Decimal(1)


def _decimal(value):
    if isinstance(value, bool):
        raise ValueError("boolean in quote or fee")
    try:
        result = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError("invalid quote or fee") from exc
    if not result.is_finite():
        raise ValueError("nonfinite quote or fee")
    return result


def _unit_charge(price, rate):
    return None if rate is None else price * rate


def _price_evidence(posting, fee_rate, previous_high=None):
    bid, ask = posting.bid, posting.ask
    # A quote-only hurdle remains observable when off-quote charges are unknown.
    breakeven = ask if fee_rate is None else ask * (1 + fee_rate) / (1 - fee_rate)
    round_trip = compare_to_hold(
        posting, posting, opening_quantity=_UNIT, tranche_quantity=_UNIT,
        trades=(CashflowLeg("sell", posting, _UNIT, _unit_charge(bid, fee_rate)),
                CashflowLeg("buy", posting, _UNIT, _unit_charge(ask, fee_rate))),
        terminal_fee_per_unit=None,
    )
    return {
        "current_bank_bid": float(bid),
        "current_bank_ask": float(ask),
        "spread_pct_of_mid": float(100 * (ask - bid) / posting.midpoint),
        "same_posting_round_trip": round_trip.explanation(),
        "ask_premium_over_bid_pct": float(100 * (ask / bid - 1)),
        "breakeven_sale_bid_at_current_ask": float(breakeven),
        "required_bid_change_pct": float(100 * (breakeven / bid - 1)),
        "highest_bid_shortfall": float(breakeven - previous_high) if previous_high is not None else None,
    }


def _same_side_range(earlier, bid, ask):
    if len(earlier) < _HORIZON:
        return None
    previous = [(old_bid, old_ask, (old_bid + old_ask) / 2) for old_bid, old_ask in earlier[-_HORIZON:]]
    current_postings = (("bank bid", bid), ("bank ask", ask), ("midpoint", (bid + ask) / 2))
    sides = {}
    for (name, current), series in zip(current_postings, zip(*previous), strict=True):
        low, high = min(series), max(series)
        relation = "above" if current > high else "below" if current < low else "within"
        sides[name] = {"current": float(current), "low": float(low), "high": float(high), "relation": relation}
    return sides


def _format_same_side_range(sides):
    if not sides:
        return []
    comparisons = [f"{name} {row['current']:.5f} is {row['relation']} its own prior range "
                   f"{row['low']:.5f} to {row['high']:.5f}" for name, row in sides.items()]
    return ["Preceding five recorded completed postings, matched by side (CNY/g): " + "; ".join(comparisons) + "."]


def _return_summary(values):
    return {"positive": sum(v > 0 for v in values), "negative": sum(v < 0 for v in values),
            "median_pct": float(median(values))}


def _summarize_paths(paths):
    if len(paths) < _MIN_MATCHED:
        return None
    summary = {name: _return_summary([path[name] for path in paths])
               for name in ("bid_change", "midpoint", "before_next_quote", "after_next_quote",
                            "add", "reduce", "retain_low", "add_low", "delayed_add", "delay_minus_first")}
    summary["rising_midpoint_with_bid_dip"] = sum(
        path["midpoint"] > 0 and path["retain_low"] < 0 for path in paths
    )
    summary["interim_bid_dips"] = sum(path["interim_bid_dip"] for path in paths)
    summary["bid_reclaims_after_interim_dip"] = sum(path["bid_reclaimed_after_interim_dip"] for path in paths)
    summary["reversal_after_next_quote"] = sum(
        path["before_next_quote"] * path["after_next_quote"] < 0 for path in paths
    )
    summary["break_even_ask_premium_quartiles_pct"] = [
        float(value) for value in quantiles(
            [path["break_even_ask_premium"] for path in paths], n=4, method="inclusive"
        )
    ]
    return summary


def bank_pullback_recovery(prior, current):
    """Describe a two-sided rebound after an observed drop using already qualified postings."""
    if len(prior) != 2:
        return None
    try:
        sides = [(_decimal(quote['bid']), _decimal(quote['ask'])) for quote in (*prior, current)]
    except (KeyError, TypeError, ValueError):
        return None
    if not all(0 < bid <= ask for bid, ask in sides):
        return None
    first, pullback, latest = sides
    before_mid, pullback_mid = sum(first) / 2, sum(pullback) / 2
    if before_mid <= pullback_mid or not all(new > old for new, old in zip(latest, pullback)):
        return None
    return {
        "before_midpoint": float(before_mid),
        "pullback_midpoint": float(pullback_mid),
        "bid_vs_before_pullback": float(latest[0] - first[0]),
        "ask_vs_before_pullback": float(latest[1] - first[1]),
    }


def _format_pullback_recovery(recovery):
    if recovery is None:
        return []
    return [
        "After the latest two-sided rebound, changes from the posting before the pullback (CNY/g): "
        f"bank bid {recovery['bid_vs_before_pullback']:+.5f}; bank ask {recovery['ask_vs_before_pullback']:+.5f}.",
    ]


def _intraday_prefix(postings):
    try:
        observed = [(datetime.fromisoformat(row["observed_at"]), _decimal(row["bid"]), _decimal(row["ask"]))
                    for row in postings]
    except (KeyError, TypeError, ValueError):
        return []
    times = [stamp for stamp, _, _ in observed]
    if any(stamp.utcoffset() is None for stamp in times) or times != sorted(set(times)):
        return []
    if len({stamp.astimezone(_BANK_ZONE).date() for stamp in times}) != 1:
        return []
    if any(not 0 < bid <= ask for _, bid, ask in observed):
        return []
    return observed


def _format_intraday_changes(postings):
    if len(postings) < 2:
        return []
    previous_at, previous_bid, previous_ask = postings[-2]
    latest_at, latest_bid, latest_ask = postings[-1]
    previous_spread = previous_ask - previous_bid
    latest_spread = latest_ask - latest_bid
    ask_moves_on_bid_rises = [ask - prior_ask for (_, prior_bid, prior_ask), (_, bid, ask) in pairwise(postings)
                              if bid > prior_bid]
    higher = sum(move > 0 for move in ask_moves_on_bid_rises)
    flat = ask_moves_on_bid_rises.count(0)
    lower = len(ask_moves_on_bid_rises) - higher - flat
    return [
        f"Previous intraday posting at {previous_at.isoformat()} (CNY/g): bank bid {previous_bid:.5f}; "
        f"bank ask {previous_ask:.5f}; observed spread {previous_spread:.5f}.",
        f"Latest intraday posting at {latest_at.isoformat()} (CNY/g): bank bid {latest_bid:.5f}; "
        f"bank ask {latest_ask:.5f}; observed spread {latest_spread:.5f}.",
        f"Latest minus previous intraday posting (CNY/g): bank bid {latest_bid - previous_bid:+.5f}; "
        f"bank ask {latest_ask - previous_ask:+.5f}; spread {latest_spread - previous_spread:+.5f}.",
        f"Of {len(postings) - 1} successive observed quote changes in this session, "
        f"{len(ask_moves_on_bid_rises)} had a higher bid (ask also higher on {higher}, flat on {flat}, lower on {lower}).",
    ]


def _format_intraday_path(prior_completed, postings):
    if not postings:
        return []
    first_at, first_bid, first_ask = postings[0]

    def change(start_bid, start_ask, end_bid, end_ask):
        bid_change, ask_change = end_bid - start_bid, end_ask - start_ask
        return (f"bank bid {bid_change:+.5f}; bank ask {ask_change:+.5f}; "
                f"midpoint {(bid_change + ask_change) / 2:+.5f}.")

    lines = []
    if prior_completed and (prior_completed[-1].get("date") or prior_completed[-1].get("day")):
        row = prior_completed[-1]
        day = date.fromisoformat(row.get("date") or row["day"])
        close_bid, close_ask = _decimal(row["bid"]), _decimal(row["ask"])
        if day < first_at.astimezone(_BANK_ZONE).date() and 0 < close_bid <= close_ask:
            lines.append(f"Last completed posting {day} to first posting in the intraday prefix "
                         f"at {first_at.isoformat()} (CNY/g): "
                         + change(close_bid, close_ask, first_bid, first_ask))
    if len(postings) == 1:
        lines.append("One verified posting is visible in this session. Intraday change requires a second posting.")
        return lines
    latest_at, latest_bid, latest_ask = postings[-1]
    low_bid_at, low_bid, _ = min(postings, key=lambda row: row[1])
    low_ask_at, _, low_ask = min(postings, key=lambda row: row[2])
    high_bid_at, high_bid, _ = max(postings, key=lambda row: row[1])
    high_ask_at, _, high_ask = max(postings, key=lambda row: row[2])
    lines.extend([
        f"First to latest in the verified intraday prefix ({len(postings)} postings, "
        f"{first_at.isoformat()} to {latest_at.isoformat()}, CNY/g): "
        + change(first_bid, first_ask, latest_bid, latest_ask),
        f"Latest vs each side's lowest observed posting in this prefix (CNY/g): "
        f"bank bid {latest_bid - low_bid:+.5f} vs {low_bid:.5f} at {low_bid_at.isoformat()}; "
        f"bank ask {latest_ask - low_ask:+.5f} vs {low_ask:.5f} at {low_ask_at.isoformat()}.",
        f"Latest vs each side's highest observed posting in this prefix (CNY/g): "
        f"bank bid {latest_bid - high_bid:+.5f} vs {high_bid:.5f} at {high_bid_at.isoformat()}; "
        f"bank ask {latest_ask - high_ask:+.5f} vs {high_ask:.5f} at {high_ask_at.isoformat()}.",
    ])
    shared_low_at = next((at for at, bid, ask in postings if bid == low_bid and ask == low_ask), None)
    if shared_low_at is None:
        lines.append("The two sides reached their lows on different postings. Use the spread from a single posting.")
    else:
        low_spread = low_ask - low_bid
        latest_spread = latest_ask - latest_bid
        lines.append(f"Spread from the shared intraday low at {shared_low_at.isoformat()} to the latest posting (CNY/g): "
                     f"{low_spread:.5f} to {latest_spread:.5f}; change {latest_spread - low_spread:+.5f}.")
    return lines


def _format_intraday_recovery(prior_completed, postings):
    """Describe the first recovery and subsequent persistence on both quote sides."""
    if len(prior_completed) != 2 or not postings:
        return []
    times = [stamp for stamp, _, _ in postings]
    recovered = [bank_pullback_recovery(prior_completed, {"bid": bid, "ask": ask}) is not None
                 for _, bid, ask in postings]
    if True not in recovered:
        return []
    first = recovered.index(True)
    old_bid, old_ask = (_decimal(prior_completed[-1][side]) for side in ("bid", "ask"))
    lines = [
        f"First observed intraday two-sided recovery: {times[first].isoformat()}. It exceeded the prior pullback "
        f"posting on the same sides, bank bid {old_bid:.5f}, bank ask {old_ask:.5f} CNY/g."
    ]
    if first + 1 == len(postings):
        lines.append("No later intraday posting is available in this prefix.")
    else:
        next_state = "retained both sides" if recovered[first + 1] else "lost one or both sides"
        lines.append(
            f"The next available intraday posting at {times[first + 1].isoformat()} {next_state} "
            "relative to the prior completed pullback."
        )
        _, first_bid, first_ask = postings[first]
        _, following_bid, following_ask = postings[first + 1]
        bid_change, ask_change = following_bid - first_bid, following_ask - first_ask
        lines.append(
            "Next posting versus first observed intraday recovery (CNY/g): "
            f"bank bid {bid_change:+.5f}; bank ask {ask_change:+.5f}."
        )
        if first + 2 < len(postings):
            state = "above both levels" if recovered[-1] else "at or below at least one level"
            lines.append(
                f"The latest available intraday posting is {state} of the prior completed pullback "
                f"(bank bid {old_bid:.5f}, bank ask {old_ask:.5f} CNY/g)."
            )
            _, latest_bid, latest_ask = postings[-1]
            lines.append(
                f"Latest posting versus first observed intraday recovery at {times[first].isoformat()} (CNY/g): "
                f"bank bid {latest_bid - first_bid:+.5f}; bank ask {latest_ask - first_ask:+.5f}."
            )
    return lines


def _midpoint_move_in_spreads(previous, posting):
    spread = posting.ask - posting.bid
    return abs(posting.midpoint - previous.midpoint) / spread if spread > 0 else None


def _disjoint_matches(candidates, *, newest_first):
    """Choose a maximum-size set of closed, equal-length windows in either time order."""
    ordered = candidates if newest_first else reversed(candidates)
    selected = []
    for candidate in ordered:
        if not selected or abs(candidate[0] - selected[-1][0]) > _HORIZON:
            selected.append(candidate)
    return selected


def _summarize_disjoint_matches(selected):
    _, adds, reductions, delayed, delay_differences, bid_changes = zip(*selected, strict=True)
    return {
        "observations": len(selected),
        "bid_change": _return_summary(bid_changes),
        "add": {"positive": sum(value > 0 for value in adds), "median_pct": float(median(adds))},
        "reduce": {"positive": sum(value > 0 for value in reductions), "median_pct": float(median(reductions))},
        "delayed_add": _return_summary(delayed),
        "delay_minus_first": _return_summary(delay_differences),
    }


def historical_bank_entry_evidence(rows, *, as_of, fee_bps_per_side=None, verified_close_received_at=None):
    """Use only earlier, already observed rows of one independently bound product.

    A caller must establish that the rows belong to the same bank, session type
    and currency/product. The local cutoff day is excluded by default. Its
    final row can be included only with an independently verified matching
    post-close receipt. Fees are a symmetric charge in basis points per side.
    """
    cutoff = datetime.fromisoformat(as_of) if isinstance(as_of, str) else as_of
    if not isinstance(cutoff, datetime) or cutoff.utcoffset() is None:
        raise ValueError("bank entry evidence requires an aware cutoff")
    cutoff_day = cutoff.astimezone(_BANK_ZONE).date()
    close = datetime.combine(cutoff_day, time(20), _BANK_ZONE)
    tape = []
    for row in rows:
        session = date.fromisoformat(row.get("day") or row["date"])
        if session == cutoff_day and verified_close_received_at is not None:
            receipt = row.get("received_at")
            received = datetime.fromisoformat(receipt) if isinstance(receipt, str) else None
            if (not isinstance(verified_close_received_at, datetime) or received is None or received.utcoffset() is None
                    or received != verified_close_received_at or not close <= received <= cutoff):
                raise ValueError("same-day bank close receipt is unverified")
        elif session >= cutoff_day:
            raise ValueError("bank quote dates must be earlier than the cutoff and strictly increasing")
        if tape and session <= tape[-1].at:
            raise ValueError("bank quote dates must be earlier than the cutoff and strictly increasing")
        bid, ask = _decimal(row["bid"]), _decimal(row["ask"])
        tape.append(Posting("BOT-CNY-GOLD", "completed_after_hours", session, bid, ask))
    if not tape:
        raise ValueError("no bank quotes")
    fee = _decimal(fee_bps_per_side) / 10000 if fee_bps_per_side is not None else None
    if fee is not None and not 0 <= fee < 1:
        raise ValueError("invalid fee")
    bid, ask = tape[-1].bid, tape[-1].ask
    recent = tape[-21:-1]
    previous_high = max((r.bid for r in recent), default=None)
    prices = _price_evidence(tape[-1], fee, previous_high)
    latest_postings = [{"bid": row.bid, "ask": row.ask} for row in tape[-3:]]

    def direction(idx):
        midpoint = tape[idx].midpoint
        return tuple((midpoint > tape[idx-d].midpoint) - (midpoint < tape[idx-d].midpoint) for d in (1, _HORIZON))

    def one_unit(origin, terminal, side, entry):
        price = entry.ask if side == "buy" else entry.bid
        return compare_to_hold(
            origin, terminal, opening_quantity=_UNIT, tranche_quantity=_UNIT,
            trades=(CashflowLeg(side, entry, _UNIT, _unit_charge(price, fee)),),
            terminal_fee_per_unit=_unit_charge(terminal.bid, fee),
        )

    history, matches, matched_entry_returns = [], [], []
    phase_add_returns = [[] for _ in range(_HORIZON + 1)]
    matched_candidates = []
    matched_moves = []
    has_prior_posting = bool(recent)
    last = len(tape) - 1
    if last >= _HORIZON:
        current = direction(last)
        # Gap-aware replay suppresses the current direction when a known
        # missing session intersects its lookback.
        has_prior_posting = has_prior_posting and current is not None
        # Phase zero supplies the main report. Other starting offsets measure
        # sampling sensitivity. Within each offset the outcomes do not overlap.
        last_origin = last - _HORIZON
        for origin in range(last_origin, _HORIZON - 1, -1):
            start, first, second = tape[origin:origin + 3]
            terminal = tape[origin + _HORIZON]
            bid_change = 100 * (terminal.bid - start.bid) / start.bid
            reference = start.midpoint
            added = one_unit(start, terminal, "buy", first)
            trimmed = one_unit(start, terminal, "sell", first)
            add_return = added.origin_midpoint_pct
            reduce_return = trimmed.origin_midpoint_pct
            delayed_add = one_unit(start, terminal, "buy", second).origin_midpoint_pct
            delay_minus_first = delayed_add - add_return
            phase = (last_origin - origin) % (_HORIZON + 1)
            matching = current is not None and direction(origin) == current
            if matching:
                phase_add_returns[phase].append(add_return)
                matched_candidates.append((origin, add_return, reduce_return, delayed_add, delay_minus_first, bid_change))
            if phase != 0:
                continue
            lowest = min(tape[origin + 1:origin + _HORIZON + 1], key=lambda posting: posting.bid)
            interim_bid_dip = any(row.bid < first.bid for row in tape[origin + 2:origin + _HORIZON])
            paid = -added.legs[0].cash_after_known_fees
            proceeds = added.legs[-1].cash_after_known_fees
            # Maximum entry ask yielding zero at this endpoint, on the historical entry-bid basis.
            buy_multiplier = paid / first.ask
            path = {"bid_change": bid_change, "midpoint": 100 * (terminal.midpoint - reference) / reference,
                    "before_next_quote": 100 * (first.midpoint - reference) / reference,
                    "after_next_quote": 100 * (terminal.midpoint - first.midpoint) / reference,
                    "break_even_ask_premium": 100 * (proceeds / (first.bid * buy_multiplier) - 1),
                    "add": add_return, "delayed_add": delayed_add, "delay_minus_first": delay_minus_first,
                    "reduce": reduce_return,
                    "retain_low": -one_unit(start, lowest, "sell", first).origin_midpoint_pct,
                    "add_low": one_unit(start, lowest, "buy", first).origin_midpoint_pct,
                    "interim_bid_dip": interim_bid_dip,
                    "bid_reclaimed_after_interim_dip": interim_bid_dip and terminal.bid >= first.bid}
            history.append(path)
            if matching:
                matches.append(path)
                matched_entry_returns.append(100 * added.difference_after_known_fees / paid)
                move = _midpoint_move_in_spreads(tape[origin - 1], tape[origin])
                if move is not None:
                    matched_moves.append(move)
    latest_move = _midpoint_move_in_spreads(recent[-1], tape[-1]) if has_prior_posting else None
    largest_matched_move = max(matched_moves, default=None)
    matched = {"observations": len(matches), "median_pct": None, "positive": None}
    if len(matches) >= _MIN_MATCHED:
        matched.update(median_pct=float(median(matched_entry_returns)), positive=sum(v > 0 for v in matched_entry_returns))
    matching_offsets = [
        {"observations": len(returns), "median_pct": float(median(returns)) if len(returns) >= _MIN_MATCHED else None}
        for returns in phase_add_returns
    ]
    result = {
        **prices,
        "posting_as_of": tape[-1].at.isoformat(),
        "previous_five_same_side_range": _same_side_range([(row.bid, row.ask) for row in tape[-6:-1]], bid, ask),
        "latest_pullback_recovery": bank_pullback_recovery(latest_postings[:-1], latest_postings[-1]),
        "previous_twenty_highest_bank_bid": float(previous_high) if previous_high is not None else None,
        "charge_supplied": fee_bps_per_side is not None,
        "historical_observations": len(history),
        "matched_history": matched,
        "matched_add_by_offset": matching_offsets,
        "one_posting_move_in_spreads": {
            "latest_completed": float(latest_move) if latest_move is not None else None,
            "matched_origin_max": float(largest_matched_move) if largest_matched_move is not None else None,
            "matched_origin_positive_spread_count": len(matched_moves),
        },
        "matched_paths": _summarize_paths(matches),
        "all_paths": _summarize_paths(history),
    }
    medians = [row["median_pct"] for row in matching_offsets if row["median_pct"] is not None]
    offset_signs_disagree = bool(medians and min(medians) < 0 < max(medians))
    if (len(matches) < _MIN_MATCHED or offset_signs_disagree) and len(matched_candidates) >= _MIN_MATCHED:
        recent_matches = _disjoint_matches(matched_candidates, newest_first=True)
        if len(recent_matches) >= _MIN_MATCHED:
            result["matched_nonoverlapping_paths"] = {
                "recent": _summarize_disjoint_matches(recent_matches),
                "earliest": _summarize_disjoint_matches(_disjoint_matches(matched_candidates, newest_first=False)),
            }
    return result


def _format_prices(evidence, heading, *, quote_label="Latest available"):
    round_trip = evidence.get("same_posting_round_trip")
    lines = [
        heading,
        f"{quote_label} bank bid {evidence['current_bank_bid']:.5f}; bank ask {evidence['current_bank_ask']:.5f}; "
        f"posted spread {evidence['spread_pct_of_mid']:.3f}% of the midpoint.",
        f"On the entry-bid basis, the quoted ask premium is {evidence['ask_premium_over_bid_pct']:+.3f}%.",
        f"If a tranche entered at that ask, its break-even future bank bid would be "
        f"{evidence['breakeven_sale_bid_at_current_ask']:.5f} "
        f"({evidence['required_bid_change_pct']:+.3f}% from the observed bid).",
    ]
    if round_trip:
        sale, repurchase = round_trip["legs"]
        net = round_trip["net_difference"]
        if net is None:
            lines.append("The break-even bid above excludes unknown off-quote charges.")
        lines.append(
            f"Hypothetical round trip of {round_trip['tranche_quantity']} g at this single posting. "
            f"Sell at {sale['quote_side']} {sale['unit_price']}, "
            f"buy back at {repurchase['quote_side']} {repurchase['unit_price']}. "
            f"Quoted difference {round_trip['quoted_difference']} CNY, "
            f"including the spread once; net after off-quote fees {net if net is not None else 'unknown'}. "
            "For a later buyback, use its own ask when observed."
        )
    if evidence.get("posting_as_of"):
        bid = evidence['current_bank_bid']
        ask = evidence['current_bank_ask']
        lines.append(f"For the {evidence['posting_as_of']} posting, the ask premium uses its own sides: "
                     f"({ask:.5f} - {bid:.5f}) / {bid:.5f} = {evidence['ask_premium_over_bid_pct']:+.3f}%.")
    return lines


def format_bank_posting_clock(quote, *, as_of, valid_until):
    """Show the as-of quote status with every clock in the same bank timezone."""
    try:
        clocks = [
            datetime.fromisoformat(value) if isinstance(value, str) else value
            for value in (quote["observed_at"], quote["received_at"], as_of, valid_until)
        ]
        remaining = posting_seconds_remaining(clocks[0], clocks[1], as_of=clocks[2], quote_expires_at=clocks[3])
        observed, received, cutoff, deadline = (stamp.astimezone(_BANK_ZONE) for stamp in clocks)
        if received >= deadline:
            return ""
    except (AttributeError, KeyError, OverflowError, TypeError, ValueError):
        return ""
    status = ("Expired at analysis cutoff." if remaining <= 0 else
              f"Valid for price evidence at analysis cutoff ({remaining:g} seconds remain).")
    return (
        "BANK POSTING CLOCK (all times in Taipei UTC+08:00): "
        f"observed {observed.isoformat()}, received {received.isoformat()}, "
        f"analysis cutoff {cutoff.isoformat()}, expiry {deadline.isoformat()} (exclusive). {status}"
    )


def format_current_bank_entry_evidence(quote, *, prior_completed=(), intraday_postings=(), as_of=None, valid_until=None):
    """Render a previously verified public quotation alongside completed sessions."""
    bid, ask = _decimal(quote["bid"]), _decimal(quote["ask"])
    observed = quote["observed_at"]
    stamp = datetime.fromisoformat(observed) if isinstance(observed, str) else observed
    posting = Posting("BOT-CNY-GOLD", "intraday_posting", stamp, bid, ask)
    prices = _price_evidence(posting, None)
    prices['posting_as_of'] = quote['observed_at']
    lines = _format_prices(prices, f"CURRENT BANK POSTING (CNY per gram, observed at {quote['observed_at']}).")
    clock = format_bank_posting_clock(quote, as_of=as_of, valid_until=valid_until)
    if clock:
        lines.append(clock)
    earlier = [(_decimal(row["bid"]), _decimal(row["ask"])) for row in prior_completed[-_HORIZON:]]
    lines.extend(_format_same_side_range(_same_side_range(earlier, bid, ask)))
    lines.extend(_format_pullback_recovery(bank_pullback_recovery(prior_completed[-2:], quote)))
    if isinstance(intraday_postings, (list, tuple)) and intraday_postings and intraday_postings[-1] == quote:
        postings = _intraday_prefix(intraday_postings)
        lines.extend(_format_intraday_changes(postings))
        lines.extend(_format_intraday_path(prior_completed, postings))
        lines.extend(_format_intraday_recovery(prior_completed[-2:], postings))
    lines.extend([
        "Use this posting for incremental entry and exit comparisons. The next bid and ask are unknown.",
        "The calculation includes the observed spread. Any additional charges are unknown. This is a public market posting.",
    ])
    return "\n".join(lines)


def _entry_delay_line(summary, count, heading):
    delayed, difference = summary.get("delayed_add"), summary.get("delay_minus_first")
    if not delayed or not difference:
        return []
    ties = count - difference["positive"] - difference["negative"]
    return [f"{heading} ({count}), fixed one-posting delay: entering at the second ask vs the first ask was "
            f"{difference['positive']} better, {difference['negative']} worse, {ties} tied "
            f"(median paired difference {difference['median_pct']:+.3f}% of origin midpoint). "
            f"The delayed entry beat keeping exposure {delayed['positive']} times (median {delayed['median_pct']:+.3f}%). "
            "Both entries use the original fifth bank bid. Waiting for a condition may leave the increment unbought."]


def _bid_direction_line(summary, count, heading):
    change = (summary or {}).get("bid_change")
    if change is None:
        return []
    up, down = change["positive"], change["negative"]
    return [f"{heading} ({count}): from origin closing bank bid to the fifth later closing bank bid, "
            f"{up} rose, {down} fell, {count - up - down} were unchanged "
            f"(median {change['median_pct']:+.3f}% of the origin bid)."]


def format_bank_entry_evidence(evidence, *, alongside_current=False):
    """Keep the executable-price distinction explicit in the market section."""
    e = evidence
    label = "Previous completed-session" if alongside_current else "Latest available"
    lines = _format_prices(e, "BANK TWO-SIDED ENTRY CHECK (CNY per gram, descriptive).", quote_label=label)
    if not alongside_current:
        lines.extend(_format_same_side_range(e.get("previous_five_same_side_range")))
        lines.extend(_format_pullback_recovery(e.get("latest_pullback_recovery")))
        lines.append(
            "The completed posting is a market reference. Begin any prospective entry comparison at the next eligible bank bid or ask."
        )
    lines.append("The next ask is unknown. This comparison is a hurdle for a hypothetical increment; the price of an old holding does not set it.")
    if not e["charge_supplied"]:
        lines.append("Only the observed spread is included; additional charges unknown.")
    matched = e["matched_history"]["observations"]
    total = e["historical_observations"]
    lines.append(f"Of {total} already completed non-overlapping paths, {matched} share the one- and five-session move directions "
                 "of the completed posting used above.")
    lines.append(
        "These matches condition only on completed-session directions. For a current intraday repair, use them as "
        "background and assess its observed bid and ask changes independently."
    )
    lines.append(
        "Historical execution clock: each recorded posting in these paths is the last verified posting of a "
        "completed session. The first and second entry quotes come from the first and second later completed "
        "sessions. The fifth completed session supplies the terminal bank bid. "
        "An executable quote for the current decision comes from separately supplied evidence and can be within "
        "the current session. For same-session decisions, these historical payoff comparisons provide background."
    )
    offsets = e.get("matched_add_by_offset")
    if offsets:
        medians = [row["median_pct"] for row in offsets if row["median_pct"] is not None]
        if medians:
            lines.append(
                f"Shifting the sampling start: {len(medians)} of {len(offsets)} offsets have at least {_MIN_MATCHED} "
                f"matched paths. Median ADD-minus-HOLD differences span {min(medians):+.3f}% to {max(medians):+.3f}% "
                f"of the decision-time midpoint; {sum(value > 0 for value in medians)} are positive. "
                "Offsets share historical observations. Their range describes sensitivity to the sampling start."
            )
    move = e.get("one_posting_move_in_spreads")
    if move is not None:
        latest = move["latest_completed"]
        maximum = move["matched_origin_max"]
        comparable = move["matched_origin_positive_spread_count"]
        if latest is not None:
            lines.append(
                f"Latest completed absolute midpoint move from the preceding posting: "
                f"{latest:.3f} times the latest posting's observed bid-ask spread."
            )
        elif e["current_bank_bid"] == e["current_bank_ask"]:
            lines.append("The latest completed posting has zero observed spread, so its move in spreads is unavailable.")
        else:
            lines.append("A continuous comparison with the preceding completed posting is unavailable.")
        if maximum is not None:
            lines.append(
                f"Largest absolute one-posting midpoint move in the selected sign-matched path origins: "
                f"{maximum:.3f} times its own observed spread, using {comparable} of {matched} origins with a positive spread."
            )
        elif matched:
            lines.append("The selected sign-matched path origins have zero observed spread.")
        if comparable < _MIN_MATCHED:
            lines.append("Too few selected sign-matched origins with a positive spread to characterize typical move size.")
    paths = e.get("matched_paths")
    lines.extend(_bid_direction_line(e.get("all_paths"), total, "All earlier market paths"))
    lines.extend(_bid_direction_line(paths, matched, "Sign-matched earlier market paths"))
    disjoint = e.get("matched_nonoverlapping_paths")
    if disjoint:
        reason = ("The fixed sampling start has too few matches." if matched < _MIN_MATCHED
                  else "Sampling offsets disagree on the sign of the median ADD-minus-HOLD difference.")
        lines.append(reason + " Match one- and five-session directions first, then select disjoint windows "
                     "from each origin through its fifth session.")
        for name, label in (("recent", "Recent-first"), ("earliest", "Earliest-first")):
            summary = disjoint[name]
            add, reduce = summary["add"], summary["reduce"]
            count = summary["observations"]
            lines.extend(_bid_direction_line(summary, count, label + " sign-matched market paths"))
            lines.append(f"{label} ({count} matched non-overlapping paths): ADD beat HOLD {add['positive']} times "
                         f"(median {add['median_pct']:+.3f}%); TRIM beat HOLD {reduce['positive']} times "
                         f"(median {reduce['median_pct']:+.3f}%). Differences use each origin midpoint and the bank's quoted "
                         "entry and exit sides.")
            lines.extend(_entry_delay_line(summary, count, label + " matched paths"))
        lines.append("The two orders may share historical observations. Compare them as a sensitivity check within one "
                     "history. HOLD is the zero-difference benchmark.")
    heading, count = "Matching earlier paths", matched
    if paths is None:
        if not disjoint:
            lines.append("Too few matched paths for a signal-specific comparison.")
        paths = e.get("all_paths")
        heading, count = "All earlier paths irrespective of signal", total
    if paths:
        mid, add, reduce = (paths[name] for name in ("midpoint", "add", "reduce"))
        lines.append(f"{heading} ({count}): fifth midpoint rose {mid['positive']} times and fell {mid['negative']} times. "
                     f"Adding beat keeping exposure {add['positive']} times (median {add['median_pct']:+.3f}%), and reducing beat keeping exposure "
                     f"{reduce['positive']} times (median {reduce['median_pct']:+.3f}%).")
        lines.append("Add uses the next recorded ask and fifth recorded bid; reduce uses the next recorded bid versus the fifth recorded bid, "
                     "without buying back. Signed deltas are per unit relative to the starting midpoint of each path.")
        lines.extend(_entry_delay_line(paths, count, heading))
        if "break_even_ask_premium_quartiles_pct" in paths:
            lower, middle, upper = paths["break_even_ask_premium_quartiles_pct"]
            lines.append(
                f"{heading} ({count}), historical break-even ask premium over each path's next bid: "
                f"lower quartile {lower:+.3f}%, median {middle:+.3f}%, upper quartile {upper:+.3f}%."
            )
            lines.append(
                "Compare this range with the quoted ask premium on the same bid basis. It describes historical outcomes. "
                "A future absolute ask or its attainable sale bid must be justified separately."
            )
        if "before_next_quote" in paths and "after_next_quote" in paths:
            before = paths["before_next_quote"]
            after = paths["after_next_quote"]
            lines.append(
                f"{heading} ({count}), midpoint to the next posting: {before['positive']} rose, "
                f"{before['negative']} fell (median {before['median_pct']:+.3f}%). "
                f"From that posting to the fifth: {after['positive']} rose, {after['negative']} fell "
                f"(median {after['median_pct']:+.3f}%). "
                f"The two segments moved in opposite directions in {paths['reversal_after_next_quote']} paths."
            )
            lines.append(
                "Both segments use the same starting midpoint for scale. The first segment is unavailable to a trade entered at the next posting."
            )
        if "retain_low" in paths:
            retained, added = paths["retain_low"], paths["add_low"]
            dip_and_rise = paths["rising_midpoint_with_bid_dip"]
            lines.append(
                f"{heading} ({count}), interim posted bids: {retained['negative']} paths dipped below the first recorded bid. "
                f"In {dip_and_rise} paths the bid dipped and the fifth midpoint still rose."
            )
            lines.append(
                f"Median interim difference for retaining exposure (lowest posted bid minus first subsequent bid): "
                f"{retained['median_pct']:+.3f}% of each path's decision-time midpoint. "
                f"Median interim difference for adding exposure (lowest posted bid minus first subsequent ask): "
                f"{added['median_pct']:+.3f}% of each path's decision-time midpoint. "
                "The decision-time midpoint precedes the first subsequent posting. The lowest bid is the lowest recorded posting among five sessions."
            )
            lines.append(
                "Both interim comparisons use the same lowest bank bid per path. The later bank bid moves by the same amount per gram "
                "for both exposures. The ask-based comparison also includes the entry spread and any supplied entry charges."
            )
            lines.append(
                "These interim differences measure each exposure from its own entry-side reference. "
                "The terminal comparison measures performance relative to holding."
            )
            lines.append(
                "The historical minimum uses only the final bank bid of each completed session. "
                "Historical intraday lows are unknown."
            )
            if "interim_bid_dips" in paths and "bid_reclaims_after_interim_dip" in paths:
                lines.append(
                    f"{heading} ({count}), same-side bank bid recovery: of {paths['interim_bid_dips']} paths with "
                    f"a bank bid below the first bid in sessions two through four, {paths['bid_reclaims_after_interim_dip']} "
                    "finished with the fifth bank bid at or above the first bank bid."
                )
            lines.append("A rise in the fifth midpoint alone does not establish that the bank bid reclaimed its first level.")
    lines.append("These are past observations. Forecast the current horizon using the evidence available now and compare adding, retaining, and reducing exposure separately.")
    return "\n".join(lines)
