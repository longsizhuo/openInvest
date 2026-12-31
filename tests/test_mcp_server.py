"""MCP adapter 契约测试 —— 工具集是封闭集合，schema 可生成（不 spawn 子进程）。"""
from __future__ import annotations

import asyncio
import inspect

import pytest

EXPECTED_TOOLS = {
    # 健康自检：纯 MCP agent（无 Bash 权限）的第一步，与 CLI `doctor` 同源（#444）
    "doctor", "quality_status",
    "status", "open_dashboard", "strategy", "history", "live_prices", "what_if", "discipline",
    "performance", "correlate", "portfolio_brief", "delete_holding", "import_holdings",
    "decisions", "explain_decision", "record_feedback", "record_execution", "ingest_event",
    "buy", "sell", "deposit", "withdraw", "run_committee",
    # Agent 自己编排委员会（Coordinator）：出题 / 收卷，后端不调模型（2026-10-18 插件不持 key）
    "prepare_committee", "submit_committee",
    # agent 模式待办队列：后端不调模型时新闻 / 触发的重跑排队给 Agent
    "pending_news", "pending_committees", "source_snapshot", "committee_review", "collect_news", "event_history",
    # 日报：agent 模式只读当天交卷，没交卷的列 missing_verdicts
    "daily_report",
    # 再平衡清单：只出清单不下单（读持仓，顾问模式拒绝）
    "rebalance_plan", "user_action_plan", "user_alpha_scoreboard", "confirm_position_limits",
    # 补录用系统前就持有的仓位（不扣现金）：独立工具，老 server 上 Unknown tool 而不是静默扣现金
    "record_existing_position", "record_balance_observation",
    # 账本活动（ADR-027 PR2）：interest 并入 record_dividend 的 kind、tax 并入 record_fee 的 kind
    "record_dividend", "record_fee", "record_split", "record_return_of_capital",
    # 场外基金两段式（ADR-027 PR3）：下单扣现金记在途 → 按净值确认 / 撤销
    "place_fund_order", "confirm_fund_order", "cancel_fund_order",
    # strategy 写操作（issue #179：读写对等）
    "set_allocations", "track_asset", "untrack_asset",
    # 新闻源管理（用户级额外源，顾问模式放行——只动本实例 rss_feeds.yml）
    "news_sources", "add_news_source", "remove_news_source",
    # 知识库 Wiki & TrendRadar 热点雷达
    "kb_search", "kb_ingest_note", "radar_brief", "discover_supply_chain", "get_discovery_radar",
}


def test_tool_set_is_closed():
    """工具名集合精确快照——加/删工具必须有意识地改这里（防 adapter 无序膨胀）。"""
    from openinvest.connectors.mcp_server import mcp
    tools = asyncio.run(mcp.list_tools())
    assert {t.name for t in tools} == EXPECTED_TOOLS
    # 每个工具都有非空描述（MCP client 靠它选工具）+ 合法 inputSchema
    for t in tools:
        assert t.description and t.inputSchema.get("type") == "object", t.name


def test_invest_skill_lists_every_tool():
    """invest skill 给 agent 的 MCP 工具清单必须与快照一致——曾漏 4 个还写着 "18 tools total"。"""
    import re
    from pathlib import Path
    skill_dir = Path(__file__).resolve().parents[1] / "plugin/skills/invest"
    skill = (skill_dir / "SKILL.md").read_text()
    # This snapshot describes the local server's tools. Hosted deployments
    # have a narrower tool set and use the connected server's schema.
    workflow_link = re.search(r"\[the local workflow\]\(([^)]+)\)", skill)
    assert workflow_link, "Local tool documentation must be reachable from the entry skill"
    workflow = (skill_dir / workflow_link[1]).read_text()
    section = workflow.split("**MCP users**", 1)[1].split("**CLI/REST agents**", 1)[0]
    listed = set(re.findall(r"[a-z_]+", section))
    assert EXPECTED_TOOLS - listed == set()


def test_every_tool_dispatches_off_the_event_loop():
    """同步工具必须经 _tool 注册（线程池执行）；直接 @mcp.tool 的同步函数在事件循环里跑，
    慢 IO 会卡住其他 HTTP 客户端、/health 和 SSE 心跳。"""
    from openinvest.connectors.mcp_server import mcp
    assert [t.name for t in mcp._tool_manager.list_tools() if not t.is_async] == []


