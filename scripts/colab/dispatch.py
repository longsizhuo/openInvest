"""Dispatch repository jobs via the Google Colab CLI.

Jobs run from the checked-out repository. Use ../data for uploaded inputs and
../outputs for artifacts passed as script arguments. Both directories are also
available through OPENINVEST_COLAB_DATA_DIR and OPENINVEST_COLAB_OUTPUT_DIR.
"""

import argparse
import json
import math
import os
import re
import subprocess
import sys
import tarfile
import time
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
from uuid import uuid4

import httpx

from . import auth, budget
from .bootstrap import (
    DEFAULT_REPO_URL,
    REMOTE_DATASET,
    REMOTE_OUTPUTS,
    render_remote_bootstrap,
    safe_extract_tar,
    write_tar,
)
from .drive import DriveClient, DriveError
from .registry import ColabJobSpec, list_jobs, resolve_job

_SESSION_LINE = re.compile(r"\[([^\]]+)\] +([A-Za-z0-9][A-Za-z0-9._:/~\-]*)(?: +\|.*)?")
_NO_SESSIONS = re.compile(r"(?:\[colab\] )?No active sessions(?: found(?: on server)?)?\.?", re.IGNORECASE)


def _finite_number(value: str) -> float:
    """Parse a finite CLI number."""
    number = float(value)
    if not math.isfinite(number):
        raise argparse.ArgumentTypeError("expected a finite number")
    return number


def _positive_seconds(value: str) -> float:
    """Parse a strictly positive wall-clock timeout."""
    seconds = _finite_number(value)
    if seconds <= 0:
        raise argparse.ArgumentTypeError("expected a positive timeout in seconds")
    return seconds


def _build_parser() -> argparse.ArgumentParser:
    """Define the dispatcher subcommands and runtime options."""
    parser = argparse.ArgumentParser(description="Run openInvest research jobs on Colab.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list-jobs", help="List registered jobs and recommended hardware.")
    usage = commands.add_parser("usage", help="Show the current Colab account usage.")
    ledger = commands.add_parser("ledger", help="Show the local monthly CU ledger.")
    run = commands.add_parser(
        "run", help="Create a Colab session and run a job.",
        epilog="Pass job arguments after --. Remote files are available in ../data and ../outputs.",
    )
    drive_ls = commands.add_parser("drive-ls", help="List files in Google Drive.")
    folder = drive_ls.add_mutually_exclusive_group()
    folder.add_argument("--folder")
    folder.add_argument("--folder-id")
    drive_ls.add_argument("--page-size", type=int, default=50)
    drive_upload = commands.add_parser("drive-upload", help="Upload a local file to Google Drive.")
    drive_upload.add_argument("local", type=Path)
    drive_upload.add_argument("--folder")
    drive_upload.add_argument("--name")
    drive_download = commands.add_parser("drive-download", help="Download a file from Google Drive.")
    drive_download.add_argument("file_id")
    drive_download.add_argument("dest", type=Path)
    for command in (run, drive_ls, drive_upload, drive_download):
        command.add_argument("--token-file", type=Path, default=(
            os.environ.get("OPENINVEST_COLAB_TOKEN_FILE") or os.environ.get("GOOGLE_APPLICATION_CREDENTIALS") or None
        ), help="Authorized-user or static-token JSON for Google Drive.")
        command.add_argument("--quota-project", default=os.environ.get("OPENINVEST_COLAB_QUOTA_PROJECT"))
    for command in (usage, run):
        command.add_argument("--auth", choices=("oauth2", "adc"), help="Colab CLI authentication mode.")
    for command in (ledger, run):
        command.add_argument("--ledger-path", type=Path)
    ledger.add_argument("--month", metavar="YYYY-MM")
    run.add_argument("job")
    run.add_argument("--script")
    run.add_argument("--repo-url", default=DEFAULT_REPO_URL)
    run.add_argument("--sha")
    run.add_argument("--dataset", type=Path)
    run.add_argument("--output-dir", type=Path)
    run.add_argument("--gpu", choices=budget.GPU_SHAPES)
    run.add_argument("--high-mem", action=argparse.BooleanOptionalAction, default=None)
    run.add_argument("--timeout", type=_positive_seconds, default=7200)
    run.add_argument("--monthly-cap", type=_finite_number, default=600)
    run.add_argument("--min-balance", type=_finite_number, default=50)
    run.add_argument("--drive-backup", action="store_true", help="Back up finished run artifacts to Google Drive.")
    run.add_argument("--drive-folder", default="openinvest-colab", help="Top-level Drive folder for backups.")
    run.add_argument("--dry-run", action="store_true")
    return parser


