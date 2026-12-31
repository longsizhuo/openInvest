"""Offline hub snapshot contract. Only synthetic roots and deliberately tiny archives."""
from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import json
import os
import sqlite3
import sys
import tarfile
from pathlib import Path

import pytest

import scripts.snapshot as snap
from openinvest.core.memory_store import MemoryStore
from openinvest.db.trades_db import TradesDB


# ============ 测试辅助 ============

def _seed_source(mem: Path, db: Path) -> None:
    """造一份假 hub 权威状态：tier1 文件 + .state 目录 + trades.db(WAL) + tier2 目录。"""
    mem.mkdir(parents=True, exist_ok=True)
    (mem / "portfolio.md").write_text(
        "---\nschema_version: 2\ncash: {AUD: 5000}\nholdings: "
        "[{symbol: NDQ.AX, kind: etf, units: 10, avg_cost: 130, cost_currency: AUD}]\n"
        "ledger_idempotency_keys: [test-key]\n---\n# synthetic\n", encoding="utf-8",
    )
    store = MemoryStore(root=mem)
    store.append_history({"action": "deposit", "currency": "AUD", "amount": 6300})
    store.append_history({"action": "buy", "symbol": "NDQ.AX", "units": 10, "price": 130})
    (mem / "user.md").write_text("# user\nrisk: Balanced\n", encoding="utf-8")
    (mem / "strategy.md").write_text("# strategy\n", encoding="utf-8")
    (mem / "MEMORY.md").write_text("# memory index\n", encoding="utf-8")
    # .state（幂等去重键也住这儿——paydays_applied / processed_emails）
    state = mem / ".state"
    state.mkdir()
    (state / "paydays_applied.json").write_text('["2026-06"]', encoding="utf-8")
    # tier2 历史目录
    comm = mem / ".committee"
    comm.mkdir()
    (comm / "NDQ.AX.json").write_text('{"verdict": "BUY"}', encoding="utf-8")
    # trades.db（WAL）—— 写一笔，模拟九个月交易史里的一条
    db.mkdir(parents=True, exist_ok=True)
    with TradesDB(db_path=str(db / "trades.db")) as tdb:
        tid = tdb.record_trade(symbol="NDQ.AX", direction="BUY", units=10.0, price=130.0, cost_currency="AUD")
        assert tdb.patch_status(tid, "executed")


@pytest.fixture
def hub(tmp_path, monkeypatch):
    """把 snapshot 的 MEMORY_ROOT / DB_ROOT 指到临时 hub，清掉远端客户端守卫。"""
    mem = tmp_path / "src" / "memory"
    db = tmp_path / "src" / "db"
    _seed_source(mem, db)
    monkeypatch.setattr(snap, "MEMORY_ROOT", mem)
    monkeypatch.setattr(snap, "DB_ROOT", db)
    monkeypatch.delenv("INVEST_API_BASE", raising=False)
    return mem, db


def _do_snapshot(out: Path) -> None:
    snap.cmd_snapshot(argparse.Namespace(out=str(out)))


def _do_restore(in_file: Path, target: Path, force: bool = False) -> None:
    snap.cmd_restore(
        argparse.Namespace(in_file=str(in_file), target=str(target), force=force)
    )


def _read_manifest(tar_path: Path) -> dict:
    with tarfile.open(tar_path, "r:gz") as t:
        name = next(n for n in t.getnames() if n.endswith("manifest.json"))
        return json.loads(t.extractfile(name).read())


def _rewrite(path, *, change=None, omit=None, extra=None, substitute=None, rewrite_manifest=None):
    """Mutate one member while preserving v2 ordering. Never extract test archives here."""
    with tarfile.open(path, "r:gz") as tar:
        records = [(info, tar.extractfile(info).read() if info.isfile() else b"") for info in tar]
    with tarfile.open(path, "w:gz") as tar:
        for entry, value in records:
            if entry.name == omit:
                continue
            if entry.name == change:
                value = substitute if substitute is not None else bytes([value[0] ^ 1]) + value[1:]
            if entry.name == "manifest.json" and rewrite_manifest:
                value = rewrite_manifest(json.loads(value))
            entry.size = len(value)
            tar.addfile(entry, io.BytesIO(value))
        if extra:
            tar.addfile(extra, io.BytesIO(b""))


def _files(root):
    return {f.relative_to(root).as_posix(): f.read_bytes() if f.is_file() else None
            for f in root.rglob("*")}


def _reject(archive, target, capsys):
    before = _files(target)
    capsys.readouterr()
    with pytest.raises(SystemExit) as failure:
        _do_restore(archive, target, force=True)
    assert failure.value.code == 1
    data = json.loads(capsys.readouterr().out)
    assert data["status"] == "error"
    assert before == _files(target)
    return data["error"]


@pytest.fixture
def archive(hub, tmp_path, capsys):
    path = tmp_path / "snap.tar.gz"
    _do_snapshot(path)
    capsys.readouterr()
    return path


@pytest.fixture
def existing(tmp_path):
    target = tmp_path / "existing"
    _seed_source(target / "memory", target / "db")
    (target / "memory/portfolio.md").write_bytes(b"previous portfolio")
    (target / "memory/portfolio_history.jsonl").write_bytes(b'{"action":"deposit","amount":5}\n')
    (target / "memory/.state/previous").write_bytes(b"do not silently lose")
    (target / "keep.txt").write_text("unmanaged", encoding="utf-8")
    return target
# ============ 测试 ============

