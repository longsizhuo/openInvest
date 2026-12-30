"""scripts/remote_dispatch.py — 远端模式分发契约

守的契约：
- 路由表：命令 → 正确的 method/path/body（hub 端点）
- 普通命令沿用服务端 JSON，账本写入必须核对回执，失败只给本地最小诊断
- init 远端禁用、live_prices/correlate 本地白名单、未归类命令默认拒绝
- 鉴权 header（INVEST_API_TOKEN / CF service token）正确携带
- run_committee 的 触发→轮询→渲染 全链路（含同日 cache 用 hub 日期口径）

模拟 requests 传输，全部使用合成数据，不打网络。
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
        self.content = self.text.encode("utf-8")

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

    def fake_request(method, url, json=None, params=None, headers=None, timeout=None, allow_redirects=True):
        calls.append({
            "method": method, "url": url, "json": json,
            "params": params, "headers": headers or {}, "timeout": timeout,
            "allow_redirects": allow_redirects,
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
    recorder["routes"][f"POST {BASE}/api/skill/buy"] = FakeResponse(200, {
        "status": "ok", "symbol": "NDQ.AX", "price": 60, "currency": "AUD", "units_added": 1,
    })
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
    """显式键原样转发，只有原键仍在账本的去重窗口内才会得到 duplicate。"""
    recorder["routes"][f"POST {BASE}/api/skill/buy"] = FakeResponse(
        200, {"status": "duplicate", "idempotency_key": "retry-7"},
    )
    rd.maybe_dispatch_remote(Namespace(
        cmd="buy", symbol="X", units=1, price=1, currency="CNY", kind="etf", unit_label="股",
        idempotency_key="retry-7",
    ))
    assert recorder["calls"][0]["json"]["idempotency_key"] == "retry-7"
    assert _out_json(capfd)["status"] == "duplicate"


@pytest.mark.parametrize("code", [500, 502, 503, 524])
def test_5xx_echoes_idempotency_key_for_reconciliation(recorder, capfd, code):
    """hub 已提交事务后 append_history 抛 500、或 Tunnel 502/524 吞掉成功响应：hub 很可能已记账，
    5xx 也要回显 key（#432 评审第 2 条），否则 agent 重试会生成新 uuid4 → 双记。"""
    recorder["routes"][f"POST {BASE}/api/skill/deposit"] = FakeResponse(code, {"detail": "boom"})
    with pytest.raises(SystemExit):
        rd.maybe_dispatch_remote(Namespace(cmd="deposit", currency="CNY", amount=1,
                                           idempotency_key="keep-me"))
    out = _out_json(capfd)
    assert out["idempotency_key"] == "keep-me"
    assert out["http_status"] == code
    _assert_unknown_receipt(out, "deposit", recorder["calls"][0]["json"])


def test_read_cmd_5xx_has_no_idempotency_key(recorder, capfd):
    """只读命令没有 key，5xx 错误 JSON 里也不该凭空多出 idempotency_key 字段。"""
    recorder["routes"][f"GET {BASE}/api/skill/status"] = FakeResponse(500, {"detail": "boom"})
    with pytest.raises(SystemExit):
        rd.maybe_dispatch_remote(Namespace(cmd="status"))
    assert "idempotency_key" not in _out_json(capfd)


def test_timeout_echoes_idempotency_key_for_reconciliation(monkeypatch, remote_env, capfd):
    """超时后保留原键核对，但不得承诺同键重试一定安全。"""
    def boom(*a, **k):
        raise rd.requests.exceptions.Timeout("slow")
    monkeypatch.setattr(rd.requests, "request", boom)
    with pytest.raises(SystemExit):
        rd.maybe_dispatch_remote(Namespace(cmd="sell", symbol="X", units=1, price=1))
    out = _out_json(capfd)
    uuid.UUID(out["idempotency_key"])
    assert out["http_status"] is None
    assert out["write_outcome"] == "unknown" and out["retryable"] is False


