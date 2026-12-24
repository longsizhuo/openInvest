"""Exercise the same account through MCP, local CLI and the remote CLI's actual REST routes."""
import asyncio
import json
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from openinvest import cli, remote_dispatch
from openinvest.connectors.mcp_server import mcp
from openinvest.connectors.web_api import app
from openinvest.core import decision_ledger
from openinvest.db import market_store
from openinvest.services import user_alpha
from tests.test_user_action_plan import account


def test_present_register_and_score_through_all_entries(account, tmp_path, monkeypatch, capfd):
    class Clock(datetime):
        instant = datetime(2026, 5, 8, 22, tzinfo=timezone.utc)

        @classmethod
        def now(cls, tz=None):
            return cls.instant.astimezone(tz) if tz else cls.instant.replace(tzinfo=None)

    def local(*argv):
        args = cli.build_parser().parse_args(argv)
        args.func(args)
        return json.loads(capfd.readouterr().out)

    def call(tool, **kwargs):
        _, result = asyncio.run(mcp.call_tool(tool, kwargs))
        return result["result"]

    monkeypatch.setattr(decision_ledger, "datetime", Clock)
    monkeypatch.setattr(user_alpha, "datetime", Clock)
    monkeypatch.setattr(market_store, "DB_PATH", str(tmp_path / "market.db"))
    client = TestClient(app)
    plan = local("user_action_plan")
    assert client.get("/api/user_action_plan").json() == call("user_action_plan") == plan
    row = next(r for r in plan["rows"] if r["symbol"] == "AAA")
    decision_id, ref = row["committee"]["decision_id"], row["plan_ref"]
    assert (row["action"], row["units"], row["fee"]) == ("BUY", 30, 7.5)
    portfolio = (account[0].root / "portfolio.md").read_bytes()

    feedback = dict(decision_id=decision_id, plan_ref=ref, feedback_status="declined",
                    display_confirmed=True, idempotency_key="user-declined")
    response = client.post("/api/decisions/feedback", json=feedback)
    assert response.status_code == 200, response.text
    assert call("record_feedback", **feedback) == response.json()

    def scoreboard():
        result = local("user_alpha_scoreboard", "--window-days", "7")
        assert result == call("user_alpha_scoreboard", window_days=7)
        assert result == client.get("/api/user_alpha_scoreboard", params={"window_days": 7}).json()
        return next(r for r in result["rows"] if r["decision_id"] == decision_id)

    waiting = scoreboard()
    assert waiting["status"] == "unmatured" and waiting["user_net"] is None
    db = market_store.MarketStore()
    try:
        db.save_completed_closes([
            ("AAA", day, previous, "USD", "EQUITY", "America/New_York", price, 0,
             f"{day}T20:00:00+00:00", f"{day}T20:01:00+00:00", 10.)
            for day, previous, price in (
                ("2026-05-08", "2026-05-07", 10.), ("2026-05-11", "2026-05-08", 10.),
                ("2026-05-12", "2026-05-11", 10.), ("2026-05-13", "2026-05-12", 10.),
                ("2026-05-14", "2026-05-13", 10.), ("2026-05-15", "2026-05-14", 11.),
            )
        ])
    finally:
        db.conn.close()
    Clock.instant = datetime(2026, 5, 15, 22, tzinfo=timezone.utc)
    before_report = scoreboard()
    assert before_report["user_net"] is None
    assert before_report["system_net"] == pytest.approx(30.3)
    assert before_report["hold_net"] == pytest.approx(9.45)

    # Hub dispatch goes through the FastAPI request parser and the real ledger.
    def hub_request(method, url, **kwargs):
        kwargs.pop("timeout")
        return client.request(method, url, **kwargs)

    monkeypatch.setenv("INVEST_API_BASE", "http://testserver")
    monkeypatch.setattr(remote_dispatch.requests, "request", hub_request)
    args = cli.build_parser().parse_args(["record_execution", decision_id, "--rejected", "--plan-ref", ref])
    assert remote_dispatch.maybe_dispatch_remote(args)
    assert json.loads(capfd.readouterr().out)["executed"] is False
    scored = scoreboard()
    assert scored["status"] == "scored" and scored["execution_evidence"] == "self_reported"
    assert scored["user_net"] == scored["hold_net"]
    assert scored["user_minus_system"] == pytest.approx(-20.85)
    assert (account[0].root / "portfolio.md").read_bytes() == portfolio
    args = cli.build_parser().parse_args(["user_alpha_scoreboard", "--window-days", "7"])
    assert remote_dispatch.maybe_dispatch_remote(args)
    assert scored in json.loads(capfd.readouterr().out)["rows"]

    fill = {"side": "buy", "units": 5, "price": 10, "fee": 0.75, "currency": "USD",
            "executed_at": "2026-05-11T18:00:00Z"}
    report = dict(decision_id=decision_id, executed=True, reported_fills=[fill], plan_ref=ref,
                  fill_status="partial", idempotency_key="confirmed-partial")
    receipt = call("record_execution", **report)
    assert receipt["execution_evidence"] == "self_reported"
    retry = client.post("/api/decisions/execution", json=report)
    assert retry.status_code == 200 and retry.json()["execution_evidence"] == "self_reported"
    partial = scoreboard()
    assert partial["user_net"] == pytest.approx(13.425)
    assert partial["user_minus_system"] == pytest.approx(-16.875)
    assert (account[0].root / "portfolio.md").read_bytes() == portfolio


