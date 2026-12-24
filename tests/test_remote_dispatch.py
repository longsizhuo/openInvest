"""scripts/remote_dispatch.py — 远端模式分发契约

守的契约：
- 路由表：命令 → 正确的 method/path/body（hub 端点）
- 输出与本地 CLI 同形状（2xx 原样打印；400 → status=error JSON + exit 1）
- init 远端禁用、live_prices/correlate 本地白名单、未归类命令默认拒绝
- 鉴权 header（INVEST_API_TOKEN / CF service token）正确携带
- run_committee 的 触发→轮询→渲染 全链路（含同日 cache 用 hub 日期口径）

全程 monkeypatch requests.request，不打网络。
"""
from __future__ import annotations

import io
import json
import sys
import uuid
from argparse import Namespace
from typing import Any, Dict, List, Optional

import pytest

import openinvest.remote_dispatch as rd

BASE = "http://hub.test:8765"


class FakeResponse:
    def __init__(self, status_code: int = 200, payload: Optional[Dict[str, Any]] = None):
        self.status_code = status_code
        self._payload = payload or {}
        self.text = json.dumps(self._payload, ensure_ascii=False)

    def json(self) -> Dict[str, Any]:
        return self._payload

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise AssertionError(f"unexpected raise_for_status {self.status_code}")


@pytest.fixture
def remote_env(monkeypatch):
    monkeypatch.setenv("INVEST_API_BASE", BASE)
    monkeypatch.delenv("INVEST_API_TOKEN", raising=False)
    monkeypatch.delenv("CF_ACCESS_CLIENT_ID", raising=False)
    monkeypatch.delenv("CF_ACCESS_CLIENT_SECRET", raising=False)


@pytest.fixture
def recorder(monkeypatch, remote_env):
    """记录所有 requests.request 调用；按 (method, url) 查表返回响应"""
    calls: List[Dict[str, Any]] = []
    routes: Dict[str, Any] = {}   # "METHOD url" → FakeResponse | [FakeResponse, ...]

    def fake_request(method, url, json=None, params=None, headers=None, timeout=None):
        calls.append({
            "method": method, "url": url, "json": json,
            "params": params, "headers": headers or {}, "timeout": timeout,
        })
        key = f"{method} {url}"
        resp = routes.get(key)
        if resp is None:
            raise AssertionError(f"未预设的请求: {key}")
        if isinstance(resp, list):
            return resp.pop(0) if len(resp) > 1 else resp[0]
        return resp

    monkeypatch.setattr(rd.requests, "request", fake_request)
    return {"calls": calls, "routes": routes}


def _out_json(capfd) -> Dict[str, Any]:
    raw = capfd.readouterr().out
    return json.loads(raw[raw.index("{"):])


# ---------- 读命令路由 ----------

def test_status_routes_to_skill_status(recorder, capfd):
    payload = {"user": {"name": "X"}, "cash": {"cny": 1.0}}
    recorder["routes"][f"GET {BASE}/api/skill/status"] = FakeResponse(200, payload)

    assert rd.maybe_dispatch_remote(Namespace(cmd="status")) is True
    assert recorder["calls"][0]["method"] == "GET"
    assert _out_json(capfd) == payload


@pytest.mark.parametrize("entry", ["cli", "handler"])
def test_remote_action_plan_rejects_explicit_bundle_before_http(recorder, capfd, monkeypatch, tmp_path, entry):
    from openinvest import cli

    ref_path = tmp_path / "ref.json"
    ref_path.write_text('{"universe_id":"public-us","version":"v1"}', encoding="utf-8")
    command = ["user_action_plan", "--research-bundle-ref", str(ref_path)]
    with pytest.raises(SystemExit) as exc:
        if entry == "cli":
            monkeypatch.setattr(sys, "stdout", sys.stdout)
            monkeypatch.setattr(sys, "argv", ["openinvest", *command])
            cli.main()
        else:
            rd._h_user_action_plan(cli.build_parser().parse_args(command))
    assert exc.value.code == 1
    assert recorder["calls"] == []
    error = _out_json(capfd)
    assert error["status"] == "error" and "--research-bundle-ref" in error["error"]
    assert "user_action_plan" in error["hint"]


def test_remote_action_plan_without_bundle_uses_existing_get(recorder, capfd):
    url = f"{BASE}/api/user_action_plan"
    payload = {"status": "blocked", "rows": []}
    recorder["routes"][f"GET {url}"] = FakeResponse(200, payload)

    assert rd.maybe_dispatch_remote(Namespace(cmd="user_action_plan")) is True
    assert [(call["method"], call["url"]) for call in recorder["calls"]] == [("GET", url)]
    assert _out_json(capfd) == payload