def _assert_unknown_receipt(error, command, sent):
    assert error["status"] == "error" and "结果不确定" in error["error"]
    assert error["write_outcome"] == "unknown" and error["retryable"] is False
    assert error["idempotency_key"] == sent["idempotency_key"]
    assert error["request"] == {"method": "POST", "path": f"/api/skill/{command}"}
    assert set(error) == {"status", "error", "hint", "write_outcome", "retryable", "request",
                          "idempotency_key", "http_status"}
    assert "500" in error["hint"] and "不比对参数" in error["hint"]
    assert "重试请" not in error["hint"] and "只记一次" not in error["hint"]


@pytest.mark.parametrize("key", [None, "operator-7"])
@pytest.mark.parametrize("committed", [True, False])
@pytest.mark.parametrize("code,content", [
    (200, b'{"status":"ok"'), (200, b""), (307, b""), (308, b""),
], ids=["truncated", "missing", "redirect-307", "redirect-308"])
def test_receipt_loss_keeps_key_without_replay(
    remote_env, tmp_path, monkeypatch, capfd, key, committed, code, content,
):
    """只替换传输。先写临时账本再损坏回执，与未写入时的客户端行为必须一致。"""
    from openinvest import cli
    from openinvest.connectors.web_api.routers.skill import SkillCashRequest, skill_deposit
    from openinvest.core.memory_store import MemoryStore
    from openinvest.core.portfolio_manager import PortfolioManager

    store = MemoryStore(tmp_path / "hub")
    store.write("user", "user", {"display_name": "test", "risk_tolerance": "Balanced"}, "# user")
    store.write("strategy", "strategy", {"target_assets": []}, "# strategy")
    store.write("portfolio", "state", {"schema_version": 2, "cash": {"CNY": 100}, "holdings": []}, "# ledger")
    sent = []
    explicit_replay = False

    def transport(adapter, request, **kwargs):
        assert request.method == "POST" and request.url == f"{BASE}/api/skill/deposit"
        assert not sent or explicit_replay, "unexpected automatic POST replay"
        sent.append(json.loads(request.body))
        response = rd.requests.Response()
        response.request, response.url = request, request.url
        response.status_code, response._content = code, content
        response._content_consumed = True
        if code in (307, 308):
            response.headers["Location"] = request.url
        if committed:
            result = skill_deposit(SkillCashRequest(**sent[-1]), PortfolioManager(store), None)
            if explicit_replay:
                response.status_code = 200
                response.headers.clear()
                response._content = json.dumps(result).encode()
            else:
                assert result["status"] == "ok"
        return response

    monkeypatch.setattr(rd.requests.adapters.HTTPAdapter, "send", transport)
    monkeypatch.setattr(sys, "stdout", sys.stdout)
    argv = ["openinvest", "deposit", "-c", "CNY", "-a", "25"]
    monkeypatch.setattr(sys, "argv", argv + (["--idempotency-key", key] if key else []))
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 1 and exc.value.__context__ is None and len(sent) == 1
    error = json.loads(capfd.readouterr().out)
    _assert_unknown_receipt(error, "deposit", sent[0])
    assert error["http_status"] == code
    recovered = error["idempotency_key"]
    if key is None:
        assert uuid.UUID(recovered).version == 4
    else:
        assert recovered == key
    assert PortfolioManager(MemoryStore(store.root)).cash_amount("CNY") == (125 if committed else 100)
    assert len(store.read_history()) == int(committed)
    if not committed:
        return

    # 仅合成对照。已直接确认原请求、账本与保留键，显式再次调用，不能由客户端自行重发。
    assert store.read("portfolio").metadata["ledger_idempotency_keys"] == [recovered]
    explicit_replay = True
    monkeypatch.setattr(sys, "argv", [*argv, "--idempotency-key", recovered])
    cli.main()
    duplicate = json.loads(capfd.readouterr().out)
    assert duplicate["status"] == "duplicate" and duplicate["idempotency_key"] == recovered
    assert len(sent) == 2 and sent[0] == sent[1]
    assert PortfolioManager(MemoryStore(store.root)).cash_amount("CNY") == 125
    assert len(store.read_history()) == 1


