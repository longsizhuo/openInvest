"""Replay public-news sentiment on matched historical asset/session paths."""
from __future__ import annotations

import argparse
from bisect import bisect_left
from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from functools import lru_cache
import hashlib
from itertools import groupby
import json
from math import isfinite
from pathlib import Path
import sqlite3
from statistics import fmean, median
from zoneinfo import ZoneInfo

import pandas as pd

from openinvest.calc.cashflow import Posting
from openinvest.calc.news_reaction import ReleaseComparison, compare_sentiment_reaction
from openinvest.calc.regime_probability import compute_regime_return_frame
from openinvest.calc.regret_utility import HorizonSession, HorizonUnavailable
from openinvest.calc.sentiment import _stance_score
from openinvest.calc.signal_statistics import event_rank_ic_hac, trailing_excess
from openinvest.calc.user_alpha import HorizonInputs, score_trajectory
from openinvest.services.finbert_sentiment import NewsText, score_news


UTC = timezone.utc
HOLDOUT = datetime(2026, 10, 8, 13, tzinfo=UTC)
GATE_START = datetime(2026, 8, 20, tzinfo=UTC)
GATE_END = datetime(2026, 10, 7, 11, tzinfo=UTC)
VINTAGE_START = datetime(2026, 11, 7, tzinfo=UTC)
VINTAGE_END = datetime(2026, 11, 13, tzinfo=UTC)
PRICE_END = datetime(2026, 12, 4, tzinfo=UTC)
FEE = Decimal("0.001")
UNIT = Decimal(1)
PUBLIC_FEEDS = {"rss", "akshare", "wscn", "yfinance"}
PRICE_EVENTS = {"price_alert", "price_action"}
SEVERITIES = ("low", "mid", "high")
US = ZoneInfo("America/New_York")
# The D20 public universe plus broad-market benchmarks for Australia, China and the US.
SYMBOLS = ("GC=F", "GLD", "518880.SS", "BTC-USD", "CL=F", "NVDA", "QQQ", "TLT",
           "^GSPC", "^IXIC", "SPY", "NDQ.AX", "510300.SS", "SCHD")
ARMS = ("event_stance", "finbert", "finbert_reaction")
COHORTS = ("halfyear_frozen_before_cutoff", "october_gate_window", "legacy_receipt_holdout", "november_publisher_holdout")
ACTIONS = {-1: "TRIM", 0: "HOLD", 1: "ADD"}


@dataclass(frozen=True)
class Story:
    event_id: str
    feed: str
    url: str
    text: NewsText
    symbols: frozenset[str]
    stance: str
    severity: str
    guidance_cut_symbol: str | None


def readonly(path: Path):
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)


def archive_time(value: str) -> datetime:
    moment = datetime.fromisoformat(value)
    if moment.utcoffset() is None:
        raise ValueError(f"archive timestamp lacks an offset: {value}")
    return moment.astimezone(UTC)


def as_story(event, observed, *, require_publication: bool) -> Story | None:
    if event["event_type"] in PRICE_EVENTS or not (symbols := frozenset(SYMBOLS).intersection(event["affected_symbols"])):
        return None
    sources = []
    for source in event["sources"]:
        feed = source["src_name"]
        if feed.split(":", 1)[0] not in PUBLIC_FEEDS or not source.get("fetched_at") or not source.get("url"):
            continue
        title, snippet = source.get("title") or "", source.get("snippet") or ""
        if not (title.strip() or snippet.strip()):
            continue
        acquired = archive_time(source["fetched_at"])
        if require_publication:
            provenance = json.loads(source.get("provenance_json") or "{}")
            if (not source.get("published_at") or not
                    (provenance.get("collector_capture_id") or provenance.get("response_capture_id"))):
                continue
            published = archive_time(source["published_at"])
        else:
            # A public feed receipt bounds publication above. Legacy archives
            # lack exact publisher clocks, so this cohort measures receipt response.
            published = acquired
        if published <= acquired:
            sources.append((published, acquired, feed, source["url"], title, snippet))
    if not sources:
        return None
    published, acquired, feed, url, title, summary = min(sources)
    fields = event.get("release_comparison")
    cut_symbol = None
    if fields:
        comparison = ReleaseComparison.model_validate(fields)
        if comparison.quotes_in(title, summary) and event["event_type"] == "earnings" and comparison.guidance:
            if comparison.guidance.difference() < 0:
                cut_symbol = comparison.symbol
    severity = event["severity"]
    return Story(event["event_id"], feed, url, NewsText(title, summary, published, max(observed, acquired)),
                 symbols, event["stance"], SEVERITIES[severity - 1] if isinstance(severity, int) else severity, cut_symbol)