class TestSnapshotRoundTrip:
    def test_round_trip_tier1_bytes_and_trades(self, hub, tmp_path, capsys):
        mem, _ = hub
        out = tmp_path / "snap.tar.gz"
        _do_snapshot(out)
        snap_out = json.loads(capsys.readouterr().out)
        assert snap_out["status"] == "ok"
        assert out.is_file()

        target = tmp_path / "target"
        _do_restore(out, target)
        restore_out = json.loads(capsys.readouterr().out)
        assert restore_out["status"] == "ok"  # 无 sha 告警
        assert not restore_out["warnings"]

        # tier1 文本文件字节一致
        for name in ("portfolio.md", "portfolio_history.jsonl", "user.md", "strategy.md", "MEMORY.md"):
            assert (target / "memory" / name).read_bytes() == (mem / name).read_bytes()
        # .state 子目录还原
        assert (target / "memory" / ".state" / "paydays_applied.json").read_text(
            encoding="utf-8"
        ) == '["2026-06"]'
        # tier2 历史目录还原
        assert (target / "memory" / ".committee" / "NDQ.AX.json").is_file()
        # trades.db：online-backup 后字节不必相同，但数据要在且一致
        restored = MemoryStore(root=target / "memory")
        assert restored.read("portfolio").metadata["ledger_idempotency_keys"] == ["test-key"]
        history = restored.read_history()
        assert [r["action"] for r in history] == ["deposit", "buy"]
        assert history[0]["amount"] - history[1]["units"] * history[1]["price"] == 5000
        assert restored.read("portfolio").metadata["cash"]["AUD"] == 5000
        with TradesDB(db_path=str(target / "db" / "trades.db")) as ledger:
            rows = ledger.list_trades(limit=10)
        assert len(rows) == 1
        assert rows[0]["symbol"] == "NDQ.AX"
        assert rows[0]["units"] == pytest.approx(10.0)
        assert rows[0]["units"] == history[1]["units"]
        assert rows[0]["status"] == "executed"
        assert rows[0]["price"] == history[1]["price"]
        assert rows[0]["cost_currency"] == "AUD"

    def test_manifest_fields_complete(self, hub, tmp_path, capsys):
        out = tmp_path / "snap.tar.gz"
        _do_snapshot(out)
        capsys.readouterr()

        m = _read_manifest(out)
        assert m["schema_version"] == snap.SCHEMA_VERSION == 2
        for key in ("memory/portfolio_history.jsonl", "memory/.state/paydays_applied.json",
                    "memory/.committee/NDQ.AX.json", "db/trades.db"):
            assert len(m["members"][key]["sha256"]) == 64
        assert m["tier1_files"]["portfolio_history.jsonl"] == m["members"]["memory/portfolio_history.jsonl"]
        assert "manifest_sha256" in m
        # tier1 文件带 sha256
        assert "portfolio.md" in m["tier1_files"]
        assert "sha256" in m["tier1_files"]["portfolio.md"]
        # tier1 sqlite 带 sha256
        assert "trades.db" in m["tier1_sqlite"]
        assert "sha256" in m["tier1_sqlite"]["trades.db"]
        # tier2 目录记数
        assert ".committee" in m["tier2_dirs"]
        # env keys 列表（名字不含值）
        assert isinstance(m["env_keys_needed"], list)

    def test_corrupted_copy_never_installs(self, hub, tmp_path, capsys):
        out = tmp_path / "snap.tar.gz"
        _do_snapshot(out)
        _rewrite(out, change="memory/portfolio.md")
        target = tmp_path / "new"
        _reject(out, target, capsys)
        assert not target.exists()

    def test_force_guard_refuses_existing_ledger(self, hub, tmp_path, capsys):
        out = tmp_path / "snap.tar.gz"
        _do_snapshot(out)
        capsys.readouterr()

        target = tmp_path / "target"
        # 目标已有真账本——无 --force 必须拒绝覆盖
        (target / "memory").mkdir(parents=True)
        (target / "memory" / "portfolio.md").write_text("# existing real ledger\n",
                                                         encoding="utf-8")
        with pytest.raises(SystemExit):
            _do_restore(out, target, force=False)
        capsys.readouterr()  # 丢掉 _die 输出

        # 加 --force 才放行
        _do_restore(out, target, force=True)
        restore_out = json.loads(capsys.readouterr().out)
        assert restore_out["status"] == "ok"


@pytest.mark.parametrize("key", [
    "memory/portfolio.md", "memory/portfolio_history.jsonl", "db/trades.db",
    "memory/.state/paydays_applied.json", "memory/.committee/NDQ.AX.json",
])
@pytest.mark.parametrize("how", ["omit", "change"])
def test_force_still_checks_every_declared_file(archive, existing, capsys, key, how):
    _rewrite(archive, **{how: key})
    _reject(archive, existing, capsys)


@pytest.mark.parametrize("kind", ["v1", "legacy-layout", "future", "duplicate-json", "malformed", "missing"])
def test_manifest_and_legacy_packages(archive, existing, capsys, kind):
    if kind == "legacy-layout":
        with tarfile.open(archive, "w:gz") as tar:
            folder = tarfile.TarInfo(".")
            folder.type = tarfile.DIRTYPE
            tar.addfile(folder)
            data = b'{"schema_version":1}'
            entry = tarfile.TarInfo("./manifest.json")
            entry.size = len(data)
            tar.addfile(entry, io.BytesIO(data))
    elif kind == "missing":
        _rewrite(archive, omit="manifest.json")
    else:
        changes = {"v1": b'{"schema_version":1}', "future": b'{"schema_version":9}',
                   "duplicate-json": b'{"a":1,"a":2}', "malformed": b"not-json"}
        _rewrite(archive, change="manifest.json", substitute=changes[kind])
    reason = _reject(archive, existing, capsys)
    if kind in ("legacy-layout", "v1"):
        assert "v1" in reason