def test_real_mcp_argument_validation_preserves_review_json_as_text(monkeypatch):
    import json
    from openinvest.connectors.mcp_server import mcp
    calls=[]
    def save(*args,**kwargs):
        calls.append(kwargs)
        return {'status':'verification_required'}
    monkeypatch.setattr('openinvest.core.committee_runner.save_committee_transcript',save)
    raw=json.dumps({'request_sha256':'a'*64,'checks':{},'issues':[]})
    asyncio.run(mcp.call_tool('submit_committee',{'symbol':'SYNTHETIC','transcript':'Synthetic complete protocol',
        'context_id':'b'*32,'reasoning_review_json':raw}))
    assert calls[0]['reasoning_review_json']==raw and isinstance(calls[0]['reasoning_review_json'],str)
    asyncio.run(mcp.call_tool('submit_committee',{'symbol':'SYNTHETIC','transcript':'Synthetic complete protocol','context_id':'b'*32}))
    assert calls[1]['reasoning_review_json'] is None


def test_review_json_survives_the_http_mcp_transport(monkeypatch):
    import json
    from starlette.testclient import TestClient
    from openinvest.connectors.mcp_server import mcp
    monkeypatch.setattr(mcp.settings,'stateless_http',True)
    monkeypatch.setattr(mcp.settings.transport_security,'enable_dns_rebinding_protection',False)
    monkeypatch.setattr(mcp,'_session_manager',None)
    calls=[]
    def save(*args,**kwargs):calls.append(kwargs);return {'status':'verification_required'}
    monkeypatch.setattr('openinvest.core.committee_runner.save_committee_transcript',save)
    raw=json.dumps({'request_sha256':'a'*64,'checks':{},'issues':[]})
    with TestClient(mcp.streamable_http_app()) as client:
        result=client.post('/mcp',headers={'Accept':'application/json, text/event-stream','MCP-Protocol-Version':'2025-03-26'},
            json={'jsonrpc':'2.0','id':1,'method':'tools/call','params':{'name':'submit_committee','arguments':{
                'symbol':'SYNTHETIC','transcript':'Synthetic protocol','context_id':'b'*32,'reasoning_review_json':raw}}})
        message=json.loads(next(line[5:].strip() for line in result.text.splitlines() if line.startswith('data:')))
        assert result.status_code==200 and not message['result'].get('isError')
    assert calls[0]['reasoning_review_json']==raw


READONLY_TOOLS = {
    "source_snapshot",
    "event_history",
    "committee_review",
    "doctor", "quality_status", "status", "open_dashboard", "strategy", "history", "live_prices", "what_if", "discipline",
    "performance", "correlate", "portfolio_brief",
    "decisions", "explain_decision", "news_sources", "rebalance_plan", "user_action_plan", "user_alpha_scoreboard",
    "kb_search", "radar_brief", "get_discovery_radar",
}
# destructive 桶：动钱 4 件 + 账本活动 4 件（动现金 / 改持仓数量与成本）+ 场外基金两段式 3 件 + untrack_asset / remove_news_source（删配置条目，client 该弹确认）
MONEY_TOOLS = {"buy", "sell", "deposit", "withdraw", "record_existing_position", "record_balance_observation",
               "record_dividend", "record_fee", "record_split", "record_return_of_capital",
               "place_fund_order", "confirm_fund_order", "cancel_fund_order",
               "untrack_asset", "remove_news_source", "delete_holding", "import_holdings"}


# 写、非资金、但重复调用会累加记录（反事实干预 / dream 事件 / 发现审计快照）
NON_IDEMPOTENT_WRITES = {"prepare_committee", "daily_report", "collect_news", "discover_supply_chain"}


def test_tool_annotations():
    """危险等级标注精确契约：读工具 readOnlyHint、动钱工具 destructiveHint，
    一个都不能漏——client 的确认弹窗策略全靠这个（issue #133 merge 后差距 #1）。"""
    from openinvest.connectors.mcp_server import mcp
    tools = {t.name: t for t in asyncio.run(mcp.list_tools())}
    for name, t in tools.items():
        ann = t.annotations
        assert ann is not None, f"{name} 缺 annotations"
        if name in READONLY_TOOLS:
            assert ann.readOnlyHint is True, name
        elif name in MONEY_TOOLS:
            assert ann.readOnlyHint is False and ann.destructiveHint is True, name
        elif name in NON_IDEMPOTENT_WRITES:
            assert ann.readOnlyHint is False and ann.destructiveHint is False \
                and ann.idempotentHint is False, name
        else:  # record_execution / run_committee / ingest_event：写但幂等
            assert ann.readOnlyHint is False and ann.destructiveHint is False \
                and ann.idempotentHint is True, name


