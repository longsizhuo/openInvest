"""Immutable input views for the historical daily simulator.

The default reads only timestamped observations. A current adjusted snapshot
is a separate explicitly unverified experiment. No provider is invoked here.
"""

from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass, asdict
from datetime import date, datetime, time, timezone
import hashlib
import json
import math
from pathlib import Path


class DataUnavailable(ValueError):
    """A result using these inputs could not be qualified."""


def cutoff(day: str) -> datetime:
    """Daily information convention, not an inferred exchange calendar."""
    return datetime.combine(date.fromisoformat(day), time.max, timezone.utc)


def stamp(value) -> datetime:
    t = datetime.fromisoformat(value) if isinstance(value, str) else value
    if not isinstance(t, datetime) or t.utcoffset() is None:
        raise DataUnavailable("a timezone-aware timestamp is required")
    return t.astimezone(timezone.utc)


def positive(x):
    return type(x) in (float, int) and math.isfinite(x) and x > 0


@dataclass(frozen=True)
class DailyBar:
    symbol: str
    day: str
    close: float
    # Time this revision became available to the observing system.
    visible_at: datetime
    source: str
    # Optional evidence of the underlying market observation, required for execution.
    market_at: datetime | None = None
    high: float | None = None
    low: float | None = None
    volume: float | None = None

    def __post_init__(self):
        if not isinstance(self.symbol, str) or not self.symbol.strip() or not positive(self.close):
            raise DataUnavailable("invalid symbol or price")
        if not isinstance(self.source, str) or self.source.strip().lower() in {"", "unknown", "none"}:
            raise DataUnavailable("missing price evidence")
        if date.fromisoformat(self.day).isoformat() != self.day:
            raise DataUnavailable("invalid session date")
        object.__setattr__(self, "visible_at", stamp(self.visible_at))
        if self.market_at is not None:
            object.__setattr__(self, "market_at", stamp(self.market_at))
            if self.market_at > self.visible_at or self.market_at.date().isoformat() != self.day:
                raise DataUnavailable("market time must match the UTC session and precede availability")
        if self.visible_at.date().isoformat() < self.day:
            raise DataUnavailable("future session cannot already be visible")
        for v in (self.high, self.low, self.volume):
            if v is not None and (type(v) not in (int, float) or not math.isfinite(v)):
                raise DataUnavailable("invalid OHLCV revision")


