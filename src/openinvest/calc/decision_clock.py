"""Point-in-time contracts for a posted price, a review and a registered forecast."""

from dataclasses import asdict, dataclass, fields
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from openinvest.calc.cashflow import CashflowLeg, Posting, compare_to_hold


def _utc(at: datetime) -> datetime:
    if not isinstance(at, datetime) or at.utcoffset() is None:
        raise ValueError("an explicit timezone is required")
    return at.astimezone(timezone.utc)


@dataclass(frozen=True)
class ResponseClock:
    """A paper action can wait for a later quote, never backdate a receipt.

    The source cutoff includes all information delivered to the decision.
    An unacknowledged notification has no response deadline and cannot fill.
    """

    information_at: datetime
    decision_at: datetime
    notified_at: datetime | None
    delay: timedelta
    expires_at: datetime | None = None

    def __post_init__(self):
        if _utc(self.decision_at) < _utc(self.information_at):
            raise ValueError("decision precedes visible information")
        if self.notified_at is not None and _utc(self.notified_at) < _utc(self.decision_at):
            raise ValueError("notification precedes decision")
        if not isinstance(self.delay, timedelta) or self.delay < timedelta(0):
            raise ValueError("invalid response delay")
        if self.expires_at is not None:
            _utc(self.expires_at)

    @property
    def earliest_at(self) -> datetime | None:
        return None if self.notified_at is None else _utc(self.notified_at) + self.delay

    def permits(self, *, sampled_at: datetime, visible_at: datetime, as_of: datetime) -> bool:
        """Conservative daily execution proxy, not a stale or revised bar."""
        sampled, visible, cutoff = map(_utc, (sampled_at, visible_at, as_of))
        if sampled > visible:
            raise ValueError("execution observation before its sample")
        return (self.notified_at is not None and sampled > _utc(self.notified_at)
                and sampled >= self.earliest_at and visible <= cutoff
                and (self.expires_at is None or visible < _utc(self.expires_at)))

    def record(self) -> dict:
        stamps = {
            "information_at": self.information_at, "decision_at": self.decision_at,
            "notification_accepted_at": self.notified_at, "earliest_at": self.earliest_at,
            "expires_at": self.expires_at,
        }
        return {k: _utc(t).isoformat() if t is not None else None for k, t in stamps.items()}


def posting_seconds_remaining(source_published_at, system_visible_at, *, as_of, quote_expires_at) -> float:
    """Time left on the original posting at a specified, observable instant."""
    published, visible, cutoff, expiry = map(_utc, (source_published_at, system_visible_at, as_of, quote_expires_at))
    if not published <= visible <= cutoff:
        raise ValueError("expected source publication <= system visibility <= as-of time")
    if expiry <= published:
        raise ValueError("quote expiry must follow source publication")
    return (expiry - cutoff).total_seconds()


@dataclass(frozen=True)
class QuoteBasis:
    """The product identifies a specific venue, instrument, currency and unit."""

    product: str
    side: str
    clock_basis: str
    completed_session: bool = False

    def __post_init__(self):
        if not self.product.strip() or self.side not in ("bid", "ask") or not self.clock_basis.strip():
            raise ValueError("product, bid/ask side and sampling clock are required")

    def require_match(self, other: "QuoteBasis") -> None:
        if self != other:
            raise ValueError("product, side or sampling clock mismatch")


@dataclass(frozen=True)
class CloseReceipt:
    """Reference to the independently qualified final sample for this session.

    A dated daily source may attest the final price without publishing the
    time of its last tick. That timestamp remains unknown.
    """

    source_ref: str
    final_sample: Posting
    final_posting_published_at: datetime | None

    def __post_init__(self):
        if not self.source_ref.strip():
            raise ValueError("a completed session requires a qualified source reference")
        end = _utc(self.final_sample.at)
        if self.final_posting_published_at is not None and _utc(self.final_posting_published_at) > end:
            raise ValueError("final posting was published after the registered session close")


@dataclass(frozen=True)
class PriceObservation:
    """Posting.at identifies the sample (individual posting or session endpoint).

    For a completed session the caller supplies its independently verified
    close receipt and the time the *completed sample* was available.
    """

    posting: Posting
    side: str
    system_visible_at: datetime
    close_receipt: CloseReceipt | None = None

    def __post_init__(self):
        if self.side not in ("bid", "ask"):
            raise ValueError("an observation needs a bid or ask side")
        sample = _utc(self.posting.at)
        if self.close_receipt is not None and self.close_receipt.final_sample != self.posting:
            raise ValueError("close receipt does not match the final posting")
        if sample > _utc(self.system_visible_at):
            raise ValueError("price became visible before its sample was complete")

    @property
    def source_published_at(self) -> datetime | None:
        return self.posting.at if self.close_receipt is None else self.close_receipt.final_posting_published_at

    @property
    def basis(self) -> QuoteBasis:
        return QuoteBasis(self.posting.product, self.side, self.posting.clock_basis, self.close_receipt is not None)

    @property
    def price(self) -> Decimal:
        return self.posting.bid if self.side == "bid" else self.posting.ask

    def clock_record(self) -> dict:
        published = self.source_published_at
        return {"sample_at": _utc(self.posting.at).isoformat(),
                "source_published_at": _utc(published).isoformat() if published is not None else None,
                "system_visible_at": _utc(self.system_visible_at).isoformat(),
                "close_source_ref": self.close_receipt.source_ref if self.close_receipt else None}


