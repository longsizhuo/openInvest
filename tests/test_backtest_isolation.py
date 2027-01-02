"""Backtest bootstrap tests in clean processes. No provider, secrets or external databases."""

import os
import subprocess
import sys
import textwrap

import pytest


def child(root, code, *args, ok=True):
    env = {**os.environ, "INVEST_HOME": str(root)}
    env.pop("OPENINVEST_BACKTEST_ROOT", None)
    p = subprocess.run(
        [sys.executable, "-B", "-c", textwrap.dedent(code), *map(str, args)],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
    )
    assert (p.returncode == 0) == ok, (p.stdout, p.stderr)
    return p


def test_preimport_isolation_survives_sql_and_child_process(tmp_path):
    fake_live = tmp_path / "sentinel"
    (fake_live / "memory").mkdir(parents=True)
    for name in ("user.md", "strategy.md", "portfolio.md"):
        (fake_live / "memory" / name).write_text("FORBIDDEN_LATE_INPUT")
    (fake_live / ".env").write_text("PROBE_PRIVATE=never\n")
    target = tmp_path / "trial"
    proc = child(
        fake_live,
        """
        import json, os, sys, subprocess
        from pathlib import Path
        from scripts.backtest_runner import prepare_workspace, require_workspace, _warmup_market_data
        root = prepare_workspace(Path(sys.argv[1]))
        from openinvest.paths import INVEST_ROOT
        from openinvest.core.memory_store import MemoryStore
        from openinvest.db.market_store import MarketStore
        from openinvest.db.insights_db import InsightsDB
        from openinvest.db.trades_db import TradesDB
        from openinvest.utils.exchange_fee import _STORE
        assert 'PROBE_PRIVATE' not in os.environ
        assert INVEST_ROOT == root == require_workspace()
        assert MemoryStore().root == root / 'memory'
        for db in (MarketStore(), _STORE, TradesDB(), InsightsDB()):
            actual = db.conn.execute("PRAGMA database_list").fetchone()[2]
            assert Path(actual).parent == root / "db", actual
        import yfinance as yf
        import pandas as pd
        class Synthetic:
            def __init__(self, symbol):pass
            def history(self, period):
                return pd.DataFrame({'Close':[100.], 'Low':[99.], 'High':[101.], 'Volume':[1.]},
                                    index=pd.to_datetime(['2026-01-05']))
        yf.Ticker=Synthetic
        _warmup_market_data(['TEST'])
        assert _STORE.get_history_df('TEST').Close.tolist()==[100]
        nested = subprocess.check_output([sys.executable, '-B', '-c',
            'from scripts.backtest_runner import require_workspace; from openinvest.db.market_store import DB_PATH; print(require_workspace(), DB_PATH)'], text=True)
        assert nested.strip() == str(root)+' '+str(root/'db/market_data.db')
        print(root)
    """,
        target,
    )
    assert str(target) in proc.stdout
    assert not (fake_live / "db").exists()
    assert all("FORBIDDEN_LATE_INPUT" not in f.read_text() for f in (target / "memory").glob("*.md"))
    assert all(f.read_text() == "FORBIDDEN_LATE_INPUT" for f in (fake_live / "memory").glob("*.md"))


def test_guard_rejects_bound_store_before_writing(tmp_path):
    pending = tmp_path / "unused"
    result = child(
        tmp_path / "elsewhere",
        """
        import sys
        from pathlib import Path
        from openinvest.db.market_store import MarketStore
        from scripts.backtest_runner import prepare_workspace
        prepare_workspace(Path(sys.argv[1]))
    """,
        pending,
        ok=False,
    )
    assert "already bound" in result.stderr and not pending.exists()


