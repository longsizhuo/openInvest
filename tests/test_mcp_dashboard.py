"""Exercise the public MCP transport and real ledger readers without a live portfolio."""
import asyncio
import json
from datetime import datetime, timedelta

from mcp.shared.memory import create_connected_server_and_client_session

from openinvest.connectors import mcp_server as server
from openinvest.core import memory_store


def _account(tmp_path, monkeypatch):
    monkeypatch.setattr(memory_store, "MEMORY_ROOT", tmp_path)
    store = memory_store.MemoryStore()
    store.write("user", "user", {"display_name": "PRIVATE_PROFILE", "risk_tolerance": "Balanced"}, "")
    store.write("strategy", "strategy", {"target_assets": []}, "")
    store.write("portfolio", "state", {"schema_version": 2, "cash": {"CNY": 50}, "holdings": []}, "")
    return store


def test_dashboard_resource_and_real_ledger(tmp_path, monkeypatch):
    store = _account(tmp_path, monkeypatch)
    now = datetime.now()

    async def check():
        async with create_connected_server_and_client_session(server.mcp) as client:
            tools = {tool.name: tool for tool in (await client.list_tools()).tools}
            tool = tools["open_dashboard"]
            assert tool.annotations.readOnlyHint is True
            assert tool.meta["ui"]["resourceUri"] == server.DASHBOARD_APP_URI
            resources = {str(item.uri): item for item in (await client.list_resources()).resources}
            uri = resources[server.DASHBOARD_APP_URI].uri
            assert resources[str(uri)].mimeType == "text/html;profile=mcp-app"
            html = (await client.read_resource(uri)).contents[0].text
            assert "<!DOCTYPE html>" in html and "openInvest" in html and "PRIVATE_PROFILE" not in html
            empty = await client.call_tool("open_dashboard", {})
            assert not empty.isError
            assert empty.structuredContent["history"] == empty.structuredContent["decisions"] == []

            for age in (0, 6):
                day = (now - timedelta(days=age)).date().isoformat()
                folder = tmp_path / ".committee" / day
                folder.mkdir(parents=True)
                (folder / "TEST.md").write_text(
                    f"# Committee: TEST\n\n**Date**: {day}\n**Symbol**: TEST\n"
                    "**Verdict**: HOLD (confidence 0.65)\n**Suggested allocation CNY**: 0\nPRIVATE_MEMO\n"
                )
                store.append_history({
                    "ts_origin": f"{day}T10:00:00", "action": "deposit", "symbol": "CNY",
                    "units": 10, "currency": "CNY", "note": "PRIVATE_NOTE",
                })

            result = await client.call_tool("open_dashboard", {"days": 2})
            assert not result.isError
            body = result.structuredContent
            assert body["days"] == 2 and body["all_holdings"] == []
            assert set(body["cash"]) == {"CNY"}
            assert [row["symbol"] for row in body["decisions"]] == ["TEST"]
            assert [row["ts"] for row in body["history"]] == [f"{now.date()}T10:00:00"]
            assert json.loads(result.content[0].text)["decisions_count"] == 1
            assert "PRIVATE_" not in result.model_dump_json()
            longer = await client.call_tool("open_dashboard", {"days": 10})
            assert len(longer.structuredContent["history"]) == len(longer.structuredContent["decisions"]) == 2
            assert (await client.call_tool("open_dashboard", {"days": 0})).isError
            monkeypatch.setenv("INVEST_ADVISORY_MODE", "1")
            assert (await client.call_tool("open_dashboard", {})).isError

    asyncio.run(check())


def test_dashboard_caps_entries_at_thirty(tmp_path, monkeypatch):
    store = _account(tmp_path, monkeypatch)
    now = datetime.now()
    for n in range(36):
        store.append_history({
            "ts_origin": (now - timedelta(minutes=n)).isoformat(),
            "action": "deposit", "symbol": "CNY", "units": n + 1, "currency": "CNY",
        })
    result = server.open_dashboard()
    assert [entry["units"] for entry in result.structuredContent["history"]] == list(range(1, 31))
