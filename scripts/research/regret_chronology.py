"""Rebuild as-of C4 quantiles for the frozen DSPy v1 and later closed-loop CIO transcripts."""

from bisect import bisect_left
from collections import Counter
from datetime import date
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
import re
import tarfile

from openinvest.calc.market_metrics import TRADING_DAYS_2Y
from openinvest.calc.regime_probability import compute_regime_return_frame
from scripts.research.regret_paired import RUNS, _verified, sealed_market
from scripts.research.regret_scoring import score_window
from scripts.research.regret_window import CIO_ACTION, CalibrationCase, HORIZONS, ResearchWindow, classify_evidence

V1 = Path("experiments/dspy_trainset_v1_2024_05_to_11.json")
CLOSED_LOOP = Path("experiments/closed-loop-skill-test/data/holdout_baseline_2025-2026.tar.gz")
V1_HASH = "32bae26b4b19a9f83ce3df263575d4e59758e167a84e90cefa1f36efcb59ebd8"
HOLDOUT_HASH = "42d8d5cfe2a4c3c89442f3b98604706a4cf38a3fddd282cd1063e5f974603c59"


def original_actions():
    for row in json.loads(_verified(V1, V1_HASH)):
        yield "fit", row["sym"], date.fromisoformat(row["date"]), CIO_ACTION[row["verdict"]]
    if sha256(CLOSED_LOOP.read_bytes()).hexdigest() != HOLDOUT_HASH:
        raise ValueError("closed-loop holdout transcript checksum mismatch")
    names = {"GC_F": "GC=F", "NDQ_AX": "NDQ.AX"}
    with tarfile.open(CLOSED_LOOP, "r:gz") as transcript:
        for member in transcript:
            found = re.fullmatch(r"memory/\.backtest/(2025-\d\d-\d\d)/(NDQ_AX|GC_F)\.md", member.name)
            if found:
                day, slug = found.groups()
                raw = transcript.extractfile(member).read().decode()
                fields = re.search(r"\*\*Date\*\*: (\S+)\n\*\*Symbol\*\*: (\S+)\n\*\*Verdict\*\*: (\w+)", raw)
                if not fields or fields.groups()[:2] != (day, names[slug]):
                    raise ValueError(f"invalid CIO transcript header: {member.name}")
                yield "holdout", names[slug], date.fromisoformat(day), CIO_ACTION[fields[3]]


def market_frame(marks, symbol, thresholds):
    import pandas as pd

    valid = [p for p in marks if p is not None]
    prices = pd.Series([float(p.bid) for p in valid], index=pd.to_datetime([p.at for p in valid]))
    frame = compute_regime_return_frame(prices.to_frame("Close"), symbol, windows=("20d", "60d"),
                                        regime_thresholds=thresholds)
    frame["close"] = prices
    frame["ma20"] = prices.rolling(20).mean()
    frame["ma120"] = prices.rolling(120).mean()
    # Production ranks all closes at or below today's close, including ties.
    frame["quantile"] = prices.rolling(TRADING_DAYS_2Y).rank(method="max", pct=True)
    return frame


def asof_evidence(frame, day, side_rate, low):
    import pandas as pd

    cutoff = pd.Timestamp(day)
    row = frame.loc[cutoff]
    if row.regime == "unknown" or pd.isna(row["quantile"]):
        return None
    medians = {}
    for h in (20, 60):
        # The first qualified close on/after an analog's target date is at or before
        # cutoff, since cutoff IS a row in this calendar. Later labels cannot enter.
        mature = frame.loc[:cutoff - pd.Timedelta(days=h)]
        observed = mature.loc[mature.regime == row.regime, f"fwd_{h}d"].dropna()
        if observed.empty:
            return None
        median = Decimal(str(observed.median()))
        medians[f"{h}d"] = 100 * ((1 + median) * (1 - side_rate) - (1 + side_rate))
    spot, ma20, ma120 = row.close, row.ma20, row.ma120
    return classify_evidence(medians, spot, ma20, ma120, Decimal(str(row["quantile"])), low, row.regime == "crash")


def chronological_cases(root, costs):
    study = root / RUNS["before"]
    seals = json.loads((study / "study-seal.json").read_bytes())["files"]
    thresholds = json.loads(_verified(study / "frozen-config.json", seals["frozen-config.json"]))["tunable"]["regime"]
    calendars, rates = sealed_market(root, costs, seals)
    frames = {sym: market_frame(marks, sym, thresholds) for sym, (_, marks) in calendars.items()}
    fit, holdout, counts = [], [], Counter()
    seen = set()
    for split, symbol, day, old in sorted(original_actions()):
        key = (symbol, day)
        if key in seen:
            raise ValueError(f"duplicate archived decision: {key}")
        seen.add(key)
        counts[f"{split}_transcripts"] += 1
        days, marks = calendars[symbol]
        i = bisect_left(days, day)
        if i >= len(days) or days[i] != day or marks[i] is None:
            counts[f"{split}_unobserved_market_date"] += 1
            continue
        evidence = asof_evidence(frames[symbol], day, rates[symbol], thresholds["low_quantile_threshold"])
        if evidence is None:
            counts[f"{split}_missing_distribution"] += 1
            continue
        window = ResearchWindow(marks[i + 1], tuple(marks[i + 2: i + 2 + max(HORIZONS)]), Decimal(1), Decimal(1),
                                "modeled_cost", "missing_next_close", rates[symbol])
        for x in HORIZONS:
            scores, missing = score_window(window, x, Decimal(1), Decimal(1))
            if missing:
                counts[f"{split}_unscored_D{x}"] += 1
            elif split == "fit" and window.future[x - 1].at >= date(2025, 1, 1):
                counts[f"purged_D{x}"] += 1
            else:
                (fit if split == "fit" else holdout).append(CalibrationCase(f"{symbol}_{day}", evidence, x, old, scores))
    return fit, holdout, counts