def _default_sha() -> str:
    """Select the current Git commit or main when no checkout is available."""
    try:
        result = subprocess.run(["git", "rev-parse", "--verify", "HEAD"], capture_output=True, text=True, timeout=10)
    except FileNotFoundError:
        return "main"
    return result.stdout.strip() if result.returncode == 0 else "main"


def _colab_prefix(auth: str | None) -> list[str]:
    """Place authentication options before Colab's subcommand."""
    return ["colab", "--auth", auth] if auth else ["colab"]


def _read_usage(prefix: list[str]) -> str:
    """Read raw account usage without letting an auth prompt block stdin."""
    return subprocess.run(
        [*prefix, "usage"], capture_output=True, stdin=subprocess.DEVNULL, check=True, text=True, timeout=30,
    ).stdout


def _live_usage(prefix: list[str]) -> budget.UsageSnapshot | None:
    """Try live usage and explain when only the local ledger is available."""
    try:
        usage = budget.parse_colab_usage(_read_usage(prefix))
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        print(f"Could not check Colab usage ({exc}). Continuing with the local ledger.", file=sys.stderr)
        return None
    if usage is None:
        print("Unrecognized Colab usage output. Continuing with the local ledger.", file=sys.stderr)
    return usage


def _session_call(prefix, session_id, deadline, command, *args, check=True):
    """Call Colab with the time remaining in the session lifecycle."""
    argv = [*prefix, command, "-s", session_id, *args]
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise subprocess.TimeoutExpired(argv, 0)
    return subprocess.run(argv, check=check, timeout=remaining)


def _parse_sessions(output: str) -> dict[str, str]:
    """Read endpoints and names from Colab's session list, including unnamed assignments."""
    endpoints = {}
    no_sessions = False
    for raw in output.splitlines():
        line = raw.strip()
        if _NO_SESSIONS.fullmatch(line):
            no_sessions = True
        elif line.startswith("[colab] ") and " | Hardware:" not in line:
            continue
        elif row := _SESSION_LINE.fullmatch(line):
            name, endpoint = row.groups()
            endpoints[endpoint] = name
        elif line:
            raise ValueError("Unrecognized Colab sessions output.")
    if bool(endpoints) == no_sessions:
        raise ValueError("Colab sessions output did not contain a consistent inventory.")
    return endpoints


