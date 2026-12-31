"""Render a self-contained Python bootstrap for a fresh Colab VM."""

import codecs
import gzip
import http.client
import inspect
import json
import os
import re
import selectors
import shutil
import site
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import tomllib
from pathlib import Path, PurePosixPath
from pprint import pformat

from .drive import DriveError, _file_url, _write_download
from .registry import SCRIPT_ROOTS, ColabJobSpec

DEFAULT_REPO_URL = "https://github.com/longsizhuo/openInvest.git"
REMOTE_DATASET = "/content/openinvest_dataset.tar.gz"
REMOTE_DRIVE_FETCH = "/content/.openinvest_drive_fetch.json"
REMOTE_OUTPUTS = "/content/openinvest_outputs.tar.gz"
# The current research extras require torch versions newer than the cu124 wheels.
DEFAULT_CUDA_INDEX_URL = "https://download.pytorch.org/whl/cu126"
_MODEL_PROFILES = ("research-models", "finbert")


def plan_dependency_install(
    profile: str, has_gpu: bool, cuda_index_url: str = "https://download.pytorch.org/whl/cu124",
) -> list[list[str]]:
    """Return dependency installation commands for the requested profile and device."""
    pip = ["uv", "pip", "install", "--python", ".venv/bin/python"]
    if profile in _MODEL_PROFILES:
        if has_gpu:
            return [
                [*pip, "torch", "--index-url", cuda_index_url],
                [*pip, "--no-sources", "-e", f".[{profile}]"],
            ]
        return [["uv", "sync", "--frozen", "--no-dev", "--extra", profile]]
    if profile == "dspy":
        return [[*pip, "-e", ".", "dspy"]]
    if profile == "base":
        return [[*pip, "-e", "."]]
    raise ValueError(f"Unsupported Colab dependency profile: {profile!r}")


def build_install_commands(
    profile: str, has_gpu: bool, cuda_index_url: str = DEFAULT_CUDA_INDEX_URL,
) -> list[list[str]]:
    """Create the Python 3.13 environment before installing its dependencies."""
    return [
        ["uv", "venv", "--python", "3.13", ".venv"],
        *plan_dependency_install(profile, has_gpu, cuda_index_url),
    ]


def safe_extract_tar(archive_path: str | Path, dest_dir: str | Path) -> set[Path]:
    """Extract safely and return the relative paths of the files written."""
    destination = Path(dest_dir)
    if destination.is_symlink():
        raise ValueError(f"Extraction directory is a symbolic link: {destination}")
    destination = destination.resolve()
    with tarfile.open(archive_path, "r:*") as archive:
        targets = {}
        for member in archive.getmembers():
            name = member.name
            path = PurePosixPath(name)
            if (
                not name or path.is_absolute() or ".." in path.parts or "\\" in name
                or ":" in name or "\x00" in name
                or (hasattr(os.path, "isreserved") and os.path.isreserved(name))
                or not (member.isdir() or (member.isfile() and path.parts))
            ):
                raise ValueError(f"Unsafe archive member: {name!r}")
            target = destination.joinpath(*path.parts)
            try:
                resolved = target.resolve()
            except (OSError, RuntimeError) as exc:
                raise ValueError(f"Cannot resolve archive member: {name!r}") from exc
            can_merge = member.isdir() and target.is_dir()
            if resolved != target or target.is_symlink() or target in targets or (target.exists() and not can_merge):
                raise ValueError(f"Archive member conflicts with an existing path: {name!r}")
            targets[target] = member

        for target, member in targets.items():
            if any(parent in targets and not targets[parent].isdir() for parent in target.parents):
                raise ValueError(f"Archive member has a file as its parent: {member.name!r}")

        destination.mkdir(parents=True, exist_ok=True)
        for target, member in targets.items():
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.extractfile(member) as source, target.open("xb") as output:
                    shutil.copyfileobj(source, output)
    return {target.relative_to(destination) for target, member in targets.items() if member.isfile()}


def _regular_archive_member(member: tarfile.TarInfo) -> tarfile.TarInfo:
    """Reject links and special files while building a portable archive."""
    if not (member.isdir() or member.isfile()):
        raise ValueError(f"Only regular files and directories can be archived: {member.name!r}")
    return member


def write_tar(source: Path, archive_path: Path) -> None:
    """Archive a file by basename or a directory relative to its root."""
    with tarfile.open(archive_path, "w:gz") as archive:
        archive.add(source, arcname="." if source.is_dir() else source.name, filter=_regular_archive_member)


