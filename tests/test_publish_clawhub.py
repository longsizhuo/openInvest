"""只用命令替身检查 ClawHub 双条目补发，不继承发布凭据。"""

import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[1]
PUBLISH = "scripts/publish_clawhub.sh"
BASH = shutil.which("bash")
pytestmark = pytest.mark.skipif(
    not BASH or not shutil.which("jq") or (
        os.name == "nt" and Path(BASH).parent.name.lower() == "system32"
    ),
    reason="补发脚本需要 Bash 和 jq",
)

# scoped metadata and exact public endpoint mocks; no real network or publishing.
COMMANDS = r"""
git() {
  case "$1" in
    status|merge-base) ;;
    rev-parse) echo 0123456789012345678901234567890123456789 ;;
    *) exit 90 ;;
  esac
}
clawhub() {
  if [[ "$1" == --registry ]]; then
    [[ "$2" == https://clawhub.ai ]] || exit 93
    shift 2
  fi
  case "$1 ${2:-}" in
    "--cli-version ") echo 0.28.3 ;;
    "package inspect"|"inspect @longsizhuo/openinvest")
      if [[ "$1" == package ]]; then
        [[ "$3" == @longsizhuo/openinvest ]] || exit 94
        response="$PACKAGE_RESPONSE"
      else
        response="$SKILL_RESPONSE"
      fi
      [[ "$response" != fail ]] || return 42
      if [[ "$response" == fail_with_json ]]; then
        if [[ "$1" == package ]]; then
          printf '%s\n' '{"package":{"name":"openinvest","family":"bundle-plugin"},"owner":{"handle":"longsizhuo"},"versions":[{"version":"1.2.3"}]}'
        else
          printf '%s\n' '{"skill":{"slug":"openinvest"},"owner":{"handle":"longsizhuo"},"versions":[{"version":"1.2.3"}]}'
        fi
        return 42
      fi
      if [[ " $* " == *" --versions "* ]]; then
        printf '%s\n' "$response"
      else
        jq -j 'del(.versions)' <<< "$response"
      fi ;;
    "package publish"|"skill publish")
      [[ " $* " == *" --version 1.2.3 "* ]] || exit 91
      printf '%s\n' "$*" >> published
      if [[ "$1" == skill && "$FAIL_SKILL" == 1 ]]; then return 43; fi ;;
    *) exit 92 ;;
  esac
}
curl() {
  case "${@: -1}" in
    "https://clawhub.ai/api/v1/packages/openinvest/versions/1.2.3") printf '%s' "$PACKAGE_EXACT" ;;
    "https://clawhub.ai/api/v1/skills/openinvest/versions/1.2.3?ownerHandle=longsizhuo") printf '%s' "$SKILL_EXACT" ;;
    *) exit 95 ;;
  esac
}
source "$0"
"""


def response(channel, versions, skill_version="1.2.2"):
    detail = ({"package": {"family": "bundle-plugin", "name": "openinvest", "latestVersion": skill_version}}
              if channel == "package" else {"skill": {"slug": "openinvest", "tags": {"latest": versions[0]}}})
    return json.dumps({**detail, "owner": {"handle": "longsizhuo"}, "versions": [{"version": v} for v in versions]})


def run_publish(tmp_path, package, skill, *args, fail_skill=False, package_exact="Version not found\n404",
                skill_exact="Version not found\n404"):
    (tmp_path / "scripts").mkdir(exist_ok=True)
    (tmp_path / PUBLISH).write_text((ROOT / PUBLISH).read_text(encoding="utf-8"), encoding="utf-8", newline="\n")
    folder = tmp_path / "plugin/skills/invest"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "SKILL.md").write_text("version: 1.2.3\n")
    for filename in ("package.json", "openclaw.plugin.json"):
        (tmp_path / "plugin" / filename).write_text('{"version":"1.2.3"}')
    log = tmp_path / "published"
    log.write_text("")
    env = dict(PATH=os.environ["PATH"], HOME=str(tmp_path), LANG="C.UTF-8", LC_ALL="C.UTF-8",
               PACKAGE_RESPONSE=package,
               SKILL_RESPONSE=skill, FAIL_SKILL=str(int(fail_skill)),
               PACKAGE_EXACT=package_exact, SKILL_EXACT=skill_exact)
    if os.name == "nt":
        env.update(SystemRoot=os.environ["SystemRoot"], TMP=str(tmp_path), TEMP=str(tmp_path))
    result = subprocess.run(
        [BASH, "-c", COMMANDS, PUBLISH, *args], cwd=tmp_path, env=env,
        capture_output=True, timeout=15,
    )
    return result, log.read_text().splitlines()


