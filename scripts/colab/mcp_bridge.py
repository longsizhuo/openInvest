"""Bridge a local stdio MCP client to the Hosted Colab Streamable HTTP endpoint."""

import argparse
import json
import math
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import TextIO

import httpx

from .auth import DEFAULT_TOKEN_URI as DEFAULT_TOKEN_URI
from .auth import AccessTokenProvider as AccessTokenProvider
from .auth import AuthError as BridgeError
from .auth import adc_path as _adc_path
from .auth import https_url as _https_url
from .auth import json_object as _json_object
from .auth import quiet_http_logs
from .auth import read_credentials as _read_credentials
from .auth import redact as _redact
from .auth import validate_quota_project

DEFAULT_ENDPOINT = "https://colaboratory.googleapis.com/mcp"


def _colab_cli_credentials(timeout: float) -> dict:
    """Get an environment token, legacy Colab CLI file, or CLI keyring entry."""
    token = os.environ.get("COLAB_MCP_ACCESS_TOKEN") or os.environ.get("COLAB_ACCESS_TOKEN")
    if token:
        return {"access_token": token}
    legacy = Path.home() / ".config" / "colab-cli" / "token.json"
    if legacy.is_file():
        return _read_credentials(legacy)
    keyring = shutil.which("keyring")
    if not keyring and (cli := shutil.which("colab")):
        launcher = Path(cli).resolve()
        sibling = launcher.with_name(f"keyring{launcher.suffix}")
        if sibling.is_file():
            keyring = str(sibling)
    hint = "Set COLAB_MCP_ACCESS_TOKEN or provide --token-file."
    if not keyring:
        raise BridgeError(f"No Colab CLI credential store found. {hint}")
    try:
        result = subprocess.run(
            [keyring, "get", "google-colab-cli", "oauth_token"],
            capture_output=True, stdin=subprocess.DEVNULL, check=True, timeout=min(timeout, 30),
        )
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        raise BridgeError(f"Cannot read Colab CLI credentials from the keyring. {hint}") from None
    return _json_object(result.stdout, "Colab CLI keyring entry")


def iter_sse_payloads(lines: Iterable[str]) -> Iterator[str]:
    """Yield event data, joining multiple data lines and ignoring SSE metadata."""
    data = []
    for index, line in enumerate(lines):
        if index == 0:
            line = line.removeprefix("\ufeff")
        if not line:
            if data and (payload := "\n".join(data)):
                yield payload
            data.clear()
            continue
        field, _, value = line.partition(":")
        if field == "data":
            data.append(value.removeprefix(" "))


def _replies(response: httpx.Response) -> Iterator[dict]:
    """Decode a JSON response or each event of an SSE response."""
    media_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if media_type == "application/json":
        yield _json_object(response.read(), "MCP response")
    elif media_type == "text/event-stream":
        response.encoding = "utf-8"
        for event in iter_sse_payloads(response.iter_lines()):
            yield _json_object(event, "MCP event")
    else:
        raise BridgeError("Colab MCP returned an unsupported content type.")


def _write_json(stream: TextIO, message: dict) -> None:
    """Write exactly one JSON-RPC message followed by a flush."""
    stream.write(json.dumps(message, separators=(",", ":")) + "\n")
    stream.flush()


def _rpc_error(request_id, code: int, message: str) -> dict:
    """Build a JSON-RPC error reply to a request or parse failure."""
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


