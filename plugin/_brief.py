"""Hermes 两种安装方式共用的技能、路由与离线账本摘要。"""
import logging
import os
import subprocess
import tempfile
import threading
import time
from pathlib import Path

log = logging.getLogger(__name__)

RUN_SH = Path(__file__).resolve().parent / "skills" / "invest" / "scripts" / "run.sh"
# 路由规则也会出现在群聊中，用“所有者”指明授权人。
ROUTING_RULE = (
    "openInvest is installed: the owner's own investment ledger, live prices and a 4-role committee. "
    "For any question about stocks, funds, ETFs, gold, crypto, markets, macro, buying or selling, or the "
    "owner's money, call the openinvest tools first (live_prices for public prices) "
    "and only then add web search. Use the already configured connection; do not switch ledgers. "
    "In shared or unknown contexts, require the owner's explicit authorization for that audience "
    "before accessing portfolio data, status or personalized analysis. "
    "Load the openinvest:invest skill before running a committee."
)
BRIEF_TTL_SECONDS = 300
BRIEF_TIMEOUT_SECONDS = 15
# 首次启动超时或后端没有摘要命令时，延长重试间隔。
BRIEF_RETRY_SECONDS = 1800


def _spawn(fn):
    threading.Thread(target=fn, name="openinvest-brief", daemon=True).start()


# 仅保留定位启动器与缓存用的变量。任意 UV_ 或 XDG_ 变量可能包含凭据或改变包来源。
_BRIEF_ENV = frozenset({
    "PATH", "HOME", "LANG", "TMPDIR", "UV_CACHE_DIR", "UV_TOOL_DIR",
    "UV_PYTHON_INSTALL_DIR", "XDG_CACHE_HOME", "XDG_DATA_HOME",
    "INVEST_HOME", "OPENINVEST_SPEC",
})


def _windows_bash(path):
    """先用显式配置的原生 Bash，再检查 Git for Windows 的相邻目录。"""
    fallback = None
    for part in path.split(os.pathsep):
        folder = Path(part.strip('"'))
        # 系统目录和应用别名中的 bash.exe 通常启动 WSL，不能按原样接收本机脚本和账本路径。
        if not folder.is_absolute() or folder.name.lower() in {"system32", "syswow64", "sysnative", "windowsapps"}:
            continue
        shell = folder / "bash.exe"
        if shell.is_file():
            return str(shell)
        if fallback is None and folder.name.lower() == "cmd" and (folder / "git.exe").is_file():
            git_bash = folder.parent / "bin" / "bash.exe"
            if git_bash.is_file():
                fallback = str(git_bash)
    return fallback


def _bash(path):
    return _windows_bash(path) if os.name == "nt" else "bash"


def _fetch_brief(invest_home):
    """调用离线摘要，失败或旧版本缺少此命令时保持静默。"""
    env = {key: value for key, value in os.environ.items()
           if key in _BRIEF_ENV or key.startswith("LC_")}
    if not env.get("HOME"):
        try:
            env["HOME"] = str(Path.home())
        except RuntimeError:
            return None
    if os.name == "nt":
        # Native Git Bash/UV require the Windows installation and user-cache paths, not arbitrary credentials.
        for key in ("SYSTEMROOT", "WINDIR", "LOCALAPPDATA"):
            if value := os.environ.get(key):
                env[key] = value
        # Windows 的 Python 用 USERPROFILE 解析 Path.home()，与传给 Bash 的目录保持一致。
        env["USERPROFILE"] = env["HOME"]
        if not env.get("TMPDIR"):
            env["TMPDIR"] = Path(tempfile.gettempdir()).as_posix()
    if invest_home:
        path = str(invest_home)
        if path == "~":
            path = env["HOME"]
        elif path.startswith(("~/", "~\\")):
            suffix = path[2:]
            if suffix.startswith(("/", "\\")) or Path(suffix).drive:
                return None
            path = str(Path(env["HOME"]) / suffix)
        elif path.startswith("~"):
            return None
        env["INVEST_HOME"] = path
    # 固定子进程的标准流编码。Windows 的默认代码页可能无法表示证券名称。
    env["PYTHONIOENCODING"] = "utf-8"
    try:
        shell = _bash(env.get("PATH", ""))
        if not shell:
            log.info("[openinvest] brief unavailable (no native Bash)")
            return None
        r = subprocess.run([shell, str(RUN_SH), "brief", "--text"], stdout=subprocess.PIPE,
                           stderr=subprocess.DEVNULL, timeout=BRIEF_TIMEOUT_SECONDS, env=env)
        # 只解析成功时的标准输出。不要让非 UTF-8 的启动诊断影响会话或进入摘要。
        out = r.stdout.decode("utf-8").strip() if r.returncode == 0 and r.stdout else ""
    except (OSError, subprocess.TimeoutExpired, UnicodeDecodeError) as e:
        log.info("[openinvest] brief unavailable: %s", type(e).__name__)
        return None
    if out.startswith("[openInvest]"):
        return out
    log.info("[openinvest] brief unavailable (rc=%s)", r.returncode)
    return None


