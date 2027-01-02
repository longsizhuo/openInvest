"""用最小宿主替身检查 Hermes 目录插件，不让普通账本测试安装整个 Hermes。"""
import importlib.util
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest
import yaml

PLUGIN = Path(__file__).resolve().parents[1] / "plugin"


class _Plugin:
    def __init__(self):
        self.skills, self.sections, self.hooks = {}, {}, {}

    def skill(self, name, path):
        self.skills[name] = Path(path)

    def system_prompt_section(self, name, text):
        self.sections[name] = text

    def setup(self, callback):
        self.start = callback
        return callback

    def on(self, event):
        def subscribe(callback):
            self.hooks[event] = callback
            return callback

        return subscribe


class _AddContext:
    def __init__(self, text):
        self.text = text


@pytest.fixture
def sdk_entry(monkeypatch):
    sdk = ModuleType("hermes_sdk")
    sdk.Plugin = _Plugin
    sdk.turn = SimpleNamespace(before_start="pre_llm_call")
    hooks = ModuleType("hermes_sdk.hooks")
    hooks.AddContext = _AddContext
    monkeypatch.setitem(sys.modules, sdk.__name__, sdk)
    monkeypatch.setitem(sys.modules, hooks.__name__, hooks)
    name = "_oi_sdk_test"
    spec = importlib.util.spec_from_file_location(name, PLUGIN / "__init__.py")
    entry = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, entry)
    try:
        spec.loader.exec_module(entry)
        yield entry
    finally:
        sys.modules.pop(name + "._brief", None)


def _activate(entry, settings):
    services = SimpleNamespace(settings=settings)
    ctx = SimpleNamespace(services=services)
    close = entry.plugin.start(ctx)

    def fire(platform="cli", session="same-id"):
        event = SimpleNamespace(session_id=session, platform=platform)
        return entry.plugin.hooks["pre_llm_call"](ctx, event)

    return fire, close


def test_sdk_declares_matching_manifest_and_skills(sdk_entry):
    manifest = yaml.safe_load((PLUGIN / "plugin.yaml").read_text(encoding="utf-8"))
    assert manifest["requires_hermes"] == ">=1.1.0"
    assert not hasattr(sdk_entry, "register")
    plugin = sdk_entry.plugin
    assert manifest["provides_hooks"] == list(plugin.hooks) == ["pre_llm_call"]
    assert "explicit authorization" in plugin.sections["openinvest.routing"]
    assert plugin.skills == {
        name: Path("skills") / name / "SKILL.md"
        for name in ("invest", "invest-backup", "invest-ibkr", "invest-setup")
    }
    assert all((PLUGIN / path).is_file() for path in plugin.skills.values())


def test_sdk_profiles_do_not_share_digest_or_session(sdk_entry, monkeypatch):
    homes = []

    def brief(home):
        homes.append(home)
        return f"[openInvest] {home}/{len(homes)}"

    monkeypatch.setattr(sdk_entry._brief, "_fetch_brief", brief)
    first, close_first = _activate(sdk_entry, {"invest_home": "/fixture"})
    second, close_second = _activate(sdk_entry, {"invest_home": "/fixture"})
    assert first().text == "[openInvest] /fixture/1"
    assert second().text == "[openInvest] /fixture/2"
    assert first() is None
    close_first()
    assert first(session="new") is None
    assert second(session="new").text == "[openInvest] /fixture/2"
    close_second()
    assert second(session="another") is None
    assert len(homes) == 2


def test_sdk_mode_changes_and_non_cli_never_reuse_a_digest(sdk_entry, monkeypatch):
    homes = []
    settings = {"connection_mode": "remote", "invest_home": "/first"}
    fire, close = _activate(sdk_entry, settings)

    def brief(home):
        homes.append(home)
        return f"[openInvest] {home}"

    monkeypatch.setattr(sdk_entry._brief, "_fetch_brief", brief)
    assert fire() is None
    settings["connection_mode"] = "local"
    for platform in (None, "cron", "telegram", "subagent"):
        assert fire(platform) is None
    assert not homes
    assert fire().text == "[openInvest] /first"
    assert fire("discord", session="shared") is None
    settings["connection_mode"] = "remote"
    assert fire(session="remote") is None
    settings.update(connection_mode="local", invest_home="/other", inject_digest=False)
    assert fire() is None
    settings["inject_digest"] = True
    assert fire().text == "[openInvest] /other"
    assert homes == ["/first", "/other"]
    close()


def test_sdk_unload_during_fetch_discards_result(sdk_entry, monkeypatch):
    fire, close = _activate(sdk_entry, {"connection_mode": "local", "invest_home": "/fixture"})

    def brief(home):
        close()
        return "[openInvest] stale"

    monkeypatch.setattr(sdk_entry._brief, "_fetch_brief", brief)
    assert fire() is None


def test_sdk_unload_cancels_a_pending_refresh(sdk_entry, monkeypatch):
    queued, homes = [], []
    fire, close = _activate(sdk_entry, {"invest_home": "/pending"})

    def brief(home):
        homes.append(home)
        return "[openInvest] cached"

    monkeypatch.setattr(sdk_entry._brief, "_fetch_brief", brief)
    monkeypatch.setattr(sdk_entry._brief, "_spawn", queued.append)
    monkeypatch.setattr(sdk_entry._brief, "BRIEF_TTL_SECONDS", 0)
    assert fire().text == "[openInvest] cached"
    assert fire() is None
    assert len(queued) == 1
    close()
    queued[0]()
    assert homes == ["/pending"]


def test_sdk_settings_error_stops_injection(sdk_entry, monkeypatch):
    class BrokenSettings:
        def get(self, name, default=None):
            raise OSError("settings unavailable")

    def fail(home):
        pytest.fail("配置读取失败时不能启动本地账本")

    monkeypatch.setattr(sdk_entry._brief, "_fetch_brief", fail)
    fire, close = _activate(sdk_entry, BrokenSettings())
    assert fire() is None
    close()

def test_sdk_no_implicit_global_ledger_for_profile(sdk_entry, monkeypatch):
    monkeypatch.setenv("INVEST_HOME", "/global-private")
    monkeypatch.setattr(sdk_entry._brief, "_fetch_brief", lambda home: pytest.fail("implicit ledger"))
    fire, close = _activate(sdk_entry, {"connection_mode": "local"})
    assert fire() is None
    close()


def test_sdk_reactivation_invalidates_old_queued_refresh(sdk_entry, monkeypatch):
    queued, homes = [], []
    services = SimpleNamespace(settings={"invest_home": "/first"})
    ctx = SimpleNamespace(services=services)
    monkeypatch.setattr(sdk_entry._brief, "_fetch_brief", lambda home: homes.append(home) or "[openInvest] ok")
    monkeypatch.setattr(sdk_entry._brief, "_spawn", queued.append)
    monkeypatch.setattr(sdk_entry._brief, "BRIEF_TTL_SECONDS", 0)
    fire = lambda sid: sdk_entry.plugin.hooks["pre_llm_call"](ctx, SimpleNamespace(platform="cli", session_id=sid))
    old_close = sdk_entry.plugin.start(ctx)
    assert fire("one").text == "[openInvest] ok"
    fire("one")
    assert len(queued) == 1
    new_close = sdk_entry.plugin.start(ctx)
    queued[0]()
    assert homes == ["/first"]
    old_close()
    assert fire("two").text == "[openInvest] ok"
    new_close()
    assert fire("three") is None
