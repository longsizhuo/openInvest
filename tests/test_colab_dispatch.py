"""Offline coverage for Colab dispatch, Google Drive, and the Hosted MCP bridge."""

import io
import json
import os
import re
import stat
import subprocess
import sys
import tarfile
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError
from email.parser import BytesParser
from email.policy import default as email_policy
from hashlib import blake2s
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest

from scripts.colab import auth, bootstrap, budget, dispatch, drive, mcp_bridge
from scripts.colab.bootstrap import (
    DEFAULT_CUDA_INDEX_URL,
    DEFAULT_REPO_URL,
    REMOTE_DATASET,
    REMOTE_OUTPUTS,
    build_install_commands,
    plan_dependency_install,
    render_remote_bootstrap,
    write_tar,
)
from scripts.colab.registry import list_jobs, resolve_job

_REPO = Path(__file__).resolve().parents[1]
_USAGE_OUTPUT = "Current balance: 1,234.50 compute units\nUsage rate: 4.82/hr\nActive assignments: 2"
_EMPTY_SESSIONS = "[colab] No active sessions found on server.\n"
_JOBS = {
    "oss-price-benchmark": ("scripts/research/oss_price_benchmark.py", False, "L4", False, "research-models"),
    "finbert-news-replay": ("scripts/research/finbert_news_replay.py", False, "L4", False, "finbert"),
    "chronos-cache-warm": ("openinvest research-cache warm", True, "L4", False, "research-models"),
    "dspy-trainset": ("scripts/research/build_dspy_trainset_v5.py", False, None, True, "base"),
    "dspy-regret-opt": ("scripts/research/rl_optimize_regret.py", False, None, True, "dspy"),
    "dspy-prompt-opt": ("scripts/research/rl_optimize_prompts_v5.py", False, None, True, "dspy"),
    "dspy-eval": ("scripts/research/rl_eval_signature_v52.py", False, None, True, "dspy"),
    "oracle-redesign": ("experiments/oracle_redesign/run_oracle_redesign.py", False, None, True, "base"),
    "regret-sweep": ("scripts/research/sweep_runner.py", False, None, True, "base"),
    "regret-scoring": ("scripts/research/regret_scoring.py", False, None, True, "base"),
    "full-validation": ("scripts/research/full_validation.py", False, None, True, "base"),
    "path-calibration": ("scripts/research/fit_path_calibration.py", False, None, True, "base"),
    "event-attribution": ("scripts/research/analyze_news_attribution.py", False, None, False, "base"),
}


@pytest.mark.parametrize("name", _JOBS)
def test_registered_job(name):
    """Check each registered job's exact entry point and recommended shape."""
    job = resolve_job(name)
    assert (job.script_or_module, job.is_cli_cmd, job.default_gpu, job.default_high_mem, job.dependency_profile) == _JOBS[name]
    assert job.category and job.description
    if not job.is_cli_cmd:
        assert (_REPO / job.script_or_module).is_file()


def test_job_listing_and_custom_defaults():
    """List all registered jobs and keep the templates immutable."""
    jobs = list_jobs()
    assert {job.name for job in jobs} == {*_JOBS, "custom"}
    assert len({job.category for job in jobs}) == 5
    with pytest.raises(FrozenInstanceError):
        jobs[0].name = "changed"
    with pytest.raises(ValueError, match="Unknown Colab job"):
        resolve_job("missing")
    scoring = resolve_job("regret-scoring")
    assert scoring.category == "validation"
    assert scoring.description == "Score sealed committee regret trajectories offline."


@pytest.mark.parametrize("path", ["scripts/research/local.py", "experiments/nested/demo.py"])
def test_custom_job(path):
    """Accept canonical repository entries under either allowed directory."""
    assert resolve_job("custom", path).script_or_module == path


@pytest.mark.parametrize("path", [
    None, "../escape.py", "/tmp/escape.py", "scripts/../escape.py", "scripts/nested/../job.py",
    "other/job.py", "scripts/job.txt", "scripts//job.py", "scripts/./job.py", "scripts/job.py/",
    "scripts\\job.py", "C:/scripts/job.py", "scripts/job\x00.py",
])
def test_custom_rejects_invalid_paths(path):
    """Reject noncanonical paths, invalid extensions, and paths outside the allowlist."""
    with pytest.raises(ValueError, match="--script"):
        resolve_job("custom", path)


@pytest.mark.parametrize("profile", ["research-models", "finbert"])
def test_install_model_dependencies(profile):
    """Use the CUDA index and bypass project sources only on the GPU install path."""
    pip = ["uv", "pip", "install", "--python", ".venv/bin/python"]
    assert plan_dependency_install(profile, True) == [
        [*pip, "torch", "--index-url", "https://download.pytorch.org/whl/cu124"],
        [*pip, "--no-sources", "-e", f".[{profile}]"],
    ]
    assert plan_dependency_install(profile, False) == [["uv", "sync", "--frozen", "--no-dev", "--extra", profile]]
    gpu_plan = build_install_commands(profile, True)
    assert gpu_plan[0] == ["uv", "venv", "--python", "3.13", ".venv"]
    assert gpu_plan[1][-1] == DEFAULT_CUDA_INDEX_URL
    assert plan_dependency_install(profile, True, "https://wheel.example.invalid/cu")[0][-1].endswith("/cu")


@pytest.mark.parametrize(("profile", "packages"), [("base", ["."]), ("dspy", [".", "dspy"])])
def test_install_base_dependencies(profile, packages):
    """Check the editable install for the base and DSPy profiles."""
    expected = [["uv", "pip", "install", "--python", ".venv/bin/python", "-e", *packages]]
    assert plan_dependency_install(profile, False) == plan_dependency_install(profile, True) == expected


def _test_checkout(tmp_path, script, *, symlink=False):
    """Commit a small local repository for running the generated bootstrap."""
    repo = tmp_path / "checkout"
    (repo / "scripts").mkdir(parents=True)
    entry = repo / "scripts/job.py"
    if symlink:
        (repo / "elsewhere.py").write_text(script, encoding="utf-8")
        entry.symlink_to("../elsewhere.py")
    else:
        entry.write_text(script, encoding="utf-8")
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run([
        "git", "-c", "user.name=Test Runner", "-c", "user.email=ci@example.invalid", "commit", "-qm", "fixture",
    ], cwd=repo, check=True)
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    return repo, sha