class DailyTape:
    """One immutable input set for decisions, marks, FX, fills and benchmarks."""

    def __init__(self, bars, *, exploratory=False, workspace=None, missing_versions=(), notes=()):
        if type(exploratory) is not bool:
            raise ValueError("exploratory must be a boolean")
        self._exploratory = exploratory
        self.workspace = workspace
        self._prices = {}
        self._days = {}
        digest = hashlib.sha256()
        self._notes = {}
        for note in notes:
            path = note["path"]
            key = (path, note["sha256"])
            if (
                not note.get("source")
                or not path
                or Path(path).is_absolute()
                or ".." in Path(path).parts
                or key in self._notes
            ):
                raise DataUnavailable("invalid historical knowledge record")
            self._notes[key] = stamp(note["visible_at"])
            digest.update(json.dumps(note, sort_keys=True).encode() + b"\n")
        for bar in sorted(bars, key=lambda b: (b.symbol, b.day, b.visible_at)):
            if not exploratory and bar.source.strip().lower() == "final_snapshot":
                raise DataUnavailable("undated final snapshot requires explicit exploratory mode")
            versions = self._prices.setdefault(bar.symbol, {}).setdefault(bar.day, [])
            if versions and versions[-1].visible_at == bar.visible_at:
                if versions[-1] != bar:
                    raise DataUnavailable(f"ambiguous version for {bar.symbol} on {bar.day}")
                continue
            versions.append(bar)
            digest.update(json.dumps(asdict(bar), default=str, sort_keys=True).encode() + b"\n")
        self._days = {s: tuple(sorted(t)) for s, t in self._prices.items()}
        self._missing_versions = tuple(sorted(missing_versions))
        for symbol, day in self._missing_versions:
            digest.update(json.dumps(["unversioned", symbol, day]).encode() + b"\n")
        self.digest = digest.hexdigest()

    @property
    def exploratory(self):
        return self._exploratory

    @classmethod
    def from_closes(cls, series):
        """Final-only daily data can NEVER serve as observed vintages."""
        return cls(
            (
                DailyBar(sym, day, value, cutoff(day), "final_snapshot", cutoff(day))
                for sym, values in series.items()
                for day, value in values.items()
            ),
            exploratory=True,
        )

    @classmethod
    def from_workspace(cls, *, exploratory=False):
        from scripts.backtest_runner import require_workspace

        root = require_workspace()
        db = root / "db"
        manifest = db / "kb_versions.jsonl"
        notes = []
        if not exploratory and manifest.is_file():
            with manifest.open(encoding="utf-8") as stream:
                notes = [json.loads(row) for row in stream if row.strip()]
        filename = db / "replay.jsonl"
        if filename.exists():
            if exploratory:
                raise DataUnavailable("timestamped replay.jsonl is only used in strict mode")
            with filename.open(encoding="utf-8") as stream:
                try:
                    return cls(
                        (DailyBar(**json.loads(row)) for row in stream if row.strip()),
                        workspace=root,
                        notes=notes,
                    )
                except (ValueError, TypeError) as exc:
                    raise DataUnavailable(f"invalid timestamped replay input: {exc}") from exc
        gaps = []
        bars = _snapshot(db / "market_data.db", exploratory, gaps)
        return cls(bars, exploratory=exploratory, workspace=root, missing_versions=gaps, notes=notes)

    def permits_note(self, root, relative_path, as_of):
        """A page's publication date alone cannot date the current bytes."""
        if self.workspace is None or root != self.workspace / "memory" / "kb" or not self._notes:
            return False
        page = root / relative_path
        if page.resolve() != page or not page.is_relative_to(root):
            raise DataUnavailable("unsafe historical note")
        digest = hashlib.sha256(page.read_bytes()).hexdigest()
        received = self._notes.get((relative_path, digest))
        return received is not None and received <= stamp(as_of)

    def check_scope(self, root):
        if self.workspace is not None and self.workspace != root:
            raise DataUnavailable("market tape belongs to a different workspace")

    def version(self, symbol, day, as_of):
        when = stamp(as_of)
        if day > when.date().isoformat():
            return None
        rows = self._prices.get(symbol, {}).get(day, ())
        return next((r for r in reversed(rows) if r.visible_at <= when), None)

    def mark(self, symbol, as_of):
        """Last *known* value for marking only. A holiday mark is never a fill."""
        when = stamp(as_of)
        days = self._days.get(symbol, ())
        for i in range(bisect_right(days, when.date().isoformat()) - 1, -1, -1):
            row = self.version(symbol, days[i], when)
            if row is not None:
                return row
        raise DataUnavailable(f"no visible {symbol} valuation at {when.isoformat()}")

    def versions_at(self, symbol, at):
        if self.exploratory:
            raise DataUnavailable("final snapshots cannot supply historical availability records")
        return [
            dict(
                date=day,
                close=b.close,
                high=b.high,
                low=b.low,
                volume=b.volume,
                close_raw=None,
                observed_at=b.visible_at.isoformat(),
            )
            for day in self._days.get(symbol, ())
            if (b := self.version(symbol, day, at))
        ]

    def first_print(self, symbol, day):
        """Only the first observation of a session can be an execution proxy."""
        rows = self._prices.get(symbol, {}).get(day, ())
        if not rows or rows[0].visible_at > cutoff(day):
            return None
        return rows[0]

    def sessions(self, assets, start, end):
        # A later revision cannot create a historical session or fill.
        for symbol, day in self._missing_versions:
            if symbol in assets and start <= day <= end:
                raise DataUnavailable(f"missing observation history for {symbol} on {day}")
        sessions = set()
        for symbol in assets:
            days = [d for d in self._days.get(symbol, ()) if start <= d <= end]
            if not days:
                raise DataUnavailable(f"no sessions for {symbol}")
            for day in days:
                if self.first_print(symbol, day) is None:
                    raise DataUnavailable(f"no as-of version of {symbol} for {day}")
                sessions.add(day)
        return sorted(sessions)

    def history(self, symbol, through, *, days=730, as_of=None):
        """Select vintages before truncating the history for the caller."""
        import pandas as pd

        when = min(cutoff(through), stamp(as_of)) if as_of is not None else cutoff(through)
        labels = self._days.get(symbol, ())
        chosen = []
        for i in range(bisect_right(labels, through) - 1, -1, -1):
            bar = self.version(symbol, labels[i], when)
            if bar is not None:
                chosen.append((bar.day, bar.close, bar.high, bar.low, bar.volume))
                if len(chosen) == days:
                    break
        frame = pd.DataFrame(reversed(chosen), columns=("Date", "Close", "High", "Low", "Volume"))
        frame["Date"] = pd.to_datetime(frame["Date"])
        return frame.set_index("Date").dropna(axis=1, how="all")

    def fx(self, currency, at):
        if currency == "CNY":
            return 1.0
        symbol = currency + "CNY=X"
        if symbol in self._prices:
            return self.mark(symbol, at).close
        return 1.0 / self.mark(f"CNY{currency}=X", at).close

    def unit_price(self, bar, at):
        # GC=F is the generic futures proxy, denominated in CNY per troy oz.
        return bar.close * self.fx("USD", at) if bar.symbol == "GC=F" else bar.close


