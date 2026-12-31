#!/usr/bin/env python3
"""Offline hub snapshot / restore. Stop all ledger writers before either operation.

    python -m scripts.snapshot snapshot --out /safe/place/account.tar.gz
    python -m scripts.snapshot restore --in /safe/place/account.tar.gz [--target DIR] [--force]

v2 requires portfolio.md, portfolio_history.jsonl (possibly empty) and an
initialized trades.db. Nonempty JSONL records must end in a newline for
safe appends. A missing journal cannot be inferred from trades.db.
Recreate v1 snapshots from the original hub. Checksums detect damage, not
forgery. Use a trusted archive and keep an independent backup before --force.

SQLite opens only private working copies. Allow temporary space for the
largest source database and its WAL in addition to the staged snapshot.
Installation replaces managed directories as units, leaving unrelated paths
alone. Interrupted installs leave a private recovery area. Do not restart
writers until the target and any remaining .openinvest-restore-* are checked.
"""
from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime, timezone
import gzip
import hashlib
import io
import json
import math
import os
from ntpath import isreserved
from pathlib import Path, PurePosixPath
import shutil
import socket
import sqlite3
import stat
import sys
import tarfile
import tempfile
import zlib

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "src"))
from openinvest.paths import INVEST_ROOT  # noqa: E402

MEMORY_ROOT = INVEST_ROOT / "memory"
DB_ROOT = INVEST_ROOT / "db"
SCHEMA_VERSION = 2

TIER1_FILES = ("portfolio.md", "portfolio_history.jsonl", "user.md", "strategy.md", "MEMORY.md", "DREAMS.md")
TIER1_DIRS = (".state",)
TIER1_SQLITE = ("trades.db",)
TIER2_DIRS = (".committee", "insights", "daily", ".dreams")
TIER2_SQLITE = ("insights.db",)
_DATABASES = TIER1_SQLITE + TIER2_SQLITE
_TREES = TIER1_DIRS + TIER2_DIRS
_REQUIRED = ("memory/portfolio.md", "memory/portfolio_history.jsonl", "db/trades.db")
_MAX_MANIFEST = 16 * 1024 * 1024
_ERRORS = (OSError, ValueError, TypeError, EOFError, sqlite3.Error, tarfile.TarError, zlib.error, RecursionError)


def _die(msg: str) -> None:
    print(json.dumps({"status": "error", "error": msg}, ensure_ascii=False))
    raise SystemExit(1)


def _guard_is_hub() -> None:
    if os.getenv("INVEST_API_BASE", "").strip():
        _die("远端客户端不能导出或恢复 hub 账本，请在已停写的 hub 操作。")


def _path(raw) -> Path:
    """Never resolve a symlink into a new source or destination."""
    if not str(raw).strip():
        raise ValueError("路径不能为空")
    try:
        path = Path(raw).expanduser()
    except RuntimeError as exc:
        raise ValueError("无法确定用户目录") from exc
    if ".." in path.parts:
        raise ValueError("路径不可包含上级目录，请指定规范路径")
    path = path.absolute()
    for part in (*reversed(path.parents), path):
        if part.is_symlink() or part.is_junction():
            raise ValueError(f"拒绝链接路径 {part}")
    return path


def _stamp(path: Path, *, directory=False):
    """Return a change detector, rejecting links, devices and unexpected file types."""
    try:
        item = path.lstat()
    except FileNotFoundError:
        return None
    if directory:
        valid = stat.S_ISDIR(item.st_mode) and not path.is_junction()
    else:
        valid = stat.S_ISREG(item.st_mode) and item.st_nlink == 1
    if not valid:
        raise ValueError(f"非预期的文件类型或链接 {path}")
    return item.st_dev, item.st_ino, item.st_size, item.st_mtime_ns, item.st_ctime_ns