@pytest.mark.parametrize("command", ["deposit", "withdraw", "buy", "sell"])
def test_receipt_invalid_for_each_ledger_write(recorder, capfd, command):
    recorder["routes"][f"POST {BASE}/api/skill/{command}"] = FakeResponse(200, {})
    with pytest.raises(SystemExit):
        rd.maybe_dispatch_remote(Namespace(
            cmd=command, currency="CNY", amount=100, symbol="X", units=1,
            price=10, kind="equity", unit_label="股",
        ))
    call, = recorder["calls"]
    assert call["allow_redirects"] is False
    _assert_unknown_receipt(_out_json(capfd), command, call["json"])


@pytest.mark.parametrize("content", [
    b"null", b"[]", b"<html>access denied</html>", b'{"status":[]}', b'{"status":"pending"}',
    b'{"status":"ok"}', b'{"status":"duplicate"}', b'{"status":"duplicate","idempotency_key":"other"}',
    b'{"status":"ok","currency":"CNY","amount_deposited":25,"new_balance":125,"idempotency_key":"other"}',
    b'{"status":"ok","currency":"CNY","amount_deposited":26,"new_balance":126}',
    b'{"status":"ok","currency":"USD","amount_deposited":25,"new_balance":125}',
    b'{"status":"ok","currency":"CNY","amount_deposited":25,"new_balance":true}',
    b'{"status":"ok","currency":"CNY","amount_deposited":25,"new_balance":NaN}',
    b'{"status":"ok","currency":"CNY","amount_deposited":25,"new_balance":125,"error":"unexpected"}',
    b'{"status":"error","status":"ok","currency":"CNY","amount_deposited":25,"new_balance":125}',
    b'{"status":"ok","currency":"CNY","amount_deposited":25,"new_balance":125,"debug":{"auth":"marker"}}',
    b'{"status":"ok","currency":"CNY","amount_deposited":25,"new_balance":125,"amount_withdrawn":25}',
    b'{"status":"ok","currency":"CNY","amount_deposited":25,"new_balance":125,"cny_total":NaN}',
], ids=[
    "null", "list", "html", "invalid-status", "pending", "missing-data", "missing-key",
    "duplicate-wrong-key", "ok-wrong-key", "wrong-amount", "wrong-currency", "bool-balance",
    "nan-balance", "contradictory", "duplicate-field", "debug-data", "mixed-operations", "nan-total",
])
def test_receipt_rejects_unrelated_or_incomplete_json(recorder, capfd, content):
    response = rd.requests.Response()
    response.status_code, response._content = 200, content
    recorder["routes"][f"POST {BASE}/api/skill/deposit"] = response
    with pytest.raises(SystemExit):
        rd.maybe_dispatch_remote(Namespace(cmd="deposit", currency="CNY", amount=25))
    call, = recorder["calls"]
    diagnostic = _out_json(capfd)
    assert "marker" not in json.dumps(diagnostic)
    _assert_unknown_receipt(diagnostic, "deposit", call["json"])