@pytest.mark.parametrize("key,invalid", [
    ("db/trades.db", b"not sqlite"),
    ("memory/portfolio.md", b"broken document"),
    ("memory/portfolio.md", b"---\ncash: {CNY: .nan}\nholdings: []\n---\n"),
    ("memory/portfolio_history.jsonl", b'{"quantity":1}\n{"partial":'),
    ("memory/portfolio_history.jsonl", b'{"amount":NaN}\n'),
    ("memory/portfolio_history.jsonl", b'{"amount":1e999}\n'),
    ("memory/portfolio_history.jsonl", b'{"x":1,"x":2}\n'),
])
def test_bad_structure_rejected_even_with_recomputed_manifest(archive, existing, capsys, key, invalid):
    def encode(doc):
        doc.pop("manifest_sha256")
        doc["members"][key] = {"sha256": hashlib.sha256(invalid).hexdigest(), "bytes": len(invalid)}
        doc.update(snap._summary(doc["members"]))
        return snap._manifest_bytes(doc)

    _rewrite(archive, change=key, substitute=invalid, rewrite_manifest=encode)
    _reject(archive, existing, capsys)


@pytest.mark.parametrize("tail", [1, 8, 91])
def test_truncated_gzip_does_not_publish(archive, existing, capsys, tail):
    archive.write_bytes(archive.read_bytes()[:-tail])
    _reject(archive, existing, capsys)


def test_valid_force_replaces_owned_tree_only(archive, existing, hub):
    _do_restore(archive, existing, force=True)
    assert (existing / "keep.txt").read_bytes() == b"unmanaged"
    assert _files(existing / "memory") == _files(hub[0])
    with TradesDB(str(existing / "db/trades.db")) as db:
        assert len(db.list_trades()) == 1


@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal"])
def test_sidecar_and_partial_target_protection(archive, tmp_path, capsys, suffix):
    target = tmp_path / "partial"
    (target / "db").mkdir(parents=True)
    (target / "db/trades.db").write_bytes(b"previous")
    with pytest.raises(SystemExit):
        _do_restore(archive, target)
    (target / ("db/trades.db" + suffix)).write_bytes(b"active")
    _reject(archive, target, capsys)


def test_uncovered_old_component_refused_even_with_force(archive, existing, capsys):
    (existing / "memory/DREAMS.md").write_text("belongs to another hub", encoding="utf-8")
    _reject(archive, existing, capsys)


@pytest.mark.parametrize("name", [
    "memory/portfolio_history.jsonl", "memory/portfolio.md", "db/trades.db",
])
def test_missing_source_is_not_fabricated(hub, tmp_path, name):
    (hub[0].parent / name).unlink()
    out = tmp_path / "new.tar.gz"
    with pytest.raises(SystemExit):
        _do_snapshot(out)
    assert not out.exists()


def test_explicit_empty_ledger_roundtrips(tmp_path, monkeypatch):
    src = tmp_path / "empty"
    mem = src / "memory"
    mem.mkdir(parents=True)
    (mem / "portfolio.md").write_text("---\ncash: {}\nholdings: []\n---\n", encoding="utf-8")
    (mem / "portfolio_history.jsonl").touch()
    with TradesDB(str(src / "db/trades.db")):
        pass
    monkeypatch.setattr(snap, "MEMORY_ROOT", mem)
    monkeypatch.setattr(snap, "DB_ROOT", src / "db")
    monkeypatch.delenv("INVEST_API_BASE", raising=False)
    archive = tmp_path / "new.tar.gz"
    _do_snapshot(archive)
    restored = tmp_path / "restored"
    _do_restore(archive, restored)
    assert (restored / "memory/portfolio_history.jsonl").read_bytes() == b""


def test_wal_and_optional_db_with_nested_state(hub, tmp_path, capsys):
    memory, db = hub
    (memory / ".state/nested/empty").mkdir(parents=True)
    (memory / ".state/nested/state.bin").write_bytes(b"\x00\x01")
    with sqlite3.connect(db / "insights.db") as con:
        con.execute("CREATE TABLE insights(id INTEGER PRIMARY KEY, body TEXT)")
        con.execute("INSERT INTO insights VALUES (1, 'synthetic')")
    con.close()
    out = tmp_path / "wal.tar.gz"
    with TradesDB(str(db / "trades.db")) as open_db:
        open_db.conn.execute("PRAGMA wal_autocheckpoint=0")
        open_db.record_trade(symbol="PAPER", direction="SELL", units=2, price=133, cost_currency="AUD")
        assert (db / "trades.db-wal").stat().st_size > 0
        _do_snapshot(out)
    target = tmp_path / "copy"
    _do_restore(out, target)
    assert _files(target / "memory") == _files(memory)
    with TradesDB(str(target / "db/trades.db")) as restored:
        assert {r["symbol"] for r in restored.list_trades()} == {"NDQ.AX", "PAPER"}
    with sqlite3.connect(target / "db/insights.db") as con:
        assert con.execute("SELECT body FROM insights").fetchone()[0] == "synthetic"
    con.close()
    _rewrite(out, change="db/insights.db")
    _reject(out, target, capsys)