def _safe_member(name: str) -> bool | None:
    """Return the expected directory flag, with no absolute paths or aliases."""
    parts = PurePosixPath(name).parts
    if (not parts or "/".join(parts) != name or "\\" in name or ":" in name
            or any(k in (".", "..", "/") or k.endswith((" ", ".")) or isreserved(k)
                   or k.casefold().startswith(".env") for k in parts)):
        raise ValueError("非法快照路径")
    if name in ("memory", "db"):
        return True
    if len(parts) >= 2 and parts[0] == "memory" and parts[1] in _TREES:
        # Only the root of a managed subtree is necessarily a directory.
        return True if len(parts) == 2 else None
    if len(parts) == 2 and ((parts[0] == "memory" and parts[1] in TIER1_FILES)
                            or (parts[0] == "db" and parts[1] in _DATABASES)):
        return False
    raise ValueError("快照包含未授权的路径")


def _scan(root: Path, *, restoring=False):
    """Inventory only the managed names. Do not traverse links or an unrelated subtree."""
    mem, db = root / "memory", root / "db"
    _path(root)  # Also recheck parents that did not exist at initial validation.
    _stamp(root, directory=True)
    for base in (mem, db):
        _stamp(base, directory=True)
    items = {}

    def visit(path, directory):
        sig = _stamp(path, directory=directory)
        if sig is None:
            return
        key = path.relative_to(root).as_posix()
        _safe_member(key)
        items[key] = (directory, sig)
        if directory:
            for child in sorted(path.iterdir()):
                visit(child, stat.S_ISDIR(child.lstat().st_mode))

    for name in TIER1_FILES:
        # POSIX MemoryStore removes sidecar locks on release. A leftover
        # sidecar must be inspected offline, never deleted by a restore.
        if os.name != "nt" and _stamp(mem / (name + ".lock")) is not None:
            raise ValueError(f"账本有锁文件 {name}.lock，请确认写入状态")
        visit(mem / name, False)
    for name in _TREES:
        visit(mem / name, True)
    for name in _DATABASES:
        visit(db / name, False)
        for suffix in ("-wal", "-shm", "-journal"):
            if _stamp(db / (name + suffix)) is None:
                continue
            if restoring:
                raise ValueError("目标库有 SQLite 边车文件，请先停写并核查数据库")
            missing_wal = suffix == "-shm" and _stamp(db / (name + "-wal")) is None
            if suffix == "-journal" or missing_wal or f"db/{name}" not in items:
                raise ValueError(f"源库 {name} 有回滚日志或孤立的边车文件，请先离线核查")
    return items


