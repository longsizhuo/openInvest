"""Exit and access contracts for discovery through the CLI entry point."""
from __future__ import annotations

import json
import sys

import pytest

from openinvest import cli
from openinvest.services import supply_chain_discovery


def test_discovery_cli_provider_failure_preserves_structured_status(monkeypatch, capfd):
    failure = {"status": "error", "degraded": True,
               "errors": [{"source": "sec_efts", "code": "http_error", "http_status": 403}]}
    monkeypatch.setattr(supply_chain_discovery, "discover_supply_chain", lambda *args, **kwargs: failure)
    monkeypatch.setattr(sys, "stdout", sys.stdout)
    monkeypatch.setattr(sys, "argv", ["openinvest", "discover-supply-chain", "900MHz spectrum"])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 1
    assert json.loads(capfd.readouterr().out) == failure


@pytest.mark.parametrize(("env", "message"), [
    ("INVEST_ADVISORY_MODE", "advisory mode"),
    ("INVEST_API_BASE", "远端模式"),
])
def test_discovery_cli_blocks_restricted_modes_before_accessing_local_data(env, message, monkeypatch, capfd):
    def unexpected(*args, **kwargs):
        pytest.fail("restricted CLI mode entered discovery")

    monkeypatch.setenv(env, "1" if env == "INVEST_ADVISORY_MODE" else "https://example.com")
    monkeypatch.setattr(supply_chain_discovery, "discover_supply_chain", unexpected)
    monkeypatch.setattr(sys, "stdout", sys.stdout)
    monkeypatch.setattr(sys, "argv", ["openinvest", "discover-supply-chain", "900MHz spectrum",
                                     "--no-exclude-watchlist"])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 1
    assert message in json.loads(capfd.readouterr().out)["error"]