def legacy_story(event) -> Story | None:
    return as_story({**event, "affected_symbols": json.loads(event["affected_symbols_json"])},
                    archive_time(event["created_at"]), require_publication=False)


def legacy_database_stories(path, start, end):
    query = """SELECT e.event_id, e.event_type, e.stance, e.severity, e.affected_symbols_json, e.created_at,
                      s.src_name, s.url, s.title, s.snippet, s.fetched_at
               FROM events e JOIN sources s USING (event_id)
               WHERE e.created_at >= ? AND e.created_at <= ? ORDER BY e.id, s.id"""
    with closing(readonly(path)) as db:
        db.row_factory = sqlite3.Row
        rows = db.execute(query, (start.isoformat(), end.isoformat()))
        for _, group in groupby(rows, key=lambda row: row["event_id"]):
            sources = [dict(row) for row in group]
            if story := legacy_story({**sources[0], "sources": sources}):
                yield story


def versioned_stories(path):
    query = """SELECT observed_at, payload_json FROM event_versions
               WHERE observed_at >= ? AND observed_at < ? ORDER BY observed_at, id"""
    seen = set()
    with closing(readonly(path)) as db:
        rows = db.execute(query, (VINTAGE_START.isoformat(), VINTAGE_END.isoformat()))
        for stamp, payload in rows:
            event = json.loads(payload)
            if event["event_id"] in seen or event["vintage"]["legacy_history_unknown"]:
                continue
            if story := as_story(event, archive_time(stamp), require_publication=True):
                if VINTAGE_START <= story.text.available_at < VINTAGE_END:
                    seen.add(story.event_id)
                    yield story


def session_clocks(symbol, day):
    """Return the latest accepted news clock and a conservative completed-bar clock."""
    if symbol == "BTC-USD":
        end = datetime.combine(day + timedelta(days=1), time.min, UTC)
        return end, end
    if symbol.endswith(".SS"):
        end = datetime.combine(day, time(15), ZoneInfo("Asia/Shanghai"))
        return end, end
    if symbol.endswith(".AX"):
        zone = ZoneInfo("Australia/Sydney")
        return datetime.combine(day, time(16), zone), datetime.combine(day, time(16, 12), zone)
    if symbol in ("GC=F", "CL=F"):
        before = time(13, 29) if symbol == "GC=F" else time(14, 29)
        return datetime.combine(day, before, US), datetime.combine(day, time(17), US)
    end = datetime.combine(day, time(13) if day == date(2026, 11, 27) else time(16), US)
    return end, end


@dataclass(eq=False)
class Tape:
    symbol: str
    days: tuple[date, ...]
    news_cutoffs: tuple[datetime, ...]
    marks: tuple[Posting, ...]
    closes: tuple[float, ...]
    history: tuple[HorizonSession, ...]

    @lru_cache(maxsize=4096)
    def outcome(self, end):
        """The next session close is the entry; horizons are fixed at the reaction close."""
        if end + 1 >= len(self.marks):
            return None, "missing_entry"
        known = self.history[:end + 1]
        try:
            result = score_trajectory(
                self.marks[end + 1], self.marks[end + 2:], opening_quantity=UNIT, tranche_quantity=UNIT,
                buy_fee_rate=FEE, sell_fee_rate=FEE,
                horizon_inputs=HorizonInputs(self.marks[end].at, self.marks[end], known),
            )
        except HorizonUnavailable:
            return None, "unavailable_endogenous_horizon"
        if result.missing:
            return None, "unmatured_endogenous_horizon"
        horizons = (result.horizons.h_short, result.horizons.h_long)
        past = self.closes[:end + 1]
        if len(past) < 252 + max(horizons):
            return None, "insufficient_trailing_reference"
        entry = self.closes[end + 1]
        exits = [self.closes[end + 1 + h] for h in horizons]
        excess = [trailing_excess(past, entry, terminal, h) for h, terminal in zip(horizons, exits, strict=True)]
        costs = [float(FEE) * (1 + terminal / entry) for terminal in exits]
        span = [(self.days[end + 1 + horizon] - self.days[end]).days for horizon in horizons]
        return (horizons, excess, costs, span, result.scores), ""