def _sha256(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _wal_stamps(root: Path):
    # A new commit can leave the main DB completely unchanged.
    return {name: _stamp(root / "db" / (name + "-wal")) for name in _DATABASES}


def _sqlite_online_backup(src: Path, dst: Path) -> None:
    """Replay a stopped hub's committed WAL without creating sidecars at the source."""
    # Even a mode=ro SQLite connection can create -wal/-shm on a writable
    # source. Only open a verified private copy. SQLite rebuilds its own SHM.
    with tempfile.TemporaryDirectory(dir=dst.parent) as folder:
        private = Path(folder) / src.name
        wal = src.with_name(src.name + "-wal")
        components = (src, wal) if _stamp(wal) is not None else (src,)
        for component in components:
            dest = private.parent / component.name
            shutil.copyfile(component, dest)
            if _sha256(dest) != _sha256(component):
                raise ValueError(f"数据库暂存副本与源文件不符 {component.name}")
        wal_size = (private.parent / wal.name).stat().st_size if wal in components else 0
        with closing(sqlite3.connect(private.as_uri() + "?mode=rw", uri=True, timeout=1)) as source:
            if wal_size:
                # SQLite may recover a valid prefix after a torn final commit.
                # Require its committed frames to explain the complete WAL.
                # A reused WAL may also have a stale tail: refuse ambiguity.
                page_size = source.execute("PRAGMA page_size").fetchone()[0]
                busy, frames, done = source.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
                expected_size = 32 + frames * (24 + page_size)  # WAL header + frame headers and pages
                if busy or frames <= 0 or frames != done or wal_size != expected_size:
                    raise ValueError(f"{wal.name} 有未核实的日志内容，请保持停写并核查源库")
            with closing(sqlite3.connect(dst)) as target:
                source.backup(target, pages=256)


def _check_db(path: Path) -> None:
    # Only staged, self-contained backup files are opened as immutable.
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        if not db.execute("PRAGMA page_count").fetchone()[0] or db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ValueError(f"SQLite 完整性检查失败 {path.name}")
        table = path.stem
        if not db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?", (table,)).fetchone():
            raise ValueError(f"数据库缺少 {table} 表")
        if path.name == "trades.db":
            # TradesDB migrates intended_date and sync_pending on first open.
            # The other columns and an integer row ID are required before that.
            columns = {c[1]: c for c in db.execute("PRAGMA table_info(trades)")}
            required = {"id", "ts", "verdict_id", "symbol", "direction", "units",
                        "price", "cost_currency", "note", "status"}
            primary = [name for name, col in columns.items() if col[5]]
            # A separate PK index (e.g. WITHOUT ROWID) cannot auto-generate
            # the id omitted by TradesDB.record_trade.
            indexed_pk = any(idx[3] == "pk" for idx in db.execute("PRAGMA index_list(trades)"))
            if (not required <= columns.keys() or primary != ["id"] or indexed_pk
                    or columns["id"][2].upper() != "INTEGER"):
                raise ValueError("交易表缺失或结构不兼容")


def _reject_number(_):
    raise ValueError("JSON 含非有限数")


def _finite(value):
    number = float(value)
    if not math.isfinite(number):
        _reject_number(value)
    return number


def _unique_pairs(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("JSON 键重复")
    return obj


def _json(raw):
    return json.loads(raw, object_pairs_hook=_unique_pairs, parse_constant=_reject_number, parse_float=_finite)


def _inventory(stage: Path):
    """Hash the staged bytes, including every file in .state and Tier 2."""
    entries = {"memory": None, "db": None}
    for key, (directory, sig) in _scan(stage, restoring=True).items():
        entries[key] = None if directory else {"bytes": sig[2], "sha256": _sha256(stage / key)}
    for key in _REQUIRED:
        if not entries.get(key):
            raise ValueError(f"缺少必需账本文件 {key}，无法确认完整性")
    return entries


def _portfolio_metadata(text: str):
    # Reject duplicate keys before a parser can silently keep the final value.
    # Keep the strict loader local so normal application reads are unaffected.
    import frontmatter
    from yaml import SafeLoader

    class UniqueKeys(SafeLoader):
        def construct_mapping(self, node, deep=False):
            result = super().construct_mapping(node, deep=deep)
            if len(result) != len(node.value):
                raise ValueError("持仓文档包含重复字段")
            return result

    class LedgerYAML(frontmatter.YAMLHandler):
        def load(self, fm, **kwargs):
            return super().load(fm, Loader=UniqueKeys)

    class LedgerJSON(frontmatter.JSONHandler):
        def load(self, fm, **kwargs):
            return _json(fm)

    handler = frontmatter.detect_format(text.strip(), (LedgerYAML(), LedgerJSON()))
    return frontmatter.loads(text, handler=handler).metadata


def _check_ledger(stage: Path) -> None:
    portfolio = stage / "memory/portfolio.md"
    from yaml import YAMLError
    from openinvest.core.memory_store import HOLDING_DELETION_COMMITS, HOLDING_DELETION_ID
    from openinvest.core.schemas import validate_portfolio

    try:
        metadata = _portfolio_metadata(portfolio.read_text(encoding="utf-8"))
        if not ({"cash", "holdings"} & metadata.keys()):
            raise ValueError("missing account fields")
        # Backups preserve bytes. Reject malformed input that the business
        # schema would silently normalize away instead of persisting a repair.
        cash = metadata.get("cash", {})
        if not isinstance(cash, dict) or any(
            not isinstance(ccy, str) or not ccy.strip() or type(amount) not in (int, float)
            for ccy, amount in cash.items()
        ):
            raise ValueError("invalid cash mapping")
        if len(validate_portfolio(metadata)["cash"]) != len(cash):
            raise ValueError("ambiguous currency keys")
        receipts = metadata.get(HOLDING_DELETION_COMMITS, [])
        if not isinstance(receipts, list) or not all(isinstance(s, str) and s.strip() for s in receipts):
            raise ValueError("invalid holding deletion receipts")
    except (ValueError, TypeError, OverflowError, YAMLError) as exc:
        raise ValueError("持仓文档格式不正确") from exc
    with (stage / "memory/portfolio_history.jsonl").open(encoding="utf-8", newline="") as f:
        for i, line in enumerate(f, 1):
            if not line.endswith("\n"):
                raise ValueError(f"第 {i} 行历史流水缺少换行，后续追加会损坏记录")
            if not line.strip():
                continue
            try:
                row = _json(line)
            except ValueError as exc:
                raise ValueError(f"第 {i} 行历史流水无效") from exc
            if not isinstance(row, dict) or not row:
                raise ValueError(f"第 {i} 行历史流水不是有效的记录")
            if row.get("action") == "delete_holding_intent":
                receipt = row.get(HOLDING_DELETION_ID)
                if not isinstance(receipt, str) or not receipt.strip():
                    raise ValueError(f"第 {i} 行历史流水缺少有效的持仓删除标识")
    for name in _DATABASES:
        path = stage / "db" / name
        if path.exists():
            _check_db(path)


def _env_keys_needed() -> list[str]:
    example = REPO_ROOT / ".env.example"
    if not example.is_file():
        return []
    keys = []
    for line in example.read_text(encoding="utf-8", errors="replace").splitlines():
        key, sep, _ = line.strip().partition("=")
        if sep and key.isidentifier() and key.isupper() and key not in keys:
            keys.append(key)
    return keys


def _summary(entries):
    def subset(folder, names):
        return {n: entries[f"{folder}/{n}"] for n in names if f"{folder}/{n}" in entries}

    trees = {}
    for name in TIER2_DIRS:
        root = f"memory/{name}"
        if root in entries:
            files = [v["bytes"] for k, v in entries.items() if k.startswith(root + "/") and v]
            trees[name] = {"files": len(files), "bytes": sum(files)}
    return dict(tier1_files=subset("memory", TIER1_FILES),
                tier1_sqlite=subset("db", TIER1_SQLITE),
                tier2_dirs=trees, tier2_sqlite=subset("db", TIER2_SQLITE))


def _canonical(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":")).encode()


def _manifest_bytes(doc):
    checksum = hashlib.sha256(_canonical(doc)).hexdigest()
    return _canonical({**doc, "manifest_sha256": checksum})


def _stage(root, stage):
    """Detect interleaved changes. These checks cannot replace stopping ledger writers."""
    items = _scan(root)
    for key in _REQUIRED:
        if key not in items:
            raise ValueError(f"源账本缺少 {key}，不会推定为新账户")
    for sub in ("memory", "db"):
        (stage / sub).mkdir(mode=0o700)
    wals = _wal_stamps(root)
    for key, (directory, _) in items.items():
        src, dst = root / key, stage / key
        if directory:
            dst.mkdir(mode=0o700)
        elif key.startswith("db/"):
            _sqlite_online_backup(src, dst)
        else:
            shutil.copyfile(src, dst)
    entries = _inventory(stage)
    for key, (directory, _) in items.items():
        if key.startswith("memory/") and not directory and entries[key]["sha256"] != _sha256(root / key):
            raise ValueError(f"暂存副本与原文件不符 {key}")
    if items != _scan(root) or wals != _wal_stamps(root):
        raise ValueError("快照期间账本发生变化，请停写后重试")
    _check_ledger(stage)
    return entries


def _data_home():
    mem, db = _path(MEMORY_ROOT), _path(DB_ROOT)
    if mem.name != "memory" or db != mem.parent / "db":
        raise ValueError("账本和交易库必须属于同一数据根目录")
    return mem.parent


def _archive_path(raw, root):
    archive = _path(raw)
    if any(archive.is_relative_to(root / d) for d in ("db", "memory")):
        raise ValueError("快照文件不能放在待处理的账本目录里")
    return archive


def _create(args):
    root = _data_home()
    now = datetime.now(timezone.utc)
    out = _archive_path(args.out or Path.cwd() / f"invest-snapshot-{now:%Y%m%d-%H%M%S-%f}.tar.gz", root)
    if _stamp(out) is not None:
        raise ValueError("输出文件已存在，请改用新文件名")
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out.parent) as raw:
        work = Path(raw)
        stage = work / "staged"
        stage.mkdir()
        entries = _stage(root, stage)
        doc = dict(schema_version=SCHEMA_VERSION, created_at=now.isoformat(), host=socket.gethostname(),
                   repo_root=str(REPO_ROOT), env_keys_needed=_env_keys_needed(),
                   members=entries, **_summary(entries))
        manifest = _manifest_bytes(doc)
        if len(manifest) > _MAX_MANIFEST:
            raise ValueError("快照清单过大")
        packed = work / "snapshot.tar.gz"
        with packed.open("xb") as stream:
            with tarfile.open(fileobj=stream, mode="w:gz") as tar:
                info = tarfile.TarInfo("manifest.json")
                info.size = len(manifest)
                tar.addfile(info, io.BytesIO(manifest))
                for sub in ("memory", "db"):
                    tar.add(stage / sub, arcname=sub)
            stream.flush()
            os.fsync(stream.fileno())
        # Stream back the packed bytes. Do not consume space for a second extraction.
        if _unpack(packed) != doc:
            raise ValueError("生成的快照与预期清单不一致")
        packed.chmod(0o600)
        size = packed.stat().st_size
        # Publish only a completed file, without replacing an existing archive.
        os.link(packed, out)
    return dict(status="ok", action="snapshot", out=str(out), bytes=size, human=f"{size / 1e6:.1f} MB",
                schema_version=SCHEMA_VERSION, tier1_files=list(doc["tier1_files"]),
                tier1_sqlite=list(doc["tier1_sqlite"]), tier2_dirs=doc["tier2_dirs"],
                env_keys_needed=doc["env_keys_needed"],
                restore_hint="停写后执行 python -m scripts.snapshot restore --in <此文件> --target <数据根目录>")