@pytest.mark.parametrize("code", [None, 200, 202, 204, 302, 400, 408, 500, 503])
def test_receipt_diagnostic_is_local_and_minimal(
    remote_env, tmp_path, monkeypatch, capfd, caplog, code,
):
    client_dir = tmp_path / "client"
    client_dir.mkdir()
    monkeypatch.chdir(client_dir)
    monkeypatch.setenv("INVEST_API_BASE", "https://url-marker@hub.invalid")
    monkeypatch.setenv("INVEST_API_TOKEN", "token-marker")
    monkeypatch.setenv("CF_ACCESS_CLIENT_ID", "client-marker")
    monkeypatch.setenv("CF_ACCESS_CLIENT_SECRET", "secret-marker")
    sent = []

    def damaged(method, url, *, json, headers, **kwargs):
        sent.append(json)
        assert headers["Authorization"] == "Bearer token-marker"
        detail = f"body-marker {headers} {url} {json}"
        if code is None:
            raise rd.requests.exceptions.ReadTimeout(detail)
        return FakeResponse(code, {"detail": detail})

    monkeypatch.setattr(rd.requests, "request", damaged)
    with pytest.raises(SystemExit) as exc:
        rd.maybe_dispatch_remote(Namespace(
            cmd="buy", symbol="PRIVATE.AX", units=9123.25, price=712.68,
            kind="equity", currency="AUD", unit_label="股", idempotency_key="manual-key",
        ))
    assert exc.value.code == 1 and exc.value.__context__ is None and len(sent) == 1
    captured = capfd.readouterr()
    diagnostic = captured.out + captured.err + caplog.text
    for private in ("-marker", "Authorization", "CF-Access", "PRIVATE.AX", "9123.25", "712.68", "hub.invalid"):
        assert private not in diagnostic
    assert "manual-key" not in captured.err + caplog.text
    assert not list(client_dir.iterdir())
    error = json.loads(captured.out)
    assert error["http_status"] == code
    _assert_unknown_receipt(error, "buy", sent[0])


@pytest.mark.parametrize("key", [
    "real\nline\r\t\x1b[31m", r"literal\n\u001b", "del\x7f", "c1\x9b31m\x85end",
    "start\u2028middle\u2029end\u202e", "  键-7  ", "--leading",
], ids=["controls", "literal", "delete", "c1", "unicode-controls", "spaces", "hyphens"])
@pytest.mark.parametrize("duplicate", [False, True])
def test_receipt_key_is_reversible_without_terminal_injection(recorder, capfd, caplog, key, duplicate):
    from openinvest import cli

    payload = ({"status": "duplicate", "idempotency_key": key, "note": "untrusted-marker"}
               if duplicate else {"detail": "no receipt"})
    recorder["routes"][f"POST {BASE}/api/skill/deposit"] = FakeResponse(200 if duplicate else 503, payload)
    args = cli.build_parser().parse_args(["deposit", "-c", "CNY", "-a", "25", "--idempotency-key=" + key])
    if duplicate:
        assert rd.maybe_dispatch_remote(args)
    else:
        with pytest.raises(SystemExit):
            rd.maybe_dispatch_remote(args)
    call, = recorder["calls"]
    assert call["json"]["idempotency_key"] == key
    captured = capfd.readouterr()
    assert all(c.isprintable() or c == "\n" for c in captured.out)
    assert key not in captured.err + caplog.text
    data = json.loads(captured.out)
    assert data["idempotency_key"] == key
    assert key not in data.get("hint", "")
    if duplicate:
        assert data == {"status": "duplicate", "idempotency_key": key}
    else:
        _assert_unknown_receipt(data, "deposit", call["json"])


@pytest.mark.parametrize("code", [401, 403, 404, 422])
def test_receipt_rejection_does_not_print_server_body(recorder, capfd, code):
    recorder["routes"][f"POST {BASE}/api/skill/deposit"] = FakeResponse(code, {"detail": "private-body"})
    with pytest.raises(SystemExit):
        rd.maybe_dispatch_remote(Namespace(cmd="deposit", currency="CNY", amount=25))
    call, = recorder["calls"]
    out = _out_json(capfd)
    assert out["status"] == "error" and out["write_outcome"] == "rejected"
    assert out["http_status"] == code and out["retryable"] is False
    assert out["idempotency_key"] == call["json"]["idempotency_key"]
    assert "private-body" not in json.dumps(out)


