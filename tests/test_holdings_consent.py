"""Consent for sending holdings to a model is independent of ledger writes."""
import io
import json

import pytest

from openinvest.cli import build_parser
from openinvest.services import holdings_import as service
from openinvest.skill_cmds import lifecycle_cmds
from openinvest.utils import llm


@pytest.fixture
def provider(monkeypatch):
    calls = []
    monkeypatch.setattr(llm, "get_llm_config_safe", lambda: (
        "fixture", "https://example.invalid:8443/private/v1?key=private", "demo", "demo"
    ))

    def parse(text, **kwargs):
        calls.append(text)
        return {"holdings": [], "cash": {}}

    monkeypatch.setattr(service, "_parse_holdings_with_llm", parse)
    return calls


def test_origin_omits_private_fields():
    assert service.holdings_origin("https://EXAMPLE.invalid:443/v1?token=test") == "https://example.invalid"
    assert service.holdings_origin("http://[::1]:123/v1") == "http://[::1]:123"
    for url in ("https://user:pass@example.invalid/v1", "not-a-url", "file:///test"):
        with pytest.raises(ValueError, match="LLM_BASE_URL"):
            service.holdings_origin(url)


@pytest.mark.parametrize("commit", [False, True])
def test_web_requires_approval_even_for_preview(provider, commit, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from openinvest.connectors.web_api.routers import holdings_write

    app = FastAPI()
    app.include_router(holdings_write.router)
    app.dependency_overrides[holdings_write.get_pm] = lambda: object()
    client = TestClient(app)
    writes = []
    monkeypatch.setattr(service, "commit_parsed", lambda pm, parsed: writes.append(parsed) or {})
    url = "/api/holdings/import"
    origin = "https://example.invalid:8443"
    assert client.get(url + "/recipient").json() == {"origin": origin}
    payload = {"content": "synthetic private position", "commit": commit}
    for allowed in (None, "https://example.invalid", "https://other.invalid"):
        response = client.post(url, json={**payload, "allow_llm_origin": allowed})
        assert response.status_code == 403
        assert "private" not in response.text
    assert not provider and not writes
    assert client.post(url, json={**payload, "allow_llm_origin": origin}).status_code == 200
    assert provider == [payload["content"]]
    assert len(writes) == int(commit)


def test_cli_commit_does_not_imply_permission(provider, capfd):
    parser = build_parser()
    args = parser.parse_args(["import", "--text", "private row", "--commit"])
    with pytest.raises(SystemExit):
        args.func(args)
    denial = capfd.readouterr().out
    assert "private" not in denial and "--allow-llm-origin" in denial
    assert not provider
    args = parser.parse_args(["import", "--text", "sample", "--allow-llm-origin", "https://example.invalid:8443"])
    args.func(args)
    assert provider == ["sample"]


def test_init_denies_before_writes_even_with_existing_key(tmp_path, monkeypatch, capfd):
    monkeypatch.setattr(lifecycle_cmds, "ROOT", tmp_path)
    monkeypatch.setattr(lifecycle_cmds, "_parse_holdings_with_llm", lambda *a, **kw: pytest.fail("unexpected parse"))
    original = "LLM_API_KEY=synthetic\nLLM_BASE_URL=https://example.invalid/v1\n"
    (tmp_path / ".env").write_text(original)
    payload = {"profile": {"holdings_description": "private"}, "allow_llm_origin": "https://example.invalid"}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    args = build_parser().parse_args(["init", "--from-stdin", "--force"])
    with pytest.raises(SystemExit) as exc:
        args.func(args)
    assert exc.value.code == 1
    assert "--allow-llm-origin" in capfd.readouterr().out
    assert (tmp_path / ".env").read_text() == original
    assert not (tmp_path / "user_profile.json").exists()



def _amount_only(monkeypatch):
    monkeypatch.setattr(llm, "get_llm_config_safe",
                        lambda: ("fixture", "https://example.invalid/v1", "test", "test"))
    monkeypatch.setattr(service, "_parse_holdings_with_llm", lambda text, **unused: {
        "cash": {}, "holdings": [{"symbol": "510300", "kind": "etf", "market_value": 10000}],
    })


@pytest.mark.parametrize("commit", [False, True])
def test_web_amount_only_does_not_claim_commit(monkeypatch, commit):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from openinvest.connectors.web_api.routers import holdings_write

    _amount_only(monkeypatch)
    app = FastAPI()
    app.include_router(holdings_write.router)
    # No ledger method may be called for an unbookable holdings-only batch.
    app.dependency_overrides[holdings_write.get_pm] = lambda: object()
    result = TestClient(app).post("/api/holdings/import", json={
        "content": "synthetic", "commit": commit, "allow_llm_origin": "https://example.invalid",
    })
    assert result.status_code == 200
    reply = result.json()
    assert not reply["committed"]
    assert "510300.SS" in reply["parsed"]["rejected_holdings"]
    if commit:
        assert reply["summary"]["added_rows"] == []
        assert reply["summary"]["rejected_holdings"] == reply["parsed"]["rejected_holdings"]


@pytest.mark.parametrize("commit", [False, True])
def test_cli_amount_only_does_not_claim_commit(monkeypatch, capfd, commit):
    from openinvest.skill_cmds import portfolio_cmds

    _amount_only(monkeypatch)
    monkeypatch.setattr(portfolio_cmds, "_resolve_pm", lambda: object())
    argv = ["import", "--text", "sample", "--allow-llm-origin", "https://example.invalid"]
    if commit:
        argv.append("--commit")
    args = build_parser().parse_args(argv)
    args.func(args)
    result = json.loads(capfd.readouterr().out)
    assert not result["committed"]
    assert "510300.SS" in result["parsed"]["rejected_holdings"]
    if commit:
        assert result["status"] == "validation_failed"
        assert result["summary"]["added_rows"] == []



def test_currency_conflict_has_structured_responses_and_no_write(monkeypatch, capfd):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from openinvest.connectors.web_api.routers import holdings_write
    from openinvest.core.memory_store import MemoryStore
    from openinvest.core.portfolio_manager import PortfolioManager
    from openinvest.skill_cmds import portfolio_cmds

    store = MemoryStore()
    store.write("user", "user", {"display_name": "T"}, "")
    store.write("strategy", "strategy", {"target_assets": []}, "")
    store.write("portfolio", "state", {"schema_version": 2, "cash": {"aud": 5, "AUD": -10}, "holdings": []}, "")
    before = store.path_of("portfolio").read_bytes()
    _amount_only(monkeypatch)
    monkeypatch.setattr(service, "_parse_holdings_with_llm", lambda *a, **kw: {"cash": {"AUD": 7}})
    pm = PortfolioManager(store)
    app = FastAPI()
    app.include_router(holdings_write.router)
    app.dependency_overrides[holdings_write.get_pm] = lambda: pm
    result = TestClient(app).post("/api/holdings/import", json={
        "content": "synthetic", "commit": True, "allow_llm_origin": "https://example.invalid",
    })
    assert result.status_code == 422 and "AUD" in result.json()["detail"]
    monkeypatch.setattr(portfolio_cmds, "_resolve_pm", lambda: pm)
    args = build_parser().parse_args(["import", "--text", "test", "--allow-llm-origin", "https://example.invalid", "--commit"])
    args.func(args)
    report = json.loads(capfd.readouterr().out)
    assert report["status"] == "validation_failed" and not report["committed"]
    assert store.path_of("portfolio").read_bytes() == before