def load_tapes(rows_by_symbol):
    tapes = {}
    for symbol in SYMBOLS:
        if symbol not in rows_by_symbol:
            continue
        frame = pd.DataFrame(rows_by_symbol[symbol]).set_index("date").sort_index()
        frame.index = pd.to_datetime(frame.index)
        frame = frame.loc["2020-05-01":"2026-12-03", ["close", "high", "low"]].rename(columns=str.title)
        if not frame.index.is_unique or not all(isfinite(v) and v > 0 for v in frame["Close"]):
            raise ValueError(f"invalid or duplicate closing prices in {symbol}")
        days = tuple(index.date() for index in frame.index)
        stamps = [session_clocks(symbol, day) for day in days]
        # Both price snapshots are dated public OHLC, with no intraday execution tape.
        # Each mark is only used after the applicable completed-session clock.
        regimes = compute_regime_return_frame(frame, symbol, windows=())["regime"]
        closes = tuple(frame["Close"])
        marks = tuple(Posting(symbol, "daily_ohlc_close", closed, Decimal(str(value)), Decimal(str(value)))
                      for (_, closed), value in zip(stamps, closes, strict=True))
        history = tuple(HorizonSession(mark.at, mark.midpoint, regime)
                        for mark, regime in zip(marks, regimes, strict=True))
        tapes[symbol] = Tape(symbol, days, tuple(stamp[0] for stamp in stamps), marks, closes, history)
    return tapes


def direction(score):
    return int(score > 0) - int(score < 0)


def match_sessions(stories, tapes):
    matched = []
    excluded = Counter()
    seen = set()
    per_session = Counter()
    for story in sorted(stories, key=lambda item: (item.text.available_at, item.event_id)):
        for symbol in sorted(story.symbols):
            key = (symbol, story.url)
            if key in seen:
                excluded["duplicate_url"] += 1
                continue
            seen.add(key)
            if symbol not in tapes:
                excluded["no_price_tape"] += 1
                continue
            tape = tapes[symbol]
            end = bisect_left(tape.news_cutoffs, story.text.available_at)
            if end == len(tape.marks) or end < 119:
                excluded["no_reaction_close_or_warmup"] += 1
                continue
            if (story.text.published_by <= tape.marks[end - 1].at
                    or (tape.days[end] - tape.days[end - 1]).days > 4):
                excluded["unbracketed_or_long_close_gap"] += 1
                continue
            key = (symbol, tape.days[end])
            if per_session[key] >= 2:
                excluded["two_story_session_limit"] += 1
                continue
            per_session[key] += 1
            outcome, reason = tape.outcome(end)
            if outcome is None:
                excluded[reason] += 1
                continue
            matched.append((story, tape, end, outcome))
    return matched, dict(excluded)


def replay(matched, predictions):
    rows = []
    for story, tape, end, outcome in matched:
        prediction = predictions[story.text]
        assessment = compare_sentiment_reaction(prediction.probabilities, tape.closes[end - 119:end + 1],
                                                 guidance_cut=story.guidance_cut_symbol == tape.symbol)
        old = _stance_score([{"stance": story.stance, "sev": story.severity, "ts": story.text.published_by}],
                            now=tape.marks[end].at)[0]
        rows.append({"date": tape.marks[end].at.astimezone(UTC).date(), "symbol": tape.symbol, "feed": story.feed,
                     "model": prediction.model.model_id, "classification": assessment["classification"],
                     "event_id": story.event_id, "outcome": outcome,
                     "scores": (old, prediction.probabilities.directional_score, assessment["score"])})
    return rows


def finite(value):
    return value if isfinite(value) else None


def summarize(rows):
    if not rows:
        return {"n": 0}
    days = [row["date"].toordinal() for row in rows]
    outcomes = list(zip(*(row["outcome"] for row in rows), strict=True))
    horizons, excess, costs, spans, regret = outcomes
    data = {"n": len(rows), "n_events": len({r["event_id"] for r in rows}), "dates": len(set(days)),
            "asset_dates": len({(r["symbol"], r["date"]) for r in rows}),
            "symbols": len({r["symbol"] for r in rows}), "start": date.fromordinal(min(days)).isoformat(),
            "last": date.fromordinal(max(days)).isoformat(), "feed": dict(Counter(r["feed"] for r in rows)),
            "model": dict(Counter(r["model"] for r in rows)),
            "classifications": dict(Counter(r["classification"] for r in rows)), "arms": {}}
    data["horizons"] = [{"min": min(values), "median": median(values), "max": max(values)}
                        for values in zip(*horizons, strict=True)]
    for name, score in zip(ARMS, zip(*(row["scores"] for row in rows), strict=True), strict=True):
        signs = [direction(value) for value in score]
        stats = {"sides": dict(Counter(signs)), "windows": []}
        for index in range(2):
            y = [values[index] for values in excess]
            lag = min(max(span[index] for span in spans), max(days) - min(days))
            ic, t = event_rank_ic_hac(score, y, days, lag=lag)
            pnl = [side * value - abs(side) * fee[index] for side, value, fee in zip(signs, y, costs, strict=True)]
            active = [value for side, value in zip(signs, pnl, strict=True) if side]
            stats["windows"].append({"ic": finite(ic), "nw_t": finite(t), "lag_days": lag,
                                     "net_bps": 10000 * fmean(pnl),
                                     "active_net_bps": 10000 * fmean(active) if active else None})
        chosen = [scores[ACTIONS[side]] for side, scores in zip(signs, regret, strict=True)]
        stats["c3_pp"] = {field: fmean(getattr(score, field) for score in chosen)
                          for field in ("utility", "loss_short", "miss_long", "excess_short", "excess_long")}
        data["arms"][name] = stats
    return data