def _session_snapshot(prefix: list[str]) -> dict[str, str] | None:
    """Read the server inventory without letting an auth prompt block cleanup."""
    try:
        result = subprocess.run(
            [*prefix, "sessions"], capture_output=True, stdin=subprocess.DEVNULL, check=True, text=True, timeout=30,
        )
        return _parse_sessions(result.stdout)
    except (OSError, ValueError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        print(f"Could not read the Colab session snapshot: {exc}", file=sys.stderr)
        return None


def _stop_session(prefix: list[str], session_id: str) -> bool:
    """Attempt teardown by session name with a separate timeout."""
    try:
        subprocess.run([*prefix, "stop", "-s", session_id], check=True, timeout=30)
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        print(f"Could not stop Colab session {session_id}: {exc}", file=sys.stderr)
        return False
    return True


def _stop_new_endpoints(prefix: list[str], session_id: str, before: dict[str, str] | None) -> bool:
    """Retry teardown by session name and report any unresolved new allocations."""
    after = _session_snapshot(prefix)
    if before is None or after is None:
        print("Colab endpoint cleanup requires two valid session snapshots. Check active sessions.", file=sys.stderr)
        return False
    new = sorted(after.keys() - before.keys())
    owned = [endpoint for endpoint in new if after[endpoint] == session_id]
    unknown = [endpoint for endpoint in new if after[endpoint] == "?"]
    errors = []
    if owned and not _stop_session(prefix, session_id):
        errors.append(f"Stopping by session name failed for endpoint(s) {', '.join(owned)}.")
    if unknown:
        errors.append(f"Cannot verify ownership of new endpoint(s) {', '.join(unknown)}.")
    if errors:
        command = " ".join(prefix)
        print(
            f"Colab cleanup incomplete for {session_id}. {' '.join(errors)} "
            f"Check `{command} sessions` and stop verified runtimes manually in the Colab console.",
            file=sys.stderr,
        )
        return False
    return True


def _require_drive_token_file(path: Path | None) -> Path:
    """Require an explicitly configured credential file before using Drive."""
    if path is None:
        raise auth.AuthError("Google Drive requires --token-file, OPENINVEST_COLAB_TOKEN_FILE, or GOOGLE_APPLICATION_CREDENTIALS.")
    return path


@contextmanager
def _drive_client(args):
    """Load credentials and share an HTTP connection pool for a Drive operation."""
    credentials = auth.read_credentials(_require_drive_token_file(args.token_file))
    auth.quiet_http_logs()
    with httpx.Client() as client:
        yield DriveClient(client, auth.AccessTokenProvider(client, credentials), quota_project=args.quota_project)


def _drive_command(args) -> None:
    """Handle the Drive listing, upload, and download subcommands."""
    with _drive_client(args) as drive:
        if args.command == "drive-download":
            dest = drive.download_file(args.file_id, args.dest)
            print(drive.safe_summary(str(dest)))
            return
        if args.command == "drive-ls":
            folder_id = drive.find_folder(args.folder) if args.folder is not None else args.folder_id
            if args.folder is not None and folder_id is None:
                raise DriveError("The named Google Drive folder was not found.")
            result = drive.list_files(folder_id, page_size=args.page_size)
        else:
            folder_id = drive.ensure_folder(args.folder) if args.folder is not None else None
            result = drive.upload_file(args.local, remote_name=args.name, folder_id=folder_id)
        print(json.dumps(drive.safe_summary(result), indent=2))


def _backup_outputs(drive: DriveClient, folder: str, run_name: str, archive: Path, output_dir: Path) -> None:
    """Upload the original output archive and extracted manifest to the run folder."""
    root_id = drive.ensure_folder(folder)
    runs_id = drive.ensure_folder("runs", root_id)
    run_id = drive.ensure_folder(run_name, runs_id)
    files = {
        path.name: drive.upload_file(path, folder_id=run_id, content_type=content_type)["id"]
        for path, content_type in (
            (archive, "application/gzip"), (output_dir / "run_manifest.json", "application/json"),
        )
    }
    summary = json.dumps(drive.safe_summary({"drive_folder_id": run_id, "drive_files": files}), indent=2)
    print(summary)
    with (output_dir / "drive_backup.json").open("x", encoding="utf-8") as saved:
        saved.write(summary + "\n")


def _manifest_result(output_dir: Path) -> tuple[str, int]:
    """Read the target status and checked-out commit from the returned manifest."""
    manifest = json.loads((output_dir / "run_manifest.json").read_text(encoding="utf-8"))
    if isinstance(manifest, dict):
        sha, code = manifest.get("sha"), manifest.get("exit_code")
        if isinstance(sha, str) and sha and type(code) is int and 0 <= code <= 255:
            return sha, code
    raise ValueError("Invalid sha or exit_code in the Colab run manifest.")


def _execute_run(args, job: ColabJobSpec, shape: str, extra_args: list[str], run_name: str, drive: DriveClient | None) -> int:
    """Manage a billable Colab attempt, safely returning artifacts and recording usage."""
    prefix = _colab_prefix(args.auth)
    timestamp = datetime.now(UTC)
    session_id = f"oi-{job.name}-{timestamp:%Y%m%dT%H%M%S}-{uuid4().hex[:8]}"
    with TemporaryDirectory(prefix="openinvest-colab-") as temporary:
        temp = Path(temporary)
        inputs = temp / "dataset.tar.gz"
        if args.dataset is not None:
            write_tar(args.dataset, inputs)
        bootstrap = temp / "bootstrap.py"
        bootstrap.write_text(render_remote_bootstrap(
            job, repo_url=args.repo_url, sha=args.sha,
            dataset_archive=REMOTE_DATASET if args.dataset is not None else None,
            extra_args=extra_args,
        ), encoding="utf-8")

        outputs = temp / "outputs.tar.gz"
        hardware = ["--gpu", args.gpu] if args.gpu else []
        if args.high_mem:
            hardware.append("--high-mem")
        sha, exit_code = args.sha, 1
        before = _session_snapshot(prefix)
        allocated = False
        started = time.monotonic()
        deadline = started + args.timeout
        try:
            try:
                _session_call(prefix, session_id, deadline, "new", *hardware)
                allocated = True
                if args.dataset is not None:
                    _session_call(prefix, session_id, deadline, "upload", str(inputs), REMOTE_DATASET)
                result = _session_call(
                    prefix, session_id, deadline, "exec", "-f", str(bootstrap), "--timeout", "0", check=False,
                )
                if result.returncode != 0:
                    exit_code = result.returncode if result.returncode > 0 else 128 - result.returncode
                    print(f"Colab exec exited with status {exit_code}. Fetching available artifacts.", file=sys.stderr)
                _session_call(prefix, session_id, deadline, "download", REMOTE_OUTPUTS, str(outputs))
            finally:
                stopped = False
                try:
                    try:
                        stopped = _stop_session(prefix, session_id)
                    finally:
                        if not allocated or not stopped:
                            stopped = _stop_new_endpoints(prefix, session_id, before)
                finally:
                    duration = time.monotonic() - started

            files = safe_extract_tar(outputs, args.output_dir)
            if Path("run_manifest.json") not in files:
                raise ValueError("The Colab outputs archive is missing run_manifest.json.")
            sha, exit_code = _manifest_result(args.output_dir)
            if not stopped and exit_code == 0:
                exit_code = 1
            print(f"Colab artifacts saved to {args.output_dir}")
        except subprocess.TimeoutExpired:
            exit_code = 124
            raise
        except KeyboardInterrupt:
            exit_code = 130
            raise
        finally:
            failure = sys.exception()
            try:
                budget.record_run(
                    args.ledger_path, job=job.name, sha=sha, shape=shape, duration_s=duration,
                    exit_code=exit_code, timestamp=timestamp,
                )
            except (OSError, ValueError) as exc:
                if failure is None:
                    raise
                print(f"Could not record Colab usage: {exc}", file=sys.stderr)
        if drive is not None:
            try:
                _backup_outputs(drive, args.drive_folder, run_name, outputs, args.output_dir)
            except (auth.AuthError, DriveError, OSError) as exc:
                print(f"Colab Drive backup failed: {drive.safe_summary(str(exc))}", file=sys.stderr)
                return exit_code or 1
    return exit_code


def _run_job(args, extra_args: list[str]) -> int:
    """Resolve a job, check its budget, and either show or execute its plan."""
    try:
        repo_url = urlsplit(args.repo_url)
    except ValueError:
        raise ValueError("Invalid repository URL.") from None
    if repo_url.scheme and (repo_url.username is not None or repo_url.password is not None):
        raise ValueError("Repository URL must not contain embedded credentials.")
    if repo_url.scheme and (repo_url.query or repo_url.fragment):
        raise ValueError("Repository URL must not contain a query or fragment.")
    if args.drive_backup:
        _require_drive_token_file(args.token_file)
    job = resolve_job(args.job, args.script)
    args.gpu = args.gpu or job.default_gpu
    args.high_mem = job.default_high_mem if args.high_mem is None else args.high_mem
    shape = budget.machine_shape_key(args.gpu, args.high_mem)
    args.sha = args.sha or _default_sha()
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    run_name = f"{job.name}-{stamp}"
    args.output_dir = (args.output_dir or Path("colab-outputs") / run_name).expanduser()
    if args.dataset is not None:
        args.dataset = args.dataset.expanduser()

    usage = None if args.dry_run else _live_usage(_colab_prefix(args.auth))
    budget.check_budget(args.ledger_path, args.monthly_cap, args.min_balance, usage)
    if args.dry_run:
        print(json.dumps({
            "job": job.name, "entry_point": job.script_or_module, "dependency_profile": job.dependency_profile,
            "gpu": args.gpu, "high_mem": args.high_mem, "shape": shape, "repo_url": args.repo_url, "sha": args.sha,
            "dataset": str(args.dataset) if args.dataset is not None else None, "output_dir": str(args.output_dir),
            "ledger_path": str(args.ledger_path), "timeout_s": args.timeout, "auth": args.auth,
            "monthly_cap": args.monthly_cap, "min_balance": args.min_balance,
            "drive_backup": args.drive_backup, "drive_folder": args.drive_folder if args.drive_backup else None,
            "estimated_cu_at_timeout": budget.estimate_cu(shape, args.timeout), "extra_args": extra_args,
        }, indent=2))
        return 0
    with (_drive_client(args) if args.drive_backup else nullcontext()) as drive:
        return _execute_run(args, job, shape, extra_args, run_name, drive)


def main(argv: list[str] | None = None) -> int:
    """Run the dispatcher CLI and convert expected failures to exit codes."""
    arguments = list(sys.argv[1:] if argv is None else argv)
    extra = []
    if "--" in arguments:
        separator = arguments.index("--")
        arguments, extra = arguments[:separator], arguments[separator + 1:]
    parser = _build_parser()
    args = parser.parse_args(arguments)
    if extra and args.command != "run":
        parser.error("Job arguments after -- are supported only with run.")
    try:
        if args.command == "list-jobs":
            for job in list_jobs():
                shape = budget.machine_shape_key(job.default_gpu, job.default_high_mem)
                print(f"{job.name:24} {job.category:12} {shape:12} {job.dependency_profile:16} {job.description}")
        elif args.command == "usage":
            output = _read_usage(_colab_prefix(args.auth))
            print(output, end="" if output.endswith("\n") else "\n")
            usage = budget.parse_colab_usage(output)
            if usage is not None:
                print(json.dumps({"balance_cu": usage.balance_cu, "usage_rate_per_hour": usage.usage_rate_per_hour}))
        elif args.command.startswith("drive-"):
            _drive_command(args)
        else:
            args.ledger_path = args.ledger_path or budget.default_ledger_path()
            if args.command == "ledger":
                print(json.dumps(budget.load_ledger(args.ledger_path, args.month), indent=2))
            else:
                return _run_job(args, extra)
    except subprocess.TimeoutExpired as exc:
        print(f"Colab operation timed out: {exc}", file=sys.stderr)
        return 124
    except KeyboardInterrupt:
        print("Colab operation interrupted.", file=sys.stderr)
        return 130
    except (
        auth.AuthError, DriveError, budget.BudgetExceededError, OSError, ValueError, EOFError,
        subprocess.CalledProcessError, tarfile.TarError,
    ) as exc:
        print(f"Colab dispatch failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