@pytest.mark.skipif(os.name == "nt", reason="The bootstrap executes on a Linux VM.")
@pytest.mark.parametrize("preset", [False, True])
def test_remote_bootstrap_packages_failed_job(tmp_path, preset):
    """Keep explicit paths, apply defaults, and archive both logs even on failure."""
    repo, sha = _test_checkout(tmp_path, """
import os
import sys
from pathlib import Path

data = Path(os.environ['OPENINVEST_COLAB_DATA_DIR'])
output = Path(os.environ['OPENINVEST_COLAB_OUTPUT_DIR'])
home = Path(os.environ['INVEST_HOME'])
cache = Path(os.environ['OPENINVEST_SHARED_CACHE_DIR'])
assert home == Path(os.environ.get('TEST_EXPECTED_HOME', data))
assert cache == Path(os.environ.get('TEST_EXPECTED_CACHE', output / 'shared-cache'))
cache.mkdir()
(cache / 'forecasts.json').write_text('{}')
content = (data / 'input.txt').read_text()
assert content == Path('../data/input.txt').read_text()
result = output / 'result.txt'
result.write_text(content + sys.argv[1])
assert result.samefile('../outputs/result.txt')
print('stdout fixture')
print('stderr fixture', file=sys.stderr)
raise SystemExit(7)
""")
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    uv = fake_bin / "uv"
    uv.write_text("#!/usr/bin/env python3\n" + """
import os
import sys
from pathlib import Path

if sys.argv[1] == 'venv':
    assert sys.argv[2:] == ['--python', '3.13', '.venv']
    Path('.venv/bin').mkdir(parents=True)
    Path('.venv/bin/python').symlink_to(os.environ['TEST_PYTHON'])
else:
    assert sys.argv[1:] == ['pip', 'install', '--python', '.venv/bin/python', '-e', '.']
""", encoding="utf-8")
    uv.chmod(0o755)
    smi = fake_bin / "nvidia-smi"
    smi.write_text("#!/bin/sh\nprintf 'Test GPU\\n'\n", encoding="utf-8")
    smi.chmod(0o755)

    raw_data = tmp_path / "dataset"
    (raw_data / "memory").mkdir(parents=True)
    (raw_data / "input.txt").write_text("input ", encoding="utf-8")
    dataset = tmp_path / "dataset.tar.gz"
    write_tar(raw_data, dataset)
    archive = tmp_path / "outputs.tar.gz"
    bootstrap = tmp_path / "bootstrap.py"
    extra = "--label=$VALUE; 'quoted'"
    bootstrap.write_text(render_remote_bootstrap(
        resolve_job("custom", "scripts/job.py"), repo_url=str(repo), sha=sha,
        extra_args=[extra], dataset_archive=str(dataset), outputs_archive=str(archive),
    ), encoding="utf-8")
    env = {**os.environ, "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}", "TEST_PYTHON": sys.executable}
    if preset:
        env["TEST_EXPECTED_HOME"] = env["INVEST_HOME"] = str(tmp_path / "explicit-home")
        env["TEST_EXPECTED_CACHE"] = env["OPENINVEST_SHARED_CACHE_DIR"] = str(tmp_path / "explicit-cache")
    else:
        env.pop("INVEST_HOME", None)
        env.pop("OPENINVEST_SHARED_CACHE_DIR", None)
    run = subprocess.run([sys.executable, str(bootstrap)], env=env, capture_output=True, text=True, timeout=20)
    assert run.returncode == 7, run.stderr
    output = tmp_path / "artifacts"
    dispatch.safe_extract_tar(archive, output)
    assert (output / "result.txt").read_text(encoding="utf-8") == f"input {extra}"
    assert (output / "stdout.log").read_text(encoding="utf-8") == "stdout fixture\n"
    assert (output / "stderr.log").read_text(encoding="utf-8") == "stderr fixture\n"
    assert "stdout fixture\n" in run.stdout and "stderr fixture\n" in run.stderr
    cache = tmp_path / "explicit-cache" if preset else output / "shared-cache"
    assert (cache / "forecasts.json").read_text(encoding="utf-8") == "{}"
    manifest = json.loads((output / "run_manifest.json").read_text(encoding="utf-8"))
    assert manifest == {"sha": sha, "gpu": "Test GPU", "duration_s": manifest["duration_s"], "exit_code": 7}
    assert manifest["duration_s"] >= 0


@pytest.mark.skipif(os.name == "nt", reason="Colab streams subprocess pipes on Linux.")
def test_remote_logs_are_flushed_while_the_process_runs(tmp_path, monkeypatch):
    """Both streams must make it to the terminal and log files before the child can finish."""
    class Relay(io.StringIO):
        """Acknowledge a flushed console write only after its log copy is visible."""

        def __init__(self, name):
            """Bind the stream to the corresponding job log and acknowledgement file."""
            super().__init__()
            self.name = name

        def flush(self):
            """Confirm terminal delivery and byte-for-byte logging."""
            assert (tmp_path / f"{self.name}.log").read_bytes() == self.getvalue().encode()
            (tmp_path / f"{self.name}.ack").touch()

    script = """
from pathlib import Path
import sys
import time

print('early stdout', flush=True)
print('early stderr', file=sys.stderr, flush=True)
deadline = time.monotonic() + 5
while not all(Path(f'{name}.ack').is_file() for name in ('stdout', 'stderr')):
    if time.monotonic() > deadline:
        raise SystemExit(9)
    time.sleep(0.01)
"""
    stdout, stderr = Relay("stdout"), Relay("stderr")
    with monkeypatch.context() as patched:
        patched.setattr(bootstrap.sys, "stdout", stdout)
        patched.setattr(bootstrap.sys, "stderr", stderr)
        code = bootstrap._run_with_logs([sys.executable, "-c", script], tmp_path, os.environ, tmp_path)
    assert code == 0
    assert (stdout.getvalue(), stderr.getvalue()) == ("early stdout\n", "early stderr\n")


@pytest.mark.skipif(os.name == "nt", reason="The bootstrap executes on a Linux VM.")
def test_remote_bootstrap_rejects_checkout_escape(tmp_path):
    """Validate a checked-out custom path again after resolving its symlinks."""
    repo, sha = _test_checkout(tmp_path, "raise SystemExit(0)", symlink=True)
    archive = tmp_path / "outputs.tar.gz"
    worker = tmp_path / "bootstrap.py"
    worker.write_text(render_remote_bootstrap(
        resolve_job("custom", "scripts/job.py"), repo_url=str(repo), sha=sha, outputs_archive=str(archive),
    ), encoding="utf-8")
    run = subprocess.run([sys.executable, str(worker)], capture_output=True, text=True, timeout=20)
    assert run.returncode != 0
    assert "must resolve to a .py file under scripts/ or experiments/" in run.stderr
    assert not archive.exists()


def test_cuda_install_pins_and_checks_the_selected_wheel(tmp_path, monkeypatch):
    """Carry the project's torch requirement and the installed CUDA version into uv."""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "pyproject.toml").write_text(
        '[project.optional-dependencies]\nfinbert = ["torch>=2.9.1,<3", "transformers"]\n', encoding="utf-8",
    )
    runs = []

    def fake_run(argv, **kwargs):
        """Capture the constraints as observed by each installer invocation."""
        assert kwargs == {"cwd": repo, "check": True}
        pin = Path(argv[-1]).read_text(encoding="utf-8") if "--constraint" in argv else None
        runs.append((argv, pin))

    def installed_version(argv, **kwargs):
        """Report a CUDA wheel version from the virtual environment."""
        assert argv[0] == str(repo / ".venv/bin/python")
        return "2.9.1+cu126\n"

    monkeypatch.setattr(bootstrap.subprocess, "run", fake_run)
    monkeypatch.setattr(bootstrap.subprocess, "check_output", installed_version)
    bootstrap._install("uv", repo, "finbert", build_install_commands("finbert", True))
    assert [pin for _, pin in runs] == [None, "torch>=2.9.1,<3\n", "torch==2.9.1+cu126\n", None]
    assert "--no-sources" in runs[2][0]
    assert "torch.cuda.is_available()" in runs[3][0][-1]


def test_parse_usage():
    """Recognize current CLI output and partial or differently formatted readings."""
    assert budget.parse_colab_usage(_USAGE_OUTPUT) == budget.UsageSnapshot(1234.5, 4.82, _USAGE_OUTPUT)
    output = "\x1b[32mBalance (CU): -0.5\x1b[0m"
    assert budget.parse_colab_usage(output) == budget.UsageSnapshot(-0.5, None, output)
    assert budget.parse_colab_usage("Consumption rate (CU/hour): 2.25").usage_rate_per_hour == 2.25
    assert budget.parse_colab_usage("Available compute units balance: 100").balance_cu == 100
    assert budget.parse_colab_usage("Account info is unavailable") is None
    with pytest.raises(TypeError):
        budget.parse_colab_usage(None)


def test_budget_checks_and_overrides(tmp_path, monkeypatch):
    """Apply monthly and balance limits independently against the configured ledger."""
    path = tmp_path / "ledger.json"
    monkeypatch.setenv("OPENINVEST_COLAB_LEDGER", str(path))
    assert budget.default_ledger_path() == path
    assert budget.machine_shape_key(None, False) == "CPU"
    assert budget.machine_shape_key(None, True) == "CPU_HIGH_MEM"
    assert budget.machine_shape_key("a100", True) == "A100"
    assert budget.estimate_cu("L4", 1800) == pytest.approx(2.41)
    budget.record_run(path, job="custom", sha="abc", shape="L4", duration_s=3600, exit_code=0, timestamp="2025-04-18T00:00:00Z")
    with pytest.raises(budget.BudgetExceededError, match="monthly budget.*4.82"):
        budget.check_budget(path, month_cap=4.82, min_balance=0, month="2025-04")
    with pytest.raises(budget.BudgetExceededError, match="49.99 CU is below"):
        budget.check_budget(path, 0, 50, budget.UsageSnapshot(49.99, None, ""), month="2025-05")
    budget.check_budget(path, 0, 50, budget.UsageSnapshot(50, None, ""), month="2025-05")
    budget.check_budget(path, 0, 0, budget.UsageSnapshot(0, None, ""), month="2025-04")


