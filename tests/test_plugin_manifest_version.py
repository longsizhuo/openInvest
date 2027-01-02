"""插件 manifest 的 version 策略（#233-6）。

- Codex：version 挂在 invest-skill 版本线上，随 SKILL.md 同一 Release PR bump
  （release-please-config.json extra-files，路径前导 / = 仓库根相对）。Codex 启动/手动
  刷新按 version 比对决定是否重装缓存，不写 version 时恒为 "local"，这条路径永不刷新。
- Claude Code：故意不写 version。marketplace 里相对路径的插件不写 version 时按 commit
  SHA 计版本，每个 commit 都能推到用户；写死 version 反而把 invest-setup / invest-backup /
  .mcp.json 的改动冻在缓存里，直到 invest-skill 下次发版。
"""

import json
from pathlib import Path
import struct
import tomllib

import yaml

ROOT = Path(__file__).resolve().parents[1]
COMPONENT = "plugin/skills/invest"
CODEX = "plugin/.codex-plugin/plugin.json"
CLAUDE = "plugin/.claude-plugin/plugin.json"


def _extra_files():
    cfg = json.loads((ROOT / "release-please-config.json").read_text())
    return {
        (f.get("type"), f.get("path"), f.get("jsonpath"))
        for f in cfg["packages"][COMPONENT]["extra-files"]
        if isinstance(f, dict)
    }


def test_codex_manifest_tracks_invest_skill_version():
    version = json.loads((ROOT / ".release-please-manifest.json").read_text())[COMPONENT]
    assert json.loads((ROOT / CODEX).read_text()).get("version") == version
    assert ("json", f"/{CODEX}", "$.version") in _extra_files()


def test_claude_manifest_stays_unversioned():
    assert "version" not in json.loads((ROOT / CLAUDE).read_text())
    assert not any(path == f"/{CLAUDE}" for _, path, _ in _extra_files())


def test_plugin_and_standalone_skill_share_mcp_icons():
    registry = json.loads((ROOT / "server.json").read_text())
    codex = json.loads((ROOT / CODEX).read_text())["interface"]
    claude = json.loads((ROOT / CLAUDE).read_text())
    openclaw = json.loads((ROOT / "plugin/openclaw.plugin.json").read_text())
    skill = yaml.safe_load((ROOT / COMPONENT / "agents/openai.yaml").read_text())["interface"]
    assert openclaw["icon"] == registry["icons"][0]["src"]
    assert [icon["theme"] for icon in registry["icons"]] == ["light", "dark"]
    # ClawHub reads the bundled assets/icon.png independently of the manifest.
    light = (ROOT / "plugin/assets/icon.png").read_bytes()
    dark = (ROOT / "plugin" / codex["logoDark"]).read_bytes()
    assert light != dark
    assert light == (ROOT / "plugin" / claude["icon"]).read_bytes()
    assert light == (ROOT / "plugin" / codex["logo"]).read_bytes()
    assert light == (ROOT / "plugin" / codex["composerIcon"]).read_bytes()
    assert dark == (ROOT / "plugin" / codex["composerIconDark"]).read_bytes()
    assert light == (ROOT / COMPONENT / skill["icon_large"]).read_bytes()
    small = (ROOT / COMPONENT / skill["icon_small"]).read_bytes()
    assert small.startswith(b"\x89PNG\r\n\x1a\n")
    assert struct.unpack(">II", small[16:24]) == (128, 128)
    for png, icon in zip((light, dark), registry["icons"], strict=True):
        assert png.startswith(b"\x89PNG\r\n\x1a\n") and icon["mimeType"] == "image/png"
        width, height = struct.unpack(">II", png[16:24])
        assert width == height == 512 and icon["sizes"] == ["512x512"]


def test_openclaw_install_uses_publisher_to_select_the_plugin():
    """同名独立技能也叫 openinvest，安装示例需选中维护者的插件包并保留用户权限确认。"""
    command = "openclaw plugins install clawhub:@longsizhuo/openinvest"
    for name in ("README.md", "README_zh.md"):
        lines = (ROOT / name).read_text(encoding="utf-8").splitlines()
        assert [line for line in lines if line.startswith("openclaw plugins install ")] == [command]
    for name in ("qmuse-app/src/logic.js", "scripts/index.html"):
        source = (ROOT / "experiments/cooldown-demo" / name).read_text(encoding="utf-8")
        assert f'cmds: ["{command}"]' in source
        assert source.count("openclaw plugins install ") == 1


def test_local_mcp_examples_resolve_the_installed_entry_point():
    """可执行文件和发行包不同名，直接让 uvx 解析文件名会找错包。"""
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert project["scripts"]["openinvest-mcp"] == "openinvest.connectors.mcp_server:main"
    launcher = f"uvx --from {project['name']} openinvest-mcp"
    for name in (
        "README.md",
        "README_zh.md",
        "PYPI_README.md",
        "docs/QUICK_START.md",
        "plugin/README.md",
        "experiments/cooldown-demo/qmuse-app/src/logic.js",
        "experiments/cooldown-demo/scripts/index.html",
    ):
        example = (ROOT / name).read_text(encoding="utf-8")
        assert launcher in example, name
        assert "uvx openinvest-mcp" not in example, name