def test_receipt_no_payload_or_fingerprint_in_diagnostics(recorder, capfd):
    recorder["routes"][f"POST {BASE}/api/skill/sell"] = FakeResponse(500, {"detail": "private"})
    outputs = []
    for symbol, units, price in [("ONE", 12, 35), ("TWO", 98, 21)]:
        with pytest.raises(SystemExit):
            rd.maybe_dispatch_remote(Namespace(
                cmd="sell", symbol=symbol, units=units, price=price, idempotency_key="same-local-key",
            ))
        outputs.append(_out_json(capfd))
    assert outputs[0] == outputs[1]
    assert "private" not in json.dumps(outputs)
    _assert_unknown_receipt(outputs[0], "sell", recorder["calls"][0]["json"])


@pytest.mark.parametrize("command,changes", [
    ("buy", {"symbol": "WRONG"}), ("buy", {"currency": "USD"}), ("buy", {"price": 4}),
    ("sell", {"units_sold": True}), ("sell", {"units_sold": 2}), ("sell", {"remaining_units": None}),
    ("withdraw", {"amount_withdrawn": 99}),
])
def test_receipt_rejects_mismatched_ledger_fields(recorder, capfd, command, changes):
    if command == "withdraw":
        payload = {"status": "ok", "currency": "CNY", "amount_withdrawn": 10, "new_balance": 90}
    elif command == "buy":
        payload = {"status": "ok", "symbol": "X", "price": 5, "units_added": 1, "currency": "CNY"}
    else:
        payload = {"status": "ok", "symbol": "X", "price": 5, "units_sold": 1, "remaining_units": 0}
    recorder["routes"][f"POST {BASE}/api/skill/{command}"] = FakeResponse(200, payload | changes)
    with pytest.raises(SystemExit):
        rd.maybe_dispatch_remote(Namespace(
            cmd=command, currency="CNY", amount=10, symbol="X", units=1, price=5, kind="etf", unit_label="股",
        ))
    call, = recorder["calls"]
    _assert_unknown_receipt(_out_json(capfd), command, call["json"])


@pytest.mark.parametrize("command,payload", [
    ("withdraw", {"currency": "CNY", "amount_withdrawn": 10, "new_balance": 90}),
    ("buy", {"symbol": "510300.SS", "price": 5, "units_added": 2, "currency": "CNY"}),
    ("sell", {"symbol": "510300.SS", "price": 5, "units_sold": 2, "remaining_units": 0}),
])
def test_receipt_accepts_confirmed_ledger_result(recorder, capfd, command, payload):
    expected = {"status": "ok", **payload}
    recorder["routes"][f"POST {BASE}/api/skill/{command}"] = FakeResponse(200, expected)
    rd.maybe_dispatch_remote(Namespace(
        cmd=command, currency="cny", amount=10, symbol="510300", units=2,
        price=5, kind="etf", unit_label="股",
    ))
    assert _out_json(capfd) == expected


@pytest.mark.parametrize("key", [None, "operator-7"])
@pytest.mark.parametrize("command,field,value", [
    ("buy", "funding_source", "external_funding"),
    ("buy", "cost_cny_estimate", 999),
    ("sell", "remaining_units", -1),
    ("sell", "proceeds_cny_estimate", 999),
])
def test_receipt_trade_contradiction_is_unknown(recorder, capfd, caplog, key, command, field, value):
    """单独替换一项。HTTP 200 也只能保留原键核对，不能回显交易或自动重发。"""
    payload = {"status": "ok", "symbol": "PRIVATE.AX", "price": 5 if command == "buy" else 6}
    if command == "buy":
        payload.update(units_added=2, currency="AUD", action="add", funding_source="cash_deduct",
                       cost_cny_estimate=10)
    else:
        payload.update(units_sold=1, remaining_units=1, proceeds_cny_estimate=6)
    payload[field] = value
    recorder["routes"][f"POST {BASE}/api/skill/{command}"] = FakeResponse(200, payload)
    with pytest.raises(SystemExit) as exc:
        rd.maybe_dispatch_remote(Namespace(
            cmd=command, symbol="PRIVATE.AX", units=2 if command == "buy" else 1,
            price=payload["price"], currency=None, kind="etf", unit_label="股", idempotency_key=key,
        ))
    assert exc.value.code == 1 and exc.value.__context__ is None
    call, = recorder["calls"]
    assert call["method"] == "POST" and call["allow_redirects"] is False
    captured = capfd.readouterr()
    out = json.loads(captured.out)
    assert out["http_status"] == 200
    _assert_unknown_receipt(out, command, call["json"])
    if key is None:
        assert uuid.UUID(out["idempotency_key"]).version == 4
    else:
        assert out["idempotency_key"] == key
    for marker in ("PRIVATE.AX", field, "external_funding", "AUD", BASE):
        assert marker not in captured.out + captured.err + caplog.text


