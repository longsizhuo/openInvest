"""Isolated CLI for historical committee, walk-forward and training runs.

The workspace must be empty or previously created by this runner. A reset
preserves the previous workspace as a sibling. No production config is seeded.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from threading import RLock
from uuid import uuid4

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_WORKSPACE = REPO_ROOT.parent / ".backtest_workspace"
_MARKER = ".openinvest-backtest-v1"
_BINDING = "OPENINVEST_BACKTEST_ROOT"
_BOOT_LOCK = RLock()
# A cached financial statement or regenerated macro dashboard is still live
# input. Remove the whole provider configuration, including live read switches.
_LIVE_PREFIXES = ("EQUIBLES_", "JAWZ_", "OPENINVEST_EQUIBLES_", "OPENINVEST_JAWZ_")
_PAPER_SEED = {
    "portfolio.md": "---\nschema_version: 2\ncash:\n  CNY: 100000.00\nholdings: []\n---\n\n# Paper account\n",
    "user.md": "---\nname: paper\n---\n",
    "strategy.md": "---\nname: paper\n---\n",
    "MEMORY.md": "---\nschema_version: 1\n---\n",
    "portfolio_history.jsonl": "",
}


class WorkspaceError(ValueError):
    """The prospective research data root is unsafe or has already been bound."""


def live_source_keys() -> set[str]:
    return {key for key in os.environ if key.startswith(_LIVE_PREFIXES)}


def _absolute(path: Path) -> Path:
    path = Path(path).expanduser()
    if ".." in path.parts:
        raise WorkspaceError("Backtest paths must not contain '..'")
    path = path.absolute()
    if path != path.resolve():
        raise WorkspaceError("Backtest paths must not traverse symlinks")
    return path


def _validate_tree(root: Path) -> None:
    # An isolated path is not sufficient if its DB/WAL or a subfolder
    # aliases live files. Check before writing, including before any reset.
    if not root.is_dir() or root.is_symlink() or root.is_mount():
        raise WorkspaceError("Expected an isolated backtest directory")
    if hasattr(os, "getuid") and root.stat().st_uid != os.getuid():
        raise WorkspaceError("Backtest workspace belongs to another user")
    for directory, names, files in os.walk(root, onerror=_walk_error):
        for name in names + files:
            child = Path(directory) / name
            if name.startswith(".env") or name in {".git", ".venv"} or child.is_symlink():
                raise WorkspaceError("Unsafe file in backtest workspace")
            if name in names:
                if child.is_mount():
                    raise WorkspaceError("Nested mount in backtest workspace")
            elif not child.is_file() or child.stat().st_nlink != 1:
                raise WorkspaceError("Unsafe link or special file in backtest workspace")


def _walk_error(error):
    raise error


def _owned(root: Path) -> bool:
    marker = root / _MARKER
    return (
        not marker.is_symlink()
        and marker.is_file()
        and marker.stat().st_nlink == 1
        and marker.read_text(encoding="utf-8") == f"{root}\n"
    )


def _validate_location(root: Path) -> None:
    protected = [REPO_ROOT, Path.home().resolve() / "openInvest"]
    home = os.environ.get("INVEST_HOME")
    if home and os.environ.get(_BINDING) != str(Path(home).expanduser().resolve()):
        protected.append(Path(home).expanduser().resolve())
    shared = os.environ.get("OPENINVEST_SHARED_CACHE_DIR", "").strip()
    bound_cache = os.environ.get(_BINDING) == str(root) and shared == str(root / "db")
    if shared and not bound_cache:
        protected.append(Path(shared).expanduser().resolve())
    if (
        root == root.parent
        or Path.cwd().resolve().is_relative_to(root)
        or any(root.is_relative_to(p) or p.is_relative_to(root) for p in protected)
    ):
        raise WorkspaceError("Workspace overlaps a protected repository, home or data path")


def _check_imports(root: Path) -> None:
    paths = {
        "openinvest.paths": ("INVEST_ROOT", root),
        "openinvest.core.memory_store": ("MEMORY_ROOT", root / "memory"),
        "openinvest.db.market_store": ("DB_PATH", root / "db/market_data.db"),
        "openinvest.db.trades_db": ("DB_PATH", root / "db/trades.db"),
        "openinvest.db.insights_db": ("DEFAULT_DB_PATH", root / "db/insights.db"),
    }
    for module, (key, expected) in paths.items():
        loaded = sys.modules.get(module)
        if loaded and (
            Path(getattr(loaded, key)).resolve() != expected
            or Path(getattr(loaded, "INVEST_ROOT", root)).resolve() != root
        ):
            raise WorkspaceError(f"{module} already bound to another root; start a fresh process")
    exchange = sys.modules.get("openinvest.utils.exchange_fee")
    if exchange and Path(exchange._STORE._path).resolve() != root / "db/market_data.db":
        raise WorkspaceError("A market connection is bound outside the workspace")


def require_workspace() -> Path:
    """Refuse an unscoped backtest before touching an application store."""
    bound = os.environ.get(_BINDING)
    if not bound or bound != os.environ.get("INVEST_HOME"):
        raise WorkspaceError("Start via scripts.backtest_runner or prepare_workspace before app imports")
    root = _absolute(Path(bound))
    _validate_location(root)
    if not _owned(root):
        raise WorkspaceError("Missing or mismatched backtest workspace marker")
    if os.environ.get("PYTHON_DOTENV_DISABLED") != "1":
        raise WorkspaceError("Workspace may not load a production dotenv file")
    if live_source_keys() or os.environ.get("OPENINVEST_SHARED_CACHE_DIR") != str(root / "db"):
        raise WorkspaceError("Historical replay cannot use live market sources or a shared cache")
    for sub in ("memory", "db"):
        child = root / sub
        if child.is_symlink() or child.is_mount() or not child.is_dir():
            raise WorkspaceError("Invalid workspace data directory")
        _validate_tree(child)
    if not all((root / "memory" / name).is_file() for name in _PAPER_SEED):
        raise WorkspaceError("Incomplete backtest workspace")
    _check_imports(root)
    return root


def prepare_workspace(workspace: Path, *, reset: bool = False) -> Path:
    """Bind a fresh process before importing openinvest or creating any database."""
    with _BOOT_LOCK:
        return _prepare(Path(workspace), reset=reset)


def _prepare(workspace: Path, *, reset: bool) -> Path:
    root = _absolute(workspace)
    _validate_location(root)
    old = os.environ.get(_BINDING)
    if old and old != str(root):
        raise WorkspaceError("Select a different workspace in a fresh process")
    _check_imports(root)
    if root.exists():
        if not root.is_dir() or (any(root.iterdir()) and not _owned(root)):
            raise WorkspaceError("Refusing an unmarked, non-empty workspace")
        _validate_tree(root)
        if reset:
            if old or "openinvest.paths" in sys.modules:
                raise WorkspaceError("Cannot reset an active workspace")
            if _owned(root):
                saved = root.with_name(f"{root.name}.previous-{uuid4().hex}")
                root.rename(saved)
                print(f"Preserved previous workspace: {saved}")
    root.mkdir(parents=True, mode=0o700, exist_ok=True)
    if not _owned(root):
        with (root / _MARKER).open("x", encoding="utf-8") as file:
            file.write(f"{root}\n")
    # Publish the binding only after all seed writes have closed successfully.
    (root / "db").mkdir(mode=0o700, exist_ok=True)
    _seed_workspace_memory(root)
    binding = dict(
        PYTHON_DOTENV_DISABLED="1",
        INVEST_EMBEDDED_SCHEDULER="0",
        OPENINVEST_SHARED_CACHE_DIR=str(root / "db"),
        INVEST_HOME=str(root),
        OPENINVEST_BACKTEST_ROOT=str(root),
    )
    live_keys = live_source_keys()
    previous = {key: os.environ.get(key) for key in binding.keys() | live_keys}
    try:
        for key in live_keys:
            del os.environ[key]
        os.environ.update(binding)
        return require_workspace()
    except BaseException:
        for key, value in previous.items():
            if os.environ.get(key) != value:
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
        raise


def _setup_isolated_paths(workspace: Path) -> None:
    """Compatibility entry point for research scripts."""
    prepare_workspace(workspace)


def _seed_workspace_memory(workspace: Path) -> None:
    """Only deterministic paper state is needed. Never read a live profile."""
    if _absolute(workspace) != workspace or os.environ.get(_BINDING) not in (None, "", str(workspace)):
        raise WorkspaceError("Mismatched seed location")
    _validate_location(workspace)
    if not _owned(workspace):
        raise WorkspaceError("Missing or mismatched backtest workspace marker")
    _validate_tree(workspace)
    _check_imports(workspace)
    memory = workspace / "memory"
    memory.mkdir(exist_ok=True, mode=0o700)
    for name, content in _PAPER_SEED.items():
        dest = memory / name
        if dest.exists():
            continue
        created = None
        try:
            with dest.open("x", encoding="utf-8") as file:
                created = os.fstat(file.fileno())
                file.write(content)
        except BaseException as exc:
            # A failed flush can leave a truncated seed that a retry would skip.
            if created is not None:
                try:
                    if os.path.samestat(created, dest.lstat()):
                        dest.unlink()
                except OSError as cleanup:
                    exc.add_note(f"Could not remove incomplete seed {dest}: {cleanup}")
            raise


def output_in_workspace(path: Path) -> Path:
    root = require_workspace()
    path = _absolute(path if path.is_absolute() else root / path)
    if (
        not path.is_relative_to(root)
        or path == root
        or path.name == _MARKER
        or path.relative_to(root).parts[0] in {"memory", "db", "provider-cache"}
        or any(part.startswith(".") for part in path.relative_to(root).parts)
    ):
        raise WorkspaceError("Backtest output must be inside its workspace")
    if path.exists() and (not path.is_file() or path.stat().st_nlink != 1):
        raise WorkspaceError("Unsafe output path")
    return path


def training_summary(workspace: Path) -> dict:
    """A holdout consumes only a prior, disjoint, managed study's read-only summary."""
    source = _absolute(workspace)
    target = require_workspace()
    _validate_location(source)
    if source.is_relative_to(target) or target.is_relative_to(source) or not _owned(source):
        raise WorkspaceError("Training and holdout require disjoint managed workspaces")
    _validate_tree(source)
    return json.loads((source / "training_summary.json").read_text(encoding="utf-8"))