@dataclass(frozen=True)
class DecisionClock:
    """Freeze the original posting's exclusive deadline independently of a plan or target.

    A late decision is a valid audit record. A missing plan or unregistered
    forecast is represented explicitly and cannot supply a comparison deadline.
    """

    source_published_at: datetime
    system_visible_at: datetime
    decision_completed_at: datetime
    quote_expires_at: datetime
    review_expires_at: datetime | None
    forecast_endpoint: datetime | None

    def __post_init__(self):
        posting_seconds_remaining(self.source_published_at, self.system_visible_at,
                                  as_of=self.decision_completed_at, quote_expires_at=self.quote_expires_at)
        if self.review_expires_at is not None:
            _utc(self.review_expires_at)
        if self.forecast_endpoint is not None and _utc(self.forecast_endpoint) <= _utc(self.source_published_at):
            raise ValueError("forecast endpoint must follow the source publication")

    def as_dict(self) -> dict[str, str | None]:
        return {f.name: _utc(at).isoformat() if (at := getattr(self, f.name)) is not None else None
                for f in fields(self)}

    def first_entry(self, basis: QuoteBasis, quotes: list[PriceObservation], *, as_of: datetime):
        """First visible post-decision sample in the original execution window.

        The input is a single, independently qualified series. Keeping an
        explicit status preserves the registration when no entry qualified.
        An eligible observation supplies a comparison price, never a fill receipt.
        """
        observed_through = _utc(as_of)
        ready = _utc(self.decision_completed_at)
        if observed_through < ready:
            raise ValueError("as-of time precedes decision completion")
        deadlines = (self.quote_expires_at, self.review_expires_at, self.forecast_endpoint)
        end = min(_utc(at) for at in deadlines if at is not None)
        eligible = None
        previous = None
        for quote in quotes:
            basis.require_match(quote.basis)
            sample, visible = _utc(quote.posting.at), _utc(quote.system_visible_at)
            if previous is not None and sample <= previous:
                raise ValueError("quote series must be strictly ordered by sample time")
            previous = sample
            if ready < sample and visible < end and visible <= observed_through:
                if eligible is None or visible < _utc(eligible.system_visible_at):
                    eligible = quote
        if eligible is not None:
            return "eligible_price", eligible
        return ("expired_unfilled" if observed_through >= end else "awaiting_price"), None

    def terminal_price(self, basis: QuoteBasis, quote: PriceObservation | None, *, as_of: datetime) -> Decimal | None:
        """Match a registered endpoint posting; an unavailable endpoint stays unscored."""
        if self.forecast_endpoint is None:
            raise ValueError("forecast endpoint is unregistered")
        endpoint = _utc(self.forecast_endpoint)
        if _utc(self.decision_completed_at) >= endpoint:
            raise ValueError("decision did not precede forecast endpoint")
        cutoff = _utc(as_of)
        if quote is None:
            return None
        basis.require_match(quote.basis)
        if _utc(quote.posting.at) != endpoint:
            raise ValueError("price does not match the registered endpoint")
        return quote.price if _utc(quote.system_visible_at) <= cutoff else None


def is_review_successor(*, plan_created_at: datetime, source_published_at: datetime,
                        system_visible_at: datetime, quote_expires_at: datetime,
                        review_expires_at: datetime, processed_at: datetime) -> bool:
    """A fresh posting can trigger a review beyond the original posting's lease."""
    published, visible = _utc(source_published_at), _utc(system_visible_at)
    if published > visible:
        raise ValueError("price became visible before source publication")
    processed = _utc(processed_at)
    return (_utc(plan_created_at) < published and visible <= processed
            and processed < min(_utc(quote_expires_at), _utc(review_expires_at)))


def settle_posting_window(clock: DecisionClock, origin: Posting, entry_basis: QuoteBasis,
                          terminal_basis: QuoteBasis, candidates: list[PriceObservation],
                          terminal: PriceObservation | None, *, as_of: datetime, opening_quantity: Decimal,
                          tranche_quantity: Decimal, entry_extra_fee: Decimal | None,
                          terminal_fee_per_unit: Decimal | None, opening_book_cost_per_unit: Decimal | None = None) -> dict:
    """Price a registered hypothetical add or trim linked to the decision's original posted quote."""
    if origin.product != entry_basis.product or origin.product != terminal_basis.product:
        raise ValueError("both legs must refer to the origin product")
    if _utc(origin.at) != _utc(clock.source_published_at) or terminal_basis.side != "bid":
        raise ValueError("expected the decision's source posting and a terminal liquidation bid")
    status, entry = clock.first_entry(entry_basis, candidates, as_of=as_of)
    result = {"clock": clock.as_dict(), "entry_basis": asdict(entry_basis), "terminal_basis": asdict(terminal_basis),
              "entry_observation": None, "terminal_observation": None, "status": status, "cashflow": None}
    if entry is None:
        return result
    result["entry_observation"] = entry.clock_record()
    if clock.forecast_endpoint is None:
        result["status"] = "unregistered_endpoint"
    elif clock.terminal_price(terminal_basis, terminal, as_of=as_of) is None:
        result["status"] = "awaiting_endpoint" if _utc(as_of) < _utc(clock.forecast_endpoint) else "missing_endpoint"
    else:
        side = "buy" if entry_basis.side == "ask" else "sell"
        calculated = compare_to_hold(
            origin, terminal.posting, opening_quantity=opening_quantity, tranche_quantity=tranche_quantity,
            trades=(CashflowLeg(side, entry.posting, tranche_quantity, entry_extra_fee),),
            terminal_fee_per_unit=terminal_fee_per_unit, opening_book_cost_per_unit=opening_book_cost_per_unit,
            entry_clock_basis=entry_basis.clock_basis, terminal_clock_basis=terminal_basis.clock_basis,
        )
        result.update(status="priced", cashflow=calculated.explanation(), terminal_observation=terminal.clock_record())
    return result