def write_deterministic_tar(source: Path, archive_path: Path) -> None:
    """Archive regular content with stable ordering, tar metadata, and gzip headers."""
    is_dir = stat.S_ISDIR(source.lstat().st_mode)
    if archive_path.resolve().is_relative_to(source.resolve()):
        raise ValueError("The archive destination must be outside its source.")
    pending = [source]
    members = {}
    while pending:
        path = pending.pop()
        name = path.relative_to(source).as_posix() if is_dir else path.name
        members[name] = path
        if stat.S_ISDIR(path.lstat().st_mode):
            pending.extend(path.iterdir())

    output = tempfile.NamedTemporaryFile(mode="wb", dir=archive_path.parent, delete=False)
    temp = Path(output.name)
    try:
        with (
            output,
            gzip.GzipFile(filename="", fileobj=output, mode="wb", mtime=0) as compressed,
            tarfile.open(fileobj=compressed, mode="w", encoding="utf-8") as archive,
        ):
            for name, path in sorted(members.items()):
                member = archive.gettarinfo(str(path), arcname=name)
                if member is None or (member.isfile() and path.lstat().st_nlink > 1):
                    raise ValueError(f"Only regular files and directories can be archived: {name!r}")
                _regular_archive_member(member)
                member.mtime = member.uid = member.gid = 0
                member.uname = member.gname = ""
                member.mode = 0o755 if member.isdir() else 0o644
                if member.isfile():
                    with path.open("rb") as content:
                        archive.addfile(member, content)
                else:
                    archive.addfile(member)
        temp.replace(archive_path)
    finally:
        temp.unlink(missing_ok=True)


def _safe_dataset_name(name: str) -> str:
    """Validate the Drive filename before using it as a local basename."""
    if (
        not isinstance(name, str) or name in ("", ".", "..") or re.search(r"[/\\:\x00-\x1f\x7f]", name)
        or (hasattr(os.path, "isreserved") and os.path.isreserved(name))
    ):
        raise ValueError("The Google Drive dataset must have a safe file basename.")
    return name


def _read_drive_fetch(path: Path) -> dict:
    """Read the one-use handoff and unlink it before parsing or using its contents."""
    try:
        contents = path.read_bytes()
    finally:
        path.unlink(missing_ok=True)
    try:
        payload = json.loads(contents)
    except (ValueError, RecursionError):
        raise ValueError("Invalid Colab Drive fetch JSON.") from None
    if not isinstance(payload, dict) or payload.keys() != {"access_token", "file_id", "expected_sha256", "quota_project"}:
        raise ValueError("Invalid Colab Drive fetch configuration.")
    return payload


def _download_drive_dataset(fetch: dict, dest: Path) -> None:
    """Stream Drive media over HTTPS without following redirects or logging the bearer."""
    token, quota, checksum = fetch["access_token"], fetch["quota_project"], fetch["expected_sha256"]
    if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9._~+/\-]+=*", token):
        raise ValueError("Invalid Google Drive dataset access token.")
    if quota is not None and (not isinstance(quota, str) or not re.fullmatch(r"[A-Za-z0-9._-]*", quota)):
        raise ValueError("Invalid Google Drive dataset quota project.")
    if checksum is not None and (not isinstance(checksum, str) or not re.fullmatch(r"[0-9a-f]{64}", checksum)):
        raise ValueError("Invalid Google Drive dataset SHA-256 checksum.")
    headers = {"Authorization": f"Bearer {token}"}
    if quota:
        headers["x-goog-user-project"] = quota
    resource = _file_url("/drive/v3/files", fetch["file_id"]) + "?alt=media"
    connection = http.client.HTTPSConnection("www.googleapis.com", timeout=300)
    try:
        connection.request("GET", resource, headers=headers)
        with connection.getresponse() as response:
            if response.status != 200:
                raise DriveError(f"Google Drive dataset download failed (HTTP {response.status}).")

            def chunks():
                """Enforce the advertised response length even when Drive supplies no hash."""
                yield from iter(lambda: response.read(1024**2), b"")
                if response.length:
                    raise DriveError("Google Drive dataset download ended before the advertised length.")

            _write_download(chunks(), dest, checksum)
    except (OSError, http.client.HTTPException) as exc:
        raise DriveError(f"Google Drive dataset download failed ({type(exc).__name__}).") from None
    finally:
        connection.close()


def _ensure_uv():
    """Find uv or install it using the VM's existing Python."""
    uv = shutil.which("uv")
    if uv:
        return uv
    subprocess.run([sys.executable, "-m", "pip", "install", "--user", "uv"], check=True)
    return str(Path(site.getuserbase()) / "bin" / "uv")


