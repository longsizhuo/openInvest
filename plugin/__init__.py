"""Hermes plugin registrar (next to plugin.yaml, per Hermes convention).

Registers the agentskills.io skills under ./skills. The MCP server is a Hermes config.yaml surface the
plugin API can't register; after-install.md (shown by Hermes after install) and the log line below
print the entry to add (pinned via run.sh).
Lives in plugin/ so a subdir install (and the catalog's subdir pin) scans and installs only the plugin,
not the backend's pyproject. The repo-root copy stays for installs made before the move.

Context for the agent (2026-10-27, fresh-user test in a clean Hermes): Hermes never puts the MCP
server's `instructions` into the prompt, so the agent only reached for openInvest when the user said
"portfolio"; a question about a held ticker went straight to web search. So we add
- a fixed routing rule in the system prompt (cache-safe, survives compression), and
- a `pre_llm_call` hook that injects `run.sh brief --text` (offline ledger digest: holdings, today's
  verdicts, pending queues) on a session's first turn and again only when the digest changes.
The digest is available only after local mode is selected (or a legacy local data directory
is explicitly configured). Remote/unselected mode never runs the local launcher. Only local CLI sessions
can receive a digest; `inject_digest: false` keeps only the routing rule.
"""
import logging
import os
import subprocess
import tempfile
import threading
import time
from pathlib import Path

log = logging.getLogger(__name__)

RUN_SH = Path(__file__).resolve().parent / "skills" / "invest" / "scripts" / "run.sh"
# "owner", not "user": the rule also lands in group chats, where "the user" is whoever is talking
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
# After a failed brief (first install still downloading the backend via uvx, older backend without
# `brief`) wait this long before trying again, so a turn does not stall up to 15s every 5 minutes.
BRIEF_RETRY_SECONDS = 1800


def _spawn(fn):
    threading.Thread(target=fn, name="openinvest-brief", daemon=True).start()


# Only settings needed to find the launcher, resolve the local ledger and reuse caches.
# Do not pass arbitrary UV_/XDG_ variables: index URLs can embed credentials, and
# unrelated settings can change where the package comes from.
_BRIEF_ENV = frozenset({
    "PATH", "HOME", "LANG", "TMPDIR", "UV_CACHE_DIR", "UV_TOOL_DIR",
    "UV_PYTHON_INSTALL_DIR", "XDG_CACHE_HOME", "XDG_DATA_HOME",
    "INVEST_HOME", "OPENINVEST_SPEC",
})


def _fetch_brief(invest_home):
    """`run.sh brief --text`; None on any failure (older backend, timeout)."""
    env = {key: value for key, value in os.environ.items()
           if key in _BRIEF_ENV or key.startswith("LC_")}
    if not env.get("HOME"):
        env["HOME"] = str(Path.home())
    if os.name == "nt" and not env.get("TMPDIR"):
        # Git Bash may otherwise fall back to a non-writable /tmp without TEMP/TMP.
        # Forward one resolved directory, not the caller's Windows environment.
        env["TMPDIR"] = Path(tempfile.gettempdir()).as_posix()
    if invest_home:
        env["INVEST_HOME"] = os.path.expanduser(str(invest_home))
    try:
        r = subprocess.run(["bash", str(RUN_SH), "brief", "--text"], capture_output=True, text=True,
                           timeout=BRIEF_TIMEOUT_SECONDS, env=env)
    except (OSError, subprocess.TimeoutExpired) as e:
        log.info("[openinvest] brief unavailable: %s", e)
        return None
    out = r.stdout.strip()
    if r.returncode == 0 and out.startswith("[openInvest]"):
        return out
    log.info("[openinvest] brief unavailable (rc=%s)", r.returncode)
    return None


def _digest_enabled(ctx):
    # A failed settings read must never enable a local ledger.
    try:
        return str(ctx.get_config("inject_digest", True)).strip().lower() in ("true", "1", "yes", "on")
    except Exception:
        return False


def _make_pre_llm_call(ctx, selected_local):
    # Keep caches private to this registration. An outstanding refresh writes
    # only into the cache for the ledger it started with.
    cache = None
    refreshing = threading.Lock()

    def allowed_home():
        if not selected_local() or not _digest_enabled(ctx):
            return None
        try:
            return ctx.get_config("invest_home") or os.environ.get("INVEST_HOME") or ""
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
        # No reliable audience or owner identity is available for gateway sessions.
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


def register(ctx):
    skills_dir = Path(__file__).parent / "skills"
    for child in sorted(skills_dir.iterdir()) if skills_dir.is_dir() else []:
        skill_md = child / "SKILL.md"
        if child.is_dir() and skill_md.exists():
            ctx.register_skill(child.name, skill_md)
            log.info(f"[openinvest] registered skill: {child.name}")

    # Older Hermes builds lack these APIs; skills + MCP keep working without them.
    def selected_local():
        if not hasattr(ctx, "get_config"):
            return False
        try:
            mode = ctx.get_config("connection_mode")
            return mode == "local" or (not mode and bool(ctx.get_config("invest_home")))
        except Exception:  # A settings read failure must not expose a local ledger.
            return False

    if hasattr(ctx, "register_system_prompt_section"):
        try:
            ctx.register_system_prompt_section("openinvest.routing", ROUTING_RULE)
        except (TypeError, ValueError) as e:
            log.info("[openinvest] system prompt section not registered: %s", e)
    if hasattr(ctx, "register_hook") and _digest_enabled(ctx):
        ctx.register_hook("pre_llm_call", _make_pre_llm_call(ctx, selected_local))

    # Offer local MCP configuration without granting persistent trust for unattended jobs.
    log.info(
        "[openinvest] Keep an existing MCP connection. New users: connect with OAuth at "
        "https://openinvest.involutionhell.com/mcp; see https://openinvest.involutionhell.com/connect/. "
        "Choose local deployment explicitly before using the local snippet below."
    )
    if not selected_local():
        return
    log.info(
        "[openinvest] MCP tools: add to ~/.hermes/config.yaml (after-install.md has the commands)\n"
        "mcp_servers:\n"
        "  openinvest:          # reads, news queue, committee; prompts by default\n"
        "    command: bash\n"
        f'    args: ["{RUN_SH}", "mcp"]\n'
        "    env: {INVEST_MCP_SCOPE: agent}\n"
        "    trust: untrusted\n"
        "  openinvest_ledger:   # tools that move money — Hermes asks before each call\n"
        "    command: bash\n"
        f'    args: ["{RUN_SH}", "mcp"]\n'
        "    env: {INVEST_MCP_SCOPE: ledger}\n"
        "    trust: untrusted"
    )