def _warmup_market_data(symbols: list) -> None:
    root = require_workspace()
    from openinvest.db.market_store import MarketStore
    import yfinance as yf

    yf.set_tz_cache_location(str(root / "provider-cache"))
    store = MarketStore()
    try:
        _populate_prices(store, symbols, yf.Ticker)
    finally:
        store.conn.close()


def _populate_prices(store, symbols, ticker_factory):
    """Only called by the explicit preparation step; replay never downloads data."""
    import math

    for sym in sorted(set(symbols) | {"^VIX", "^TNX", "USDCNY=X", "AUDCNY=X", "HKDCNY=X"}):
        frame = ticker_factory(sym).history(period="10y")
        if frame.empty:
            raise ValueError(f"No historical data for {sym}")
        for idx, row in frame.iterrows():
            close, high, low = (float(row.get(k, math.nan)) for k in ("Close", "High", "Low"))
            if not all(math.isfinite(v) for v in (close, high, low)):
                continue
            volume = float(row.get("Volume", 0))
            store.backfill_ohlcv_row(
                sym, idx.strftime("%Y-%m-%d"), close, high, low, volume if math.isfinite(volume) else 0.0
            )


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--workspace", type=Path, default=DEFAULT_WORKSPACE)
    parser.add_argument("--reset", action="store_true", help="Archive an owned workspace, then start fresh")
    warmup = parser.add_mutually_exclusive_group()
    warmup.add_argument("--skip-warmup", action="store_true", help="Use only the workspace's prepared quotes")
    warmup.add_argument("--warmup", action="store_true", help="Fetch a final snapshot for exploratory use")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--walk-forward", action="store_true")
    mode.add_argument("--rl-train", action="store_true")
    mode.add_argument("--init-only", action="store_true")
    args, rest = parser.parse_known_args()
    if args.warmup and "--exploratory" not in rest:
        parser.error("--warmup cannot establish strict historical availability; use --exploratory")
    root = prepare_workspace(args.workspace, reset=args.reset)
    if args.init_only:
        print(f"Initialized isolated workspace: {root}")
        return
    if args.warmup:
        options = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
        options.add_argument("--assets", default="NDQ.AX,GC=F")
        symbol_csv = options.parse_known_args(rest)[0].assets
        _warmup_market_data([s.strip() for s in symbol_csv.split(",") if s.strip()])
    if args.walk_forward:
        from scripts.run_walk_forward import main as run

        rest.extend(["--workspace", str(root)])
    elif args.rl_train:
        from scripts.rl_train import main as run

        rest.extend(["--workspace", str(root)])
    else:
        from scripts.backtest_committee import main as run
    sys.argv = [run.__module__, *rest]
    run()


if __name__ == "__main__":
    main()