def test_replay_discards_live_provider_secrets_and_cache_before_import(tmp_path):
    shared = tmp_path / "shared"
    child(
        tmp_path / "live",
        """
        import os, subprocess, sys
        from pathlib import Path
        from scripts.backtest_runner import prepare_workspace, require_workspace, WorkspaceError
        inherited = dict(EQUIBLES_API_KEY="synthetic", OPENINVEST_JAWZ_ENABLED="1",
                         JAWZ_API_KEY="synthetic", OPENINVEST_EQUIBLES_INCOME_TTL_SECONDS="30",
                         OPENINVEST_SHARED_CACHE_DIR=sys.argv[2])
        os.environ.update(inherited)
        root = prepare_workspace(Path(sys.argv[1]))
        assert 'openinvest.paths' not in sys.modules
        assert not (set(inherited) - {"OPENINVEST_SHARED_CACHE_DIR"}) & os.environ.keys()
        from openinvest.services.market_cache import MarketCache
        cache = MarketCache()
        assert cache.path == root / "db/market-cache.sqlite3"
        cache.put("test", "dummy", {"test": 1})
        subprocess.run([sys.executable, '-B', '-c',
            'from scripts.backtest_runner import require_workspace; from openinvest.services.market_cache import MarketCache; assert require_workspace() / "db" == MarketCache().path.parent'], check=True)
        for name, value in inherited.items():
            os.environ[name] = value
            try:
                require_workspace()
            except WorkspaceError:
                pass
            else:
                raise AssertionError(name)
            prepare_workspace(root)
        # Even if a provider is re-enabled after validation, source adapters
        # must reject access before touching caches, snapshots or the network.
        from unittest.mock import patch
        from openinvest.services import jawz, equibles_snapshot
        from openinvest.utils import equibles
        os.environ.update(inherited)
        with patch.object(MarketCache, 'fill_lock') as lock, patch.object(equibles, 'call_tool') as request:
            assert jawz.current_macro_summary() is None
            try:
                jawz.read_macro_context('2026-01-05')
            except ValueError:
                pass
            else:
                raise AssertionError('Explicit historical dashboard allowed in a backtest')
            assert equibles_snapshot.snapshot_for('0700.HK') is None
            assert equibles.build_fundamentals_brief('0700.HK') == ''
            assert equibles_snapshot.fetch_summary('0700.HK', 'synthetic', usage={}) is None
            assert equibles.fetch_daily_prices('0700.HK', '2026-01-05') is None
            lock.assert_not_called()
            request.assert_not_called()
        """,
        tmp_path / "trial",
        shared,
    )
    assert not shared.exists()


def test_cache_cannot_become_replay_workspace(tmp_path):
    shared = tmp_path / "shared"
    child(
        tmp_path / "live",
        """
        import os, sys
        from pathlib import Path
        from scripts.backtest_runner import prepare_workspace, WorkspaceError
        shared = Path(sys.argv[1])
        os.environ["OPENINVEST_SHARED_CACHE_DIR"] = str(shared / "provider")
        for candidate in (shared, shared / "provider", shared / "provider" / "study"):
            try:
                prepare_workspace(candidate, reset=True)
            except WorkspaceError:
                continue
            raise AssertionError(candidate)
        """,
        shared,
    )
    assert not shared.exists()


def test_full_validation_blocks_live_sources_and_restores_environment(tmp_path, monkeypatch):
    from scripts.research.full_validation import run_committee_at_date
    from openinvest.core import committee_runner
    from openinvest.services.market_cache import MarketCache

    shared = tmp_path / "shared"
    inherited = {"OPENINVEST_SHARED_CACHE_DIR": str(shared), "EQUIBLES_API_KEY": "synthetic",
                 "OPENINVEST_EQUIBLES_INCOME_TTL_SECONDS": "30", "OPENINVEST_JAWZ_ENABLED": "1"}
    for name, value in inherited.items():
        monkeypatch.setenv(name, value)

    def assert_isolated(**kwargs):
        assert kwargs["event_as_of"].isoformat() == "2026-01-05T23:59:59.999999+00:00"
        assert os.environ["PYTHON_DOTENV_DISABLED"] == "1"
        assert "OPENINVEST_JAWZ_ENABLED" not in os.environ
        assert "OPENINVEST_EQUIBLES_INCOME_TTL_SECONDS" not in os.environ
        assert "EQUIBLES_API_KEY" not in os.environ
        cache = MarketCache()
        assert cache.path.parent != shared
        cache.put("test", "dummy", {"test": 1})
        raise RuntimeError("simulated failure")

    monkeypatch.setattr(committee_runner, "run_committee_session", assert_isolated)
    with pytest.raises(RuntimeError, match="simulated failure"):
        run_committee_at_date("0700.HK", "2026-01-05")
    assert all(os.environ[name] == value for name, value in inherited.items())
    assert not shared.exists()