@pytest.mark.parametrize("command,estimate", [("buy", "cost_cny_estimate"), ("sell", "proceeds_cny_estimate")])
@pytest.mark.parametrize("units,price,altered", [
    (1.0, 1.0, True), (1.0, 1.0, float("inf")), (1.0, 1.0, 10 ** 400),
    (0.000001, 0.000001, 0), (1_000_000, 1_000, 1_000_000_000.01),
])
def test_receipt_invalid_trade_estimate(recorder, capfd, command, estimate, units, price, altered):
    payload = {"status": "ok", "symbol": "X", "price": price, estimate: altered}
    if command == "buy":
        payload.update(units_added=units, currency="CNY", funding_source="cash_deduct")
    else:
        payload.update(units_sold=units, remaining_units=0)
    recorder["routes"][f"POST {BASE}/api/skill/{command}"] = FakeResponse(200, payload)
    with pytest.raises(SystemExit):
        rd.maybe_dispatch_remote(Namespace(
            cmd=command, symbol="X", units=units, price=price, currency="CNY", kind="etf", unit_label="股",
        ))
    call, = recorder["calls"]
    _assert_unknown_receipt(_out_json(capfd), command, call["json"])


def test_receipt_trade_estimate_is_unrounded_in_holding_currency(recorder, capfd, tmp_path):
    """使用实际路由和合成澳元账本，验证沿用币种、加仓、部分卖出和清仓。"""
    from openinvest.connectors.web_api.routers.skill import SkillBuyRequest, SkillSellRequest, skill_buy, skill_sell
    from openinvest.core.memory_store import MemoryStore
    from openinvest.core.portfolio_manager import PortfolioManager

    store = MemoryStore(tmp_path / "hub")
    store.write("user", "user", {"display_name": "test", "risk_tolerance": "Balanced"}, "# user")
    store.write("strategy", "strategy", {"target_assets": []}, "# strategy")
    store.write("portfolio", "state", {"schema_version": 2, "cash": {"AUD": 100}, "holdings": []}, "# ledger")
    for command, units, price, currency in [
        ("buy", 0.1, 0.2, "aud"), ("buy", 0.2, 1.1234, None),
        ("sell", 0.1, 2.3435, None), ("sell", 0.2, 3.0, None),
    ]:
        body = dict(symbol="NDQ.AX", units=units, price=price)
        pm = PortfolioManager(store)
        if command == "buy":
            result = skill_buy(SkillBuyRequest(**body, currency=currency, kind="etf"), pm, None)
            assert result["funding_source"] == "cash_deduct" and result["currency"] == "AUD"
            assert result["cost_cny_estimate"] == units * price
        else:
            result = skill_sell(SkillSellRequest(**body), pm, None)
            assert result["proceeds_cny_estimate"] == units * price
            assert result["remaining_units"] == (0.3 - 0.1 if units == 0.1 else 0)
        recorder["routes"][f"POST {BASE}/api/skill/{command}"] = FakeResponse(200, result)
        rd.maybe_dispatch_remote(Namespace(cmd=command, **body, currency=currency, kind="etf", unit_label="股"))
        assert _out_json(capfd) == result
    assert len(recorder["calls"]) == 4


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