def _gpu_model():
    """Return the GPU model names reported by the VM, if any."""
    executable = shutil.which("nvidia-smi")
    if executable is None:
        return None
    result = subprocess.run(
        [executable, "--query-gpu=name", "--format=csv,noheader"],
        capture_output=True, text=True, timeout=10,
    )
    if result.returncode != 0:
        print("nvidia-smi could not detect an available GPU. Using the CPU install plan.", file=sys.stderr)
        return None
    return ", ".join(line.strip() for line in result.stdout.splitlines() if line.strip()) or None


def _install(uv, repo, profile, commands):
    """Install the selected plan and keep the CUDA wheel pinned across steps."""
    venv, *dependencies = commands
    subprocess.run([uv, *venv[1:]], cwd=repo, check=True)
    if len(dependencies) == 1:
        subprocess.run([uv, *dependencies[0][1:]], cwd=repo, check=True)
        return

    torch, editable = dependencies
    project = tomllib.loads((repo / "pyproject.toml").read_text(encoding="utf-8"))
    extras = project["project"]["optional-dependencies"][profile]
    requirements = [requirement for requirement in extras if re.match(r"^torch\b(?!-)", requirement, re.I)]
    constraint = repo.parent / "torch-constraint.txt"
    constraint.write_text("\n".join(requirements) + "\n", encoding="utf-8")
    subprocess.run([uv, *torch[1:], "--no-sources", "--constraint", str(constraint)], cwd=repo, check=True)

    python = str(repo / ".venv/bin/python")
    version = subprocess.check_output(
        [python, "-c", "from importlib.metadata import version; print(version('torch'))"], text=True,
    ).strip()
    constraint.write_text(f"torch=={version}\n", encoding="utf-8")
    subprocess.run([uv, *editable[1:], "--constraint", str(constraint)], cwd=repo, check=True)
    subprocess.run([
        python, "-c",
        "import torch\nif not (torch.version.cuda and torch.cuda.is_available()):\n"
        "    raise SystemExit('Installed PyTorch cannot use CUDA on this VM.')",
    ], cwd=repo, check=True)


