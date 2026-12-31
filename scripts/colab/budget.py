"""Estimate compute-unit use and maintain a monthly JSON ledger."""

import json
import math
import os
import re
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile

HOURLY_CU_RATES = {
    "CPU": 0.07,
    "CPU_HIGH_MEM": 0.11,
    "T4": 1.96,
    "L4": 4.82,
    "A100": 11.77,
    "H100": 18.0,
}
GPU_SHAPES = tuple(shape for shape in HOURLY_CU_RATES if not shape.startswith("CPU"))
_NUMBER = r"([+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)(?![\d,.])"
_BALANCE = re.compile(
    rf"^[ \t]*(?:(?:current|remaining|available) +)?(?:(?:paid )?(?:compute units?|CU) +)?"
    rf"(?:balance|remaining)(?: *\((?:CU|compute units?)\))?[ \t]*[:=][ \t]*{_NUMBER}",
    re.IGNORECASE | re.MULTILINE,
)
_RATE = re.compile(
    rf"^[ \t]*(?:(?:current|hourly)\s+)?(?:usage|consumption)\s+rate(?:\s*\([^\n]*\))?\s*[:=]\s*{_NUMBER}",
    re.IGNORECASE | re.MULTILINE,
)


@dataclass(frozen=True)
class UsageSnapshot:
    """The values parsed from a Colab CLI usage response."""

    balance_cu: float | None
    usage_rate_per_hour: float | None
    raw_text: str


class BudgetExceededError(RuntimeError):
    """The estimated monthly use or the live balance blocks an allocation."""


def default_ledger_path() -> Path:
    """Return the configured ledger path or the per-user default."""
    configured = os.environ.get("OPENINVEST_COLAB_LEDGER")
    return Path(configured).expanduser() if configured else Path.home() / ".config" / "openinvest-colab" / "ledger.json"


def machine_shape_key(gpu: str | None, high_mem: bool) -> str:
    """Map a requested accelerator and memory setting to a priced shape."""
    if gpu is None:
        return "CPU_HIGH_MEM" if high_mem else "CPU"
    if gpu.upper() not in GPU_SHAPES:
        raise ValueError(f"Unsupported GPU shape: {gpu!r}")
    return gpu.upper()


def estimate_cu(shape: str, duration_s: float) -> float:
    """Estimate the compute units used by a shape over a duration in seconds."""
    if not math.isfinite(duration_s) or duration_s < 0:
        raise ValueError("Run duration must be finite and nonnegative.")
    if shape not in HOURLY_CU_RATES:
        raise ValueError(f"Unknown Colab machine shape: {shape!r}")
    return duration_s / 3600 * HOURLY_CU_RATES[shape]


def parse_colab_usage(output: str) -> UsageSnapshot | None:
    """Parse balance and hourly usage, allowing either field to be absent."""
    plain = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", output)
    balance = _BALANCE.search(plain)
    rate = _RATE.search(plain)
    if balance is None and rate is None:
        return None
    return UsageSnapshot(
        float(balance[1].replace(",", "")) if balance else None,
        float(rate[1].replace(",", "")) if rate else None,
        output,
    )


def _read_months(path: Path) -> dict:
    """Read the ledger, treating only a missing file as an empty ledger."""
    try:
        ledger = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ValueError(f"Invalid JSON in Colab ledger {path}: {exc}") from exc
    if not isinstance(ledger, dict) or not isinstance(ledger.get("months"), dict):
        raise ValueError(f"Invalid monthly records in Colab ledger {path}.")
    return ledger["months"]


def _valid_estimate(value) -> bool:
    """Check a stored CU estimate before using it in budget arithmetic."""
    return type(value) in (int, float) and 0 <= value <= sys.float_info.max


def _month_record(months: dict, month: str) -> dict:
    """Return the month's validated totals and run list."""
    row = months.get(month, {"estimated_cu": 0.0, "runs": []})
    if isinstance(row, dict) and isinstance(row.get("runs"), list):
        total = row.get("estimated_cu")
        if _valid_estimate(total) and all(
            isinstance(run, dict) and _valid_estimate(run.get("estimated_cu")) for run in row["runs"]
        ):
            return row
    raise ValueError(f"Invalid Colab ledger entry for {month}.")


def load_ledger(ledger_path: str | Path, month: str | None = None) -> dict:
    """Read a YYYY-MM ledger summary, defaulting to the current UTC month."""
    key = datetime.now(UTC).strftime("%Y-%m") if month is None else month
    if not re.fullmatch(r"[0-9]{4}-(?:0[1-9]|1[0-2])", key) or key.startswith("0000-"):
        raise ValueError("Ledger month must be in YYYY-MM format.")
    return {"month": key, **_month_record(_read_months(Path(ledger_path).expanduser()), key)}


def check_budget(
    ledger_path: str | Path,
    month_cap: float,
    min_balance: float,
    live_usage: UsageSnapshot | None = None,
    month: str | None = None,
) -> None:
    """Raise before allocation if the selected budget or balance threshold is crossed."""
    ledger = load_ledger(ledger_path, month)
    total = ledger["estimated_cu"]
    if month_cap > 0 and total >= month_cap:
        raise BudgetExceededError(
            f"Colab monthly budget reached for {ledger['month']} ({total:g} CU used, cap {month_cap:g} CU)."
        )
    balance = live_usage.balance_cu if live_usage else None
    if min_balance > 0 and balance is not None and balance < min_balance:
        raise BudgetExceededError(f"Colab balance {balance:g} CU is below the {min_balance:g} CU minimum.")


def _lock_ledger(lock_file) -> None:
    """Hold an exclusive writer lock until its separate lock file is closed."""
    if os.name == "nt":
        import msvcrt

        msvcrt.locking(lock_file.fileno(), msvcrt.LK_LOCK, 1)
    else:
        import fcntl

        fcntl.flock(lock_file, fcntl.LOCK_EX)


def _write_ledger(path: Path, months: dict) -> None:
    """Flush a private temporary ledger and atomically replace the old file."""
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
        temp = Path(stream.name)
        try:
            os.chmod(temp, 0o600)
            json.dump({"months": months}, stream, indent=2, allow_nan=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            os.replace(temp, path)
        finally:
            stream.close()
            temp.unlink(missing_ok=True)


def record_run(
    ledger_path: str | Path,
    *,
    job: str,
    sha: str,
    shape: str,
    duration_s: float,
    exit_code: int,
    timestamp: datetime | str | None = None,
) -> None:
    """Append a run and update the estimated total for its UTC start month."""
    when = datetime.fromisoformat(timestamp) if isinstance(timestamp, str) else timestamp or datetime.now(UTC)
    when = when.replace(tzinfo=UTC) if when.tzinfo is None else when.astimezone(UTC)
    month = when.date().isoformat()[:7]
    run = {
        "timestamp": when.isoformat(), "job": job, "sha": sha, "shape": shape,
        "duration_s": duration_s, "exit_code": exit_code, "estimated_cu": estimate_cu(shape, duration_s),
    }
    path = Path(ledger_path).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_name(f"{path.name}.lock").open("ab") as lock:
        _lock_ledger(lock)
        months = _read_months(path)
        record = _month_record(months, month)
        record["runs"].append(run)
        record["estimated_cu"] = math.fsum(row["estimated_cu"] for row in record["runs"])
        months[month] = record
        _write_ledger(path, months)