def sha256(path):
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--halfyear", type=Path, required=True, help="frozen news/price archive directory")
    parser.add_argument("--gate-db", type=Path, required=True, help="read-only legacy events snapshot")
    parser.add_argument("--vintage-db", type=Path, required=True, help="read-only events snapshot with event_versions")
    parser.add_argument("--quotes", type=Path, required=True, help="frozen public OHLC in the same format as the halfyear tape")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--cohort", choices=COHORTS, action="append", help="select specific cohorts for a partial rerun")
    parser.add_argument("--download-models", action="store_true")
    args = parser.parse_args()
    news = args.halfyear / "news-events.json"
    prices = args.halfyear / "frozen-price-history-full.json"
    halfyear = [story for event in json.loads(news.read_bytes()) if (story := legacy_story(event)) is not None]
    quotes = load_tapes(json.loads(args.quotes.read_bytes()))
    archived = load_tapes(json.loads(prices.read_bytes()))
    # Broaden the chronological holdout beyond the halfyear archive's gold-heavy universe.
    holdout = {story.event_id: story for story in halfyear if HOLDOUT <= story.text.available_at < VINTAGE_START}
    for story in legacy_database_stories(args.gate_db, HOLDOUT, VINTAGE_START):
        if HOLDOUT <= story.text.available_at < VINTAGE_START:
            holdout.setdefault(story.event_id, story)
    inputs = {
        "halfyear_frozen_before_cutoff": ([s for s in halfyear if s.text.available_at < HOLDOUT], archived),
        "october_gate_window": (list(legacy_database_stories(args.gate_db, GATE_START, GATE_END)), quotes),
        "legacy_receipt_holdout": (list(holdout.values()), quotes),
        "november_publisher_holdout": (list(versioned_stories(args.vintage_db)), quotes),
    }
    cohorts = {}
    for name, (stories, tapes) in inputs.items():
        if args.cohort and name not in args.cohort:
            continue
        matched, excluded = match_sessions(stories, tapes)
        cohorts[name] = (len(stories), matched, excluded)
        print(name, len(stories), len(matched), excluded, flush=True)
    items = list(dict.fromkeys(story.text for _, matched, _ in cohorts.values() for story, *_ in matched))
    if not items:
        raise ValueError("no common eligible event and price windows")
    print(f"Scoring {len(items)} archived title/summary inputs on CPU", flush=True)
    scores = score_news(items, as_of=PRICE_END, local_files_only=not args.download_models)
    if any(score is None for score in scores):
        raise ValueError("archive returned an ineligible input at the replay cutoff")
    predictions = dict(zip(items, scores, strict=True))
    result = {"sha256": {key: sha256(p) for key, p in (
        ("news", news), ("prices", prices), ("gate-db", args.gate_db),
        ("vintage-db", args.vintage_db), ("quotes", args.quotes),
    )}, "n_text_inputs": len(items), "cohorts": {}}
    for name, (story_count, matched, excluded) in cohorts.items():
        rows = replay(matched, predictions)
        breakdown = {tag: summarize([r for r in rows if r["classification"] == tag])
                     for tag in ("contrarian_candidate", "bearish_breakdown", "unconfirmed_bearish")}
        result["cohorts"][name] = {"eligible_stories": story_count, "excluded": excluded, "all": summarize(rows),
                                      "by_reaction": breakdown,
                                      "by_model": {model: summarize([r for r in rows if r["model"] == model])
                                                   for model in sorted({r["model"] for r in rows})}}
    args.output.write_text(json.dumps(result, indent=2, allow_nan=False) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