def _read_manifest(tar):
    first = tar.next()
    if (first is None or first.name != "manifest.json" or not first.isreg()
            or first.issparse() or not 0 < first.size <= _MAX_MANIFEST):
        raise ValueError("需要以清单开头的 v2 快照。v1 缺少可验证流水，请从原始账本重新生成")
    with tar.extractfile(first) as reader:
        doc = _json(reader.read())
    if (not isinstance(doc, dict) or type(doc.get("schema_version")) is not int
            or doc["schema_version"] != SCHEMA_VERSION):
        raise ValueError("拒绝 v1 或未知版本快照，请从原始账本重新生成 v2")
    digest = doc.pop("manifest_sha256", None)
    if digest != hashlib.sha256(_canonical(doc)).hexdigest():
        raise ValueError("快照清单校验失败")
    entries = doc.get("members")
    keys = doc.get("env_keys_needed")
    if (not isinstance(entries, dict) or not isinstance(keys, list)
            or not all(isinstance(k, str) and k.isidentifier() for k in keys)
            or not all(isinstance(doc.get(k), str) for k in ("created_at", "host", "repo_root"))
            or not datetime.fromisoformat(doc["created_at"]).tzinfo):
        raise ValueError("快照清单字段无效")
    for name, meta in entries.items():
        directory = _safe_member(name)
        if directory is not None and directory != (meta is None):
            raise ValueError("清单文件类型不正确")
        if meta is not None and (not isinstance(meta, dict) or type(meta.get("bytes")) is not int
                                 or meta["bytes"] < 0 or not isinstance(meta.get("sha256"), str)):
            raise ValueError("清单缺少长度或校验值")
    if not all(k in entries for k in (*_REQUIRED, "db", "memory")):
        raise ValueError("快照缺少必需的账本文件")
    return doc


