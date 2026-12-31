"""Exercise the release workflow with local GitHub CLI responses only."""

import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest
import yaml


ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github/workflows"
RELEASE = yaml.load((WORKFLOWS / "release-please.yml").read_text(), Loader=yaml.BaseLoader)
STEPS = RELEASE["jobs"]["release-please"]["steps"]
GATE = next(step for step in STEPS if step.get("id") == "gate")
MERGE = next(step for step in STEPS if step.get("name") == "Auto-merge release PRs")
MAIN = "a" * 40
HEAD = "b" * 40


def test_only_generated_release_commits_skip_the_duplicate_pr_run():
    config = json.loads((ROOT / "release-please-config.json").read_text())
    for package in config["packages"].values():
        pattern = package.get("pull-request-title-pattern", config["pull-request-title-pattern"])
        assert pattern.endswith("${version} [skip ci]")
    triggers = yaml.load((WORKFLOWS / "ci.yml").read_text(), Loader=yaml.BaseLoader)["on"]
    for event in ("push", "pull_request"):
        assert triggers[event] == {"branches": ["main"]}
    assert STEPS.index(GATE) < STEPS.index(next(s for s in STEPS if s.get("id") == "rp")) < STEPS.index(MERGE)


# Bash functions shadow the CLI even on developer machines with real credentials.
FAKE_GH = r"""
gh() {
  case "$1 $2" in
    "api repos/example/invest/commits/main") echo "$MAIN" ;;
    "api repos/example/invest/commits/$MAIN") echo contributor ;;
    "run list")
      [[ "$*" == *"--workflow ci.yml --event push --commit $MAIN "* ]] || exit 8
      echo "completed/$CONCLUSION" ;;
    "pr list")
      [[ "$*" == *"--base main --state open "* ]] || exit 9
      jq -r "${@: -1}" <<< "$PULLS" ;;
    "pr merge") printf '%s\n' "$@" >> "$RUNNER_TEMP/merged" ;;
    *) echo "Unexpected gh command" >&2; exit 10 ;;
  esac
}
"""


def run_step(step, folder, **params):
    env = dict(PATH=os.environ["PATH"], GITHUB_REPOSITORY="example/invest", GITHUB_REPOSITORY_OWNER="example",
               RUNNER_TEMP=str(folder), GITHUB_OUTPUT=str(folder / "output"), **params)
    return subprocess.run(["bash", "-eo", "pipefail", "-c", FAKE_GH + step["run"]],
                          env=env, text=True, capture_output=True, timeout=5)


@pytest.mark.skipif(not shutil.which("bash"), reason="GitHub release jobs use Bash")
@pytest.mark.parametrize("conclusion", ["failure", "cancelled"])
def test_unsuccessful_main_ci_stops_release(tmp_path, conclusion):
    result = run_step(GATE, tmp_path, MAIN=MAIN, CONCLUSION=conclusion)
    assert result.returncode == 1 and "::error::" in result.stdout
    assert not (tmp_path / "output").exists()


@pytest.mark.skipif(not shutil.which("bash") or not shutil.which("jq"), reason="Needs Bash and jq")
def test_only_merge_generated_head_after_successful_main_ci(tmp_path):
    gate = run_step(GATE, tmp_path, MAIN=MAIN, CONCLUSION="success")
    assert gate.returncode == 0, gate.stderr
    assert (tmp_path / "output").read_text().strip() == f"sha={MAIN}"
    title = "chore(main): release 1.2.3"
    release = {
        "number": 1, "title": title + " [skip ci]", "author": {"login": "app/github-actions"},
        "isCrossRepository": False, "headRefOid": HEAD,
        "headRefName": "release-please--branches--main--components--invest",
    }
    pulls = json.dumps([
        release,
        {**release, "number": 2, "author": {"login": "contributor"}},
        {**release, "number": 3, "isCrossRepository": True},
        {**release, "number": 4, "headRefName": "feat/ordinary"},
    ])
    merged = tmp_path / "merged"
    moved = run_step(MERGE, tmp_path, MAIN="c" * 40, GATED=MAIN, PULLS=pulls)
    assert moved.returncode == 0 and not merged.exists(), moved.stderr
    result = run_step(MERGE, tmp_path, MAIN=MAIN, GATED=MAIN, PULLS=pulls)
    assert result.returncode == 0, result.stderr
    args = merged.read_text().splitlines()
    assert args[:3] == ["pr", "merge", "1"] and args.count("merge") == 1
    assert args[args.index("--match-head-commit") + 1] == HEAD
    assert args[args.index("--body") + 1] == title
    assert "[skip ci]" not in merged.read_text()