def test_history_passes_n_param(recorder, capfd):
    recorder["routes"][f"GET {BASE}/api/skill/history"] = FakeResponse(
        200, {"recent_trades": [], "recent_debates": []})
    rd.maybe_dispatch_remote(Namespace(cmd="history", n=5))
    assert recorder["calls"][0]["params"] == {"n": 5}


def test_what_if_builds_body_from_args(recorder, capfd):
    recorder["routes"][f"POST {BASE}/api/skill/what_if"] = FakeResponse(200, {"status": "ok"})
    rd.maybe_dispatch_remote(Namespace(
        cmd="what_if", symbol="NDQ.AX", pct=-5.0, price=None,
        gold_price=None, gold_pct=None, ndq_price=None, ndq_pct=None, audcny=None,
    ))
    body = recorder["calls"][0]["json"]
    assert body["symbol"] == "NDQ.AX" and body["pct"] == -5.0


# ---------- 写命令 + 错误映射 ----------

def test_buy_maps_400_to_cli_error(recorder, capfd):
    recorder["routes"][f"POST {BASE}/api/skill/buy"] = FakeResponse(
        400, {"detail": "units / price 必须 > 0"})
    with pytest.raises(SystemExit) as exc:
        rd.maybe_dispatch_remote(Namespace(
            cmd="buy", symbol="X", units=-1, price=1,
            currency="CNY", kind="etf", unit_label="股",
        ))
    assert exc.value.code == 1
    out = _out_json(capfd)
    assert out["status"] == "error" and "units / price" in out["error"]


def test_buy_without_currency_omits_the_key(recorder, capfd):
    """不写 --currency 不发 currency 键：新 hub 沿用持仓币种，旧 hub 也不会因 null 而 422"""
    recorder["routes"][f"POST {BASE}/api/skill/buy"] = FakeResponse(200, {"status": "ok"})
    rd.maybe_dispatch_remote(Namespace(
        cmd="buy", symbol="NDQ.AX", units=1, price=60, currency=None, kind="etf", unit_label="股",
    ))
    assert "currency" not in recorder["calls"][0]["json"]


def test_buy_existing_position_refused_not_forwarded(recorder, capfd):
    # /api/skill/buy 不认这个字段：转发出去 hub 会扣现金，必须本地拒绝、一个请求都不发
    with pytest.raises(SystemExit) as exc:
        rd.maybe_dispatch_remote(Namespace(
            cmd="buy", symbol="X", units=1, price=1, currency="CNY", kind="etf",
            unit_label="股", existing_position=True,
        ))
    assert exc.value.code == 1 and recorder["calls"] == []
    assert "existing-position" in _out_json(capfd)["error"]


def test_deposit_routes_and_prints_cli_shape(recorder, capfd):
    payload = {"status": "ok", "currency": "CNY", "amount_deposited": 100.0,
               "new_balance": 1100.0, "cny_total": 1100.0}
    recorder["routes"][f"POST {BASE}/api/skill/deposit"] = FakeResponse(200, payload)
    rd.maybe_dispatch_remote(Namespace(cmd="deposit", currency="CNY", amount=100))
    sent = recorder["calls"][0]["json"]
    uuid.UUID(sent.pop("idempotency_key"))  # 不传 --idempotency-key → 本次调用自动生成 uuid4
    assert sent == {"currency": "CNY", "amount": 100.0}
    assert _out_json(capfd) == payload


def test_money_cmds_reuse_explicit_idempotency_key(recorder, capfd):
    """--idempotency-key 显式给了就原样转发（重试同一笔复用同 key，hub 只入账一次，ADR-016）。"""
    recorder["routes"][f"POST {BASE}/api/skill/buy"] = FakeResponse(200, {"status": "duplicate"})
    rd.maybe_dispatch_remote(Namespace(
        cmd="buy", symbol="X", units=1, price=1, currency="CNY", kind="etf", unit_label="股",
        idempotency_key="retry-7",
    ))
    assert recorder["calls"][0]["json"]["idempotency_key"] == "retry-7"
    assert _out_json(capfd)["status"] == "duplicate"


