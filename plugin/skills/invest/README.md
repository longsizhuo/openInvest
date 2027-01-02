# invest skill — daily usage

The **daily-usage agent skill** for openInvest. View portfolio / run the committee / add or trim
positions / "btw" correlation analysis.

> When `doctor` returns `needs_setup`, the plugin can use the companion `invest-setup`
> skill. The standalone ClawHub skill includes only `invest`. See its
> [onboarding guide](references/onboarding.md) for local setup.

## Directory layout

```
skills/invest/
├── SKILL.md          ← agent trigger guide (decision tree / subcommands / Web API endpoints)
├── scripts/
│   └── run.sh        ← subcommand dispatcher (internally pulls the backend from PyPI via `uvx`, version pinned in this file)
├── references/
│   ├── committee-protocol.md     ← detailed Coordinator-path stages
│   ├── two-paths.md              ← Coordinator vs Direct differences
│   ├── adding-assets.md          ← adding a new tracked symbol
│   ├── troubleshooting.md        ← read when doctor is all green but things still fail
│   └── onboarding.md             ← detailed onboarding flow (also referenced by the invest-setup skill)
└── README.md         ← you are here
```

## Installation

For a Claude Code installation from source, run this from the openInvest repository root.

```bash
bash skills/install.sh
```

`install.sh` installs into `~/.claude/skills/invest/` and `~/.claude/skills/invest-setup/`,
whose contents are symlinks pointing back at the source directory — updates to `SKILL.md` /
`scripts/` take effect immediately, no reinstall needed. The backend itself is distributed via
PyPI at the version pinned in `run.sh`; `git pull` in the clone moves that pin.

## Workflow when changing the protocol

```bash
vim plugin/skills/invest/SKILL.md
bash plugin/skills/invest/scripts/run.sh status
git diff -- plugin/skills/invest
```

## Relationship with the invest-setup skill

| | invest (this skill) | invest-setup |
|---|---|---|
| When it triggers | Daily — "show portfolio" (看持仓), "analyze X" (分析 X), "add to a position" (加仓) | First time — "set up invest / 帮我初始化 invest", or `doctor` returns `needs_setup` |
| Frequency | High-frequency, continuous use | Once (retires after onboarding) |
| Local launcher | `scripts/run.sh` | Uses the same file in the adjacent `invest` skill |
| Local setup | `references/onboarding.md` | Links to the guide in `invest` |

The design follows OpenClaw's [`convex-setup-auth`](https://github.com/openclaw/clawhub/tree/main/.agents/skills/convex-setup-auth)
pattern: **one skill per single working scenario**.

## Custom installation path

```bash
CLAUDE_SKILLS_DIR=/some/other/path bash skills/install.sh
```

Usually unnecessary — Claude Code reads skills from `~/.claude/skills/<name>/` by default.

## Uninstall

Delete the two folders `~/.claude/skills/invest` and `~/.claude/skills/invest-setup`.

The repository itself is unaffected.

## Cross-agent compatibility

SKILL.md follows the [agentskills.io](https://agentskills.io) open standard and is theoretically
compatible with 35+ agent clients: Claude Code / Cursor / OpenCode / OpenHands / Cline / Goose /
Gemini CLI / Codex, etc. The repository installer defaults to `~/.claude/skills/`.
Set `CLAUDE_SKILLS_DIR` to choose a different destination.

For OpenClaw, run `openclaw plugins install clawhub:@longsizhuo/openinvest` to get the
plugin with its skills and hosted MCP configuration. Review the publisher and
[requested permissions](https://docs.openclaw.ai/cli/plugins/install) before approving.

## Also read

- The full SKILL.md protocol: [`SKILL.md`](SKILL.md)
- Project architecture wiki: [openInvest documentation](https://github.com/longsizhuo/openInvest-docs/tree/main/wiki)
- Two-path decision: [`references/two-paths.md`](references/two-paths.md)