@pytest.mark.parametrize("failure", ["open", "write", "publish", "validate"])
def test_boot_failure_preserves_environment_and_rejects_partial_workspace(tmp_path, failure):
    source, target = tmp_path / "source", tmp_path / "trial"
    child(
        source,
        """
        import os, sys
        from pathlib import Path
        from unittest.mock import patch
        from scripts import backtest_runner as runner

        root, failure = Path(sys.argv[1]), sys.argv[2]
        os.environ["INVEST_EMBEDDED_SCHEDULER"] = ""
        os.environ.update(EQUIBLES_API_KEY="synthetic", OPENINVEST_JAWZ_ENABLED="1",
                          OPENINVEST_EQUIBLES_INCOME_TTL_SECONDS="30")
        os.environ.pop("PYTHON_DOTENV_DISABLED", None)
        before = os.environ.copy()
        failed = root / "memory" / ("user.md" if failure == "write" else "portfolio.md")
        fault = OSError(28, "synthetic write failure")
        original_open = Path.open

        def inject(path, *args, **kwargs):
            if path != failed or failure not in ("open", "write"):
                return original_open(path, *args, **kwargs)
            assert os.environ.copy() == before
            if failure == "open":
                raise fault
            file = original_open(path, *args, **kwargs)
            def partial(content):
                file.buffer.write(b"truncated")
                raise fault
            file.write = partial
            return file

        def deny_publish(event, args):
            if event == "os.putenv" and args[0] == b"OPENINVEST_BACKTEST_ROOT":
                raise fault

        if failure == "publish":
            sys.addaudithook(deny_publish)
        if failure == "validate":
            fault = ImportError("synthetic final validation failure")
        validation = runner.require_workspace
        def check():
            if failure == "validate":
                raise fault
            return validation()
        with patch.object(Path, "open", inject), patch.object(runner, "require_workspace", check):
            try:
                runner.prepare_workspace(root)
            except (OSError, ImportError) as exc:
                assert exc is fault
            else:
                raise AssertionError("injection not observed")
        assert os.environ.copy() == before
        try:
            runner.require_workspace()
        except runner.WorkspaceError:
            pass
        else:
            raise AssertionError("failed boot remained bound")
        if failure in ("open", "write"):
            assert not failed.exists()
            for key in runner.live_source_keys():
                del os.environ[key]
            os.environ.update(INVEST_HOME=str(root), OPENINVEST_BACKTEST_ROOT=str(root),
                              PYTHON_DOTENV_DISABLED="1", INVEST_EMBEDDED_SCHEDULER="0",
                              OPENINVEST_SHARED_CACHE_DIR=str(root / "db"))
            try:
                runner.require_workspace()
            except runner.WorkspaceError:
                pass
            else:
                raise AssertionError("partial workspace accepted with inherited binding")
        """,
        target,
        failure,
    )
    assert not source.exists()
    portfolio = target / "memory" / "portfolio.md"
    if failure != "open":
        assert b"100000.00" in portfolio.read_bytes()
        portfolio.write_text("preserve this paper account")
    child(
        source,
        """
        import sys
        from pathlib import Path
        from scripts.backtest_runner import prepare_workspace, require_workspace
        root = Path(sys.argv[1])
        assert prepare_workspace(root) == require_workspace() == root
        assert (root / "memory" / "user.md").read_text() == "---\\nname: paper\\n---\\n"
        """,
        target,
    )
    if failure != "open":
        assert portfolio.read_text() == "preserve this paper account"
    assert not source.exists()


def test_unguarded_public_entry_cannot_open_app_store(tmp_path):
    foreign = tmp_path / "sentinel"
    result = child(
        foreign,
        """
        from scripts.run_walk_forward import run_walk_forward
        run_walk_forward("2026-01-05","2026-01-06",1,["SYNTHETIC"])
    """,
        ok=False,
    )
    assert "WorkspaceError" in result.stderr
    assert not foreign.exists()


