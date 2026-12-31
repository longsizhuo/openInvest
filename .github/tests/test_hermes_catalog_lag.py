"""Execute the workflow's actual Bash with real Git histories and offline API doubles.

Run with python3 .github/tests/test_hermes_catalog_lag.py (stdlib + git + jq + bash).
No application imports, credentials, remote Git operations or real issue writes.
"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import textwrap
import unittest


ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github/workflows/hermes-catalog-lag.yml"
DAY = 86400
NOW = 1798454980
RECOVERED = "<!-- hermes-catalog-lag:recovered -->"
LAGGING = "<!-- hermes-catalog-lag:lagging -->"

STUB = r'''#!/usr/bin/env python3
import json, os, pathlib, subprocess, sys
state_path = pathlib.Path(os.environ["FIXTURE_STATE"])
state = json.loads(state_path.read_text())
name = pathlib.Path(sys.argv[0]).name
args = sys.argv[1:]
if name == "curl":
    assert args == ["-fsSL", "https://hermes-agent.nousresearch.com/docs/api/plugin-catalog.json"]
    print(json.dumps({"entries": state["entries"]}))
elif name == "date":
    assert args == ["+%s"]
    print(state["now"])
elif name == "gh":
    assert args[0] == "issue", args
    command = args[1]
    state["calls"].append(args)
    if command in ("list", "view"):
        issue = state["issue"]
        data = ([issue] if issue else []) if command == "list" else issue
        assert data is not None
        query = args[args.index("--jq") + 1]
        result = subprocess.run(["jq", "-r", query], input=json.dumps(data),
                                text=True, capture_output=True, check=True)
        print(result.stdout, end="")
    elif command == "create":
        assert state["issue"] is None
        state["issue"] = {"number": 674, "title": args[args.index("--title") + 1],
                          "body": args[args.index("--body") + 1], "comments": []}
    elif command == "comment":
        assert args[2] == str(state["issue"]["number"])
        state["issue"]["comments"].append({"body": args[args.index("--body") + 1]})
    else:
        raise AssertionError("unexpected issue mutation: " + repr(args))
    state_path.write_text(json.dumps(state))
else:
    raise AssertionError(name)
'''


class CatalogLagTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="hermes-lag-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        bins = self.root / "bin"
        bins.mkdir()
        # The shell and doubles cannot fall through to real curl/gh or user config.
        for name in ("git", "jq", "bash", "head", "grep", "python3"):
            executable = shutil.which(name)
            self.assertIsNotNone(executable, name)
            (bins / name).symlink_to(executable)
        for name in ("curl", "gh", "date"):
            script = bins / name
            script.write_text(STUB)
            script.chmod(0o755)
        self.state_path = self.root / "state.json"
        self.env = {"PATH": str(bins), "HOME": str(self.root), "LC_ALL": "C.UTF-8",
                    "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
                    "GIT_AUTHOR_NAME": "Fixture", "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
                    "GIT_COMMITTER_NAME": "Fixture", "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
                    "FIXTURE_STATE": str(self.state_path)}
        self.git("init", "-q")
        self.base = self.commit(plugin="base", age=200 * DAY)
        self.state = {"entries": [], "now": NOW, "calls": [],
                      "issue": {"number": 674, "title": "Hermes 官方目录落后：old pin",
                                "body": "legacy lag alert", "comments": []}}

    def git(self, *args, data=None, env=None):
        return subprocess.run(["git", *args], cwd=self.repo, env=env or self.env,
                              input=data, text=True, capture_output=True, check=True).stdout.strip()

    def commit(self, *, plugin="base", backend="base", parents=(), age=0):
        blob = self.git("hash-object", "-w", "--stdin", data=plugin)
        plugin_tree = self.git("mktree", data=f"100644 blob {blob}\tplugin.yaml\n")
        backend_blob = self.git("hash-object", "-w", "--stdin", data=backend)
        tree = self.git("mktree", data=f"100644 blob {backend_blob}\tbackend.txt\n040000 tree {plugin_tree}\tplugin\n")
        env = self.env | {key: f"{NOW - age} +0000" for key in ("GIT_AUTHOR_DATE", "GIT_COMMITTER_DATE")}
        return self.git("commit-tree", tree, *(part for p in parents for part in ("-p", p)),
                        data="fixture\n", env=env)

    def tag(self, version, commit, annotated=False):
        tag = f"invest-skill-v{version}"
        args = ("-a", "-m", "fixture") if annotated else ()
        self.git("tag", *args, tag, commit)
        return tag

    def run_workflow(self, pin, *, no_entry=False):
        self.state["entries"] = [] if no_entry else [{"name": "openinvest", "sha": pin}]
        self.state_path.write_text(json.dumps(self.state))
        source = WORKFLOW.read_text().split("        run: |\n", 1)[1]
        result = subprocess.run(["bash", "-c", textwrap.dedent(source)], cwd=self.repo,
                                env=self.env, text=True, capture_output=True, timeout=20)
        self.state = json.loads(self.state_path.read_text())
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout

    def mutations(self):
        return [call for call in self.state["calls"] if call[1] in ("create", "comment")]

    def last_body(self):
        issue = self.state["issue"]
        return issue["comments"][-1]["body"] if issue["comments"] else issue["body"]

    def stale_branch(self):
        old = self.commit(plugin="abandoned", parents=(self.base,), age=190 * DAY)
        self.tag("0.11.0", old)
        return old

    def test_latest_pin_ignores_abandoned_190_day_tag(self):
        self.stale_branch()
        latest = self.commit(plugin="latest", parents=(self.base,), age=8 * DAY)
        self.tag("0.39.0", latest)
        self.run_workflow(latest)
        self.assertIn(RECOVERED, self.last_body())
        self.assertNotIn("190", self.last_body())
        self.assertEqual(len(self.mutations()), 1)

    def test_backend_release_pin_after_latest_tag_recovers(self):
        self.stale_branch()
        latest = self.commit(plugin="latest", parents=(self.base,), age=8 * DAY)
        self.tag("0.39.0", latest)
        pin = self.commit(plugin="latest", backend="new", parents=(latest,))
        self.run_workflow(pin)
        self.assertIn(RECOVERED, self.last_body())

    def test_zero_plugin_commits_recovers_without_latest_ancestry(self):
        latest = self.commit(backend="released", parents=(self.base,), age=10 * DAY)
        self.tag("0.39.0", latest)
        pin = self.commit(backend="other", parents=(self.base,))
        self.run_workflow(pin)
        self.assertIn(RECOVERED, self.last_body())

    def test_recovery_does_not_create_issue(self):
        self.tag("0.39.0", self.base)
        self.state["issue"] = None
        self.run_workflow(self.base)
        self.assertEqual(self.mutations(), [])

    def test_recovery_once_even_after_manual_reply(self):
        self.tag("0.39.0", self.base)
        self.run_workflow(self.base)
        self.state["issue"]["comments"].append({"body": "human acknowledgement"})
        self.run_workflow(self.base)
        self.assertEqual(len(self.mutations()), 1)

    def test_less_than_seven_days_ignores_old_branch(self):
        self.stale_branch()
        latest = self.commit(plugin="new", parents=(self.base,), age=6 * DAY)
        self.tag("0.39.0", latest)
        output = self.run_workflow(self.base)
        self.assertIn("only 6 days old", output)
        self.assertEqual(self.mutations(), [])

    def test_seven_day_boundary(self):
        for age, expected in ((7 * DAY - 1, 0), (7 * DAY, 1)):
            with self.subTest(age=age):
                latest = self.commit(plugin="new", parents=(self.base,), age=age)
                self.git("tag", "-f", "invest-skill-v0.39.0", latest)
                self.run_workflow(self.base)
                self.assertEqual(len(self.mutations()), expected)
        self.assertIn("已 7 天", self.last_body())

    def test_clock_starts_at_first_missing_release_not_newest(self):
        first = self.commit(plugin="first", parents=(self.base,), age=8 * DAY)
        self.tag("0.38.0", first, annotated=True)
        latest = self.commit(plugin="latest", parents=(first,), age=DAY)
        self.tag("0.39.0", latest)
        self.run_workflow(self.base)
        self.assertIn("`invest-skill-v0.38.0`", self.last_body())
        self.assertIn("已 8 天", self.last_body())
        self.assertIn("落后 2 个提交", self.last_body())

    def test_merged_side_branch_tag_cannot_start_lag_clock(self):
        old = self.stale_branch()
        pin = self.commit(plugin="pin", parents=(self.base,), age=20 * DAY)
        latest = self.commit(plugin="new", parents=(pin, old), age=DAY)
        self.tag("0.39.0", latest)
        self.run_workflow(pin)
        self.assertEqual(self.mutations(), [])

    def test_release_without_plugin_changes_cannot_start_clock(self):
        backend = self.commit(backend="new", parents=(self.base,), age=20 * DAY)
        self.tag("0.38.0", backend)
        latest = self.commit(plugin="new", parents=(backend,), age=DAY)
        self.tag("0.39.0", latest)
        self.run_workflow(self.base)
        self.assertEqual(self.mutations(), [])

    def test_unknown_pin_reports_uncertainty_without_recovery(self):
        self.tag("0.39.0", self.base)
        self.run_workflow("a" * 40)
        self.assertIn("没法判断", self.last_body())
        self.assertNotIn(RECOVERED, self.last_body())

    def test_diverged_pin_with_plugin_changes_warns_without_dating(self):
        latest = self.commit(plugin="latest", parents=(self.base,), age=20 * DAY)
        self.tag("0.39.0", latest)
        pin = self.commit(plugin="fork", parents=(self.base,), age=DAY)
        output = self.run_workflow(pin)
        self.assertIn("cannot date lag", output)
        self.assertEqual(self.mutations(), [])

    def test_missing_catalog_entry_leaves_issue_untouched(self):
        self.tag("0.39.0", self.base)
        self.run_workflow(self.base, no_entry=True)
        self.assertEqual(self.mutations(), [])

    def test_missing_tags_leaves_issue_untouched(self):
        self.run_workflow(self.base)
        self.assertEqual(self.mutations(), [])

    def test_real_lag_creates_issue_and_deduplicates_after_manual_reply(self):
        latest = self.commit(plugin="new", parents=(self.base,), age=8 * DAY)
        self.tag("0.39.0", latest)
        self.state["issue"] = None
        self.run_workflow(self.base)
        self.assertIn(LAGGING, self.last_body())
        self.assertEqual(self.mutations()[0][1], "create")
        self.state["issue"]["comments"].append({"body": "human acknowledgement"})
        self.run_workflow(self.base)
        self.assertEqual(len(self.mutations()), 1)

    def test_legacy_alert_still_deduplicates(self):
        latest = self.commit(plugin="new", parents=(self.base,), age=8 * DAY)
        tag = self.tag("0.39.0", latest)
        self.state["issue"]["body"] = f"legacy alert {self.base} `{tag}`"
        self.run_workflow(self.base)
        self.assertEqual(self.mutations(), [])

    def test_new_lag_after_recovery_is_reported_even_for_same_pin_and_tag(self):
        latest = self.commit(plugin="new", parents=(self.base,), age=8 * DAY)
        tag = self.tag("0.39.0", latest)
        self.state["issue"]["comments"].append({"body": f"{RECOVERED}\n{self.base} `{tag}`"})
        self.run_workflow(self.base)
        self.assertIn(LAGGING, self.last_body())
        self.run_workflow(latest)
        self.assertIn(RECOVERED, self.last_body())
        self.run_workflow(latest)
        self.assertEqual(len(self.mutations()), 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