def test_bad_ledger_is_preserved(tmp_path):
    """Surface malformed JSON for both readers and writers without replacing it."""
    path = tmp_path / "broken.json"
    path.write_text("{broken", encoding="utf-8")
    with pytest.raises(ValueError, match="Invalid JSON.*ledger"):
        budget.check_budget(path, 0, 0)
    with pytest.raises(ValueError, match="Invalid JSON.*ledger"):
        budget.record_run(path, job="custom", sha="abc", shape="CPU", duration_s=1, exit_code=1)
    assert path.read_text(encoding="utf-8") == "{broken"


def test_ledger_replaces_atomically(tmp_path, monkeypatch):
    """Check the temporary file location and mode and retain the prior ledger on failure."""
    path = tmp_path / "ledger.json"
    run = dict(job="custom", sha="abc", shape="L4", duration_s=1800, exit_code=0, timestamp="2025-05-01T00:00:00+02:00")
    budget.record_run(path, **run)
    before = path.read_bytes()

    def fail_replace(source, dest):
        """Simulate a filesystem failure immediately before the atomic replacement."""
        assert source.parent == dest.parent == tmp_path
        if os.name != "nt":
            assert stat.S_IMODE(source.stat().st_mode) == 0o600
        assert dest.read_bytes() == before
        record = json.loads(source.read_bytes())["months"]["2025-04"]
        assert len(record["runs"]) == 2
        assert record["estimated_cu"] == pytest.approx(4.82)
        raise OSError("replace failed")

    monkeypatch.setattr(budget.os, "replace", fail_replace)
    with pytest.raises(OSError, match="replace failed"):
        budget.record_run(path, **run)
    assert path.read_bytes() == before
    assert sorted(file.name for file in tmp_path.iterdir()) == ["ledger.json", "ledger.json.lock"]


def test_concurrent_ledger_writes(tmp_path):
    """Concurrent updates preserve both the month total and every run."""
    path = tmp_path / "ledger.json"

    def record(index):
        """Append one run using a distinct commit label."""
        budget.record_run(path, job="custom", sha=str(index), shape="CPU", duration_s=3600, exit_code=0)

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(record, range(12)))
    ledger = budget.load_ledger(path)
    assert ledger["estimated_cu"] == pytest.approx(0.84)
    assert {row["sha"] for row in ledger["runs"]} == {str(index) for index in range(12)}