@pytest.mark.parametrize("name", [
    "../outside", "/tmp/unrelated", "memory/../outside", "C:/outside", "memory/.state/a\\b",
    "memory/.state/../portfolio.md", "memory/.env", "memory/.state/.env.bak",
    "db/trades.db-shm", "db/other.db", "memory/unknown", "memory/.state/./alias",
])
def test_even_checksummed_unmanaged_paths_rejected(archive, tmp_path, existing, capsys, name):
    def changed(doc):
        doc.pop("manifest_sha256")
        doc["members"][name] = {"sha256": hashlib.sha256(b"").hexdigest(), "bytes": 0}
        return snap._manifest_bytes(doc)

    _rewrite(archive, extra=tarfile.TarInfo(name), rewrite_manifest=changed)
    assert "路径" in _reject(archive, existing, capsys)
    assert not (tmp_path / "outside").exists()


@pytest.mark.parametrize("link_type", [tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.FIFOTYPE])
def test_nonregular_members_rejected(archive, existing, capsys, link_type):
    name = "memory/.state/placeholder"
    def changed(doc):
        doc.pop("manifest_sha256")
        doc["members"][name] = {"sha256": hashlib.sha256(b"").hexdigest(), "bytes": 0}
        return snap._manifest_bytes(doc)

    item = tarfile.TarInfo(name)
    item.type = link_type
    if link_type != tarfile.FIFOTYPE:
        item.linkname = "memory/portfolio.md"
    _rewrite(archive, extra=item, rewrite_manifest=changed)
    _reject(archive, existing, capsys)


def test_duplicates_refused_even_for_valid_paths(archive, existing, capsys):
    _rewrite(archive, extra=tarfile.TarInfo("memory/portfolio.md"))
    assert "重复" in _reject(archive, existing, capsys)


@pytest.mark.skipif(os.name == "nt", reason="POSIX link fixtures")
def test_links_in_source_and_output_cannot_escape(hub, archive, tmp_path):
    canary = tmp_path / "outside"
    canary.write_bytes(b"unchanged")
    out = tmp_path / "second.tar.gz"
    (hub[0] / ".state/link").symlink_to(canary)
    with pytest.raises(SystemExit):
        _do_snapshot(out)
    assert not out.exists()
    (hub[0] / ".state/link").unlink()
    out.symlink_to(canary)
    with pytest.raises(SystemExit):
        _do_snapshot(out)
    assert canary.read_bytes() == b"unchanged"
    link = tmp_path / "archive-link"
    link.symlink_to(archive)
    with pytest.raises(SystemExit):
        _do_restore(link, tmp_path / "refused")
    assert not (tmp_path / "refused").exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX link fixtures")
@pytest.mark.parametrize("alias", ["parent", "target", "memory", "db", "leaf", "hardlink"])
def test_never_follows_target_links(archive, tmp_path, capsys, alias):
    destination = tmp_path / "target"
    outside = tmp_path / "outside"
    outside.mkdir()
    canary = outside / "sentinel"
    canary.write_bytes(b"protect")
    if alias in ("parent", "target"):
        destination.symlink_to(outside, target_is_directory=True)
        if alias == "parent":
            destination = destination / "child"
    elif alias in ("memory", "db"):
        destination.mkdir()
        (destination / alias).symlink_to(outside, target_is_directory=True)
    else:
        (destination / "memory").mkdir(parents=True)
        path = destination / "memory/portfolio.md"
        if alias == "leaf":
            path.symlink_to(canary)
        else:
            os.link(canary, path)
    _reject(archive, destination, capsys)
    assert _files(outside) == {"sentinel": b"protect"}


def test_output_cannot_clobber_a_source_or_prior_archive(archive, hub):
    protected = [hub[0] / "portfolio.md", hub[1] / "trades.db", archive]
    for p in protected:
        original = p.read_bytes()
        with pytest.raises(SystemExit):
            _do_snapshot(p)
        assert original == p.read_bytes()
    with pytest.raises(SystemExit):
        _do_snapshot(hub[0] / "nested/out.tar.gz")
    assert not (hub[0] / "nested").exists()