def test_position_and_policy_inputs_via_public_routes(account, tmp_path, capfd):
    store, _, _ = account
    client = TestClient(app)
    pm_data = store.read("portfolio").metadata
    original_cash = pm_data["cash"]
    limits = {"symbol": "AAA", "kind": "equity", "held_units": 10, "sellable_units": 3,
              "lot_size": 5, "currency": "USD", "observed_at": "2026-05-08T21:30:00Z"}
    response = client.put("/api/position_limits", json=limits)
    assert response.status_code == 200, response.text
    assert response.json()["sellable_units"] == 3
    assert client.put("/api/position_limits", json={**limits, "held_units": 4}).status_code == 422
    assert client.put("/api/position_limits", json={**limits, "sellable_units": 6}).status_code == 422
    path = store.root / "portfolio.md"
    previous = path.stat()
    assert client.put("/api/position_limits", json=limits).json() == response.json()
    assert (path.stat().st_ino, path.stat().st_mtime_ns) == (previous.st_ino, previous.st_mtime_ns)
    saved = store.read("portfolio").metadata
    assert saved["cash"] == original_cash and saved["holdings"][0]["units"] == 10
    assert saved["holdings"][0]["sellable_units"] == 3
    store.update_fields("strategy", target_assets=[*store.read("strategy").get("target_assets"),
                                                  {"symbol": "CCC", "max_single_invest_cny": 0}])
    empty = {**limits, "symbol": "CCC", "held_units": 0, "sellable_units": 0}
    assert client.put("/api/position_limits", json=empty).status_code == 200
    assert store.read("portfolio").get("holdings")[-1]["units"] == 0
    policy = store.read("strategy").get("action_plan_policy")
    policy["cash_floor"] = 210.
    path = tmp_path / "policy.json"
    path.write_text(json.dumps(policy))
    args = cli.build_parser().parse_args(["set_allocations", "--action-plan-policy", str(path)])
    args.func(args)
    assert json.loads(capfd.readouterr().out)["status"] == "ok"
    invalid_policy = {**policy, "risk_budgets": {"AAA": 0.25}}
    assert client.put("/api/strategy/allocations", json={"action_plan_policy": invalid_policy}).status_code == 422
    assert store.read("strategy").get("action_plan_policy") == {**policy, "risk_budgets": None}
