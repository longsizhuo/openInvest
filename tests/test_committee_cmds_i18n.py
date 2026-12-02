from __future__ import annotations

import argparse
import json


def test_cmd_run_committee_english_next_step(monkeypatch, capfd, tmp_path):
    # 用 capfd 而非 capsys：_print_json 直写 sys.__stdout__（fd 级）绕过 capsys（见 test_prepare_committee.py）。
    from openinvest.core import committee_runner
    from openinvest.core.config import reset_config, set_config_override
    from openinvest.skill_cmds import committee_cmds as cc

    reset_config()
    set_config_override({"language": {"invest_lang": "en"}})
    # Direct 路径的 LLM key 闸：此前本测试没设 key 却能过，是因为某模块的裸 load_dotenv()
    # 把开发机生产 .env 的 DEEPSEEK_API_KEY 灌进了测试进程（CI 靠 workflow 的 env）。
    # 裸 load_dotenv 已全部删除（tests/test_no_bare_dotenv.py 守），这里显式给假 key。
    monkeypatch.setenv("LLM_API_KEY", "test-key-not-real")

    monkeypatch.setattr(cc, "ROOT", tmp_path)

    class FakePM:
        strategy = {
            "target_assets": [
                {
                    "symbol": "AAPL",
                    "target_pct": 0.7,
                    "max_single_invest_cny": 100.0,
                    "display_name": "Apple Inc.",
                }
            ]
        }

    class FakeReport:
        cio_memo = "VERDICT: BUY\nCONFIDENCE: 0.5\nDOMINANT_VIEW: macro\nSUGGESTED_ALLOC_CNY: 100"

    monkeypatch.setattr("openinvest.core.portfolio_manager.PortfolioManager", lambda: FakePM())
    monkeypatch.setattr(
        committee_runner, "run_committee_session",
        lambda **_: {
            "asset_committees": {
                "AAPL": {
                    "verdict": {"verdict": "BUY", "confidence": 0.5, "alloc_cny": 100, "dominant_view": "macro", "reasoning_review":{"status":"passed","origin":"synthetic_fixture"}},
                    "report": FakeReport(),
                }
            }
        },
    )

    args = argparse.Namespace(symbol="AAPL", force=True, max_rounds=1)
    cc.cmd_run_committee(args)
    out = json.loads(capfd.readouterr().out)

    assert out["status"] == "ok"
    next_step = out["next_step"]
    # 三步流程全覆盖，不只测第一句——之前只断言步骤 1，步骤 2/3、render hint、
    # memory 警告改错了也不会被这个测试抓到。
    assert "The `cio_memo` field is a Markdown string" in next_step
    assert "1) The user opens their broker or banking app" in next_step
    assert "2) Come back and record the trade with the CLI `buy`/`sell` subcommands" in next_step
    assert "3) Use `record_execution` to report whether a trade occurred" in next_step
    assert "Use `record_feedback` for the user's response" in next_step
    assert "Do not write to memory/ directly" in next_step
    assert "已生成 verdict" not in next_step
    assert "直接写 memory/" not in next_step

    reset_config()