def test_error_paths_return_dict_not_raise():
    """错误输入返回 {"error"/"status": ...} 而不是抛异常（MCP 协议层不该收到 traceback）。"""
    from openinvest.connectors.mcp_server import (
        explain_decision, record_execution, sell, withdraw,
    )
    assert "error" in explain_decision("no-slash")
    with pytest.raises(ValueError):
        record_execution("no-slash", True)
    assert sell("GC=F", units=-1, price=1)["status"] == "error"
    assert withdraw("CNY", amount=0)["status"] == "error"


# ============================================================================
# 顾问模式（INVEST_ADVISORY_MODE）—— 白名单必须是封闭集合
# ============================================================================
# 黑名单式"逐个工具手动加 _check_advisory()"最大的风险是：以后新增工具忘了加，
# 默认对群聊陌生人开放——漏一个就是一个新的持仓泄露洞。这里反过来从源码结构
# 校验：不在 ADVISORY_ALLOWED_TOOLS 白名单里的工具，函数体必须真的调用
# _check_advisory()；白名单里的工具则不应该调（否则顾问模式下核心分析能力被
# 意外堵死）。新增/修改工具时漏加闸，这条测试直接红。

def test_advisory_mode_gate_is_closed_set():
    """白名单机器强制：非白名单工具必须源码里调 _check_advisory()。"""
    from openinvest.connectors import mcp_server as m

    tool_names = EXPECTED_TOOLS
    assert m.ADVISORY_ALLOWED_TOOLS <= tool_names, (
        "ADVISORY_ALLOWED_TOOLS 里有拼错的工具名，不在真实工具集合里"
    )
    for name in tool_names:
        func = getattr(m, name)
        src = inspect.getsource(func)
        calls_guard = "_check_advisory()" in src
        if name in m.ADVISORY_ALLOWED_TOOLS:
            assert not calls_guard, (
                f"{name} 在顾问模式白名单里，不应该调 _check_advisory()"
                "（会把顾问模式仅剩的分析能力也堵死）"
            )
        else:
            assert calls_guard, (
                f"{name} 不在顾问模式白名单里，必须调 _check_advisory() 拒绝顾问模式访问，"
                "否则群聊陌生人能直接拿到真实持仓/账本数据"
            )


def test_advisory_mode_blocks_non_whitelisted_tools(monkeypatch):
    """INVEST_ADVISORY_MODE=1 时，白名单外的工具必须在业务逻辑之前就抛
    RuntimeError——不是返回 {"status": "error"}，是直接拒绝执行，避免任何一条
    分支意外把真实数据算出来又忘了拦。"""
    monkeypatch.setenv("INVEST_ADVISORY_MODE", "1")
    from openinvest.connectors import mcp_server as m

    calls = {
        "doctor": {}, "status": {}, "open_dashboard": {}, "history": {}, "strategy": {}, "discipline": {}, "decisions": {},
        "performance": {}, "correlate": {}, "portfolio_brief": {},
        "delete_holding": {"symbol": "AAPL", "confirm": False}, "import_holdings": {},
        "what_if": {"symbol": "GC=F"},
        "rebalance_plan": {}, "user_action_plan": {}, "user_alpha_scoreboard": {},
        "confirm_position_limits": {"symbol": "AAA", "kind": "equity", "currency": "USD", "held_units": 0,
                                    "sellable_units": 0, "lot_size": 1, "observed_at": "2026-05-08T22:00:00Z"},
        "buy": {"symbol": "GC=F", "units": 1, "price": 1},
        "record_existing_position": {"symbol": "GC=F", "units": 1, "price": 1},
        "record_balance_observation": {'reference_symbol':'SYNTHETIC','as_of':'2026-11-08T00:00:00+00:00',
            'source_text':'Synthetic original statement','source_locator':'synthetic:test','idempotency_key':'synthetic-test'},
        "sell": {"symbol": "GC=F", "units": 1, "price": 1},
        "deposit": {"currency": "CNY", "amount": 1},
        "withdraw": {"currency": "CNY", "amount": 1},
        "record_dividend": {"symbol": "GC=F", "amount": 1, "currency": "CNY"},
        "record_fee": {"amount": 1, "currency": "CNY"},
        "record_split": {"symbol": "GC=F", "ratio": 2},
        "record_return_of_capital": {"symbol": "GC=F", "amount": 1, "currency": "CNY"},
        "place_fund_order": {"symbol": "FUND:110020", "amount": 1},
        "confirm_fund_order": {"order_id": "x"},
        "cancel_fund_order": {"order_id": "x"},
        "set_allocations": {"target_allocation_stock": 0.7, "target_allocation_cash": 0.3},
        "track_asset": {"symbol": "GC=F"},
        "untrack_asset": {"symbol": "GC=F"},
        "prepare_committee": {"symbol": "GC=F"},
        "submit_committee": {"symbol": "GC=F", "transcript": "=== CIO ===\nVERDICT: HOLD"},
        "pending_news": {}, "pending_committees": {}, "source_snapshot": {"snapshot_id":"synthetic"}, "committee_review": {"context_id":"a"*32}, "daily_report": {}, "quality_status": {}, "collect_news":{}, "event_history":{},
        "record_feedback": {"decision_id": "2026-01-01/GC=F", "feedback_status": "declined"},
        "record_execution": {"decision_id": "2026-01-01/GC=F", "executed": True},
        "ingest_event": {"title": "t", "url": "https://x.co/a"},
        "kb_search": {"query": "test"},
        "kb_ingest_note": {"title": "t", "content": "c"},
        "radar_brief": {},
        "discover_supply_chain": {"theme": "800G optical transceiver"},
        "get_discovery_radar": {},
    }
    assert set(calls) == EXPECTED_TOOLS - m.ADVISORY_ALLOWED_TOOLS
    for name, kwargs in calls.items():
        with pytest.raises(RuntimeError, match="advisory mode"):
            getattr(m, name)(**kwargs)