@pytest.mark.parametrize(("package", "skill", "expected"), [
    (["1.2.2"], ["1.2.2"], ["package", "skill"]),
    (["1.2.2"], ["1.2.3"], ["package"]),
    (["1.2.3"], ["1.2.2"], ["skill"]),
    (["1.2.3"], ["1.2.3"], []),
    (["1.2.4", "1.2.3"], ["1.2.3"], []),
])
def test_publish_only_missing_versions(tmp_path, package, skill, expected):
    result, calls = run_publish(tmp_path, response("package", package, skill[0]), response("skill", skill))
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert [c.split()[0] for c in calls] == expected


@pytest.mark.parametrize("channel", ["package", "skill"])
@pytest.mark.parametrize("bad", [
    "fail", "fail_with_json", "", "{}", "bad json", '{"versions":[{}]}', '{"versions":null}', '{"versions":[{"version":""}]}',
])
def test_inspection_failure_prevents_both_uploads(tmp_path, channel, bad):
    inputs = {name: response(name, ["1.2.2"]) for name in ("package", "skill")}
    inputs[channel] = bad
    result, calls = run_publish(tmp_path, **inputs)
    assert result.returncode != 0
    assert not calls


def test_retry_after_skill_failure_and_offline_preview(tmp_path):
    package, skill = response("package", ["1.2.2"]), response("skill", ["1.2.2"])
    result, calls = run_publish(tmp_path, package, skill, fail_skill=True)
    assert result.returncode == 43
    assert [c.split()[0] for c in calls] == ["package", "skill"]
    result, calls = run_publish(tmp_path, response("package", ["1.2.3"]), skill)
    assert result.returncode == 0 and len(calls) == 1 and calls[0].startswith("skill publish ")
    result, calls = run_publish(tmp_path, "fail", "fail", "--dry-run")
    assert result.returncode == 0 and len(calls) == 2
    assert all("--dry-run" in c.split() for c in calls)

def test_exact_check_does_not_republish_when_version_absent_from_list(tmp_path):
    package = response("package", ["1.2.2"])
    skill = response("skill", ["1.2.2"])
    version = {"version": {"version": "1.2.3"}}
    package_exact = json.dumps({**version, "package": {"name": "openinvest", "family": "bundle-plugin"}}) + "\n200"
    skill_exact = json.dumps({**version, "skill": {"slug": "openinvest"}}) + "\n200"
    result, calls = run_publish(tmp_path, package, skill, package_exact=package_exact, skill_exact=skill_exact)
    assert result.returncode == 0 and not calls


@pytest.mark.parametrize("bad", ["Unauthorized\n401", "Not found\n404", "bad json\n200",
                                  '{"package":{"family":"skill"},"version":{"version":"1.2.3"}}\n200'])
def test_exact_check_must_fail_closed(tmp_path, bad):
    result, calls = run_publish(tmp_path, response("package", ["1.2.2"]), response("skill", ["1.2.2"]),
                                package_exact=bad)
    assert result.returncode != 0 and not calls


def test_wrong_owner_or_family_and_fake_dry_run_text_fail_closed(tmp_path):
    skill = response("skill", ["1.2.2"])
    for bad in (response("package", ["1.2.2"]).replace("bundle-plugin", "skill"),
                response("package", ["1.2.2"]).replace("longsizhuo", "other")):
        result, calls = run_publish(tmp_path, bad, skill)
        assert result.returncode != 0 and not calls
    result, calls = run_publish(tmp_path, "fail", "fail", "--changelog", "text --dry-run text")
    assert result.returncode != 0 and not calls