class MCPBridge:
    """Forward stdio messages to a Streamable HTTP MCP session."""

    def __init__(
        self,
        client: httpx.Client,
        tokens: AccessTokenProvider,
        *,
        endpoint: str = DEFAULT_ENDPOINT,
        quota_project: str | None = None,
        timeout: float = 300.0,
    ) -> None:
        """Use an injected HTTP client and keep the negotiated session in memory."""
        self.client = client
        self.tokens = tokens
        self.endpoint = _https_url(endpoint, "Colab MCP endpoint")
        self.quota_project = validate_quota_project(quota_project)
        self.timeout = timeout
        self.session_id: str | None = None
        self.protocol_version: str | None = None

    def _post(self, message: dict) -> Iterator[dict]:
        """Stream a POST response, retrying at most once after unauthorized."""
        for refresh in (False, True):
            token = self.tokens.get_token(force_refresh=refresh)
            headers = {
                "Content-Type": "application/json", "Accept": "application/json, text/event-stream",
                "Authorization": f"Bearer {token}",
            }
            if self.quota_project:
                headers["x-goog-user-project"] = self.quota_project
            if self.session_id:
                headers["Mcp-Session-Id"] = self.session_id
            if self.protocol_version:
                headers["MCP-Protocol-Version"] = self.protocol_version
            try:
                with self.client.stream(
                    "POST", self.endpoint, headers=headers, json=message, timeout=self.timeout, follow_redirects=False,
                ) as response:
                    if response.status_code == 401 and not refresh and self.tokens.can_refresh:
                        continue
                    if not response.is_success:
                        raise BridgeError(f"Colab MCP request failed (HTTP {response.status_code}).")
                    session_id = response.headers.get("Mcp-Session-Id")
                    if session_id is not None:
                        if not re.fullmatch(r"[!-~]+", session_id):
                            raise BridgeError("Colab MCP returned an invalid session ID.")
                        self.session_id = session_id
                    if response.status_code != 202:
                        yield from _replies(response)
                    return
            except httpx.HTTPError as exc:
                raise BridgeError(f"Colab MCP request failed ({type(exc).__name__}).") from None

    def serve(self, stdin: TextIO, stdout: TextIO, stderr: TextIO) -> None:
        """Process newline-delimited JSON-RPC messages and flush each reply."""
        for line in stdin:
            if not line.strip():
                continue
            try:
                message = json.loads(line)
            except (ValueError, RecursionError):
                _write_json(stdout, _rpc_error(None, -32700, "Parse error"))
                continue
            if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
                _write_json(stdout, _rpc_error(None, -32600, "Invalid Request"))
                continue
            request = "id" in message and "method" in message
            request_id = message.get("id")
            responded = False
            try:
                for reply in self._post(message):
                    if request and reply.get("id") == request_id and ("result" in reply or "error" in reply):
                        responded = True
                        if message["method"] == "initialize" and isinstance(result := reply.get("result"), dict):
                            version = result.get("protocolVersion")
                            if isinstance(version, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", version, re.ASCII):
                                self.protocol_version = version
                    _write_json(stdout, _redact(reply, self.tokens.secret_values()))
                if request and not responded:
                    raise BridgeError("Upstream closed stream before returning a response.")
            except BridgeError as exc:
                if request and not responded:
                    _write_json(stdout, _redact(_rpc_error(request_id, -32000, str(exc)), self.tokens.secret_values()))
                else:
                    print(_redact(str(exc), self.tokens.secret_values()), file=stderr, flush=True)


def main(argv: list[str] | None = None) -> int:
    """Configure the bridge from arguments and serve MCP on stdio."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--endpoint", default=os.environ.get("COLAB_MCP_ENDPOINT") or DEFAULT_ENDPOINT)
    parser.add_argument("--auth-mode", choices=("token-file", "adc", "colab-cli"), default="token-file")
    parser.add_argument("--token-file", type=Path, default=os.environ.get("COLAB_MCP_TOKEN_FILE") or None)
    parser.add_argument("--quota-project", default=os.environ.get("COLAB_MCP_QUOTA_PROJECT"))
    parser.add_argument("--timeout", type=float, default=300.0)
    args = parser.parse_args(argv)
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        parser.error("--timeout must be finite and greater than zero.")
    quiet_http_logs()
    try:
        if args.token_file is not None:
            credentials = _read_credentials(args.token_file)
        elif args.auth_mode == "adc":
            credentials = _read_credentials(_adc_path())
        elif args.auth_mode == "colab-cli":
            credentials = _colab_cli_credentials(args.timeout)
        else:
            credentials = _read_credentials(Path.home() / ".config" / "openinvest-colab" / "token.json")
        with httpx.Client() as client:
            bridge = MCPBridge(
                client, AccessTokenProvider(client, credentials, args.timeout),
                endpoint=args.endpoint, quota_project=args.quota_project, timeout=args.timeout,
            )
            bridge.serve(sys.stdin, sys.stdout, sys.stderr)
    except BridgeError as exc:
        print(exc, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