@pytest.mark.parametrize("raw,expected", [
    ("", False), ("0", False), ("false", False), ("False", False), ("no", False),
    ("1", True), ("true", True), ("True", True), ("TRUE", True),
])
def test_advisory_mode_truthiness(monkeypatch, raw, expected):
    """INVEST_ADVISORY_MODE=0/false 不能被当成"已开启"——之前 `.strip()` 判非空即真，
    运维手滑写 =0 会意外把顾问模式打开，暴露真实持仓。"""
    monkeypatch.setenv("INVEST_ADVISORY_MODE", raw)
    from openinvest.utils.advisory import is_advisory_mode
    assert is_advisory_mode() is expected


def test_cli_mcp_subcommand_strips_argv(monkeypatch):
    """`openinvest mcp` 分流必须摘掉 "mcp" token——mcp_server.main() 自己 argparse
    （--http），留着会 `unrecognized arguments: mcp`（0.32.0 打挂过 uvx 部署）。"""
    import sys

    from openinvest import cli
    from openinvest.connectors import mcp_server

    seen: dict = {}
    monkeypatch.setattr(mcp_server, "main", lambda: seen.setdefault("argv", list(sys.argv)))
    monkeypatch.setattr(sys, "argv", ["openinvest", "mcp"])
    cli.main()
    assert seen["argv"] == ["openinvest"]


# MCP 工具名 → (CLI 子命令, 必须存在的 flag)：只收"改名映射"，同名的不用登记
CLI_ALIASES = {
    "open_dashboard": ("status", None),  # Same read views as status, decisions and history.
    "portfolio_brief": ("brief", None),
    "import_holdings": ("import", "--commit"),
    "record_existing_position": ("buy", "--existing-position"),
    "add_news_source": ("news_sources", "--add"),
    "remove_news_source": ("news_sources", "--remove"),
    "submit_committee": ("save_committee", "--model"),   # MCP 的 model 参数 ↔ CLI --model（复盘按 provider:model 分桶）
    "kb_search": ("kb", None),
    "kb_ingest_note": ("kb", None),
    "radar_brief": ("radar", None),
    "discover_supply_chain": ("discover-supply-chain", "--as-of"),
    "get_discovery_radar": ("discovery-radar", "--as-of"),
}


def test_every_mcp_tool_has_cli_equivalent():
    """CLI 必须拥有全部功能（CLAUDE.md 产品哲学 #1）：新加 MCP 工具漏了 CLI 子命令 → 红。
    曾漏过 explain_decision（只有 MCP 能回放决议，CLI/REST agent 拿不到）。

    注意：读 argparse 的 _actions / _option_string_actions（私有属性，多年稳定）；
    Python 升级若改了它们，这个测试会先红，届时换成 parse_args 探测。
    """
    import argparse

    from openinvest import cli
    from openinvest.connectors.mcp_server import mcp

    sub = next(a for a in cli.build_parser()._actions
               if isinstance(a, argparse._SubParsersAction))
    missing = []
    for t in asyncio.run(mcp.list_tools()):
        cmd, flag = CLI_ALIASES.get(t.name, (t.name, None))
        p = sub.choices.get(cmd)
        if p is None or (flag and flag not in p._option_string_actions):
            missing.append(t.name)
    assert missing == [], f"这些 MCP 工具没有 CLI 等价物: {missing}"