def _run_with_logs(command, repo, env, output_dir):
    """Relay both child pipes to Colab and keep byte-for-byte copies in the artifacts."""
    with (
        (output_dir / "stdout.log").open("xb") as stdout_file,
        (output_dir / "stderr.log").open("xb") as stderr_file,
        subprocess.Popen(command, cwd=repo, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process,
    ):
        try:
            with selectors.DefaultSelector() as channels:
                for pipe, log, console in (
                    (process.stdout, stdout_file, sys.stdout), (process.stderr, stderr_file, sys.stderr),
                ):
                    encoding = getattr(console, "encoding", None) or "utf-8"
                    decoder = codecs.getincrementaldecoder(encoding)(errors="replace")
                    channels.register(pipe, selectors.EVENT_READ, (log, console, decoder))
                while channels.get_map():
                    for key, _ in channels.select():
                        log, console, decoder = key.data
                        chunk = os.read(key.fd, 64 * 1024)
                        if chunk:
                            log.write(chunk)
                            log.flush()
                        else:
                            channels.unregister(key.fileobj)
                        if text := decoder.decode(chunk, final=not chunk):
                            console.write(text)
                            console.flush()
            return process.wait()
        finally:
            if process.poll() is None:
                process.kill()


def _run_remote(config):
    """Check out the requested commit, run the job, and package its artifacts."""
    drive_name = config["drive_dataset_name"]
    drive_fetch = _read_drive_fetch(Path(REMOTE_DRIVE_FETCH)) if drive_name is not None else None
    archive = Path(config["outputs_archive"])
    with tempfile.TemporaryDirectory(prefix="openinvest-colab-", dir=archive.parent) as workspace:
        root = Path(workspace).resolve()
        repo, data_dir, output_dir = (root / name for name in ("repo", "data", "outputs"))
        data_dir.mkdir()
        output_dir.mkdir()
        if drive_fetch is not None:
            name = _safe_dataset_name(drive_name)
            downloaded = Path(REMOTE_DATASET)
            _download_drive_dataset(drive_fetch, downloaded)
            del drive_fetch
            try:
                if name.lower().endswith((".tar.gz", ".tgz")):
                    safe_extract_tar(downloaded, data_dir)
                else:
                    downloaded.replace(data_dir / name)
            finally:
                downloaded.unlink(missing_ok=True)
        subprocess.run(["git", "clone", "--no-checkout", "--", config["repo_url"], str(repo)], check=True)
        commit = subprocess.check_output(
            ["git", "rev-parse", "--verify", "--end-of-options", f"{config['sha']}^{{commit}}"], cwd=repo, text=True,
        ).strip()
        subprocess.run(["git", "checkout", "--detach", commit], cwd=repo, check=True)

        bin_dir = repo / ".venv/bin"
        if config["is_cli_cmd"]:
            executable, *args = config["entry_point"].split()
            command = [str(bin_dir / executable), *args]
        else:
            script = (repo / config["entry_point"]).resolve(strict=True)
            allowed = any(script.is_relative_to(repo / directory) for directory in SCRIPT_ROOTS)
            if not allowed or not script.is_file() or script.suffix != ".py":
                raise ValueError("The checkout script must resolve to a .py file under scripts/ or experiments/.")
            command = [str(bin_dir / "python"), str(script)]

        if config["dataset_archive"] is not None:
            safe_extract_tar(config["dataset_archive"], data_dir)
        gpu = _gpu_model()
        _install(_ensure_uv(), repo, config["profile"], config["gpu_install"] if gpu else config["cpu_install"])
        env = {
            **os.environ,
            "OPENINVEST_COLAB_DATA_DIR": str(data_dir),
            "OPENINVEST_COLAB_OUTPUT_DIR": str(output_dir),
            "PATH": os.pathsep.join(filter(None, (str(bin_dir), os.environ.get("PATH")))),
            "PYTHONPATH": os.pathsep.join(filter(None, (str(repo), os.environ.get("PYTHONPATH")))),
        }
        if (data_dir / "memory").is_dir():
            env.setdefault("INVEST_HOME", str(data_dir))
        env.setdefault("OPENINVEST_SHARED_CACHE_DIR", str(output_dir / "shared-cache"))
        env.setdefault("PYTHONUNBUFFERED", "1")
        started = time.monotonic()
        status = _run_with_logs([*command, *config["extra_args"]], repo, env, output_dir)
        exit_code = status if status >= 0 else 128 - status
        manifest = {"sha": commit, "gpu": gpu, "duration_s": time.monotonic() - started, "exit_code": exit_code}
        # The job may write other files to the output directory. Replace any manifest it left there.
        (output_dir / "run_manifest.json").unlink(missing_ok=True)
        (output_dir / "run_manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        write_tar(output_dir, archive)
        return exit_code


def render_remote_bootstrap(
    job: ColabJobSpec,
    *,
    repo_url: str = DEFAULT_REPO_URL,
    sha: str = "main",
    dataset_archive: str | None = None,
    drive_dataset_name: str | None = None,
    extra_args: list[str] | None = None,
    cuda_index_url: str | None = None,
    outputs_archive: str = REMOTE_OUTPUTS,
) -> str:
    """Generate a standalone script for colab exec -f with literal configuration."""
    cuda_index = cuda_index_url or os.environ.get("OPENINVEST_COLAB_CUDA_INDEX") or DEFAULT_CUDA_INDEX_URL
    profile = job.dependency_profile
    config = {
        "entry_point": job.script_or_module, "is_cli_cmd": job.is_cli_cmd, "profile": profile,
        "repo_url": repo_url, "sha": sha, "extra_args": extra_args or [],
        "dataset_archive": dataset_archive, "drive_dataset_name": drive_dataset_name, "outputs_archive": outputs_archive,
        "cpu_install": build_install_commands(profile, False, cuda_index),
        "gpu_install": build_install_commands(profile, True, cuda_index),
    }
    imports = (
        "import codecs, hashlib, http.client, json, os, re, selectors, shutil, site, subprocess, sys, tarfile, tempfile, time, tomllib\n"
        "from collections.abc import Iterable\n"
        "from pathlib import Path, PurePosixPath\n"
        "from tempfile import NamedTemporaryFile\n"
        "from urllib.parse import quote\n"
    )
    definitions = (
        safe_extract_tar, _regular_archive_member, write_tar, DriveError, _file_url, _write_download,
        _safe_dataset_name, _read_drive_fetch, _download_drive_dataset, _ensure_uv, _gpu_model, _install,
        _run_with_logs, _run_remote,
    )
    sources = "\n\n".join(inspect.getsource(definition) for definition in definitions)
    constants = (
        f"SCRIPT_ROOTS = {SCRIPT_ROOTS!r}\nREMOTE_DATASET = {REMOTE_DATASET!r}\nREMOTE_DRIVE_FETCH = {REMOTE_DRIVE_FETCH!r}"
    )
    return f"{imports}\n{constants}\n\n{sources}\n\nraise SystemExit(_run_remote({pformat(config)}))\n"