@pytest.mark.parametrize("repo_url", [None, "git@github.com:example/repo.git"])
def test_dry_run_is_offline(tmp_path, monkeypatch, capsys, repo_url):
    """Print the effective shape and arguments without invoking Colab or writing state."""
    def fake_run(argv, **kwargs):
        """Resolve HEAD and reject every other subprocess call."""
        assert argv == ["git", "rev-parse", "--verify", "HEAD"]
        return subprocess.CompletedProcess(argv, 0, stdout="example-sha\n")

    monkeypatch.setattr(dispatch.subprocess, "run", fake_run)
    ledger = tmp_path / "ledger.json"
    results = tmp_path / "results"
    repo_args = ["--repo-url", repo_url] if repo_url else []
    assert dispatch.main([
        "run", "dspy-trainset", "--gpu", "T4", "--no-high-mem", "--auth", "adc", "--dry-run",
        "--ledger-path", str(ledger), "--output-dir", str(results), *repo_args, "--", "--limit", "3",
    ]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert (plan["gpu"], plan["shape"], plan["high_mem"], plan["estimated_cu_at_timeout"]) == ("T4", "T4", False, 3.92)
    assert plan["repo_url"] == (repo_url or DEFAULT_REPO_URL)
    assert (plan["sha"], plan["extra_args"], plan["auth"]) == ("example-sha", ["--limit", "3"], "adc")
    assert not ledger.exists() and not results.exists()


@pytest.mark.parametrize(("repo_url", "dry_run", "message"), [
    ("https://fixture-repo-token@github.com/example/repo.git", True, "Repository URL must not contain embedded credentials."),
    ("https://runner:fixture-repo-token@github.com/example/repo.git", False, "Repository URL must not contain embedded credentials."),
    ("https://fixture-repo-token@github.com\uff1a443/example/repo.git", True, "Invalid repository URL."),
    ("https://example.com/repo.git?token=secret", True, "Repository URL must not contain a query or fragment."),
    ("https://example.com/repo.git#fixture-secret", False, "Repository URL must not contain a query or fragment."),
], ids=["dry-run-token", "live-password", "invalid-url", "dry-run-query", "live-fragment"])
def test_run_rejects_repo_url_credentials_without_printing_them(tmp_path, monkeypatch, capsys, repo_url, dry_run, message):
    """Reject unsafe repository URLs before invoking Git or Colab or printing a plan."""
    def unexpected_command(*args, **kwargs):
        """Reject all subprocess use before the repository URL is validated."""
        pytest.fail("Unexpected subprocess before URL validation")

    monkeypatch.setattr(dispatch.subprocess, "run", unexpected_command)
    args = ["run", "regret-scoring", "--repo-url", repo_url, "--ledger-path", str(tmp_path / "ledger.json")]
    if dry_run:
        args.append("--dry-run")
    assert dispatch.main(args) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == f"Colab dispatch failed: {message}\n"


@pytest.mark.parametrize(("step", "error", "status"), [
    ("new", subprocess.CalledProcessError(1, "new"), 1),
    ("upload", subprocess.CalledProcessError(1, "upload"), 1),
    ("exec", subprocess.CalledProcessError(1, "exec"), 1),
    ("exec", subprocess.TimeoutExpired("exec", 1), 124),
    ("exec", KeyboardInterrupt(), 130),
    ("download", subprocess.TimeoutExpired("download", 1), 124),
])
def test_failed_run_still_stops(tmp_path, monkeypatch, step, error, status):
    """Release the same session even after timeouts, interrupts, or command failures."""
    commands = []

    def fake_run(argv, **kwargs):
        """Simulate a failure at the selected stage of a real dispatch."""
        commands.append(argv)
        assert argv[:3] == ["colab", "--auth", "adc"]
        if argv[3] == step:
            raise error
        raw = _EMPTY_SESSIONS if argv[3] == "sessions" else _USAGE_OUTPUT
        return subprocess.CompletedProcess(argv, 0, stdout=raw)

    monkeypatch.setattr(dispatch.subprocess, "run", fake_run)
    path = tmp_path / "ledger.json"
    dataset = tmp_path / "data.txt"
    dataset.write_text("data", encoding="utf-8")
    assert dispatch.main([
        "run", "dspy-trainset", "--sha", "example-sha", "--auth", "adc", "--ledger-path", str(path),
        "--dataset", str(dataset), "--output-dir", str(tmp_path / "outputs"),
    ]) == status
    assert commands[0][3:] == ["usage"]
    assert commands[1][3:] == ["sessions"]
    assert commands[2][3:5] == ["new", "-s"]
    assert "--high-mem" in commands[2]
    assert [argv[3:] for argv in commands if argv[3] == "stop"] == [["stop", "-s", commands[2][5]]]
    assert sum(argv[3] == "sessions" for argv in commands) == (2 if step == "new" else 1)
    assert budget.load_ledger(path)["runs"][0]["exit_code"] == status


@pytest.mark.parametrize("baseline_valid", [True, False])
def test_new_timeout_cleans_up_only_owned_endpoints(tmp_path, monkeypatch, capsys, baseline_valid):
    """After a timeout, stop only new endpoints with the exact run name and a valid baseline."""
    prior = "[existing] keeper-endpoint | Hardware: CPU | Shape: Standard | Variant: DEFAULT\n"
    commands = []

    def fake_run(argv, **kwargs):
        """Expose named, concurrent, and unknown allocations after a timed-out create."""
        action = argv[1]
        commands.append(argv[1:])
        if action == "sessions":
            if len(commands) == 2:
                output = prior if baseline_valid else "unrecognized"
            else:
                output = (
                    prior.replace("[existing]", "[renamed]") + f"[{commands[2][2]}] ep-owned | Hardware: L4\n"
                    "[other-session] ep-other | Hardware: L4\n[?] ep-unknown | Hardware: L4\n[colab] warning\n"
                )
            return subprocess.CompletedProcess(argv, 0, stdout=output)
        if action == "new":
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        if action == "stop":
            assert argv[-1] == commands[2][2]
            raise subprocess.CalledProcessError(1, argv)
        return subprocess.CompletedProcess(argv, 0, stdout=_USAGE_OUTPUT)

    monkeypatch.setattr(dispatch.subprocess, "run", fake_run)
    ledger = tmp_path / "ledger.json"
    assert dispatch.main(["run", "regret-scoring", "--sha", "main", "--ledger-path", str(ledger)]) == 124
    assert [command[0] for command in commands[:5]] == ["usage", "sessions", "new", "stop", "sessions"]
    assert commands[2][2] == commands[3][2]
    assert commands[5:] == ([commands[3]] if baseline_valid else [])
    assert budget.load_ledger(ledger)["runs"][0]["exit_code"] == 124
    error = capsys.readouterr().err
    if baseline_valid:
        assert "Stopping by session name failed for endpoint(s) ep-owned" in error
        assert "Cannot verify ownership of new endpoint(s) ep-unknown" in error
        assert "Check `colab sessions` and stop verified runtimes manually in the Colab console" in error
    else:
        assert "requires two valid session snapshots" in error


@pytest.mark.parametrize("name_stops", [True, False])
def test_cleanup_never_uses_endpoint_even_after_a_late_name_collision(monkeypatch, capsys, name_stops):
    """Model a concurrent name collision that appears after both snapshots."""
    before = {"ep-other": "other-session"}
    after = {**before, "ep-owned": "our-session"}
    active = dict(after)
    calls, stopped = [], []

    def snapshot(prefix):
        """Expose the current endpoint-to-name mapping."""
        return after

    def stop(prefix, selector):
        """Resolve a name before an endpoint, like the Colab CLI."""
        calls.append(selector)
        if selector == "our-session" and not name_stops:
            active["ep-concurrent"] = "ep-owned"
            return False
        endpoint = next((ep for ep, name in active.items() if name == selector), selector)
        stopped.append(endpoint)
        return True

    monkeypatch.setattr(dispatch, "_session_snapshot", snapshot)
    monkeypatch.setattr(dispatch, "_stop_session", stop)
    assert dispatch._stop_new_endpoints(["colab"], "our-session", before) is name_stops
    assert calls == ["our-session"]
    assert stopped == (["ep-owned"] if name_stops else [])
    assert ("Stopping by session name failed for endpoint(s) ep-owned" in capsys.readouterr().err) is not name_stops


@pytest.mark.parametrize(("backup", "fallback"), [
    (False, None), (True, None), (False, "owned"), (False, "ambiguous"), (False, "stop-failed"),
])
def test_dispatch_downloads_outputs_and_reports_cleanup(tmp_path, monkeypatch, capsys, backup, fallback):
    """Preserve artifacts, record the run before backup, and report incomplete cleanup."""
    commands = []
    session_id = None
    target_status = 0 if fallback else 7
    expected_status = 1 if fallback in ("ambiguous", "stop-failed") else target_status
    returned = tmp_path / "remote-outputs"
    returned.mkdir()
    (returned / "run_manifest.json").write_text(json.dumps({"sha": "resolved-commit", "exit_code": target_status}), encoding="utf-8")
    (returned / "result.txt").write_text("result", encoding="utf-8")

    def fake_run(argv, **kwargs):
        """Expose the commands and exchange fixture archives with the dispatcher."""
        nonlocal session_id
        action = argv[1]
        commands.append(action)
        if action == "new":
            session_id = argv[3]
        if action == "upload":
            assert argv[-1] == REMOTE_DATASET
            with tarfile.open(argv[-2]) as archive:
                assert archive.extractfile("./input.txt").read() == b"test input"
        if action == "download":
            assert argv[-2] == REMOTE_OUTPUTS
            write_tar(returned, Path(argv[-1]))
        if action == "exec":
            assert not kwargs["check"]
            assert 0 < kwargs["timeout"] <= 60
            source = Path(argv[argv.index("-f") + 1]).read_text(encoding="utf-8")
            assert "openinvest research-cache warm" in source
            assert REMOTE_DATASET in source
            return subprocess.CompletedProcess(argv, 11 if target_status else 0)
        if fallback and action == "sessions" and commands.count("sessions") == 2:
            output = f"[{session_id}] ep-owned | Hardware: L4\n[other-session] ep-other | Hardware: L4\n"
            if fallback == "ambiguous":
                output += "[?] ep-unknown | Hardware: L4\n"
            return subprocess.CompletedProcess(argv, 0, stdout=output)
        if fallback and action == "stop":
            assert argv[-1] == session_id
            if commands.count("stop") == 1 or fallback == "stop-failed":
                raise subprocess.CalledProcessError(1, argv)
        raw = _EMPTY_SESSIONS if action == "sessions" else _USAGE_OUTPUT
        return subprocess.CompletedProcess(argv, 0, stdout=raw)

    monkeypatch.setattr(dispatch.subprocess, "run", fake_run)
    path = tmp_path / "ledger.json"
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    (inputs / "input.txt").write_text("test input", encoding="utf-8")
    outputs = tmp_path / "outputs"
    arguments = [
        "run", "chronos-cache-warm", "--sha", "main", "--ledger-path", str(path), "--timeout", "60",
        "--dataset", str(inputs), "--output-dir", str(outputs),
    ]
    folders, uploads = [], []

    def handler(request):
        """Mock the Drive folder hierarchy and both uploads after VM teardown."""
        assert commands[-1] == "stop"
        assert budget.load_ledger(path)["runs"][0]["exit_code"] == 7
        assert request.headers["x-goog-user-project"] == "backup-quota"
        if request.method == "GET":
            return httpx.Response(200, json={"files": []})
        if request.url.path == "/drive/v3/files":
            folders.append(json.loads(request.content))
            return httpx.Response(200, json={"id": f"folder-{len(folders)}"})
        metadata, payload = _multipart_parts(request)
        assert metadata["parents"] == ["folder-3"]
        uploads.append((metadata["name"], payload))
        return httpx.Response(201, json={"id": f"file-{len(uploads)}"})

    if backup:
        credentials = _drive_cli_fixture(tmp_path, monkeypatch, handler)
        arguments.extend(["--drive-backup", "--drive-folder", "backup-fixture", "--token-file", str(credentials),
                          "--quota-project", "backup-quota"])
    assert dispatch.main(arguments) == expected_status
    captured = capsys.readouterr()
    lifecycle = ["usage", "sessions", "new", "upload", "exec", "download", "stop"]
    assert commands == lifecycle + (["sessions", "stop"] if fallback else [])
    assert ("Cannot verify ownership of new endpoint(s) ep-unknown" in captured.err) == (fallback == "ambiguous")
    assert ("Stopping by session name failed for endpoint(s) ep-owned" in captured.err) == (fallback == "stop-failed")
    assert (outputs / "result.txt").read_text(encoding="utf-8") == "result"
    run = budget.load_ledger(path)["runs"][0]
    assert (run["shape"], run["sha"], run["exit_code"]) == ("L4", "resolved-commit", expected_status)
    if backup:
        assert [item["name"] for item in folders[:2]] == ["backup-fixture", "runs"]
        assert [item["parents"] for item in folders[1:]] == [["folder-1"], ["folder-2"]]
        assert folders[2]["name"].startswith("chronos-cache-warm-")
        assert [name for name, _ in uploads] == ["outputs.tar.gz", "run_manifest.json"]
        with tarfile.open(fileobj=io.BytesIO(uploads[0][1]), mode="r:gz") as archive:
            assert archive.extractfile("./result.txt").read() == b"result"
        assert json.loads(uploads[1][1])["exit_code"] == 7
        summary = {"drive_folder_id": "folder-3", "drive_files": {"outputs.tar.gz": "file-1", "run_manifest.json": "file-2"}}
        assert json.loads((outputs / "drive_backup.json").read_bytes()) == summary
        assert json.loads(captured.out.split("\n", 1)[1]) == summary
    else:
        assert not (outputs / "drive_backup.json").exists()


def test_dispatch_budget_blocks_allocation(tmp_path, monkeypatch, capsys):
    """Check live balance before sending any VM creation command."""
    def fake_run(argv, **kwargs):
        """Return a low balance and reject any attempt to allocate."""
        assert argv == ["colab", "usage"]
        return subprocess.CompletedProcess(argv, 0, stdout="Current balance: 49.00 compute units")

    monkeypatch.setattr(dispatch.subprocess, "run", fake_run)
    assert dispatch.main(["run", "full-validation", "--sha", "main", "--ledger-path", str(tmp_path / "ledger.json")]) == 1
    assert "49 CU is below" in capsys.readouterr().err


def test_usage_and_ledger_subcommands(tmp_path, monkeypatch, capsys):
    """Print raw usage plus its summary and read the selected local month."""
    def fake_run(argv, **kwargs):
        """Supply an account usage response for the requested auth mode."""
        assert argv == ["colab", "--auth", "oauth2", "usage"]
        return subprocess.CompletedProcess(argv, 0, stdout=_USAGE_OUTPUT)

    monkeypatch.setattr(dispatch.subprocess, "run", fake_run)
    assert dispatch.main(["usage", "--auth", "oauth2"]) == 0
    raw, summary = capsys.readouterr().out.rstrip().rsplit("\n", 1)
    assert raw == _USAGE_OUTPUT
    assert json.loads(summary) == {"balance_cu": 1234.5, "usage_rate_per_hour": 4.82}
    assert dispatch.main(["ledger", "--month", "2025-01", "--ledger-path", str(tmp_path / "ledger.json")]) == 0
    assert json.loads(capsys.readouterr().out) == {"month": "2025-01", "estimated_cu": 0, "runs": []}


@pytest.mark.parametrize(("name", "kind"), [
    ("../escape", tarfile.REGTYPE), ("inside/../escape", tarfile.REGTYPE), ("/tmp/escape", tarfile.REGTYPE),
    ("C:/escape", tarfile.REGTYPE), ("link", tarfile.SYMTYPE), ("link", tarfile.LNKTYPE),
    ("device", tarfile.CHRTYPE), ("fifo", tarfile.FIFOTYPE),
])
def test_safe_extract_rejects_archive_escape(tmp_path, name, kind):
    """Validate the whole archive before writing files and reject all link types."""
    archive = tmp_path / "bad.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        tar.addfile(tarfile.TarInfo("valid.txt"))
        unsafe = tarfile.TarInfo(name)
        unsafe.type = kind
        unsafe.linkname = "../escape"
        tar.addfile(unsafe)
    destination = tmp_path / "outputs"
    with pytest.raises(ValueError, match="Unsafe archive member"):
        dispatch.safe_extract_tar(archive, destination)
    assert not destination.exists()


@pytest.mark.skipif(os.name == "nt", reason="Creating symlinks may require administrator rights.")
def test_safe_extract_rejects_existing_symlink(tmp_path):
    """Keep an existing destination symlink from redirecting even a normal member."""
    archive = tmp_path / "outputs.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        tar.addfile(tarfile.TarInfo("redirect/file"))
    destination = tmp_path / "dest"
    destination.mkdir()
    (destination / "redirect").symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(ValueError, match="conflicts with an existing path"):
        dispatch.safe_extract_tar(archive, destination)
    assert not (tmp_path / "file").exists()


_ACCESS = "fixture-access-token"
_REFRESH = "fixture-refresh-token"
_SECRET = "fixture-client-secret"
_REFRESHED = "new-fixture-access-token"
_OAUTH = {"type": "authorized_user", "client_id": "test-client", "client_secret": _SECRET, "refresh_token": _REFRESH}


def _multipart_parts(request):
    """Decode the metadata and content from a Drive multipart request."""
    prefix = f"Content-Type: {request.headers['Content-Type']}\r\n\r\n".encode("ascii")
    parts = list(BytesParser(policy=email_policy).parsebytes(prefix + request.content).iter_parts())
    assert len(parts) == 2 and parts[0].get_content_type() == "application/json"
    return json.loads(parts[0].get_payload(decode=True)), parts[1].get_payload(decode=True)


def _drive_cli_fixture(tmp_path, monkeypatch, handler):
    """Inject a Drive transport and provide a synthetic credential file."""
    for variable in ("OPENINVEST_COLAB_TOKEN_FILE", "GOOGLE_APPLICATION_CREDENTIALS", "OPENINVEST_COLAB_QUOTA_PROJECT"):
        monkeypatch.delenv(variable, raising=False)
    path = tmp_path / "drive-credentials.json"
    path.write_text(json.dumps({"access_token": _ACCESS}), encoding="utf-8")
    client = httpx.Client(transport=httpx.MockTransport(handler))

    def make_client():
        """Provide the mock Google HTTP connection to the dispatcher."""
        return client

    monkeypatch.setattr(dispatch.httpx, "Client", make_client)
    return path


def test_shared_auth_finds_adc_and_reads_token_file(tmp_path, monkeypatch):
    """Use user ADC paths and preserve the bridge's public token provider import."""
    monkeypatch.delenv("GOOGLE_APPLICATION_CREDENTIALS", raising=False)
    monkeypatch.setenv("CLOUDSDK_CONFIG", str(tmp_path))
    assert auth.adc_path() == tmp_path / "application_default_credentials.json"
    path = tmp_path / "authorized-user.json"
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(path))
    path.write_text(json.dumps({**_OAUTH, "quota_project_id": "credential-project"}), encoding="utf-8")
    assert auth.adc_path() == path
    with httpx.Client() as client:
        tokens = auth.AccessTokenProvider(client, auth.read_credentials(path))
        assert tokens.can_refresh is True
        assert tokens.quota_project_id == "credential-project"
        assert auth.AccessTokenProvider(client, {"access_token": _ACCESS, "refresh_token": ""}).can_refresh is False
    assert mcp_bridge.AccessTokenProvider is auth.AccessTokenProvider
    path.write_text(_REFRESH, encoding="utf-8")
    with pytest.raises(auth.AuthError, match="Invalid JSON") as failure:
        auth.read_credentials(path)
    assert _REFRESH not in str(failure.value)