# ============================================================================
# issue #133 merge 后差距 #2 / #3
# ============================================================================

def test_run_committee_reports_progress_over_real_mcp_session(monkeypatch):
    """差距 #2：委员会 phase 回调必须变成 client 收得到的 MCP progress 通知
    （走真实 client↔server 内存会话，不是直接调函数）。删掉 progress_callback
    透传或 report_progress 那行，client 收到 0 条，这条就红。"""
    from mcp.shared.memory import create_connected_server_and_client_session

    from openinvest.connectors.mcp_server import mcp

    reference = {"universe_id": "public-us", "version": "v1", "sha256": "a" * 64}

    receipt = {"context_id": "original-context", "research_view": {"bundle_ref": reference, "parameters": {}}}

    def fake_session(*, symbols, max_debate_rounds, progress_callback, research_bundle_ref):
        assert research_bundle_ref == reference
        for phase in ("round_1_start", "round_1_done", "cio_start", "cio_done"):
            progress_callback({"phase": phase})
        verdict = {"verdict": "HOLD", "confidence": 0.5, "decision_id": "a" * 32, "context_id": "b" * 32}
        return {"asset_committees": {symbols[0]: {"input_health": receipt, "verdict": verdict}}}

    monkeypatch.setattr("openinvest.core.committee_runner.run_committee_session", fake_session)
    monkeypatch.setattr("openinvest.jobs.verdict_review.load_confidence_lookup", lambda: {})

    got = []

    async def on_progress(progress, total, message):
        got.append((progress, message))

    async def go():
        async with create_connected_server_and_client_session(mcp) as client:
            return await client.call_tool(
                "run_committee", {"symbol": "AAPL", "force": True, "research_bundle_ref": reference},
                progress_callback=on_progress)

    res = asyncio.run(go())
    assert not res.isError
    assert {key: res.structuredContent["result"][key] for key in receipt} == receipt
    assert got == [(1, "round_1_start"), (2, "round_1_done"), (3, "cio_start"), (4, "cio_done")]


def test_decisions_view_filters_and_caps(monkeypatch):
    """差距 #3：symbol（不分大小写）/ verdict 过滤 + limit 只截列表，
    count / summary 仍按全部匹配算。"""
    from openinvest.core import decision_ledger as dl

    def d(i, sym, verdict, executed):
        return {"decision_id": f"2026-10-{i:02d}/{sym}", "symbol": sym, "verdict": verdict,
                "executed": executed, "intervention": None, "execution": None,
                "feedback_status": "no_response", "execution_evidence": "unknown"}

    rows = [d(9, "GC=F", "ACCUMULATE", True), d(8, "AAPL", "HOLD", None),
            d(7, "GC=F", "ACCUMULATE", False), d(6, "GC=F", "HOLD", None)]
    monkeypatch.setattr(dl, "list_decisions", lambda days=90: list(rows))

    out = dl.decisions_view(symbol="gc=f", verdict="accumulate", limit=1)
    assert out["count"] == 2 and out["returned"] == 1
    assert out["decisions"][0]["decision_id"] == "2026-10-09/GC=F"  # 最新在前
    assert out["summary"]["executed"] == 1 and out["summary"]["not_executed"] == 1

    assert dl.decisions_view(limit=0)["returned"] == 4  # 0 = 全部


def test_local_cli_records_feedback_and_legacy_execution_independently(capfd):
    import json
    from datetime import date

    from openinvest.cli import build_parser
    from openinvest.core.memory_store import MemoryStore

    day = date.today().isoformat()
    directory = MemoryStore().root / ".committee" / day
    directory.mkdir(parents=True)
    (directory / "AAPL.md").write_text("**Symbol**: AAPL\n**Verdict**: BUY (confidence 0.70)\n")
    legacy = f"{day}/AAPL"
    parser = build_parser()

    def run(*argv):
        args = parser.parse_args(argv)
        args.func(args)
        return json.loads(capfd.readouterr().out)

    receipt = run("record_feedback", legacy, "deferred", "--reason", "timing",
                  "--display-confirmed", "--idempotency-key", "later")
    assert receipt["feedback_status"] == "deferred" and receipt["display_confirmed"] is True
    run("record_execution", legacy, "--rejected", "--reason", "still waiting")
    row, = run("decisions")["decisions"]
    assert row["feedback_status"] == "deferred" and row["executed"] is False
    assert row["execution_evidence"] == "self_reported"