@pytest.mark.parametrize("code", [500, 502, 503, 524])
def test_5xx_echoes_idempotency_key_for_retry(recorder, capfd, code):
    """hub 已提交事务后 append_history 抛 500、或 Tunnel 502/524 吞掉成功响应：hub 很可能已记账，
    5xx 也要回显 key（#432 评审第 2 条），否则 agent 重试会生成新 uuid4 → 双记。"""
    recorder["routes"][f"POST {BASE}/api/skill/deposit"] = FakeResponse(code, {"detail": "boom"})
    with pytest.raises(SystemExit):
        rd.maybe_dispatch_remote(Namespace(cmd="deposit", currency="CNY", amount=1,
                                           idempotency_key="keep-me"))
    out = _out_json(capfd)
    assert out["idempotency_key"] == "keep-me"
    assert "--idempotency-key keep-me" in out["hint"] and "hub 须为支持幂等键的版本" in out["hint"]


def test_read_cmd_5xx_has_no_idempotency_key(recorder, capfd):
    """只读命令没有 key，5xx 错误 JSON 里也不该凭空多出 idempotency_key 字段。"""
    recorder["routes"][f"GET {BASE}/api/skill/status"] = FakeResponse(500, {"detail": "boom"})
    with pytest.raises(SystemExit):
        rd.maybe_dispatch_remote(Namespace(cmd="status"))
    assert "idempotency_key" not in _out_json(capfd)


def test_timeout_echoes_idempotency_key_for_retry(monkeypatch, remote_env, capfd):
    """超时 = 不知道 hub 记没记。error JSON 回显本次 key，agent 重试带同一个 key 即安全。"""
    def boom(*a, **k):
        raise rd.requests.exceptions.Timeout("slow")
    monkeypatch.setattr(rd.requests, "request", boom)
    with pytest.raises(SystemExit):
        rd.maybe_dispatch_remote(Namespace(cmd="sell", symbol="X", units=1, price=1))
    out = _out_json(capfd)
    uuid.UUID(out["idempotency_key"])
    assert f"--idempotency-key {out['idempotency_key']}" in out["hint"]


# ---------- 禁用 / 白名单 / 默认拒绝 ----------

def test_init_disabled_without_http(recorder, capfd):
    with pytest.raises(SystemExit) as exc:
        rd.maybe_dispatch_remote(Namespace(cmd="init", from_stdin=True, force=False))
    assert exc.value.code == 1
    assert not recorder["calls"], "禁用命令不应发任何 HTTP"
    out = _out_json(capfd)
    assert "hub" in out["hint"]


def test_local_whitelist_falls_through(recorder):
    assert rd.maybe_dispatch_remote(Namespace(cmd="live_prices")) is False
    assert rd.maybe_dispatch_remote(Namespace(cmd="correlate")) is False
    assert not recorder["calls"]


def test_unknown_command_rejected_by_default(recorder, capfd):
    """新子命令必须显式归类——防远端模式静默写客户端本地 memory/"""
    with pytest.raises(SystemExit):
        rd.maybe_dispatch_remote(Namespace(cmd="some_future_cmd"))
    assert not recorder["calls"]
    assert "尚未支持远端模式" in _out_json(capfd)["error"]


def test_event_check_recall_disabled(recorder, capfd):
    with pytest.raises(SystemExit):
        rd.maybe_dispatch_remote(Namespace(cmd="event_check", recall="NDQ.AX", live=False))
    assert not recorder["calls"]


# ---------- 鉴权 header ----------

def test_bearer_token_header(recorder, monkeypatch, capfd):
    monkeypatch.setenv("INVEST_API_TOKEN", "sek-ret")
    recorder["routes"][f"GET {BASE}/api/skill/strategy"] = FakeResponse(200, {})
    rd.maybe_dispatch_remote(Namespace(cmd="strategy"))
    assert recorder["calls"][0]["headers"]["Authorization"] == "Bearer sek-ret"


def test_cf_access_service_token_headers(recorder, monkeypatch, capfd):
    monkeypatch.setenv("CF_ACCESS_CLIENT_ID", "id.access")
    monkeypatch.setenv("CF_ACCESS_CLIENT_SECRET", "shhh")
    recorder["routes"][f"GET {BASE}/api/skill/strategy"] = FakeResponse(200, {})
    rd.maybe_dispatch_remote(Namespace(cmd="strategy"))
    h = recorder["calls"][0]["headers"]
    assert h["CF-Access-Client-Id"] == "id.access"
    assert h["CF-Access-Client-Secret"] == "shhh"


def test_401_dies_with_token_hint(recorder, capfd):
    recorder["routes"][f"GET {BASE}/api/skill/status"] = FakeResponse(401, {"detail": "unauthorized"})
    with pytest.raises(SystemExit):
        rd.maybe_dispatch_remote(Namespace(cmd="status"))
    assert "INVEST_API_TOKEN" in _out_json(capfd)["hint"]