def _unpack(src: Path, stage: Path | None = None):
    """Read back a new archive, or verify and extract into a private restore directory."""
    seen = set()
    with gzip.open(src, "rb") as stream, tarfile.open(fileobj=stream, mode="r|") as tar:
        doc = _read_manifest(tar)
        entries = doc["members"]
        needed = sum(v["bytes"] for v in entries.values() if v is not None)
        if stage is not None and needed > shutil.disk_usage(stage).free:
            raise ValueError("临时恢复目录剩余容量不足")
        for _ in entries:
            member = tar.next()
            if member is None:
                raise ValueError("快照文件缺失")
            name = member.name
            if name not in entries or name in seen:
                raise ValueError("未知或重复的快照条目")
            seen.add(name)
            meta = entries[name]
            if meta is None:
                if not member.isdir() or member.size:
                    raise ValueError("快照目录类型错误")
                if stage is not None:
                    (stage / name).mkdir(mode=0o700)
            else:
                if not member.isreg() or member.issparse() or member.size != meta["bytes"]:
                    raise ValueError("快照文件类型或大小不符")
                with tar.extractfile(member) as data:
                    if stage is None:
                        if hashlib.file_digest(data, "sha256").hexdigest() != meta["sha256"]:
                            raise ValueError("打包内容校验失败")
                    else:
                        dst = stage / name
                        with dst.open("xb") as out:
                            shutil.copyfileobj(data, out)
                        dst.chmod(0o600)
        # tarfile tolerates a missing end marker. After the last declared
        # member, require padding plus two zero blocks and check the gzip CRC.
        tail = tar.fileobj.tell() - tar.offset
        while padding := tar.fileobj.read(65536):
            if any(padding):
                raise ValueError("快照尾部含重复或额外内容")
            tail += len(padding)
        if tail < 2 * tarfile.BLOCKSIZE or tail % tarfile.BLOCKSIZE:
            raise ValueError("快照缺少完整的 tar 结束块")
    if seen != entries.keys() or (stage is not None and _inventory(stage) != entries):
        raise ValueError("快照文件缺失或校验失败")
    if any(doc.get(k) != value for k, value in _summary(entries).items()):
        raise ValueError("快照清单摘要不一致")
    if stage is not None:
        _check_ledger(stage)
    return doc


