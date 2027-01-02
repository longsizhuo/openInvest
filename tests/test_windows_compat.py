"""Windows 原生兼容：oslock 垫片（POSIX 上就是 fcntl 原物）、pid_alive 不杀进程、文本写钉死 LF。"""
import os
import subprocess
import sys

from openinvest.utils import oslock


def test_posix_is_fcntl_passthrough():
    if os.name == "nt":
        return
    import fcntl
    assert oslock.flock is fcntl.flock and oslock.LOCK_EX == fcntl.LOCK_EX
    assert oslock.CAN_UNLINK_OPEN


def test_nonblocking_lock_conflicts_across_handles(tmp_path):
    p = tmp_path / "x.lock"
    p.touch()
    with open(p, "a") as a, open(p, "a") as b:
        oslock.flock(a.fileno(), oslock.LOCK_EX)
        try:
            oslock.flock(b.fileno(), oslock.LOCK_EX | oslock.LOCK_NB)
            raise AssertionError("second handle must not get the lock")
        except BlockingIOError:
            pass
        oslock.flock(a.fileno(), oslock.LOCK_UN)
        oslock.flock(b.fileno(), oslock.LOCK_EX | oslock.LOCK_NB)


def test_windows_cache_lock_preserves_short_paths_and_expands_long_ones():
    from openinvest.services.market_cache import _windows_fill_path

    # 包含附加的 .lock，259 个 UTF-16 代码单元能用普通路径，260 个开始须用扩展路径。
    short = "C:\\cache\\" + "a" * 245
    assert len(short + ".lock") == 259
    assert _windows_fill_path(short) == short
    for path in (short + "a", short[:-1] + "😀"):
        assert _windows_fill_path(path) == "\\\\?\\" + path
    share = "\\\\server\\share\\" + "a" * 245
    assert _windows_fill_path(share) == "\\\\?\\UNC\\" + share[2:]
    assert _windows_fill_path("C:\\cache\\temp\\..\\" + "a" * 246) == "\\\\?\\" + short + "a"
    for prefix in ("\\\\?\\", "\\\\.\\"):
        assert _windows_fill_path(prefix + short) == prefix + short


def test_windows_cache_lock_normalizes_extended_prefix_and_overlong_relative_path(monkeypatch):
    import ntpath
    from openinvest.services.market_cache import _windows_fill_path

    for prefix in ("//?/", "//./"):
        path = prefix + "C:/cache/" + "a" * 246
        assert _windows_fill_path(path) == ntpath.abspath(path)

    for prefix in ("\\\\?\\", "\\\\.\\"):
        absolute = prefix + "C:\\cache\\" + "a" * 246
        with monkeypatch.context() as patch:
            patch.setattr(ntpath, "abspath", lambda _: absolute)
            assert _windows_fill_path("relative") == absolute

    path = "C:\\cache\\" + "tmp\\..\\" * 40 + "short"
    assert len(path + ".lock") >= 260
    assert _windows_fill_path(path) == ntpath.abspath(path)


def test_long_windows_market_cache_key_keeps_mutual_exclusion(tmp_path, monkeypatch):
    if os.name != "nt":
        return
    import json
    from hashlib import sha256
    from pathlib import Path

    from openinvest.services.market_cache import MarketCache

    # 让相对路径本身很短，补全绝对目录和锁文件名后才超过传统上限。
    monkeypatch.chdir(tmp_path)
    root = Path("样本") / ("x" * max(1, 184 - len(str(tmp_path))))
    cache = MarketCache(path=root / "market-cache.sqlite3")
    name = sha256(json.dumps(("example", "ABC")).encode()).hexdigest() + ".lock"
    target = tmp_path / root / "market-cache-locks" / name
    assert len(str(target)) >= 260
    path = str(target)
    lock = Path("\\\\?\\UNC\\" + path[2:] if path.startswith("\\\\") else "\\\\?\\" + path)
    try:
        with cache.fill_lock("example", "ABC"):
            with lock.open("r+b") as other:
                try:
                    oslock.flock(other.fileno(), oslock.LOCK_EX | oslock.LOCK_NB)
                except BlockingIOError:
                    pass
                else:
                    raise AssertionError("同一键不应取得第二把锁")
        with lock.open("r+b") as other:
            oslock.flock(other.fileno(), oslock.LOCK_EX | oslock.LOCK_NB)
            oslock.flock(other.fileno(), oslock.LOCK_UN)
    finally:
        # 测试临时目录的常规清理器可能无法处理这个长文件名。
        lock.unlink(missing_ok=True)