def test_drive_ensure_folder_is_idempotent_and_quotes_query():
    """Scope folder lookup to the exact escaped name and parent before creation."""
    name = "run\\fixture's data"
    parent = "parent's\\folder"
    calls = []

    def handler(request):
        """Return a match on the second lookup so only one folder is created."""
        assert request.url.path == "/drive/v3/files"
        calls.append(request.method)
        if request.method == "POST":
            assert json.loads(request.content) == {
                "mimeType": "application/vnd.google-apps.folder", "name": name, "parents": [parent],
            }
            return httpx.Response(200, json={"id": "folder-fixture"})
        assert request.url.params["q"] == (
            r"trashed = false and mimeType = 'application/vnd.google-apps.folder' "
            r"and name = 'run\\fixture\'s data' and 'parent\'s\\folder' in parents"
        )
        return httpx.Response(200, json={"files": [{"id": "folder-fixture"}] if "POST" in calls else []})

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        client = drive.DriveClient(http, auth.AccessTokenProvider(http, {"access_token": _ACCESS}))
        assert client.ensure_folder(name, parent) == client.ensure_folder(name, parent) == "folder-fixture"
    assert calls == ["GET", "POST", "GET"]


@pytest.mark.parametrize(("explicit", "configured", "expected"), [
    ("flag-project", "env-project", "flag-project"), (None, "env-project", "env-project"),
    ("", None, "credential-project"),
])
def test_drive_quota_project_precedence(monkeypatch, explicit, configured, expected):
    """Apply explicit, environment, and credential quota defaults in that order."""
    monkeypatch.delenv("OPENINVEST_COLAB_QUOTA_PROJECT", raising=False)
    if configured is not None:
        monkeypatch.setenv("OPENINVEST_COLAB_QUOTA_PROJECT", configured)

    def handler(request):
        """Verify the configured quota header on a Drive request."""
        assert request.headers["x-goog-user-project"] == expected
        return httpx.Response(200, json={"files": []})

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        tokens = auth.AccessTokenProvider(http, {"access_token": _ACCESS, "quota_project_id": "credential-project"})
        assert drive.DriveClient(http, tokens, quota_project=explicit).list_files() == []


@pytest.mark.parametrize("client_class", [drive.DriveClient, mcp_bridge.MCPBridge])
def test_google_clients_reject_invalid_quota_project(client_class):
    """Reject invalid quota header values consistently before issuing a request."""
    with httpx.Client() as http:
        tokens = auth.AccessTokenProvider(http, {"access_token": _ACCESS})
        with pytest.raises(auth.AuthError, match="Invalid Google quota project"):
            client_class(http, tokens, quota_project="invalid\nproject")


