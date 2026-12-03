"""Compare source-reported surprises, a completed close-to-close move and a C4 distribution."""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


IssuerMetric = Literal["eps", "revenue", "operating_margin"]
MacroMetric = Literal["inflation_rate", "policy_rate", "unemployment_rate"]

# Preserve both currency and scale. Never compare $10 million to $10 billion,
# or an adjusted EPS figure to a revenue number from the same release.
_NUMBER = r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
_AMOUNT = re.compile(
    rf"(?<![\d.])(?:[-−]?(?:US\$|[$€£¥]|(?:USD|EUR|CNY|GBP)\s+)[-−]?{_NUMBER}"
    rf"(?:\s*(?:thousand|million|billion|trillion|mn|bn|[kmbt])\b)?|[-−]?{_NUMBER}\s*(?:%|bps\b|[亿万]?(?:美元|港元|欧元|日元|元)))(?![a-zA-Z0-9]|[.,]\d)",
    re.IGNORECASE,
)
_MAGNITUDE = re.compile(_NUMBER)
PANIC_RETURN = -0.03  # Descriptive one-session screen, not a calibrated probability.


class ReportedPair(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    metric: IssuerMetric | MacroMetric
    actual: str = Field(max_length=48)
    reference: str = Field(max_length=48)
    quote: str = Field(min_length=1, max_length=480)

    @model_validator(mode="after")
    def comparable_amounts(self):
        amounts = [m.group() for m in _AMOUNT.finditer(self.quote)]
        units = set()
        for token in (self.actual, self.reference):
            if token not in amounts:
                raise ValueError("release comparison requires two verbatim amounts with explicit units in the quote")
            amounts.remove(token)
            units.add(_MAGNITUDE.sub("", token).replace("-", "").replace("−", "").replace(" ", "").lower())
        if amounts:
            raise ValueError("release comparison requires an unambiguous two-amount excerpt")
        rate_unit = bool(re.search(r"%|bps", self.actual, re.IGNORECASE))
        if rate_unit != (self.metric not in ("eps", "revenue")):
            raise ValueError("release comparison unit does not match the reported metric")
        if len(units) != 1:
            raise ValueError("reported amounts require matching units and scale")
        if (self.metric == "eps" and re.search(r"\bloss(?:es)?\b|亏损", self.quote, re.I)
                and any(not re.search(r"[-−]", amount) for amount in (self.actual, self.reference))):
            raise ValueError("EPS loss magnitudes require explicit signed amounts")
        return self

    def check_reference(self, label: str) -> None:
        # A quote containing two numbers alone cannot establish which one is the baseline.
        # Accept either ordering, but require the *reference token* adjacent to its role.
        marker = (r"consensus|expect(?:ed|ations?)|estimat(?:e|es|ed)|forecast|预期"
                  if label == "consensus" else r"prior|previous(?:ly)?|earlier|from|此前|前次|原指引|原为")
        prefix = rf"(?:{marker})\s*(?:(?:guidance|outlook|of|was|at|为|指引)\s*){{0,2}}[:：]?\s*$"
        suffix = rf"^\s*(?:{marker})(?![a-z])"
        for amount in _AMOUNT.finditer(self.quote):
            if amount.group() == self.reference and (re.search(prefix, self.quote[:amount.start()], re.I)
                                                     or re.search(suffix, self.quote[amount.end():], re.I)):
                return
        raise ValueError(f"release comparison must identify its {label} amount in the source quote")

    def difference(self) -> Decimal:
        def value(token):
            number = Decimal(_MAGNITUDE.search(token).group().replace(",", ""))
            return -number if "-" in token or "−" in token else number
        return value(self.actual) - value(self.reference)


class GuidancePair(ReportedPair):
    metric: IssuerMetric


class ReleaseComparison(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    symbol: str = Field(min_length=1, max_length=64)
    headline: ReportedPair
    guidance: GuidancePair | None = None

    @classmethod
    def from_source(cls, fields, symbols, title, snippet):
        comparison = cls.model_validate(fields)
        if comparison.symbol not in symbols:
            raise ValueError("release comparison requires a matching affected symbol")
        if not comparison.quotes_in(title, snippet):
            raise ValueError("release comparison quote missing from bound source headline/snippet")
        return comparison

    def quotes_in(self, title: str, snippet: str) -> bool:
        return all(pair.quote in title or pair.quote in snippet for pair in (self.headline, self.guidance) if pair)

    @model_validator(mode="after")
    def distinct_baselines(self):
        self.headline.check_reference("consensus")
        if self.guidance:
            if self.headline.quote == self.guidance.quote:
                raise ValueError("guidance requires separate evidence of the issuer's own prior outlook")
            if not re.search(r"guidance|outlook|指引|业绩预告|盈利预测", self.guidance.quote, re.I):
                raise ValueError("guidance quote must identify an issuer outlook")
            if re.search(r"year[- ]ago|last year|year[- ]over[- ]year|同比|去年同期", self.guidance.quote, re.I):
                raise ValueError("prior-period results cannot serve as prior issuer guidance")
            self.guidance.check_reference("prior guidance")
        return self


def compare_news_reaction(symbol, reports, bar, research, as_of: datetime):
    """Associate releases with a completed return window, without attributing causality.

    The headline is versus pre-release consensus. Guidance compares the same
    issuer, metric and fiscal period against its prior guidance. Macro prints
    have no universal sign for an instrument. An in-line release has zero
    measured surprise and can support review without asserting issuer health.
    """
    if not bar:
        return None
    before = datetime.fromisoformat(bar["previous_close_by"])
    end = datetime.fromisoformat(bar["closed_at"])
    if not before < end <= as_of:
        return None
    visible = []
    for report in reports:
        if report["symbol"] != symbol:
            continue
        published = datetime.fromisoformat(report["published_at"])
        acquired = datetime.fromisoformat(report["acquired_at"])
        if not (before < published <= acquired <= as_of and datetime.fromisoformat(report["version_observed_at"]) <= as_of):
            continue
        if published > end:
            # This new information was available at decision time. The signed
            # price pair predates it and cannot establish a response to it.
            visible.append({**report, "interpretation": "subsequent_release_awaiting_completed_close"})
            continue
        if report["comparison"] is None:
            visible.append({**report, "interpretation": "unquantified_concurrent_risk"})
            continue
        comparison = ReleaseComparison.model_validate(report["comparison"])
        headline = comparison.headline.difference()
        guidance = comparison.guidance.difference() if comparison.guidance else None
        issuer = (report["event_type"] == "earnings"
                  and comparison.headline.metric in ("eps", "revenue", "operating_margin"))
        visible.append({**report, "actual_minus_consensus": float(headline),
                        "guidance_minus_previous": float(guidance) if guidance is not None else None,
                        "issuer_fundamentals": issuer})
    if not any("actual_minus_consensus" in r for r in visible):
        return None
    distribution = None
    if (research and research["status"] == "available" and research["use"] == "advice"
            and research["symbol"] == symbol and research["price_basis"] == bar["price_basis"]
            and research["currency"] == bar["currency"]
            and datetime.fromisoformat(research["effective_at"]) <= datetime.fromisoformat(research["as_of"]) <= as_of
            and as_of < datetime.fromisoformat(research["expires_at"])):
        field = research["parameters"].get("return_distribution")
        if field:
            distribution = {"bundle_ref": research["bundle_ref"], "regime": field["value"]["regime"],
                            "calendar_days": {h: field["value"]["windows"][h] for h in ("20d", "60d")}}
    change = Decimal(str(bar["close"])) / Decimal(str(bar["previous_close"])) - 1
    issuer_reports = [r for r in visible if r.get("issuer_fundamentals")]
    macro_reports = [r for r in visible if r["event_type"] in ("macro", "policy") and "actual_minus_consensus" in r
                     and r["comparison"]["headline"]["metric"] in ("inflation_rate", "policy_rate", "unemployment_rate")]
    as_expected = bool(macro_reports) and all(r["actual_minus_consensus"] == 0 for r in macro_reports)
    unexplained = (len(issuer_reports) + len(macro_reports) != len(visible)
                   or any(r["actual_minus_consensus"] != 0 for r in macro_reports))
    cuts = [r for r in issuer_reports if r["guidance_minus_previous"] is not None and r["guidance_minus_previous"] < 0]
    # A miss can coexist with an improved forward outlook. An unexplained miss
    # on another visible release keeps the combined assessment inconclusive.
    intact = any(r["guidance_minus_previous"] is not None for r in issuer_reports)
    reconciled = all(r["actual_minus_consensus"] >= 0 or
                     (r["guidance_minus_previous"] is not None and r["guidance_minus_previous"] > 0)
                     for r in issuer_reports)
    if cuts:
        classification = "fundamental_deterioration"
    elif (change <= Decimal(str(PANIC_RETURN)) and (intact or as_expected) and reconciled and not unexplained
          and distribution and all(q["p50"] > 0 for q in distribution["calendar_days"].values())):
        classification = "contrarian_tranche_review"
    else:
        classification = "inconclusive"
    return {"classification": classification, "symbol": symbol, "as_of": as_of.isoformat(),
            "fundamental_evidence": ("issuer_guidance_cut" if cuts else "issuer_guidance_maintained_or_raised"
                                     if intact else "issuer_impact_unknown"),
            "macro_in_line_with_consensus": as_expected,
            "reports": visible, "price_reaction": {**bar, "return_fraction": float(change),
                                                   "panic_threshold_fraction": PANIC_RETURN},
            "research_distribution": distribution}
