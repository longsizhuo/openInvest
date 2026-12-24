"""stdio MCP 的 stdout 只许走 JSON-RPC。

业务代码里的 print（如 exchange_fee 的 "🔄 [yfinance] Refreshing ..."）、直接写 fd 1 的 C 扩展、
继承 stdout 的子进程，以前都会把字节写进 JSON-RPC 通道：宿主逐行解析，单独成行时报错丢弃，
偶尔粘在真回包前面，整行连同回包一起被丢，调用干等到宿主超时（2026-10-27 Hermes 上
submit_committee / prepare_committee 各卡满 1200s）。这里起真 server 进程端到端验证。
"""
from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import textwrap
import threading

import pytest

SERVER = textwrap.dedent("""
    import os, subprocess, sys
    from openinvest.connectors import mcp_server

    @mcp_server.mcp.tool()
    def noisy() -> str:
        print("noise-from-print")
        os.write(1, b"noise-from-fd1\\n")
        subprocess.run([sys.executable, "-c", "print('noise-from-child')"], check=True)
        return "ok"

    sys.argv = ["openinvest-mcp"]
    mcp_server.main()
""")


def _json(line):
    try:
        return json.loads(line)
    except ValueError:
        pytest.fail(f"stdout 混进了非 JSON-RPC 内容: {line!r}")


def _rpc(proc, msg):
    proc.stdin.write(json.dumps(msg) + "\n")
    proc.stdin.flush()


def test_stdout_carries_only_jsonrpc(tmp_path):
    env = {**os.environ, "INVEST_HOME": str(tmp_path), "INVEST_EMBEDDED_SCHEDULER": "0"}
    env.pop("INVEST_MCP_SCOPE", None)
    proc = subprocess.Popen([sys.executable, "-c", SERVER], env=env, text=True,
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    lines: queue.Queue[str] = queue.Queue()
    threading.Thread(target=lambda: [lines.put(l) for l in proc.stdout], daemon=True).start()

    def response(id_):
        while True:
            line = lines.get(timeout=60)
            msg = _json(line)
            if msg.get("id") == id_:
                return msg

    try:
        _rpc(proc, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "test", "version": "0"}}})
        assert "result" in response(1)
        _rpc(proc, {"jsonrpc": "2.0", "method": "notifications/initialized"})
        _rpc(proc, {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                    "params": {"name": "noisy", "arguments": {}}})
        result = response(2)["result"]
        assert not result.get("isError") and result["content"][0]["text"] == "ok"
    finally:
        proc.stdin.close()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
    while not lines.empty():
        _json(lines.get())
    stderr = proc.stderr.read()
    for noise in ("noise-from-print", "noise-from-fd1", "noise-from-child"):
        assert noise in stderr
