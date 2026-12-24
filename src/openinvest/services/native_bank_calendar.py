"""Published Bank of Taiwan CNY after-hours windows and holiday tape coverage."""
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone

from openinvest.utils.market_observation import utc_time


_TAIPEI = timezone(timedelta(hours=8))
_OPEN = time(16)
_CLOSE = time(20)
_BANK_HOURS_SOURCE = "https://rate.bot.com.tw/gold/obu?Lang=zh-TW"
NATIVE_BANK_TAPE_MAX_AGE = timedelta(days=4)


@dataclass(frozen=True)
class _HolidaySchedule:
    first_day: date
    last_day: date
    known_by: date
    closures: frozenset[date]
    url: str
    sha256: str


def _schedule(first, last, available, closures, url, sha256):
    year = first[:4]
    return _HolidaySchedule(date.fromisoformat(first), date.fromisoformat(last), date.fromisoformat(available),
                            frozenset(date.fromisoformat(f"{year}-{day}") for day in closures.split()), url, sha256)


# FSC publications, in version order. Use the following Taipei day when
# only a publication date is known. The 2025 correction replaces July–December.
# Saturday makeup workdays remain closed for this specific Bank of Taiwan product.
_SCHEDULES = (
    _schedule("2024-01-01", "2024-12-31", "2023-09-20",
              "01-01 02-08 02-09 02-12 02-13 02-14 02-28 04-04 04-05 05-01 06-10 09-17 10-10",
              "https://law.banking.gov.tw/Chi/GetLawFile.ashx?FileID=0000350257",
              "649388ed69dc3c94ad84f4cbe500d00fca443bc7e74bf4c41d29f0340d9078a6"),
    _schedule("2025-01-01", "2025-12-31", "2024-09-11",
              "01-01 01-27 01-28 01-29 01-30 01-31 02-28 04-03 04-04 05-01 05-30 10-06 10-10",
              "https://law.banking.gov.tw/Chi/GetLawFile.ashx?FileID=0000375025",
              "0839a5be614ff09def0cbccaf40deda89a72f40295eb121c93637d46a6c0da2e"),
    _schedule("2025-07-01", "2025-12-31", "2025-07-08",
              "09-29 10-06 10-10 10-24 12-25",
              "https://law.banking.gov.tw/Chi/GetLawFile.ashx?FileID=0000399245",
              "f9098e0c545b4e23a3439f01eb6f3ddf3dd3af73a3f4f4a50856d1929612561e"),
    _schedule("2026-01-01", "2026-12-31", "2025-07-08",
              "01-01 02-16 02-17 02-18 02-19 02-20 02-27 04-03 04-06 05-01 06-19 09-25 09-28 10-09 10-26 12-25",
              "https://law.banking.gov.tw/Chi/GetLawFile.ashx?FileID=0000399247",
              "ba7e7a3bb4337205bc9bd11b9bb6f41cca0904a9b648512fe8515a168a805d92"),
    _schedule("2027-01-01", "2027-12-31", "2026-06-17",
              "01-01 02-04 02-05 02-08 02-09 02-10 03-01 04-05 04-06 04-30 06-09 09-15 09-28 10-11 10-25 12-24 12-31",
              "https://law.banking.gov.tw/Chi/GetLawFile.ashx?FileID=0000419744",
              "052b3410bb17b45a021ae56e623eca15d21ec8579860afc9f128b0dd51986fee"),
)


@dataclass(frozen=True)
class ScheduledBankPosting:
    opens_at: datetime
    closes_at: datetime
    sources: tuple[_HolidaySchedule, ...]


def next_scheduled_bank_posting(as_of) -> ScheduledBankPosting | None:
    """Return the first advertised window still ahead of this Taipei clock."""
    stamp = utc_time(as_of)
    if stamp is None:
        return None
    local = stamp.astimezone(_TAIPEI)
    day = local.date()
    sources = {}
    while True:
        schedule = next((item for item in reversed(_SCHEDULES)
                         if item.first_day <= day <= item.last_day and item.known_by <= local.date()), None)
        if schedule is None:
            return None
        sources[schedule.url] = schedule
        closes = datetime.combine(day, _CLOSE, _TAIPEI)
        if day.weekday() < 5 and day not in schedule.closures and local < closes:
            opens = datetime.combine(day, _OPEN, _TAIPEI)
            return ScheduledBankPosting(opens, closes, tuple(sources.values()))
        day += timedelta(days=1)


def bank_posting_schedule_brief(as_of) -> str:
    window = next_scheduled_bank_posting(as_of)
    if window is None:
        return ""
    calendars = ", ".join(source.url for source in window.sources)
    return (
        "BANK OF TAIWAN CNY AFTER-HOURS SCHEDULE (Taipei): the first scheduled window for a new posting "
        f"runs from {window.opens_at.isoformat()} to {window.closes_at.isoformat()} (close exclusive). "
        "This is advance scheduling information. A review still requires a new, independently qualified posting. "
        f"Product hours: {_BANK_HOURS_SOURCE}. Published bank holiday calendars: {calendars}."
    )


def holiday_tape_bridge(last_observed_at) -> dict | None:
    """Describe the official schedule that can qualify a new extended tape."""
    observed = utc_time(last_observed_at)
    if observed is None:
        return None
    session = observed.astimezone(_TAIPEI).date()
    scheduled = next_scheduled_bank_posting(datetime.combine(session, _CLOSE, _TAIPEI))
    if scheduled is None or scheduled.closes_at <= observed + NATIVE_BANK_TAPE_MAX_AGE:
        return None
    return {
        "contract": "openinvest.native_bank_holiday_bridge.v1",
        "next_opens_at": scheduled.opens_at.isoformat(),
        "next_closes_at": scheduled.closes_at.isoformat(),
        "product_hours_source": _BANK_HOURS_SOURCE,
        "calendars": [{"url": item.url, "sha256": item.sha256, "known_by": item.known_by.isoformat()}
                      for item in scheduled.sources],
    }