def test_drive_lists_all_pages():
    """Follow an empty page's continuation while retaining the requested filter and page size."""
    pages = []

    def handler(request):
        """Return an empty first page followed by the folder's file."""
        assert request.url.params["q"] == "trashed = false and 'folder-fixture' in parents"
        assert request.url.params["pageSize"] == "2"
        pages.append(request.url.params.get("pageToken"))
        if len(pages) == 1:
            return httpx.Response(200, json={"files": [], "nextPageToken": "next"})
        return httpx.Response(200, json={"files": [{"id": "one"}]})

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        client = drive.DriveClient(http, auth.AccessTokenProvider(http, {"access_token": _ACCESS}))
        assert client.list_files("folder-fixture", page_size=2) == [{"id": "one"}]
    assert pages == [None, "next"]


def test_drive_multipart_at_size_limit(tmp_path):
    """Send exactly five MiB as multipart metadata and unmodified file bytes."""
    local = tmp_path / "artifact.bin"
    data = b"\x00\xff\r\n" * (5 * 1024**2 // 4)
    local.write_bytes(data)

    def handler(request):
        """Require an authenticated multipart upload to the Drive files endpoint."""
        assert request.method == "POST"
        assert request.url.path == "/upload/drive/v3/files"
        assert request.url.params["uploadType"] == "multipart"
        assert request.headers["Authorization"] == f"Bearer {_ACCESS}"
        metadata, payload = _multipart_parts(request)
        assert metadata == {"name": "renamed.bin", "parents": ["folder-fixture"]}
        assert payload == data
        return httpx.Response(201, json={"id": "uploaded"})

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        client = drive.DriveClient(http, auth.AccessTokenProvider(http, {"access_token": _ACCESS}))
        assert client.upload_file(local, "renamed.bin", "folder-fixture")["id"] == "uploaded"


def test_drive_resumable_uses_acknowledged_offsets(tmp_path):
    """Resume at the server's actual offset when a chunk is only partially accepted."""
    local = tmp_path / "large.bin"
    data = b"A" * (4 * 1024**2) + b"B" * (1024**2 + 1)
    local.write_bytes(data)
    offset = 4 * 1024**2 - 256 * 1024
    session = f"{drive._UPLOAD_FILES}?uploadType=resumable&upload_id=fixture-id"
    ranges = []

    def handler(request):
        """Start a session, acknowledge part of the first chunk, and accept the rest."""
        assert request.headers["Authorization"] == f"Bearer {_ACCESS}"
        if request.method == "POST":
            assert request.url.params["uploadType"] == "resumable"
            assert request.headers["X-Upload-Content-Length"] == str(len(data))
            assert request.headers["X-Upload-Content-Type"] == "application/gzip"
            assert json.loads(request.content) == {"name": local.name}
            return httpx.Response(200, headers={"Location": session})
        assert request.method == "PUT" and str(request.url) == session
        ranges.append(request.headers["Content-Range"])
        assert int(request.headers["Content-Length"]) == len(request.content)
        if len(ranges) == 1:
            assert request.content == data[:4 * 1024**2]
            return httpx.Response(308, headers={"Range": f"bytes=0-{offset - 1}"})
        assert request.content == data[offset:]
        return httpx.Response(201, json={"id": "uploaded-large"})

    with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True) as http:
        client = drive.DriveClient(http, auth.AccessTokenProvider(http, {"access_token": _ACCESS}))
        assert client.upload_file(local, content_type="application/gzip")["id"] == "uploaded-large"
    assert ranges == [f"bytes 0-{4 * 1024**2 - 1}/{len(data)}", f"bytes {offset}-{len(data) - 1}/{len(data)}"]


def test_drive_resumable_refuses_cross_origin_session(tmp_path):
    """Prevent a resumable Location from forwarding a Google bearer to another origin."""
    local = tmp_path / "large.bin"
    with local.open("wb") as stream:
        stream.truncate(5 * 1024**2 + 1)

    def handler(request):
        """Offer an untrusted session URL and reject subsequent requests."""
        assert request.method == "POST"
        return httpx.Response(200, headers={"Location": f"https://upload.example.invalid/{_ACCESS}"})

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        client = drive.DriveClient(http, auth.AccessTokenProvider(http, {"access_token": _ACCESS}))
        with pytest.raises(drive.DriveError, match="different origin") as failure:
            client.upload_file(local)
    assert _ACCESS not in str(failure.value)


@pytest.mark.parametrize(("refreshable", "retry_status"), [(False, 401), (True, 200), (True, 401)])
def test_drive_401_retries_only_with_refresh_token(refreshable, retry_status):
    """Refresh at most once and exclude upstream credential echoes from errors."""
    calls = []

    def handler(request):
        """Reject the cached token and verify the OAuth refresh and any retry."""
        if str(request.url) == auth.DEFAULT_TOKEN_URI:
            calls.append("refresh")
            assert parse_qs(request.content.decode())["refresh_token"] == [_REFRESH]
            return httpx.Response(200, json={"access_token": _REFRESHED, "expires_in": 3600})
        calls.append(request.headers["Authorization"])
        code = 401 if len(calls) == 1 else retry_status
        if code == 401:
            return httpx.Response(code, text=f"Bearer {_ACCESS} {_REFRESH} {_SECRET}")
        return httpx.Response(code, json={"files": []})

    credentials = {"access_token": _ACCESS, "expires_at": time.time() + 3600}
    if refreshable:
        credentials.update(_OAUTH)
    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        client = drive.DriveClient(http, auth.AccessTokenProvider(http, credentials))
        if retry_status == 200:
            assert client.list_files() == []
        else:
            with pytest.raises(drive.DriveError, match="HTTP 401") as failure:
                client.list_files()
            assert all(secret not in str(failure.value) for secret in (_ACCESS, _REFRESH, _SECRET))
    assert calls == ([f"Bearer {_ACCESS}", "refresh", f"Bearer {_REFRESHED}"] if refreshable else [f"Bearer {_ACCESS}"])


@pytest.mark.parametrize("interrupt", [False, True])
def test_drive_download_is_streamed_and_atomic(tmp_path, interrupt):
    """Write through a temporary file and preserve an older destination on read failure."""
    dest = tmp_path / "artifact.bin"
    dest.write_bytes(b"old")
    data = b"a" * 1024**2

    class Content(httpx.SyncByteStream):
        """Deliver bytes in two parts, optionally breaking the stream between them."""

        def __iter__(self):
            """Ensure the live destination still contains the old contents mid-stream."""
            yield data
            assert dest.read_bytes() == b"old"
            assert len(list(tmp_path.iterdir())) == 2
            if interrupt:
                raise httpx.ReadError(f"Bearer {_ACCESS}")
            yield b"b"

    def handler(request):
        """Serve the media body at its file ID endpoint."""
        assert request.method == "GET" and request.url.path == "/drive/v3/files/file-fixture"
        assert request.url.params["alt"] == "media"
        return httpx.Response(200, stream=Content())

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        client = drive.DriveClient(http, auth.AccessTokenProvider(http, {"access_token": _ACCESS}))
        if interrupt:
            with pytest.raises(drive.DriveError, match="ReadError") as failure:
                client.download_file("file-fixture", dest)
            assert _ACCESS not in str(failure.value)
        else:
            assert client.download_file("file-fixture", dest) == dest
    assert dest.read_bytes() == (b"old" if interrupt else data + b"b")
    assert list(tmp_path.iterdir()) == [dest]


@pytest.mark.parametrize("by_name", [True, False])
def test_dispatch_drive_ls_from_environment(tmp_path, monkeypatch, capsys, by_name):
    """Resolve the folder by name or ID and honor the token-file environment precedence."""
    calls = []

    def handler(request):
        """Check read-only folder lookup, filtered listing, and credential selection."""
        assert request.method == "GET"
        assert request.headers["Authorization"] == f"Bearer {_ACCESS}"
        query = request.url.params["q"]
        calls.append(query)
        if "mimeType = " in query:
            assert "name = 'exports'" in query
            return httpx.Response(200, json={"files": [{"id": "folder-id"}]})
        assert "'folder-id' in parents" in query and request.url.params["pageSize"] == "3"
        return httpx.Response(200, json={"files": [{"id": "file-id", "name": _ACCESS}]})

    credential = _drive_cli_fixture(tmp_path, monkeypatch, handler)
    if by_name:
        monkeypatch.setenv("OPENINVEST_COLAB_TOKEN_FILE", str(credential))
        monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(tmp_path / "unused.json"))
    else:
        monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(credential))
    args = ["--folder", "exports"] if by_name else ["--folder-id", "folder-id"]
    assert dispatch.main(["drive-ls", *args, "--page-size", "3"]) == 0
    assert json.loads(capsys.readouterr().out) == [{"id": "file-id", "name": "[redacted]"}]
    assert len(calls) == (2 if by_name else 1)