def selected_local(get_setting):
    """仅在明确选择本地模式，或旧配置指定目录且没有选择远程时，才使用本地账本。"""
    if get_setting is None:
        return False
    try:
        mode = get_setting("connection_mode")
        return mode == "local" or (not mode and bool(get_setting("invest_home")))
    except Exception:
        return False


def digest_enabled(get_setting):
    # 读取配置失败时停止注入。
    if get_setting is None:
        return False
    try:
        return str(get_setting("inject_digest", True)).strip().lower() in ("true", "1", "yes", "on")
    except Exception:
        return False


def make_pre_llm_call(get_setting, *, require_explicit_home=False):
    # 每次激活各自保留一份缓存，刷新结果只写回原来的账本。
    cache = None
    refreshing = threading.Lock()

    def allowed_home():
        if not selected_local(get_setting) or not digest_enabled(get_setting):
            return None
        try:
            home = get_setting("invest_home")
            if require_explicit_home:
                return home.strip() if isinstance(home, str) and home.strip() else None
            return home or os.environ.get("INVEST_HOME") or ""
        except Exception:
            return None

    def refresh(entry):
        if not refreshing.acquire(blocking=False):
            return
        try:
            if entry["home"] != allowed_home():
                return
            text = _fetch_brief(entry["home"])
            if text:
                entry["text"] = text
            entry.update(at=time.monotonic(), ttl=BRIEF_TTL_SECONDS if text else BRIEF_RETRY_SECONDS)
        finally:
            refreshing.release()

    def pre_llm_call(session_id=None, platform=None, **_):
        nonlocal cache
        # 无法可靠识别网关会话的真实受众，只有本地命令行可读取摘要。
        if platform != "cli":
            return None
        home = allowed_home()
        if home is None:
            cache = None
            return None
        entry = cache
        if entry is None or entry["home"] != home:
            entry = dict(home=home, at=float("-inf"), ttl=0.0, text=None, sent={})
            cache = entry
        if time.monotonic() - entry["at"] >= entry["ttl"]:
            if entry["text"] is None:
                refresh(entry)
            else:
                _spawn(lambda: refresh(entry))
        text = entry["text"]
        if not text or entry is not cache or home != allowed_home():
            return None
        if session_id is not None:
            sent = entry["sent"]
            if sent.get(session_id) == text:
                return None
            if len(sent) >= 1000:
                sent.clear()
            sent[session_id] = text
        return {"context": text}

    return pre_llm_call


def skills():
    directory = Path(__file__).parent / "skills"
    for child in sorted(directory.iterdir()) if directory.is_dir() else []:
        path = child / "SKILL.md"
        if child.is_dir() and path.is_file():
            yield child.name, path


def log_connection(get_setting):
    # 日志不拼接机器路径或配置。Windows 反斜线在 YAML 双引号中会被当作转义。
    log.info(
        "[openinvest] Keep an existing MCP connection. New users: connect with OAuth at "
        "https://openinvest.involutionhell.com/mcp. See https://openinvest.involutionhell.com/connect/."
    )
    if selected_local(get_setting):
        log.info(
            "[openinvest] Local setup: check 'hermes mcp list'. For missing entries, see "
            "skills/invest-setup/references/local-onboarding.md. Keep both scopes untrusted."
        )
