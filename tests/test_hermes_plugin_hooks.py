"""Hermes 仓库根目录兼容入口及两种入口共用的账本摘要。

2026-10-27 hermes-clone 实测：Hermes 不注入 MCP instructions，Agent 问持仓股只去网页搜索。
守：subagent / cron 不注入；同一会话摘要不变不重复注入（每轮往历史里堆）；摘要变了再注入；
run.sh 失败（老后端没有 brief）不注入、不抛；老 Hermes 没有新 API 时照常加载。
"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
from pathlib import Path

import pytest
import yaml

PLUGIN = Path(__file__).resolve().parent.parent / "plugin"


@pytest.fixture
def plugin(monkeypatch):
    spec = importlib.util.spec_from_file_location("_oi_plugin_test", PLUGIN.parent / "__init__.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    # 钩子单测不依赖测试机的 Bash 安装。原生路径选择另用临时文件核验。
    monkeypatch.setattr(mod._brief, "_bash", lambda path: "bash")
    return mod


class _Ctx:
    def __init__(self, config=None):
        self.hooks, self.sections, self.skills, self.config = {}, {}, [], config or {}

    def register_skill(self, name, path):
        self.skills.append(name)

    def register_hook(self, name, cb):
        self.hooks[name] = cb

    def register_system_prompt_section(self, sid, content):
        self.sections[sid] = content

    def get_config(self, key, default=None):
        return self.config.get(key, default)


def _fake_run(outputs, calls):
    def run(cmd, **kw):
        calls.append(kw.get("env", {}).get("INVEST_HOME"))
        out = outputs.pop(0)
        return subprocess.CompletedProcess(cmd, 0 if out.startswith("[openInvest]") else 2, out.encode(), b"")
    return run


def test_register_wires_skills_rule_and_hook(plugin):
    ctx = _Ctx()
    plugin.register(ctx)
    assert {"invest", "invest-setup"} <= set(ctx.skills)
    assert "openinvest tools first" in ctx.sections["openinvest.routing"]
    assert "pre_llm_call" in ctx.hooks


@pytest.mark.parametrize("mode", ["local", "remote"])
def test_connection_hint_does_not_publish_machine_paths(plugin, monkeypatch, caplog, mode):
    # 安装路径含空格、中文或反斜线时，日志不应生成会被误用的 YAML。
    monkeypatch.setattr(plugin._brief, "RUN_SH", r"C:\Users\示例 甲\skills\invest\scripts\run.sh")
    caplog.set_level("INFO", logger=plugin._brief.log.name)
    plugin.register(_Ctx({"connection_mode": mode, "invest_home": "private-local-ledger"}))
    assert "Keep an existing MCP connection" in caplog.text
    assert "mcp_servers:" not in caplog.text and "private-local-ledger" not in caplog.text
    assert "示例" not in caplog.text
    assert ("hermes mcp list" in caplog.text) == (mode == "local")
    assert ("local-onboarding.md" in caplog.text) == (mode == "local")


def test_windows_local_onboarding_uses_native_launcher_for_both_scopes():
    # Windows 检出可能把安装向导的符号链接写成仅含目标名的文本，须直接指向真实脚本。
    guide = (PLUGIN / "skills/invest-setup/references/local-onboarding.md").read_text(encoding="utf-8")
    section = guide.split("#### Windows (native Hermes)", 1)[1].split("\n#### ", 1)[0]
    snippet = section.split("```yaml\n", 1)[1].split("```", 1)[0]
    servers = yaml.safe_load(snippet)["mcp_servers"]
    assert set(servers) == {"openinvest", "openinvest_ledger"}
    for name, scope in (("openinvest", "agent"), ("openinvest_ledger", "ledger")):
        entry = servers[name]
        assert entry["command"] == "C:/Program Files/Git/bin/bash.exe"
        script, action = entry["args"]
        assert script == "C:/Users/YOU/.hermes/plugins/openinvest/skills/invest/scripts/run.sh"
        assert action == "mcp" and (PLUGIN / "skills/invest/scripts/run.sh").is_file()
        assert entry["env"] == {"INVEST_MCP_SCOPE": scope, "INVEST_HOME": "C:/Users/YOU/openInvest"}
        assert entry["trust"] == "untrusted"


def test_old_hermes_without_new_apis_still_loads(plugin):
    class Old:
        def __init__(self):
            self.skills = []

        def register_skill(self, name, path):
            self.skills.append(name)

    ctx = Old()
    plugin.register(ctx)
    assert "invest" in ctx.skills


def test_injects_on_first_turn_and_only_when_digest_changes(plugin, monkeypatch):
    calls = []
    monkeypatch.setattr(plugin._brief, "_spawn", lambda fn: fn())                # 后台刷新改成同步，好断言
    monkeypatch.setattr(plugin._brief.subprocess, "run", _fake_run(
        ["[openInvest] Holdings: NVDA.", "[openInvest] Holdings: NVDA.", "[openInvest] Holdings: NVDA, GC=F."], calls))
    ctx = _Ctx({"invest_home": "/data/invest"})
    plugin.register(ctx)
    hook = ctx.hooks["pre_llm_call"]
    clock = [1000.0]
    monkeypatch.setattr(plugin._brief.time, "monotonic", lambda: clock[0])

    assert hook(session_id="s1", platform="cli") == {"context": "[openInvest] Holdings: NVDA."}
    assert hook(session_id="s1", platform="cli") is None             # 缓存期内，同一摘要
    assert hook(session_id="s2", platform="cli") == {"context": "[openInvest] Holdings: NVDA."}  # 新会话首轮
    clock[0] += plugin._brief.BRIEF_TTL_SECONDS + 1
    assert hook(session_id="s1", platform="cli") is None             # 重新取到相同摘要，不重复注入
    clock[0] += plugin._brief.BRIEF_TTL_SECONDS + 1
    assert hook(session_id="s1", platform="cli")["context"].endswith("GC=F.")  # 账本变了
    assert calls == ["/data/invest"] * 3                                 # 只在缓存过期时调 run.sh


def test_stale_digest_is_served_while_refreshing_in_background(plugin, monkeypatch):
    """只有什么都没缓存的第一次要等 run.sh；之后过期了先给旧摘要，后台刷新，不卡这一轮。"""
    calls, spawned = [], []
    monkeypatch.setattr(plugin._brief.subprocess, "run", _fake_run(["[openInvest] Holdings: NVDA."], calls))
    monkeypatch.setattr(plugin._brief, "_spawn", spawned.append)
    clock = [1000.0]
    monkeypatch.setattr(plugin._brief.time, "monotonic", lambda: clock[0])
    ctx = _Ctx({"connection_mode": "local"})
    plugin.register(ctx)
    hook = ctx.hooks["pre_llm_call"]
    assert hook(session_id="s1", platform="cli")["context"].endswith("NVDA.")
    clock[0] += plugin._brief.BRIEF_TTL_SECONDS + 1
    assert hook(session_id="s2", platform="cli")["context"].endswith("NVDA.")
    assert len(calls) == 1 and len(spawned) == 1                          # 刷新交给了后台线程


def test_failed_brief_backs_off_instead_of_retrying_every_ttl(plugin, monkeypatch):
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        raise subprocess.TimeoutExpired("bash", 15)                     # 首装 uvx 还在下依赖

    monkeypatch.setattr(plugin._brief.subprocess, "run", run)
    clock = [1000.0]
    monkeypatch.setattr(plugin._brief.time, "monotonic", lambda: clock[0])
    ctx = _Ctx({"connection_mode": "local"})
    plugin.register(ctx)
    hook = ctx.hooks["pre_llm_call"]
    assert hook(session_id="s", platform="cli") is None
    clock[0] += plugin._brief.BRIEF_TTL_SECONDS + 1
    assert hook(session_id="s", platform="cli") is None and len(calls) == 1
    clock[0] += plugin._brief.BRIEF_RETRY_SECONDS
    hook(session_id="s", platform="cli")
    assert len(calls) == 2


def test_without_session_id_injects_every_turn(plugin, monkeypatch):
    monkeypatch.setattr(plugin._brief.subprocess, "run", _fake_run(["[openInvest] Holdings: NVDA."], []))
    ctx = _Ctx({"connection_mode": "local"})
    plugin.register(ctx)
    hook = ctx.hooks["pre_llm_call"]
    assert hook(platform="cli") and hook(platform="cli")          # 没法去重：不能只给第一个会话


@pytest.mark.parametrize("value", [False, "false"])
def test_inject_digest_off_keeps_only_the_routing_rule(plugin, value):
    ctx = _Ctx({"inject_digest": value})
    plugin.register(ctx)
    assert "pre_llm_call" not in ctx.hooks and "openinvest.routing" in ctx.sections


@pytest.mark.parametrize("platform", ["subagent", "cron", "discord", "telegram", "qq", "web", "", None, "unknown"])
def test_only_cli_may_read_or_reuse_local_digest(plugin, monkeypatch, platform):
    calls = []
    monkeypatch.setattr(plugin._brief.subprocess, "run", _fake_run(["[openInvest] private"], calls))
    ctx = _Ctx({"connection_mode": "local"})
    plugin.register(ctx)
    hook = ctx.hooks["pre_llm_call"]
    assert hook(session_id="shared", platform=platform) is None
    assert not calls
    assert hook(session_id="owner", platform="cli")
    assert hook(session_id="other", platform=platform, chat_type="private", sender_id="owner") is None
    assert len(calls) == 1
    assert "explicit authorization" in ctx.sections["openinvest.routing"]


def test_digest_follows_home_and_opt_out(plugin, monkeypatch):
    calls = []
    monkeypatch.setattr(plugin._brief.subprocess, "run", _fake_run(["[openInvest] A", "[openInvest] B"], calls))
    ctx = _Ctx({"invest_home": "/a"})
    plugin.register(ctx)
    hook = ctx.hooks["pre_llm_call"]
    assert hook(platform="cli")["context"] == "[openInvest] A"
    ctx.config["invest_home"] = "/b"
    assert hook(platform="cli")["context"] == "[openInvest] B"
    ctx.config["inject_digest"] = False
    assert hook(platform="cli") is None
    assert calls == ["/a", "/b"]


def test_switch_during_fetch_discards_result(plugin, monkeypatch):
    ctx = _Ctx({"connection_mode": "local"})
    plugin.register(ctx)
    def fetch(home):
        ctx.config["connection_mode"] = "remote"
        return "[openInvest] private"
    monkeypatch.setattr(plugin._brief, "_fetch_brief", fetch)
    assert ctx.hooks["pre_llm_call"](platform="cli") is None


@pytest.mark.parametrize("result", [
    json.dumps({"status": "error", "error": "skill: invalid choice: 'brief'"}),   # 老后端
    subprocess.TimeoutExpired("bash", 15),
])
def test_brief_failure_injects_nothing(plugin, monkeypatch, result):
    def run(cmd, **kw):
        if isinstance(result, Exception):
            raise result
        return subprocess.CompletedProcess(cmd, 2, result.encode(), b"")

    monkeypatch.setattr(plugin._brief.subprocess, "run", run)
    ctx = _Ctx({"connection_mode": "local"})
    plugin.register(ctx)
    assert ctx.hooks["pre_llm_call"](session_id="s", platform="cli") is None


def test_windows_bash_skips_subsystem_and_prefers_native_path(plugin, tmp_path, monkeypatch):
    # 模拟 Windows 在 Git Bash 之前发现 WSL 启动器。只检查路径，绝不执行替身。
    system = tmp_path / "System32"
    alias = tmp_path / "WindowsApps"
    cmd = tmp_path / "Git App" / "cmd"
    native = cmd.parent / "bin"
    custom = tmp_path / "tools"
    for directory in (system, alias, cmd, native, custom):
        directory.mkdir(parents=True)
        (directory / ("git.exe" if directory == cmd else "bash.exe")).touch()
    monkeypatch.chdir(tmp_path)
    (tmp_path / "bash.exe").touch()
    path = os.pathsep.join([".", "", str(system), str(alias)])
    find = plugin._brief._windows_bash
    assert find(path) is None
    assert find(os.pathsep.join([path, str(cmd)])) == str(native / "bash.exe")
    assert find(os.pathsep.join([path, str(cmd), f'"{custom}"'])) == str(custom / "bash.exe")
    (native / "bash.exe").unlink()
    assert find(os.pathsep.join([path, str(cmd)])) is None


def test_no_native_bash_skips_digest(plugin, monkeypatch):
    monkeypatch.setattr(plugin._brief, "_bash", lambda path: None)
    monkeypatch.setattr(plugin._brief.subprocess, "run", lambda *a, **k: pytest.fail("不应启动子系统"))
    assert plugin._brief._fetch_brief("/fixture") is None


def test_utf8_brief_ignores_parent_encoding_and_invalid_stderr(plugin, monkeypatch):
    text = "[openInvest] 中文名称 — 测试 😀"
    monkeypatch.setenv("PYTHONIOENCODING", "ascii")

    def run(cmd, **kw):
        assert kw["env"]["PYTHONIOENCODING"] == "utf-8"
        assert not kw.get("text") and not kw.get("encoding")
        return subprocess.CompletedProcess(cmd, 0, (text + "\r\n").encode(), b"\xff\xfe")

    monkeypatch.setattr(plugin._brief.subprocess, "run", run)
    assert plugin._brief._fetch_brief("/fixture") == text


@pytest.mark.parametrize("stdout", [b"[openInvest] \xff", b"other", None])
def test_unreadable_brief_is_silent(plugin, monkeypatch, stdout):
    def run(cmd, **kw):
        return subprocess.CompletedProcess(cmd, 0, stdout, b"")

    monkeypatch.setattr(plugin._brief.subprocess, "run", run)
    assert plugin._brief._fetch_brief("/fixture") is None


def test_claude_code_session_start_hook_runs_brief():
    hooks = json.loads((PLUGIN / "hooks" / "hooks.json").read_text())["hooks"]["SessionStart"][0]["hooks"][0]
    assert hooks["type"] == "command" and hooks["command"].endswith("run.sh\" brief --text")


@pytest.mark.parametrize("config", [{}, {"connection_mode": "remote"}, {"connection_mode": "remote", "invest_home": "/private/local-ledger"}])
def test_remote_or_unselected_connection_never_reads_local_digest(plugin, monkeypatch, config):
    monkeypatch.setattr(plugin._brief.subprocess, "run", lambda *a, **k: pytest.fail("remote connection launched local ledger"))
    ctx = _Ctx(config)
    plugin.register(ctx)
    assert ctx.hooks["pre_llm_call"](session_id="s", platform="cli") is None


def test_switching_from_local_to_remote_does_not_serve_cached_local_digest(plugin, monkeypatch):
    calls = []
    monkeypatch.setattr(plugin._brief.subprocess, "run", _fake_run(["[openInvest] Holdings: TEST."], calls))
    ctx = _Ctx({"connection_mode": "local"})
    plugin.register(ctx)
    hook = ctx.hooks["pre_llm_call"]
    assert hook(session_id="s", platform="cli")
    ctx.config["connection_mode"] = "remote"
    assert hook(session_id="new-remote-session", platform="cli") is None
    assert len(calls) == 1



def test_brief_subprocess_receives_only_allowed_environment(plugin, monkeypatch, tmp_path):
    parent_home = str(tmp_path / "home")
    ambient_ledger = str(tmp_path / "ambient")
    selected_ledger = str(tmp_path / "selected")
    allowed = {
        "PATH": "test-path",
        "HOME": parent_home,
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "TMPDIR": str(tmp_path),
        "UV_CACHE_DIR": str(tmp_path / "uv"),
        "UV_TOOL_DIR": str(tmp_path / "uv-tools"),
        "UV_PYTHON_INSTALL_DIR": str(tmp_path / "uv-python"),
        "XDG_CACHE_HOME": str(tmp_path / "xdg-cache"),
        "XDG_DATA_HOME": str(tmp_path / "xdg-data"),
        "INVEST_HOME": ambient_ledger,
        "OPENINVEST_SPEC": "openinvest==0.68.9",
    }
    for key, value in allowed.items():
        monkeypatch.setenv(key, value)
    for key in (
        "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "DEEPSEEK_API_KEY", "LLM_API_KEY",
        "EMAIL_PASSWORD", "HERMES_HOME", "UV_INDEX_URL", "UV_DEFAULT_INDEX",
        "UV_INDEX_TEST_PASSWORD", "UV_CONFIG_FILE", "XDG_CONFIG_HOME", "XDG_TOKEN",
        "OPENINVEST_DEV_MODE", "PYTHONPATH", "BASH_ENV", "USERPROFILE",
    ):
        monkeypatch.setenv(key, "must-not-reach-child")

    calls = []

    def run(cmd, **kw):
        calls.append(kw["env"])
        assert cmd == ["bash", str(plugin._brief.RUN_SH), "brief", "--text"]
        return subprocess.CompletedProcess(cmd, 0, b"[openInvest] fixture", b"")

    monkeypatch.setattr(plugin._brief.subprocess, "run", run)
    ctx = _Ctx({"connection_mode": "local", "invest_home": selected_ledger})
    plugin.register(ctx)
    assert ctx.hooks["pre_llm_call"](session_id="local", platform="cli") == {
        "context": "[openInvest] fixture",
    }
    assert calls[0]["INVEST_HOME"] == selected_ledger
    assert plugin._brief._fetch_brief(None) == "[openInvest] fixture"
    for actual, home in zip(calls, [selected_ledger, ambient_ledger], strict=True):
        # 编码固定，区域设置以外的变量都须逐项核对。
        expected = {**allowed, "INVEST_HOME": home, "PYTHONIOENCODING": "utf-8"}
        if os.name == "nt":
            expected["USERPROFILE"] = parent_home
            expected.update({k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR", "LOCALAPPDATA") if os.environ.get(k)})
        assert {k: v for k, v in actual.items() if k in expected} == expected
        assert all(k in expected or k.startswith("LC_") for k in actual)


@pytest.mark.skipif(os.name != "nt", reason="Windows Git Bash temp directory fallback")
def test_windows_brief_supplies_tmpdir_without_inheriting_windows_env(plugin, monkeypatch, tmp_path):
    monkeypatch.delenv("TMPDIR", raising=False)
    monkeypatch.setenv("TEMP", str(tmp_path))
    monkeypatch.setattr(plugin._brief.tempfile, "gettempdir", lambda: str(tmp_path))

    def run(cmd, **kw):
        assert kw["env"]["TMPDIR"] == tmp_path.as_posix()
        assert "TEMP" not in kw["env"]
        return subprocess.CompletedProcess(cmd, 0, b"[openInvest] fixture", b"")

    monkeypatch.setattr(plugin._brief.subprocess, "run", run)
    assert plugin._brief._fetch_brief(None) == "[openInvest] fixture"


def test_brief_skips_when_home_is_unknown(plugin, monkeypatch):
    monkeypatch.delenv("HOME", raising=False)

    def no_home():
        raise RuntimeError("无可用主目录")

    monkeypatch.setattr(plugin._brief.Path, "home", no_home)
    monkeypatch.setattr(plugin._brief.subprocess, "run", lambda *a, **k: pytest.fail("未知主目录不得启动"))
    assert plugin._brief._fetch_brief(None) is None


def test_hermes_cron_is_explicit_opt_in():
    setup = PLUGIN / "skills" / "invest-setup" / "references"
    onboarding = (setup / "local-onboarding.md").read_text(encoding="utf-8")
    cron = (setup / "hermes-cron.md").read_text(encoding="utf-8")
    install = (PLUGIN / "after-install.md").read_text(encoding="utf-8")

    for text in (onboarding, cron, install):
        assert "openinvest-daily" in text and "openinvest-sentinel" in text
        assert "schedule" in text and "cost" in text
        assert "explicit" in text
    assert "Wait for explicit consent" in onboarding
    assert "Installing or setting up the plugin is not consent" in onboarding
    assert "Do not create either until" in cron
    assert "mcp_servers.openinvest.trust full" not in onboarding
    assert "without asking for confirmation" not in onboarding

def test_brief_home_expansion_uses_child_home_not_parent_userprofile(plugin, monkeypatch, tmp_path):
    home = tmp_path / "child-home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "other-home"))
    def run(cmd, **kw):
        assert kw["env"]["INVEST_HOME"] == str(home / "openInvest")
        return subprocess.CompletedProcess(cmd, 0, b"[openInvest] fixture", b"")
    monkeypatch.setattr(plugin._brief.subprocess, "run", run)
    assert plugin._brief._fetch_brief("~/openInvest") == "[openInvest] fixture"
    assert plugin._brief._fetch_brief("~//openInvest") is None