@pytest.mark.parametrize("operation", ["drive-upload", "drive-download"])
def test_dispatch_drive_transfer_commands(tmp_path, monkeypatch, capsys, operation):
    """Transfer files through the CLI with explicit credentials and quota project."""
    local = tmp_path / "artifact.txt"
    if operation == "drive-upload":
        local.write_bytes(b"contents")

    def handler(request):
        """Supply the outgoing upload or incoming download at the right endpoint."""
        assert request.headers["x-goog-user-project"] == "explicit-project"
        assert request.headers["Authorization"] == f"Bearer {_ACCESS}"
        if operation == "drive-download":
            assert request.url.path == "/drive/v3/files/file-id"
            return httpx.Response(200, content=b"contents")
        if request.method == "GET":
            assert "name = 'exports'" in request.url.params["q"]
            return httpx.Response(200, json={"files": [{"id": "folder-id"}]})
        assert _multipart_parts(request) == ({"name": "renamed.txt", "parents": ["folder-id"]}, b"contents")
        return httpx.Response(201, json={"id": "file-id"})

    credential = _drive_cli_fixture(tmp_path, monkeypatch, handler)
    args = [str(local), "--name", "renamed.txt", "--folder", "exports"] if operation == "drive-upload" else ["file-id", str(local)]
    monkeypatch.setenv("OPENINVEST_COLAB_TOKEN_FILE", str(tmp_path / "unused.json"))
    assert dispatch.main([operation, *args, "--token-file", str(credential), "--quota-project", "explicit-project"]) == 0
    assert local.read_bytes() == b"contents"
    out = capsys.readouterr().out
    if operation == "drive-upload":
        assert json.loads(out)["id"] == "file-id"
    else:
        assert out.strip() == str(local)


def test_dispatch_drive_backup_requires_credentials(tmp_path, monkeypatch, capsys):
    """Fail a Drive backup with missing configuration before invoking Git or Colab."""
    for variable in ("OPENINVEST_COLAB_TOKEN_FILE", "GOOGLE_APPLICATION_CREDENTIALS"):
        monkeypatch.delenv(variable, raising=False)

    def unexpected_command(argv, **kwargs):
        """Reject subprocess calls until the backup configuration is complete."""
        pytest.fail(f"Unexpected subprocess: {argv}")

    monkeypatch.setattr(dispatch.subprocess, "run", unexpected_command)
    assert dispatch.main(["run", "regret-scoring", "--drive-backup", "--ledger-path", str(tmp_path / "ledger.json")]) == 1
    assert "requires --token-file, OPENINVEST_COLAB_TOKEN_FILE, or GOOGLE_APPLICATION_CREDENTIALS" in capsys.readouterr().err


def _request(method, request_id=None):
    """Build a JSON-RPC request or notification for the transport fixtures."""
    message = {"jsonrpc": "2.0", "method": method}
    if request_id is not None:
        message["id"] = request_id
    return message


def _serve_mcp(handler, *messages, credentials=None, output=None):
    """Run the stdio bridge against an injected transport and capture both streams."""
    stdin = io.StringIO("".join(json.dumps(message) + "\n" for message in messages))
    stdout = output if output is not None else io.StringIO()
    stderr = io.StringIO()
    with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True) as client:
        tokens = mcp_bridge.AccessTokenProvider(client, credentials if credentials is not None else {"access_token": _ACCESS})
        bridge = mcp_bridge.MCPBridge(client, tokens, quota_project="test-quota-project")
        bridge.serve(stdin, stdout, stderr)
    return stdout.getvalue(), stderr.getvalue()


def test_mcp_json_notification_and_session():
    """Carry the session and negotiated protocol across JSON and empty responses."""
    requests = []
    initialized = {"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": "2025-11-25"}}
    listed = {"jsonrpc": "2.0", "id": 2, "result": {"tools": []}}

    def handler(request):
        """Simulate the initialization handshake followed by a list request."""
        assert str(request.url) == mcp_bridge.DEFAULT_ENDPOINT
        assert request.method == "POST"
        assert request.headers["Content-Type"] == "application/json"
        assert request.headers["Accept"] == "application/json, text/event-stream"
        assert request.headers["Authorization"] == f"Bearer {_ACCESS}"
        assert request.headers["x-goog-user-project"] == "test-quota-project"
        message = json.loads(request.content)
        requests.append(message)
        if message["method"] == "initialize":
            assert "Mcp-Session-Id" not in request.headers
            return httpx.Response(200, headers={"Mcp-Session-Id": "session-first"}, json=initialized)
        assert request.headers["MCP-Protocol-Version"] == "2025-11-25"
        if message["method"] == "notifications/initialized":
            assert request.headers["Mcp-Session-Id"] == "session-first"
            return httpx.Response(202, headers={"Mcp-Session-Id": "session-second"})
        assert request.headers["Mcp-Session-Id"] == "session-second"
        return httpx.Response(200, json=listed)

    messages = [_request("initialize", 1), _request("notifications/initialized"), _request("tools/list", 2)]
    out, err = _serve_mcp(handler, *messages)
    assert requests == messages
    assert [json.loads(line) for line in out.splitlines()] == [initialized, listed]
    assert not err


def test_mcp_sse_streams_and_flushes_events():
    """Join multiline SSE data and flush each event before reading the next one."""
    class Output(io.StringIO):
        """Count the bridge's flush calls in addition to recording its output."""

        flushes = 0

        def flush(self):
            """Record that an event was delivered to the stdio peer."""
            self.flushes += 1
            super().flush()

    stdout = Output()

    class Events(httpx.SyncByteStream):
        """Yield the response piecemeal and inspect output before the stream ends."""

        def __iter__(self):
            """Send keep-alive, progress, and result events in multiple chunks."""
            yield b"\xef\xbb\xbf: keepalive\r\nid: priming\r\ndata:\r\n\r\n"
            yield b'event: message\r\ndata: {"jsonrpc":"2.0",\r\n'
            yield b'data:"method":"notifications/progress"}\r\n\r\n'
            assert stdout.flushes == 1
            yield b'id: done\ndata: {"jsonrpc":"2.0","id":4,"result":{"ok":true}}\n\n'
            assert stdout.flushes == 2

    def handler(request):
        """Serve an SSE body with a content type parameter."""
        return httpx.Response(200, headers={"content-type": "text/event-stream; charset=utf-8"}, stream=Events())

    out, err = _serve_mcp(handler, _request("tools/call", 4), output=stdout)
    assert [json.loads(line) for line in out.splitlines()] == [
        _request("notifications/progress"), {"jsonrpc": "2.0", "id": 4, "result": {"ok": True}},
    ]
    assert not err


@pytest.mark.parametrize("with_notification", [True, False])
def test_mcp_reports_stream_closed_before_response(with_notification):
    """Report an unfinished request after any notifications have been forwarded."""
    notification = {**_request("notifications/message"), "params": {"level": "info", "data": "fixture progress"}}

    def handler(request):
        """Close the upstream stream without returning a response for the request ID."""
        events = f"data: {json.dumps(notification)}\n\n" if with_notification else ""
        return httpx.Response(200, text=events, headers={"Content-Type": "text/event-stream"})

    out, err = _serve_mcp(handler, _request("tools/call", 17))
    error_reply = {
        "jsonrpc": "2.0", "id": 17,
        "error": {"code": -32000, "message": "Upstream closed stream before returning a response."},
    }
    assert [json.loads(line) for line in out.splitlines()] == ([notification, error_reply] if with_notification else [error_reply])
    assert not err