def test_reset_refuses_unmanaged_symlinks_ancestors_and_protected_roots(tmp_path):
    fake = tmp_path / "fake"
    fake.mkdir()
    keep = fake / "preserve"
    keep.write_text("untouched")
    unrelated = tmp_path / "unrelated"
    unrelated.mkdir()
    other = unrelated / "unrelated-data"
    other.write_text("untouched")
    alias = tmp_path / "alias"
    alias.symlink_to(fake, target_is_directory=True)
    child(
        fake,
        """
        import sys
        from pathlib import Path
        from scripts.backtest_runner import prepare_workspace, WorkspaceError, REPO_ROOT
        candidates=[REPO_ROOT,REPO_ROOT/'subdir', Path.home(),Path.home()/'openInvest',*[Path(s)for s in sys.argv[1:]]]
        for target in candidates:
            try: prepare_workspace(target,reset=True)
            except WorkspaceError: continue
            raise AssertionError(target)
    """,
        fake,
        fake / "inside",
        unrelated,
        tmp_path,
        alias,
        alias / "nested",
    )
    assert keep.read_text() == other.read_text() == "untouched"
    assert not (fake / "inside").exists()
    assert not (fake / "nested").exists()


def test_clean_reset_archives_only_a_recognised_workspace(tmp_path):
    fake, managed = tmp_path / "unrelated", tmp_path / "trial"
    boot = "from scripts.backtest_runner import prepare_workspace; from pathlib import Path; import sys; prepare_workspace(Path(sys.argv[1]),reset=True)"
    child(fake, boot, managed)
    (managed / "db" / "simulated.log").write_text("old experiment")
    child(fake, boot, managed)
    (prior,) = list(tmp_path.glob("trial.previous-*"))
    assert (prior / "db" / "simulated.log").read_text() == "old experiment"
    assert not (managed / "db" / "simulated.log").exists()
    assert (managed / "memory" / "portfolio.md").is_file()


@pytest.mark.parametrize("kind", ["symlink", "hardlink", "dotenv"])
def test_aliased_file_inside_marked_root_is_not_accepted(tmp_path, kind):
    marker = tmp_path / "protected"
    marker.write_text("before")
    managed = tmp_path / "owned"
    root = tmp_path / "live"
    boot = "from pathlib import Path; import sys; from scripts.backtest_runner import prepare_workspace; prepare_workspace(Path(sys.argv[1]))"
    child(root, boot, managed)
    candidate = managed / "db" / "market_data.db"
    if kind == "symlink":
        candidate.symlink_to(marker)
    elif kind == "hardlink":
        candidate.hardlink_to(marker)
    else:
        (managed / ".env").write_text("TEST=1")
    fail = child(root, boot, managed, ok=False)
    assert "WorkspaceError" in fail.stderr and marker.read_text() == "before"


def test_output_escape_and_missing_trust_do_not_touch_production(tmp_path):
    root, active = tmp_path / "other", tmp_path / "test"
    child(
        root,
        """
        import sys
        from pathlib import Path
        from scripts.backtest_runner import output_in_workspace, prepare_workspace, WorkspaceError
        r=prepare_workspace(Path(sys.argv[1]))
        for path in [r/'db/replay.jsonl',r/'memory/user.md', r.parent/'outside.json',r/'../write.txt',r/'.env']:
            try:output_in_workspace(path)
            except WorkspaceError:continue
            raise AssertionError(path)
    """,
        active,
    )
    assert not (tmp_path / "outside.json").exists()


def test_resume_only_skips_completed_work_without_price_or_model(tmp_path):
    root, active = tmp_path / "live", tmp_path / "test"
    child(
        root,
        """
        import sys
        from pathlib import Path
        from scripts.backtest_runner import prepare_workspace
        r=prepare_workspace(Path(sys.argv[1]))
        from scripts.backtest_committee import run_one_day
        from scripts.backtest_market import DataUnavailable
        out=r/'memory/.backtest/2026-01-05'
        out.mkdir(parents=True)
        (out/'AAPL.md').write_text('old result')
        assert run_one_day('2026-01-05',['AAPL'])['verdicts']=={'AAPL':{'skipped':True}}
        try:run_one_day('2026-01-05',['AAPL','GC=F'])
        except DataUnavailable:pass
        else:raise AssertionError('partial resume must still verify its market evidence')
        assert not (r/'db/market_data.db').exists()
    """,
        active,
    )
    assert not root.exists()