def _tops(entries):
    return sorted(key for key in entries if key.count("/") == 1)


def _install(stage, target, previous, entries):
    """Replace only declared roots. The caller retains the rollback area if recovery fails."""
    incoming = _tops(entries)
    if not set(_tops(previous)).issubset(incoming):
        raise ValueError("目标存在快照未覆盖的账本内容，请恢复到空目录")
    if _scan(target, restoring=True) != previous:
        raise ValueError("恢复过程中目标已变化")
    # The presence of previous/ marks an unconfirmed install. Create it
    # before the first mutation, never after an exception or signal.
    old = stage.parent / "previous"
    old.mkdir()
    created, started = [], []
    new_root = not target.exists()
    try:
        for parent in reversed(target.parents):
            if not parent.exists():
                parent.mkdir(mode=0o700)
                created.append(parent)
        if new_root:
            os.replace(stage, target)
            return
        for sub in ("db", "memory"):
            dst = target / sub
            if not dst.exists():
                dst.mkdir(mode=0o700)
                created.append(dst)
            (old / sub).mkdir()
        for key in incoming:
            # Record intent first. A signal can interrupt us right after a rename.
            started.append(key)
            dst = target / key
            if key in previous:
                os.replace(dst, old / key)
            os.replace(stage / key, dst)
    except BaseException:
        # Moving old entries back requires no additional data copy or free space.
        if new_root and not stage.exists():
            os.replace(target, stage)
        for key in reversed(started):
            if not (stage / key).exists():
                os.replace(target / key, stage / key)
            if (old / key).exists():
                os.replace(old / key, target / key)
        for parent in reversed(created):
            parent.rmdir()
        # Only remove empty directories, and only after the last move back.
        # Any unexpected original or interrupted rollback must keep the marker.
        for directory in sorted(old.iterdir()):
            directory.rmdir()
        old.rmdir()
        raise