def test_reject_client_and_conflicting_roots(archive, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("INVEST_API_BASE", "https://invalid.example")
    with pytest.raises(SystemExit):
        _do_snapshot(tmp_path / "new.tar.gz")
    _reject(archive, tmp_path / "refused", capsys)
    monkeypatch.delenv("INVEST_API_BASE")
    monkeypatch.setattr(snap, "DB_ROOT", tmp_path / "other/db")
    with pytest.raises(SystemExit):
        _do_snapshot(tmp_path / "other.tar.gz")


def test_restore_defaults_to_data_home_not_code(archive, tmp_path, monkeypatch):
    code, data = tmp_path / "checkout", tmp_path / "home"
    code.mkdir()
    monkeypatch.setattr(snap, "REPO_ROOT", code)
    monkeypatch.setattr(snap, "MEMORY_ROOT", data / "memory")
    monkeypatch.setattr(snap, "DB_ROOT", data / "db")
    monkeypatch.setattr(sys, "argv", ["snapshot", "restore", "--in", str(archive)])
    snap.main()
    assert (data / "memory/portfolio_history.jsonl").exists()
    assert (data / "db/trades.db").exists()
    assert not list(code.iterdir())


@pytest.mark.parametrize("source", ["history", "state", "wal", "backup_error"])
def test_capture_refuses_interleaved_change_or_backup_failure(hub, tmp_path, monkeypatch, source):
    mem, db = hub
    original = snap._sqlite_online_backup

    def changed(src, dst):
        original(src, dst)
        if source == "history":
            MemoryStore(root=mem).append_history({"action": "withdraw", "amount": 1})
        elif source == "state":
            (mem / ".state/late.json").write_text("{}", encoding="utf-8")
        elif source == "wal":
            with sqlite3.connect(db / "trades.db") as con:
                con.execute("UPDATE trades SET price=140")
            con.close()
        else:
            raise OSError("simulated backup failure")

    monkeypatch.setattr(snap, "_sqlite_online_backup", changed)
    out = tmp_path / "refused.tar.gz"
    with pytest.raises(SystemExit):
        _do_snapshot(out)
    assert not out.exists()


def test_change_to_target_while_staging_is_not_overwritten(archive, existing, monkeypatch):
    original = snap._unpack
    late = existing / "memory/portfolio_history.jsonl"

    def changed(src, stage):
        doc = original(src, stage)
        late.write_bytes(b'{"action":"buy","amount":7}\n')
        return doc

    monkeypatch.setattr(snap, "_unpack", changed)
    with pytest.raises(SystemExit):
        _do_restore(archive, existing, True)
    assert late.read_bytes() == b'{"action":"buy","amount":7}\n'
    assert (existing / "memory/portfolio.md").read_bytes() == b"previous portfolio"


@pytest.mark.parametrize("failed", ["db/trades.db", "memory/.state", "memory/portfolio_history.jsonl"])
def test_publish_failure_rolls_back_every_managed_file(archive, existing, capsys, monkeypatch, failed):
    replace = os.replace

    def fail_once(src, dst):
        if Path(dst) == existing / failed and "staged" in Path(src).parts:
            raise OSError("injected install failure")
        return replace(src, dst)

    monkeypatch.setattr(snap.os, "replace", fail_once)
    assert "injected install failure" in _reject(archive, existing, capsys)
    assert not list(existing.parent.glob(".openinvest-restore-*"))


def test_double_failure_preserves_rollback_directory(archive, existing, capsys, monkeypatch):
    replace = os.replace

    def fail_both(src, dst):
        if Path(dst) == existing / "memory/portfolio.md":
            raise OSError("write and roll back both failed")
        return replace(src, dst)

    monkeypatch.setattr(snap.os, "replace", fail_both)
    with pytest.raises(SystemExit):
        _do_restore(archive, existing, True)
    error = json.loads(capsys.readouterr().out)["error"]
    recovery, = existing.parent.glob(".openinvest-restore-*")
    assert "回滚未完成" in error and str(recovery) in error
    previous = recovery / "previous/memory/portfolio.md"
    assert previous.read_bytes() == b"previous portfolio"
    with pytest.raises(SystemExit):
        _do_restore(archive, existing, True)
    assert previous.read_bytes() == b"previous portfolio"


def test_failed_archive_publish_does_not_leave_partial_file(hub, tmp_path, monkeypatch):
    path = tmp_path / "failed.tar.gz"

    def interrupted(*args):
        raise OSError("storage full")

    monkeypatch.setattr(snap.os, "link", interrupted)
    with pytest.raises(SystemExit):
        _do_snapshot(path)
    assert not path.exists()


def test_even_well_formed_gzip_requires_full_tar_terminator(archive, existing, capsys):
    # Gzip CRC still matches, and all files are present. Remove just the tar end blocks.
    with tarfile.open(archive, "r:gz") as tar:
        last = tar.getmembers()[-1]
        end = last.offset_data + ((last.size + 511) // 512) * 512
    raw = gzip.decompress(archive.read_bytes())
    archive.write_bytes(gzip.compress(raw[:end]))
    _reject(archive, existing, capsys)


def test_capture_cannot_certify_a_corrupted_staged_copy(hub, tmp_path, monkeypatch):
    real = snap.shutil.copyfile

    def corrupt(src, dst, *args, **kwargs):
        result = real(src, dst, *args, **kwargs)
        if Path(src).name == "user.md":
            Path(dst).write_bytes(Path(dst).read_bytes().replace(b"user", b"USER"))
        return result

    monkeypatch.setattr(snap.shutil, "copyfile", corrupt)
    path = tmp_path / "rejected.tar.gz"
    with pytest.raises(SystemExit):
        _do_snapshot(path)
    assert not path.exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX link fixture")
def test_missing_parent_replaced_by_symlink_during_staging(archive, tmp_path, monkeypatch, capsys):
    original = snap._unpack
    outside = tmp_path / "outside"
    outside.mkdir()
    parent = tmp_path / "fresh-parent"

    def redirect(src, stage):
        doc = original(src, stage)
        parent.symlink_to(outside, target_is_directory=True)
        return doc

    monkeypatch.setattr(snap, "_unpack", redirect)
    _reject(archive, parent / "hub", capsys)
    assert not list(outside.iterdir())


def test_required_history_cannot_be_dropped_from_both_archive_and_index(archive, existing, capsys):
    def remove_history(doc):
        doc.pop("manifest_sha256")
        del doc["members"]["memory/portfolio_history.jsonl"]
        doc.update(snap._summary(doc["members"]))
        return snap._manifest_bytes(doc)

    _rewrite(archive, omit="memory/portfolio_history.jsonl", rewrite_manifest=remove_history)
    assert "必需" in _reject(archive, existing, capsys)


def test_corrupt_manifest_checksum_stops_before_install(archive, existing, capsys):
    def tamper(doc):
        doc["host"] = "different"
        return json.dumps(doc).encode()

    _rewrite(archive, rewrite_manifest=tamper)
    assert "校验" in _reject(archive, existing, capsys)


def test_active_ledger_lock_during_restore(archive, existing, capsys):
    if os.name == "nt":
        pytest.skip("Windows may retain unlocked sidecars")
    (existing / "memory/portfolio.md.lock").touch()
    _reject(archive, existing, capsys)


def test_missing_space_does_not_publish(archive, existing, capsys, monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(snap.shutil, "disk_usage", lambda path: SimpleNamespace(free=0))
    assert "容量不足" in _reject(archive, existing, capsys)


def test_uninitialized_target_creation_error_leaves_no_new_directories(archive, tmp_path, monkeypatch, capsys):
    target = tmp_path / "absent" / "new"

    def fail(*args):
        raise OSError("simulated failure on first publish")

    monkeypatch.setattr(snap.os, "replace", fail)
    _reject(archive, target, capsys)
    assert not target.parent.exists()



def test_incomplete_tar_writer_cannot_publish_success(hub, tmp_path, monkeypatch):
    real = tarfile.TarFile.add

    def omit_file(tar, name, *args, **kwargs):
        if Path(name).name != "portfolio_history.jsonl":
            return real(tar, name, *args, **kwargs)

    monkeypatch.setattr(tarfile.TarFile, "add", omit_file)
    out = tmp_path / "incomplete.tar.gz"
    with pytest.raises(SystemExit):
        _do_snapshot(out)
    assert not out.exists()


@pytest.mark.parametrize("name", ["insights.db", "trades.db"])
def test_wrong_database_role_not_accepted(hub, tmp_path, name):
    path = hub[1] / name
    if path.exists():
        path.unlink()
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE dummy (item TEXT)")
    db.close()
    with pytest.raises(SystemExit):
        _do_snapshot(tmp_path / "incorrect.tar.gz")


def test_partial_publication_failure_preserves_a_preexisting_empty_root(archive, tmp_path, monkeypatch, capsys):
    empty = tmp_path / "previously-empty"
    empty.mkdir()
    real = os.replace

    def late_failure(src, dst):
        if Path(dst) == empty / "memory/portfolio.md":
            raise OSError("late failure")
        return real(src, dst)

    monkeypatch.setattr(snap.os, "replace", late_failure)
    assert "late failure" in _reject(archive, empty, capsys)
    assert empty.is_dir() and not list(empty.iterdir())


def test_concurrent_creation_cannot_overwrite_another_archive(hub, tmp_path, monkeypatch):
    out = tmp_path / "race.tar.gz"
    publish = os.link

    def concurrent_creation(packed, target):
        Path(target).write_bytes(b"other snapshot")
        return publish(packed, target)

    monkeypatch.setattr(snap.os, "link", concurrent_creation)
    with pytest.raises(SystemExit):
        _do_snapshot(out)
    assert out.read_bytes() == b"other snapshot"


def test_backup_and_restore_file_modes_and_long_names(hub, tmp_path):
    mem, _ = hub
    relative = ".state/" + "nested" * 24
    (mem / relative).write_text("state", encoding="utf-8")
    out = tmp_path / "round trip #1?.tar.gz" if os.name != "nt" else tmp_path / "round trip #1.tar.gz"
    _do_snapshot(out)
    target = tmp_path / "elsewhere" / "hub #2"
    _do_restore(out, target)
    assert (target / "memory" / relative).read_bytes() == b"state"
    if os.name == "posix":
        for f in (out, target / "memory" / relative, target / "db/trades.db"):
            assert not f.stat().st_mode & 0o077


def test_snapshot_while_source_is_locked(hub, tmp_path):
    if os.name == "nt":
        pytest.skip("Windows may retain unlocked sidecars")
    (hub[0] / "portfolio_history.jsonl.lock").touch()
    with pytest.raises(SystemExit):
        _do_snapshot(tmp_path / "busy.tar.gz")



@pytest.mark.parametrize("phase", ["old", "new", "new-root"])
def test_rename_applied_before_error_can_still_roll_back(archive, existing, tmp_path, monkeypatch, capsys, phase):
    """An exception can arrive after rename but before a caller records success."""
    target = tmp_path / "brand-new" if phase == "new-root" else existing
    real = os.replace

    def lost_ack(src, dst):
        result = real(src, dst)
        if ((phase == "old" and Path(src) == target / "memory/portfolio.md")
                or (phase == "new" and Path(dst) == target / "memory/.state" and "staged" in Path(src).parts)
                or (phase == "new-root" and Path(dst) == target)):
            raise OSError("rename returned late failure")
        return result

    monkeypatch.setattr(snap.os, "replace", lost_ack)
    assert "rename returned late failure" in _reject(archive, target, capsys)
    assert not list(tmp_path.glob(".openinvest-restore-*"))
    if phase == "new-root":
        assert not target.exists()


def test_failure_to_clean_up_does_not_claim_the_restore_was_rolled_back(archive, existing, monkeypatch, capsys):
    cleanup = snap.shutil.rmtree

    def denied(path, *args, **kwargs):
        if Path(path).name.startswith(".openinvest-restore-"):
            raise OSError("cleanup failed")
        return cleanup(path, *args, **kwargs)

    monkeypatch.setattr(snap.shutil, "rmtree", denied)
    with pytest.raises(SystemExit):
        _do_restore(archive, existing, True)
    error = json.loads(capsys.readouterr().out)
    assert error["status"] == "error" and "目标已更新" in error["error"]
    assert len(MemoryStore(root=existing / "memory").read_history()) == 2
    work, = existing.parent.glob(".openinvest-restore-*")
    assert (work / "previous/memory/portfolio.md").read_bytes() == b"previous portfolio"


def test_blank_target_cannot_implicitly_select_current_data_root(archive, hub, capsys):
    before = _files(hub[0].parent)
    with pytest.raises(SystemExit):
        snap.cmd_restore(argparse.Namespace(in_file=str(archive), target="", force=True))
    assert json.loads(capsys.readouterr().out)["status"] == "error"
    assert _files(hub[0].parent) == before


def test_unrelated_files_never_packaged_and_synthetic_source_not_changed(hub, tmp_path):
    mem, db = hub
    (mem / "not-a-ledger.txt").write_bytes(b"private placeholder")
    (mem.parent / ".env").write_bytes(b"SYNTHETIC_ONLY=not-a-credential")
    (db / "market_data.db").write_bytes(b"unrelated cache")
    keep = (mem / "portfolio.md", mem / "portfolio_history.jsonl", db / "trades.db")
    before = {path: path.read_bytes() for path in keep}
    out = tmp_path / "scope.tar.gz"
    _do_snapshot(out)
    with tarfile.open(out) as tar:
        assert all(not any(f in name for f in (".env", "not-a-ledger", "market_data")) for name in tar.getnames())
    assert before == {path: path.read_bytes() for path in keep}


# Recovery is safe only once the caller has positive evidence of commit or rollback.
@pytest.mark.parametrize("point", ["rollback-error", "return-before-ack"])
def test_interrupt_at_install_handoff_keeps_all_originals(archive, existing, monkeypatch, point):
    before = _files(existing)
    install, replace = snap._install, os.replace
    denied = []

    def fail_write_and_rollback(src, dst):
        if point == "rollback-error" and Path(dst) == existing / "memory/portfolio.md":
            denied.append(Path(src))
            raise PermissionError("synthetic target became read-only")
        return replace(src, dst)

    def interrupt_handoff(*args, **kwargs):
        try:
            install(*args, **kwargs)
        except (snap._RecoveryRequired, PermissionError) as exc:
            assert point == "rollback-error"
            raise KeyboardInterrupt from exc
        assert point == "return-before-ack"
        raise KeyboardInterrupt

    monkeypatch.setattr(snap.os, "replace", fail_write_and_rollback)
    monkeypatch.setattr(snap, "_install", interrupt_handoff)
    with pytest.raises((KeyboardInterrupt, SystemExit)):
        _do_restore(archive, existing, True)
    assert len(denied) == (2 if point == "rollback-error" else 0)
    work, = existing.parent.glob(".openinvest-restore-*")
    originals = _files(work / "previous")
    assert originals["memory/portfolio.md"] == b"previous portfolio"
    assert originals["db/trades.db"] == before["db/trades.db"]
    combined = {**_files(existing), **originals}
    assert all(combined.get(k) == v for k, v in before.items() if v is not None)
    with pytest.raises(SystemExit):
        _do_restore(archive, existing, True)
    assert _files(work / "previous") == originals


def _trade_table(path, *, omit_ts=False, primary=True):
    with sqlite3.connect(path) as db:
        db.execute(
            "CREATE TABLE trades (" + ("id INTEGER PRIMARY KEY, " if primary else "id INTEGER, ")
            + ("" if omit_ts else "ts TEXT NOT NULL, ")
            + "verdict_id TEXT, symbol TEXT, direction TEXT, units REAL, price REAL, "
            "cost_currency TEXT, note TEXT, status TEXT DEFAULT 'planned')"
        )
    db.close()
    return path.read_bytes()


@pytest.mark.parametrize("invalid", [
    "missing-ts", "no-row-id", "intent-no-id", "intent-bad-id", "unterminated",
    "cash-scalar", "invalid-receipts", "cash-boolean", "duplicate-currency",
])
def test_inoperable_ledger_rejected_at_both_boundaries(hub, archive, existing, tmp_path, capsys, invalid):
    key = "memory/portfolio.md"
    if invalid in ("missing-ts", "no-row-id"):
        key = "db/trades.db"
        payload = _trade_table(tmp_path / "malformed.db", omit_ts=invalid == "missing-ts",
                               primary=invalid != "no-row-id")
    elif invalid in ("intent-no-id", "intent-bad-id", "unterminated"):
        key = "memory/portfolio_history.jsonl"
        payload = {
            "intent-no-id": b'{"action":"delete_holding_intent"}\n',
            "intent-bad-id": b'{"action":"delete_holding_intent","holding_deletion_id":[]}\n',
            "unterminated": b'{"action":"deposit","amount":42}',
        }[invalid]
    else:
        field = {
            "cash-scalar": "cash: broken",
            "invalid-receipts": "cash: {}\nholding_deletion_commits: [null]",
            "cash-boolean": "cash: {CNY: true}",
            "duplicate-currency": "cash: {CNY: 10, cny: 100}",
        }[invalid]
        payload = ("---\nholdings: []\n" + field + "\n---\n").encode()

    # Simulate a fully checksummed v2 archive produced by the previous writer.
    def encode(doc):
        doc.pop("manifest_sha256")
        doc["members"][key] = {"sha256": hashlib.sha256(payload).hexdigest(), "bytes": len(payload)}
        doc.update(snap._summary(doc["members"]))
        return snap._manifest_bytes(doc)

    _rewrite(archive, change=key, substitute=payload, rewrite_manifest=encode)
    _reject(archive, existing, capsys)
    source = hub[0].parent / key
    source.write_bytes(payload)
    out = tmp_path / "invalid-source.tgz"
    with pytest.raises(SystemExit):
        _do_snapshot(out)
    assert not out.exists() and source.read_bytes() == payload


def test_compatible_old_table_and_receipts_remain_usable(hub, tmp_path):
    memory, db = hub
    path = db / "trades.db"
    path.unlink()
    _trade_table(path)
    ledger = MemoryStore(memory)
    ledger.update_fields("portfolio", holding_deletion_commits=["committed"])
    for key in ("committed", "pending"):
        ledger.append_history({"action": "delete_holding", "holding_deletion_id": key})
    out = tmp_path / "compatible.tgz"
    _do_snapshot(out)
    target = tmp_path / "migrated"
    _do_restore(out, target)
    with TradesDB(str(target / "db/trades.db")) as restored:
        assert restored.record_trade("TEST", "BUY", 1, 10) == 1
        assert len(restored.list_trades()) == 1
    store = MemoryStore(target / "memory")
    assert [r["action"] for r in store.read_history()] == ["deposit", "buy", "delete_holding"]
    store.append_history({"action": "deposit", "amount": 4, "currency": "AUD"})
    assert len(store.read_history()) == 4


@pytest.mark.parametrize("bad", ["same-currency", "same-section", "without-rowid"])
def test_refuse_ambiguous_balances_and_non_rowid_trades(hub, archive, existing, tmp_path, capsys, bad):
    key = "memory/portfolio.md"
    if bad == "without-rowid":
        key = "db/trades.db"
        db_path = tmp_path / "nonstandard.db"
        with sqlite3.connect(db_path) as db:
            db.execute(
                "CREATE TABLE trades (id INTEGER PRIMARY KEY, ts TEXT, verdict_id TEXT, "
                "symbol TEXT, direction TEXT, units REAL, price REAL, cost_currency TEXT, "
                "note TEXT, status TEXT, intended_date TEXT, sync_pending INTEGER DEFAULT 0) WITHOUT ROWID"
            )
        db.close()
        payload = db_path.read_bytes()
    elif bad == "same-currency":
        payload = b"---\ncash: {CNY: 10, CNY: 100}\nholdings: []\n---\n"
    else:
        payload = b"---\ncash: {USD: 3}\ncash: {USD: 9}\nholdings: []\n---\n"

    def encode(doc):
        doc.pop("manifest_sha256")
        doc["members"][key] = {"sha256": hashlib.sha256(payload).hexdigest(), "bytes": len(payload)}
        doc.update(snap._summary(doc["members"]))
        return snap._manifest_bytes(doc)

    _rewrite(archive, change=key, substitute=payload, rewrite_manifest=encode)
    _reject(archive, existing, capsys)
    (hub[0].parent / key).write_bytes(payload)
    out = tmp_path / "bad.tgz"
    with pytest.raises(SystemExit):
        _do_snapshot(out)
    assert not out.exists()


@pytest.mark.parametrize("invalid", [False, True])
def test_wal_capture_never_creates_sidecars_at_source(hub, tmp_path, invalid):
    mem, db = hub
    if invalid:
        (mem / "portfolio_history.jsonl").write_bytes(b'{"action":"buy"}')
    assert not list(db.glob("trades.db-*"))
    before = _files(mem.parent)
    out = tmp_path / "offline.tgz"
    if invalid:
        with pytest.raises(SystemExit):
            _do_snapshot(out)
        assert not out.exists()
    else:
        _do_snapshot(out)
    assert _files(mem.parent) == before
    if not invalid:
        _do_restore(out, mem.parent, force=True)
        assert _files(mem) == {k[7:]: v for k, v in before.items() if k.startswith("memory/")}
        with TradesDB(str(db / "trades.db")) as restored:
            assert len(restored.list_trades()) == 1


@pytest.mark.parametrize("damage", ["truncated", "bad-checksum", "garbage", "orphan-shm", "unresolved-journal"])
def test_source_wal_cannot_silently_lose_the_last_commit(hub, tmp_path, damage):
    source = hub[1] / "trades.db"
    base = source.read_bytes()
    wal = source.with_name(source.name + "-wal")
    with sqlite3.connect(source) as db:
        db.execute("PRAGMA wal_autocheckpoint=0")
        for note in ("first", "last"):
            db.execute("UPDATE trades SET note=?", (note,))
            db.commit()
        frames = wal.read_bytes()
    db.close()
    # Recreate the stopped source before a checkpoint, with only the requested
    # damage. A SQLite reader alone can silently accept a shorter WAL prefix.
    source.write_bytes(base)
    if damage == "orphan-shm":
        source.with_name(source.name + "-shm").write_bytes(b"unresolved")
    elif damage == "unresolved-journal":
        source.with_name(source.name + "-journal").write_bytes(b"unresolved")
    else:
        data = {"truncated": frames[:-1], "garbage": b"nonempty invalid WAL",
                "bad-checksum": frames[:-1] + bytes([frames[-1] ^ 1])}
        wal.write_bytes(data[damage])
    before = _files(source.parent)
    out = tmp_path / "invalid-wal.tgz"
    with pytest.raises(SystemExit):
        _do_snapshot(out)
    assert not out.exists()
    assert _files(source.parent) == before


def test_commit_only_in_wal_during_stage_is_detected(hub, tmp_path, monkeypatch):
    source = hub[1] / "trades.db"
    backup = snap._sqlite_online_backup
    out = tmp_path / "changed-wal.tgz"
    with sqlite3.connect(source) as db:
        db.execute("PRAGMA wal_autocheckpoint=0")
        db.execute("UPDATE trades SET note='before'")
        db.commit()
        before = _files(source.parent)

        def commit_late(src, dest):
            backup(src, dest)
            db.execute("UPDATE trades SET note='after'")
            db.commit()

        monkeypatch.setattr(snap, "_sqlite_online_backup", commit_late)
        with pytest.raises(SystemExit):
            _do_snapshot(out)
        after = _files(source.parent)
        assert before["trades.db"] == after["trades.db"]
        assert before["trades.db-wal"] != after["trades.db-wal"]
    db.close()
    assert not out.exists()