def _snapshot(path: Path, exploratory: bool, gaps: list):
    """One read-only SQLite transaction. No market API, no implicit migrations."""
    from openinvest.utils.read_only import sqlite_snapshot

    with sqlite_snapshot(path) as connection:
        if connection is None:
            raise DataUnavailable("missing isolated market cache or db/replay.jsonl")
        tables = {r[0] for r in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if exploratory:
            for sym, day, close, high, low, vol in connection.execute(
                "SELECT symbol,date,close,high,low,volume FROM daily_prices"
            ):
                yield DailyBar(sym, day, close, cutoff(day), "final_snapshot", cutoff(day), high, low, vol)
            return
        if "daily_price_versions" not in tables:
            raise DataUnavailable("historical revisions unavailable; final snapshots require --exploratory")
        # A known but unversioned row is missing evidence, not evidence of a holiday.
        if "daily_prices" in tables:
            gaps.extend(
                connection.execute("""
                SELECT symbol, date FROM daily_prices AS p
                WHERE NOT EXISTS (SELECT 1 FROM daily_price_versions AS v
                                  WHERE v.symbol = p.symbol AND v.date = p.date)
            """)
            )
        closes = {}
        if "completed_native_closes" in tables:
            for sym, day, price, end, seen in connection.execute(
                "SELECT symbol,day,close,end_at,received_at FROM completed_native_closes"
            ):
                if end is not None and seen is not None:
                    closes[sym, day, price] = (stamp(end), stamp(seen))
        for sym, day, close, observed, source, high, low, vol in connection.execute(
            "SELECT symbol,date,close,observed_at,source,high,low,volume FROM daily_price_versions"
        ):
            # observed_at is local acquisition evidence, not a market timestamp.
            # A later native receipt cannot qualify an earlier hypothetical trade.
            visible = stamp(observed)
            pair = closes.get((sym, day, close))
            market = pair[0] if pair and pair[0] <= pair[1] <= visible else None
            yield DailyBar(sym, day, close, visible, source, market, high, low, vol)