def test_separate_workers_cannot_share_roots(tmp_path):
    base = tmp_path / "original"
    env = {**os.environ, "INVEST_HOME": str(base)}
    env.pop("OPENINVEST_BACKTEST_ROOT", None)
    task = """
import sys
from pathlib import Path
from scripts.backtest_runner import prepare_workspace
root = prepare_workspace(Path(sys.argv[1]))
from openinvest.db.market_store import MarketStore
from openinvest.core.memory_store import MemoryStore
store = MarketStore()
store.save_generic_price('SIM', '2026-01-05', float(sys.argv[2]))
assert MemoryStore().root == root / 'memory'
print(root.name, store.get_latest_price('SIM'))
"""
    procs = [
        subprocess.Popen(
            [sys.executable, "-B", "-c", task, str(tmp_path / tag), str(price)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        for tag, price in (("case_A", 100), ("case_B", 200))
    ]
    for p, expected in zip(procs, ("case_A 100.0", "case_B 200.0"), strict=True):
        out, err = p.communicate(timeout=60)
        assert p.returncode == 0, err
        assert out.strip() == expected
    assert not base.exists()


def test_concurrent_boot_selects_one_workspace_without_switching(tmp_path):
    child(
        tmp_path / "unused",
        """
        from concurrent.futures import ThreadPoolExecutor
        from pathlib import Path
        from scripts.backtest_runner import WorkspaceError,prepare_workspace,require_workspace
        import sys,threading
        gate=threading.Barrier(2)
        def attempt(folder):
            gate.wait(timeout=5)
            try:
                return prepare_workspace(Path(folder))
            except WorkspaceError:
                return None
        with ThreadPoolExecutor(max_workers=2) as pool:
            results=list(pool.map(attempt,sys.argv[1:]))
        assert results.count(None)==1
        bound = require_workspace()
        assert bound in results
        from openinvest.db.market_store import DB_PATH
        assert Path(DB_PATH) == bound/'db/market_data.db'
        assert not Path(sys.argv[1+results.index(None)]).exists()
    """,
        tmp_path / "case1",
        tmp_path / "case2",
    )


def test_legacy_studies_cannot_be_used_for_validation_or_migrated_in_place(tmp_path):
    child(
        tmp_path / "outside",
        """
        from pathlib import Path
        import sys
        from scripts.backtest_runner import prepare_workspace
        source=prepare_workspace(Path(sys.argv[1]))
        (source/'training_summary.json').write_text('{"best_reward": 99}')
    """,
        tmp_path / "training",
    )
    proc = child(
        tmp_path / "outside",
        """
        from pathlib import Path
        import sys
        from scripts.holdout_validate import run_holdout
        run_holdout(Path(sys.argv[1]),Path(sys.argv[2]))
    """,
        tmp_path / "training",
        tmp_path / "holdout",
        ok=False,
    )
    assert "requires a strict study" in proc.stderr
    assert (tmp_path / "training" / "training_summary.json").read_text() == '{"best_reward": 99}'
    assert not (tmp_path / "training" / "optuna_study.db").exists()


def test_no_cross_workspace_seed_or_unvalidated_resume(tmp_path):
    child(
        tmp_path / "original",
        """
        from scripts.backtest_runner import prepare_workspace,require_workspace,WorkspaceError
        from pathlib import Path
        import sys
        ws=prepare_workspace(Path(sys.argv[1]))
        try:prepare_workspace(Path(sys.argv[2]))
        except WorkspaceError:pass
        else:raise AssertionError('second root unexpectedly accepted')
        assert require_workspace()==ws
        (ws/'db'/'market_data.db').symlink_to(ws.parent/'outside.sqlite')
        try:require_workspace()
        except WorkspaceError:pass
        else:raise AssertionError("DB symlink not caught")
    """,
        tmp_path / "owned",
        tmp_path / "other",
    )
    assert not (tmp_path / "other").exists()


def test_importing_historical_entrypoints_never_opens_an_unbound_data_root(tmp_path):
    sentinel = tmp_path / "forbidden"
    child(
        sentinel,
        """
        import os, sys
        from pathlib import Path
        root = Path(os.environ['INVEST_HOME'])
        seen=[]
        def check(event, args):
            if event in ('open', 'sqlite3.connect', 'os.mkdir') and isinstance(args[0], str):
                if Path(args[0]).is_relative_to(root):
                    seen.append(args[0])
        sys.addaudithook(check)
        from scripts import backtest_committee, run_walk_forward, holdout_validate, rl_train
        assert 'openinvest.paths' not in sys.modules
        from scripts.backtest_runner import WorkspaceError
        try:
            backtest_committee.run_one_day('2026-01-05', ['SIM'])
        except WorkspaceError:
            pass
        else:
            raise AssertionError("unguarded historical committee")
        assert not seen, seen
        """,
    )
    assert not sentinel.exists()