def test_connection_error_dies_with_hint(monkeypatch, remote_env, capfd):
    def boom(*a, **k):
        raise rd.requests.exceptions.ConnectionError("refused")
    monkeypatch.setattr(rd.requests, "request", boom)
    with pytest.raises(SystemExit):
        rd.maybe_dispatch_remote(Namespace(cmd="status"))
    out = _out_json(capfd)
    assert "无法连接 hub" in out["error"] and "INVEST_API_BASE" in out["hint"]


# ---------- committee 三命令 ----------

def test_prepare_committee_posts_symbol(recorder, capfd):
    recorder["routes"][f"POST {BASE}/api/committee/prepare"] = FakeResponse(
        200, {"asset": {"symbol": "NDQ.AX"}, "prompts": {}})
    rd.maybe_dispatch_remote(Namespace(cmd="prepare_committee", symbol="NDQ.AX"))
    assert recorder["calls"][0]["json"] == {"symbol": "NDQ.AX"}


def test_save_committee_pipes_stdin(recorder, monkeypatch, capfd):
    transcript = "=== CIO ===\nverdict: HOLD\n"
    monkeypatch.setattr(sys, "stdin", io.StringIO(transcript))
    recorder["routes"][f"POST {BASE}/api/committee/save"] = FakeResponse(
        200, {"saved": "/hub/path.md", "verdict": {"verdict": "HOLD"}})
    rd.maybe_dispatch_remote(Namespace(cmd="save_committee", symbol="NDQ.AX"))
    body = recorder["calls"][0]["json"]
    assert body == {"symbol": "NDQ.AX", "transcript": transcript}
    assert _out_json(capfd)["verdict"]["verdict"] == "HOLD"


def test_save_committee_forwards_provider_and_model(recorder, monkeypatch, capfd):
    """host 传的 provider / model 要带到 hub（复盘按 provider:model 分桶）；没传就不带，旧 hub 行为不变。"""
    monkeypatch.setattr(sys, "stdin", io.StringIO("=== CIO ===\nverdict: HOLD\n"))
    recorder["routes"][f"POST {BASE}/api/committee/save"] = FakeResponse(200, {"saved": "x", "verdict": {}})
    rd.maybe_dispatch_remote(Namespace(cmd="save_committee", symbol="NDQ.AX",
                                       provider="hermes", model="claude-haiku-5-5"))
    body = recorder["calls"][0]["json"]
    assert body["provider"] == "hermes" and body["model"] == "claude-haiku-5-5"


def test_save_committee_empty_stdin_no_http(recorder, monkeypatch, capfd):
    monkeypatch.setattr(sys, "stdin", io.StringIO("  \n"))
    assert rd.maybe_dispatch_remote(Namespace(cmd="save_committee", symbol="NDQ.AX")) is True
    assert not recorder["calls"]
    assert _out_json(capfd) == {"error": "empty stdin"}


@pytest.mark.parametrize("cached_health", [
    None, '{"context_id":"bound","research_view":{"status":"unavailable","reason":"expired"}}', '{"research_view":',
])
def test_run_committee_full_flow(recorder, monkeypatch, capfd, cached_health):
    """触发 → 轮询(running→done) → 输出 verdict/cio_memo；日期取 hub 时间戳"""
    monkeypatch.setattr(rd.time, "sleep", lambda s: None)
    r = recorder["routes"]
    r[f"GET {BASE}/api/health"] = FakeResponse(
        200, {"ok": True, "timestamp": "2026-06-12T10:00:00+08:00"})
    cached = FakeResponse(404, {})
    if cached_health is not None:
        cached = FakeResponse(200, {"content": "**Verdict**: HOLD (confidence 0.55)\n## Input Health\n"
                                              f"```json\n{cached_health}\n```\n"})
    r[f"GET {BASE}/api/committee_sessions/2026-06-12/NDQ_AX"] = cached
    r[f"POST {BASE}/api/committee/run"] = FakeResponse(
        200, {"task_id": "tsk123", "status": "queued", "started_at": "x",
              "poll_url": "/api/committee/tsk123"})
    r[f"GET {BASE}/api/committee/tsk123"] = [
        FakeResponse(200, {"task_id": "tsk123", "status": "running", "phase": "macro_start"}),
        FakeResponse(200, {
            "task_id": "tsk123", "status": "done", "phase": "done",
            "result": {"by_asset": {"NDQ.AX": {
                "verdict": {"verdict": "HOLD", "confidence": 0.6},
                "confidence_lookup": "LOOKUP-TEXT",
                "cio_memo": "## verdict\nHOLD",
            }}},
        }),
    ]

    rd.maybe_dispatch_remote(Namespace(
        cmd="run_committee", symbol="NDQ.AX", force=False, max_rounds=1))
    out = _out_json(capfd)
    assert out["status"] == "ok"
    assert out["verdict"]["verdict"] == "HOLD"
    assert out["cio_memo"].startswith("## verdict")
    assert out["confidence_lookup"] == "LOOKUP-TEXT"   # hub 的查表文本原样透传给 spoke agent
    run_call = next(c for c in recorder["calls"] if c["url"].endswith("/api/committee/run"))
    assert run_call["json"]["symbols"] == ["NDQ.AX"]
    assert run_call["json"]["max_debate_rounds"] == 1