@pytest.mark.parametrize("cached", [None, -120, 299])
def test_mcp_expiring_token_refreshes_and_caches(cached):
    """Refresh a missing, expired, or near-expiry token, then reuse it in memory."""
    calls = []

    def handler(request):
        """Accept a Google token refresh and verify both MCP bearer headers."""
        calls.append(str(request.url))
        if str(request.url) == mcp_bridge.DEFAULT_TOKEN_URI:
            assert "Authorization" not in request.headers
            assert parse_qs(request.content.decode()) == {
                "grant_type": ["refresh_token"], "client_id": ["test-client"],
                "refresh_token": [_REFRESH], "client_secret": [_SECRET],
            }
            return httpx.Response(200, json={"access_token": _REFRESHED, "expires_in": 3600})
        assert request.headers["Authorization"] == f"Bearer {_REFRESHED}"
        return httpx.Response(202)

    credentials = dict(_OAUTH)
    if cached is not None:
        credentials.update(token=_ACCESS, expires_at=time.time() + cached)
    out, err = _serve_mcp(handler, _request("notifications/initialized"), _request("notifications/initialized"), credentials=credentials)
    assert calls == [mcp_bridge.DEFAULT_TOKEN_URI, mcp_bridge.DEFAULT_ENDPOINT, mcp_bridge.DEFAULT_ENDPOINT]
    assert out == err == ""


@pytest.mark.parametrize("retry_status", [200, 401])
def test_mcp_401_retries_once(retry_status):
    """Force one refresh on a 401, then emit either the reply or a sanitized error."""
    calls = []
    reply = {"jsonrpc": "2.0", "id": 5, "result": {"tools": []}}

    def handler(request):
        """Reject the cached token and respond according to the retry fixture."""
        if str(request.url) == mcp_bridge.DEFAULT_TOKEN_URI:
            calls.append("refresh")
            return httpx.Response(200, json={"access_token": _REFRESHED, "expires_in": 3600})
        calls.append(request.headers["Authorization"])
        if len(calls) == 1 or retry_status == 401:
            return httpx.Response(401, text=f"Authorization: Bearer {_ACCESS} {_REFRESH} {_SECRET}")
        return httpx.Response(200, json=reply)

    out, err = _serve_mcp(handler, _request("tools/list", 5), credentials={
        **_OAUTH, "access_token": _ACCESS, "expires_at": time.time() + 3600,
    })
    assert calls == [f"Bearer {_ACCESS}", "refresh", f"Bearer {_REFRESHED}"]
    if retry_status == 200:
        assert json.loads(out) == reply
    else:
        assert json.loads(out) == {
            "jsonrpc": "2.0", "id": 5, "error": {"code": -32000, "message": "Colab MCP request failed (HTTP 401)."},
        }
    assert not err


def test_mcp_static_401_does_not_resend_token():
    """Send only one upstream request when a static bearer is rejected."""
    calls = []

    def handler(request):
        """Reject the cached bearer and reflect a synthetic secret in the HTTP body."""
        calls.append(request.headers["Authorization"])
        return httpx.Response(401, text=f"Authorization: Bearer {_ACCESS}")

    out, err = _serve_mcp(handler, _request("tools/list", 5))
    assert calls == [f"Bearer {_ACCESS}"]
    assert json.loads(out) == {
        "jsonrpc": "2.0", "id": 5, "error": {"code": -32000, "message": "Colab MCP request failed (HTTP 401)."},
    }
    assert _ACCESS not in out + err


def test_mcp_redacts_entire_notifications_and_results():
    """Redact nested values and keys in every payload before writing it to stdio."""
    notification = {
        "jsonrpc": "2.0", "method": "notifications/message", "params": {
            "level": "info", "data": {f"field:{_ACCESS}": [f"Bearer {_ACCESS}", {"details": f"{_REFRESH} {_SECRET}"}]},
        },
    }
    result = {"jsonrpc": "2.0", "id": 7, "result": {"text": _SECRET}}

    def handler(request):
        """Serve both notification and result payloads on one event stream."""
        events = "".join(f"data: {json.dumps(item)}\n\n" for item in (notification, result))
        return httpx.Response(200, text=events, headers={"Content-Type": "text/event-stream"})

    out, err = _serve_mcp(handler, _request("tools/call", 7), credentials={
        **_OAUTH, "access_token": _ACCESS, "expires_at": time.time() + 3600,
    })
    replies = [json.loads(line) for line in out.splitlines()]
    assert replies[0]["method"] == "notifications/message"
    assert replies[0]["params"]["data"] == {"field:[redacted]": ["Bearer [redacted]", {"details": "[redacted] [redacted]"}]}
    assert replies[1]["result"] == {"text": "[redacted]"}
    assert all(secret not in out + err for secret in (_ACCESS, _REFRESH, _SECRET))


@pytest.mark.parametrize("failure", ["transport", "oauth", "rpc"])
def test_mcp_errors_redact_tokens(failure, caplog):
    """Keep secrets out of transport, refresh, and upstream JSON-RPC errors."""
    reflected = f"Authorization: Bearer {_ACCESS} {_REFRESH} {_SECRET}"

    def handler(request):
        """Pretend the network or server echoes credentials into its error."""
        if failure == "transport":
            raise httpx.ConnectError(reflected, request=request)
        if failure == "oauth":
            return httpx.Response(403, json={"error_description": reflected})
        return httpx.Response(200, json={
            "jsonrpc": "2.0", "id": 6, "error": {"code": -32010, "message": reflected, "data": {"details": [_SECRET]}},
        })

    expiry = time.time() + (3600 if failure != "oauth" else -1)
    out, err = _serve_mcp(handler, _request("tools/list", 6), _request("notifications/example"), credentials={
        **_OAUTH, "access_token": _ACCESS, "expires_at": expiry,
    })
    assert json.loads(out.splitlines()[0])["error"]["code"] == (-32010 if failure == "rpc" else -32000)
    for secret in (_ACCESS, _REFRESH, _SECRET, reflected):
        assert secret not in out + err + caplog.text
    if failure == "rpc":
        assert "[redacted]" in out
    else:
        assert err


@pytest.mark.parametrize("auth_mode", ["token-file", "adc", "colab-cli"])
def test_mcp_cli_auth_modes(tmp_path, monkeypatch, capsys, auth_mode):
    """Load credentials from the selected mode and honor endpoint and quota configuration."""
    credential_path = tmp_path / "credentials.json"
    credential_path.write_text(json.dumps({"access_token": _ACCESS}), encoding="utf-8")
    monkeypatch.delenv("COLAB_MCP_TOKEN_FILE", raising=False)
    if auth_mode == "token-file":
        monkeypatch.setenv("COLAB_MCP_TOKEN_FILE", str(credential_path))
    elif auth_mode == "adc":
        monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(credential_path))
    else:
        monkeypatch.setenv("COLAB_MCP_ACCESS_TOKEN", _ACCESS)
    endpoint = "https://mcp.example.invalid/colab"
    monkeypatch.setenv("COLAB_MCP_ENDPOINT", endpoint)
    monkeypatch.setenv("COLAB_MCP_QUOTA_PROJECT", "test-quota")

    def handler(request):
        """Check that the selected credential reaches the configured endpoint."""
        assert str(request.url) == endpoint
        assert request.headers["Authorization"] == f"Bearer {_ACCESS}"
        assert request.headers["x-goog-user-project"] == "test-quota"
        return httpx.Response(202)

    client = httpx.Client(transport=httpx.MockTransport(handler))

    def make_client():
        """Provide the injected transport to the CLI entry point."""
        return client

    monkeypatch.setattr(mcp_bridge.httpx, "Client", make_client)
    monkeypatch.setattr(mcp_bridge.sys, "stdin", io.StringIO(json.dumps(_request("notifications/initialized")) + "\n"))
    assert mcp_bridge.main(["--auth-mode", auth_mode]) == 0
    assert capsys.readouterr() == ("", "")


def test_colab_sources_omit_private_identifiers():
    """Scan source and tests without embedding the blocked strings in the test itself."""
    blocked = (
        (3, "46fb5e21c7326fee"), (6, "69d08e3d31891842"), (10, "756d87dc42ddd9ab"),
        (11, "40350a77f17837c4"), (12, "ed76ebb567fa8db5"), (14, "7ca57fee2e9abbfa"), (15, "858977be6223395a"),
    )
    for path in [*(_REPO / "scripts/colab").glob("*.py"), Path(__file__)]:
        source = path.read_bytes()
        assert not re.search(rb"/(?:home|Users)/[\w.-]+", source), path.name
        for size, fingerprint in blocked:
            assert all(
                blake2s(source[index:index + size], digest_size=8).hexdigest() != fingerprint
                for index in range(len(source) - size + 1)
            ), f"Blocked identifier in {path.name}"