def test_pid_alive_does_not_kill():
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        assert oslock.pid_alive(child.pid)
        assert child.poll() is None  # 探活没把它杀掉（Windows 上 os.kill(pid, 0) 会）
    finally:
        child.kill()
        child.wait()
    assert not oslock.pid_alive(child.pid) or os.name == "nt"  # Windows PID 句柄回收时机不定，只断言 POSIX
    assert not oslock.pid_alive(0)


def test_replace_waits_out_a_reader_holding_target(tmp_path):
    """Windows：目标被读者打开时 os.replace 抛 PermissionError；oslock.replace 等读者关掉再替换。"""
    import threading

    dst, src = tmp_path / "a.json", tmp_path / "a.json.tmp"
    dst.write_text("old", newline="\n")
    src.write_text("new", newline="\n")
    reader = open(dst)
    threading.Timer(0.3, reader.close).start()
    oslock.replace(src, dst)
    reader.close()
    assert dst.read_text() == "new" and not src.exists()


# 函数名 → (位置参数里 mode 的下标, 默认 mode)
_MODE_ARG = {"open": (1, "r"), "fdopen": (1, "r"), "NamedTemporaryFile": (0, "w+b"), "TemporaryFile": (0, "w+b")}


def _unpinned_text_writes(source: str):
    """源码里没钉 newline= 的文本写调用的行号。"""
    import ast

    out = []
    for c in ast.walk(ast.parse(source)):
        if not isinstance(c, ast.Call):
            continue
        fn = c.func
        name = fn.id if isinstance(fn, ast.Name) else getattr(fn, "attr", "")
        owner = fn.value.id if isinstance(fn, ast.Attribute) and isinstance(fn.value, ast.Name) else None
        if name not in _MODE_ARG and name != "write_text":
            continue
        if name == "open" and isinstance(fn, ast.Attribute) and isinstance(fn.value, ast.Call):
            owner = ast.unparse(fn.value.func)
        if owner in ("tarfile", "zipfile", "webbrowser") or (name == "open" and owner in ("os", "build_opener")):
            continue  # os.open 接收 flags，urllib 的 build_opener().open 接收 HTTP 请求。
        kw = {k.arg: k.value for k in c.keywords}
        if name == "write_text":
            mode = "w"
        else:
            i, default = _MODE_ARG[name]
            if name == "open" and isinstance(fn, ast.Attribute) and owner not in ("io", "gzip"):
                i = 0  # Path.open(mode)
            pos = c.args[i] if len(c.args) > i else None
            m = kw.get("mode", pos)
            mode = default if m is None else (m.value if isinstance(m, ast.Constant) else "?")
        if "b" not in mode and any(x in mode for x in "wax+?") and "newline" not in kw:
            out.append(c.lineno)
    return out


def test_src_text_writes_pin_newline():
    """src/ 里所有文本写（open / io.open / gzip.open / os.fdopen / Path.open 的 w/a/+、Path.write_text、
    NamedTemporaryFile/TemporaryFile 的文本 mode）必须显式 newline=：
    Windows 文本模式默认把 \n 写成 \r\n，产物就和 Linux 不一致（jsonl / md / svg）。"""
    from pathlib import Path

    bad = [f"{f.name}:{ln}" for f in sorted((Path(__file__).resolve().parents[1] / "src").rglob("*.py"))
           for ln in _unpinned_text_writes(f.read_text(encoding="utf-8"))]
    assert bad == [], f"文本写缺 newline=\"\\n\"：{bad}"


def test_newline_guard_catches_sneaky_forms():
    caught = """
open(p, "w")
io.open(p, "a")
gzip.open(p, "wt")
os.fdopen(fd, "w")
tempfile.NamedTemporaryFile(mode="w")
tempfile.TemporaryFile("w+")
p.open("a")
p.write_text(s)
Path(p).open(mode)
"""
    ok = """
open(p)
open(p, "wb")
gzip.open(p, "wb")
gzip.open(p)
os.open(p, os.O_RDWR)
os.fdopen(fd, "rb")
tempfile.NamedTemporaryFile()
p.open()
open(p, "w", newline="\\n")
zipfile.open(p, "w")
build_opener(handler).open(request, timeout=35)
"""
    assert _unpinned_text_writes(caught) == list(range(2, 11))
    assert _unpinned_text_writes(ok) == []


def test_json_output_on_legacy_windows_codepage(monkeypatch):
    import io
    from types import SimpleNamespace
    from openinvest.skill_cmds import _helpers

    buffer = io.BytesIO()
    stream = io.TextIOWrapper(buffer, encoding="cp1252")
    monkeypatch.setattr(_helpers, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(_helpers.sys, "__stdout__", stream)
    _helpers._print_json({"error": "六位代码"})
    assert buffer.getvalue().decode("utf-8").endswith("\n")
    assert b"\r\n" not in buffer.getvalue()
    assert "六位代码" in buffer.getvalue().decode("utf-8")
    stream.detach()