def test_run_committee_same_day_cache(recorder, capfd):
    r = recorder["routes"]
    r[f"GET {BASE}/api/health"] = FakeResponse(
        200, {"ok": True, "timestamp": "2026-06-12T10:00:00+08:00"})
    r[f"GET {BASE}/api/committee_sessions/2026-06-12/NDQ_AX"] = FakeResponse(
        200, {"content": "# Committee: NDQ.AX\n...", "confidence_lookup": "LOOKUP-TEXT"})

    rd.maybe_dispatch_remote(Namespace(
        cmd="run_committee", symbol="NDQ.AX", force=False, max_rounds=1))
    out = _out_json(capfd)
    assert out["status"] == "cached"
    assert "--force" in out["reason"]
    assert out["transcript_md"].startswith("# Committee")
    assert out["confidence_lookup"] == "LOOKUP-TEXT"
    # cache 命中后不应触发 run
    assert not any(c["url"].endswith("/api/committee/run") for c in recorder["calls"])


def test_explain_decision_forwards_to_committee_session(recorder, capfd):
    """真实 symbol → safe_symbol 路径；输出与本地 explain_decision 同形状（hub 无 snapshot → None）"""
    md = "# Committee\n**Symbol**: GC=F\n**Verdict**: HOLD (confidence 0.65)\n" \
         "**Suggested allocation CNY**: -5,000\n"
    recorder["routes"][f"GET {BASE}/api/committee_sessions/2026-07-03/GC_F"] = FakeResponse(
        200, {"content": md, "confidence_lookup": "LOOKUP-TEXT"})
    rd.maybe_dispatch_remote(Namespace(cmd="explain_decision", decision_id="2026-07-03/GC=F"))
    assert _out_json(capfd) == {
        "decision_id": "2026-07-03/GC=F", "verdict": "HOLD", "confidence": 0.65,
        "alloc_cny": -5000.0, "alloc_currency": "CNY", "confidence_lookup": "LOOKUP-TEXT",
        "transcript_markdown": md, "path_snapshot": None,
    }


def test_explain_decision_bad_id_and_404(recorder, capfd):
    with pytest.raises(SystemExit):   # date 段防逃逸：本地就拒，不发请求
        rd.maybe_dispatch_remote(Namespace(cmd="explain_decision", decision_id="../skill/X"))
    assert not recorder["calls"]
    assert "error" in _out_json(capfd)
    recorder["routes"][f"GET {BASE}/api/committee_sessions/2026-07-03/NOPE"] = FakeResponse(404)
    with pytest.raises(SystemExit) as exc:
        rd.maybe_dispatch_remote(Namespace(cmd="explain_decision", decision_id="2026-07-03/NOPE"))
    assert exc.value.code == 1 and "not found" in _out_json(capfd)["error"]


def test_doctor_appends_remote_section(recorder, monkeypatch, capfd):
    monkeypatch.setenv("INVEST_API_TOKEN", "sekret-do-not-echo")
    recorder["routes"][f"GET {BASE}/api/doctor"] = FakeResponse(
        200, {"status": "ready", "checks": []})
    rd.maybe_dispatch_remote(Namespace(cmd="doctor"))
    out = _out_json(capfd)
    assert out["status"] == "ready"
    assert out["remote"]["api_base"] == BASE
    assert out["remote"]["auth"] == "bearer_token"
    # 输出绝不回显 token
    assert "sekret-do-not-echo" not in json.dumps(out)


def test_other_4xx_dies_with_json_not_traceback(recorder, capfd):
    """403（Cloudflare Access 拦截）等 4xx 给结构化错误，不再落到 raise_for_status（#414 评审）"""
    recorder["routes"][f"GET {BASE}/api/skill/status"] = FakeResponse(403, {"detail": "forbidden"})
    with pytest.raises(SystemExit) as exc:
        rd.maybe_dispatch_remote(Namespace(cmd="status"))
    assert exc.value.code == 1
    out = _out_json(capfd)
    assert out["status"] == "error" and "403" in out["error"]