class _RecoveryRequired(Exception):
    """Never remove saved originals after a rollback failure."""


def _cleanup_restore(work: Path, *, committed: bool) -> None:
    try:
        shutil.rmtree(_path(work))
    except (OSError, ValueError) as exc:
        state = "目标已更新，请勿重试" if committed else "未完成恢复"
        raise _RecoveryRequired(f"{state}，清理失败，请检查 {work}") from exc


def _restore(args):
    target = _path(args.target) if args.target is not None else _data_home()
    if target == target.parent:
        raise ValueError("拒绝恢复到文件系统根目录")
    src = _archive_path(args.in_file, target)
    if not _stamp(src):
        raise ValueError("找不到快照文件")
    previous = _scan(target, restoring=True)
    if previous and not args.force:
        raise ValueError("目标已有账本内容，停写并备份后才能使用 --force")
    # Private staging and old entries share the destination filesystem.
    parent = next(p for p in target.parents if p.exists())
    tag = hashlib.sha256(os.fsencode(target)).hexdigest()[:20]
    work = parent / (".openinvest-restore-" + tag)
    work.mkdir(mode=0o700)
    try:
        stage = work / "staged"
        stage.mkdir()
        doc = _unpack(src, stage)
        _install(stage, target, previous, doc["members"])
    except BaseException as exc:
        # Never erase originals from a finally block. A second interrupt can
        # precede even the first instruction of an exception handler.
        if _stamp(work / "previous", directory=True) is not None:
            raise _RecoveryRequired(f"回滚未完成或安装状态未确认，请保持停写，人工检查 {work}") from exc
        _cleanup_restore(work, committed=False)
        raise
    _cleanup_restore(work, committed=True)
    return dict(status="ok", action="restore", schema_version=SCHEMA_VERSION,
                from_snapshot={"created_at": doc["created_at"], "host": doc["host"]},
                target=str(target), restored=_tops(doc["members"]), warnings=[],
                env_keys_needed=doc["env_keys_needed"],
                next=["启动服务前请核对账本和配置。"])


def cmd_snapshot(args: argparse.Namespace) -> None:
    _guard_is_hub()
    try:
        result = _create(args)
    except _ERRORS as error:
        _die(f"生成快照失败：{error}")
    print(json.dumps(result, ensure_ascii=False, indent=2))


def cmd_restore(args: argparse.Namespace) -> None:
    _guard_is_hub()
    try:
        result = _restore(args)
    except _RecoveryRequired as error:
        _die(str(error))
    except _ERRORS as error:
        _die(f"恢复失败：{error}")
    print(json.dumps(result, ensure_ascii=False, indent=2))


def main() -> None:
    p = argparse.ArgumentParser(
        prog="snapshot", description="离线 v2 快照。请先停写，旧版包必须从原始账本重新生成。",
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("snapshot", help="打包权威状态成 tar.gz",
                        description="需要持仓、已存在的流水文件（可为空）及已初始化的交易库。")
    sp.add_argument("--out", help="输出文件路径（默认 ./invest-snapshot-<时间>.tar.gz）")
    sp.set_defaults(func=cmd_snapshot)

    rp = sub.add_parser("restore", help="从 tar.gz 还原",
                        description="仅接受受信任的 v2 包。先停写，覆盖前应另存备份。")
    rp.add_argument("--in", dest="in_file", required=True, help="快照 tar.gz 路径")
    rp.add_argument("--force", action="store_true", help="确认在停写状态下替换已有账本，不能跳过完整性校验")
    rp.add_argument("--target", help="目标数据根目录（默认当前 INVEST_HOME）")
    rp.set_defaults(func=cmd_restore)

    args = p.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
