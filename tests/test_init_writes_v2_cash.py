"""回归（#191）：init --from-stdin 录入的现金必须对 PortfolioManager 可见；错 shape 必须报错。

之前 migrate_profile 写 v1 扁平 cash_cny，PortfolioManager 只读 v2 cash dict → 新装用户 status 现金=0；
扁平 payload（没包 profile）被静默吃掉还回 status ok。
子进程 + INVEST_HOME 走真实链路（不 patch 模块常量，不受测试顺序污染）。
"""
import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from openinvest.core.memory_store import MemoryStore
from openinvest.core.portfolio_manager import PortfolioManager


def _run_init(home, payload, *flags):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("INVEST_", "LLM_", "DEEPSEEK_"))}
    env["INVEST_HOME"] = str(home)
    env["NO_PROXY"] = "127.0.0.1"
    return subprocess.run(
        [sys.executable, "-c", "from openinvest.cli import main; main()", "init", "--from-stdin", *flags],
        input=json.dumps(payload), capture_output=True, text=True, env=env,
    )


def _json(out):
    return json.loads(out.stdout[out.stdout.index("{"):])


@pytest.mark.parametrize("extra, expected_cny", [
    ({}, 20000.0),
    # 无 key 的 holdings_description → 回退 current_assets 现金
    ({"holdings_description": "只有 2 万人民币现金"}, 20000.0),
    # cash_cny + holdings_v2 同给：v2 覆盖不能被 _write_v2_portfolio 的防覆盖 guard 拦掉
    ({"holdings_v2": {"cash": {"CNY": 5000}, "holdings": []}}, 5000.0),
])
def test_init_cash_visible_to_portfolio_manager(tmp_path, extra, expected_cny):
    payload = {"profile": {"name": "T", "risk_tolerance": "Balanced",
                           "current_assets": {"cash_cny": 20000}, **extra}, "env": {}}
    out = _run_init(tmp_path, payload)
    assert out.returncode == 0, out.stderr
    result = _json(out)
    assert result["migrate_returncode"] == 0, result["migrate_stderr"]
    assert "v2 write failed" not in result["holdings_parse_note"]

    pm = PortfolioManager(MemoryStore(tmp_path / "memory"))
    assert pm.portfolio.get("schema_version") == 2
    assert pm.cash_amount("CNY") == expected_cny


def test_init_rejects_flat_payload(tmp_path):
    # 旧 invest-setup SKILL.md 教的扁平 shape：以前 status ok + 全部丢失
    out = _run_init(tmp_path, {"display_name": "T", "holdings_description": "2 万现金"})
    assert out.returncode == 1
    result = _json(out)
    assert result["status"] == "error"
    assert "profile" in result["expected_shape"]
    assert not (tmp_path / "user_profile.json").exists()


_PARSED = {"cash": {"CNY": 50000}, "holdings": [
    {"symbol": "510300.SS", "kind": "etf", "units": 3000, "avg_cost": 4.2, "cost_currency": "CNY"}]}
_LLM_REPLY = {"value": _PARSED}  # 测试可 monkeypatch.setitem 换回复


@pytest.fixture
def fake_llm():
    """本地 OpenAI 兼容端点，返回 _LLM_REPLY["value"]（默认 _PARSED）。"""
    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            body = json.dumps({"id": "x", "object": "chat.completion", "created": 0, "model": "m",
                               "choices": [{"index": 0, "finish_reason": "stop", "message": {
                                   "role": "assistant", "content": json.dumps(_LLM_REPLY["value"])}}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}/v1"
    srv.shutdown()


@pytest.mark.parametrize("traded", [False, True])
def test_force_reinit_with_key_records_holdings_unless_traded(tmp_path, fake_llm, traded):
    # no-key init 写的是纯现金兜底；配 key 后 init --force 必须能写入解析出的持仓（init 自己推荐的恢复路径）
    profile = {"name": "T", "holdings_description": "510300 3000股 4.2元，现金5万",
               "current_assets": {"cash_cny": 50000}}
    assert _run_init(tmp_path, {"profile": profile, "env": {}}).returncode == 0
    store = MemoryStore(tmp_path / "memory")
    if traded:  # 有流水（buy/sell/deposit 都会记）= 真实数据，--force 也不能覆盖
        store.append_history({"action": "deposit", "currency": "CNY", "amount": 1})

    before = (tmp_path / "memory" / "portfolio.md").read_bytes()
    out = _run_init(tmp_path, {"profile": profile, "env": {"LLM_API_KEY": "sk-fake", "LLM_BASE_URL": fake_llm}},
                    "--force", "--allow-llm-origin", fake_llm.removesuffix("/v1"))
    assert out.returncode == 0, out.stderr
    result = _json(out)
    pm = PortfolioManager(MemoryStore(tmp_path / "memory"))
    assert pm.cash_amount("CNY") == 50000.0
    # 覆盖（fresh）和拒绝两条路都先留原文件备份
    assert before in [b.read_bytes() for b in (tmp_path / "memory").glob("portfolio.md.bak.*")]
    if traded:
        assert list(pm.holdings) == []
        assert "v2 write failed" in result["holdings_parse_note"]
        assert result["user_review_required"] is False
        # 不能叫 agent 把解析出的仓位全补一遍（status 里已有的会重复计数），也不能再教 deposit+buy
        nxt = result["next_step"]
        assert "没有写入" in nxt and "不要再加" in nxt and "--existing-position" in nxt
        assert "deposit" not in nxt
    else:
        assert [(h["symbol"], h["units"]) for h in pm.holdings] == [("510300.SS", 3000.0)]
        assert result["user_review_required"] is True


def test_init_gold_booking_rejects_usd_ounce_but_writes_other_rows(tmp_path):
    """#501：onboarding 同 buy / import --commit 走 gold_booking；USD/盎司黄金不入账，整个 init 不失败。"""
    holdings = [
        {"symbol": "GC=F", "kind": "metal", "units": 2, "avg_cost": 2300, "cost_currency": "USD", "unit_label": "盎司"},
        {"symbol": "510300.SS", "kind": "etf", "units": 3000, "avg_cost": 4.2},
    ]
    out = _run_init(tmp_path, {"profile": {"name": "T", "holdings_v2": {"cash": {"CNY": 5000}, "holdings": holdings}},
                               "env": {}})
    assert out.returncode == 0, out.stderr
    r = _json(out)
    assert "v2 write failed" not in r["holdings_parse_note"]
    assert "CNY" in r["rejected_holdings"]["GC=F"] and "existing" in r["rejected_holdings"]["GC=F"]
    assert "被拒" in r["next_step"]
    pm = PortfolioManager(MemoryStore(tmp_path / "memory"))
    assert [h["symbol"] for h in pm.holdings] == ["510300.SS"]
    assert pm.cash_amount("CNY") == 5000.0


def test_init_all_holdings_rejected_is_not_reported_as_written(tmp_path):
    """CR #514：全被拒时 holdings_count=0、user_review_required=False，不说"持仓已存在"。"""
    gold = {"symbol": "GC=F", "kind": "metal", "units": 2, "avg_cost": 2300, "cost_currency": "USD", "unit_label": "盎司"}
    out = _run_init(tmp_path, {"profile": {"name": "T", "holdings_v2": {"cash": {"CNY": 100}, "holdings": [gold]}}, "env": {}})
    assert out.returncode == 0, out.stderr
    r = _json(out)
    assert r["holdings_count"] == 0 and r["user_review_required"] is False
    assert "--existing-position" in r["rejected_holdings"]["GC=F"] and "被拒" in r["next_step"]
    assert "持仓已存在" not in r["next_step"]
    assert list(PortfolioManager(MemoryStore(tmp_path / "memory")).holdings) == []


@pytest.mark.parametrize("unit_label", ["g", ""])   # LLM 没给单位 → 按克，不能比 import 更严
def test_init_books_cny_gram_gold_with_proxy_kind(tmp_path, unit_label):
    gold = {"symbol": "GC=F", "kind": "stock", "units": 5, "avg_cost": 880, "cost_currency": "CNY", "unit_label": unit_label}
    out = _run_init(tmp_path, {"profile": {"name": "T", "holdings_v2": {"cash": {}, "holdings": [gold]}}, "env": {}})
    assert out.returncode == 0, out.stderr
    assert "rejected_holdings" not in _json(out)
    (h,) = PortfolioManager(MemoryStore(tmp_path / "memory")).holdings
    assert h["proxy_kind"] == "gold_cny_per_gram" and h["kind"] == "metal" and h["unit_label"] == "克"


def test_init_survives_malformed_existing_portfolio(tmp_path):
    (tmp_path / "memory").mkdir()
    (tmp_path / "memory" / "portfolio.md").write_text("---\ncash: {CNY: [unclosed\n---\n", encoding="utf-8")
    out = _run_init(tmp_path, {"profile": {"name": "T"}, "env": {}})
    assert out.returncode == 0, out.stderr
    assert _json(out)["status"] == "ok"


_NOKEY = {"profile": {"name": "T", "holdings_description": "510300 3000股 4.2元，现金5万",
                      "current_assets": {"cash_cny": 50000}}, "env": {}}


def test_backfill_existing_position_cli_keeps_cash_and_marks_history(tmp_path):
    # 用系统前就持有的仓位不是现金买入：--existing-position 不扣现金，history 可区分
    assert "--existing-position" in _json(_run_init(tmp_path, _NOKEY))["next_step"]
    env = {k: v for k, v in os.environ.items() if not k.startswith(("INVEST_", "LLM_", "DEEPSEEK_"))}
    out = subprocess.run(
        [sys.executable, "-c", "from openinvest.cli import main; main()", "buy", "--symbol", "510300.SS",
         "--units", "3000", "--price", "4.2", "--kind", "etf", "--existing-position"],
        capture_output=True, text=True, env=dict(env, INVEST_HOME=str(tmp_path)))
    assert out.returncode == 0, out.stdout + out.stderr
    store = MemoryStore(tmp_path / "memory")
    pm = PortfolioManager(store)
    assert pm.cash_amount("CNY") == 50000.0
    assert [(h["symbol"], h["units"]) for h in pm.holdings] == [("510300.SS", 3000.0)]
    last = store.read_history()[-1]
    assert (last["action"], last["source"], last["funding_source"]) == (
        "buy", "skill_cli:existing_position", "external_funding")


def test_backfill_existing_position_mcp(tmp_path, monkeypatch):
    assert _run_init(tmp_path, _NOKEY).returncode == 0
    import asyncio
    import openinvest.connectors.mcp_server as m
    store = MemoryStore(tmp_path / "memory")
    monkeypatch.setattr(m, "_pm", lambda: PortfolioManager(store))
    out = m.record_existing_position(symbol="510300.SS", units=3000, price=4.2, kind="etf")
    assert out["funding_source"] == "external_funding", out
    assert PortfolioManager(store).cash_amount("CNY") == 50000.0
    assert store.read_history()[-1]["source"] == "mcp:existing_position"
    # 照 CLI --existing-position 类推调 MCP buy：显式报错、不扣现金（补录走独立工具）
    res = asyncio.run(m.mcp.call_tool("buy", {"symbol": "510300.SS", "units": 1, "price": 4.2,
                                               "existing_position": True}))
    assert "record_existing_position" in json.dumps(res, ensure_ascii=False, default=str)
    assert PortfolioManager(store).cash_amount("CNY") == 50000.0
    m.buy(symbol="510300.SS", units=1, price=4.2)  # buy 是现金买入
    assert PortfolioManager(store).cash_amount("CNY") == 50000.0 - 4.2


def test_parse_failed_and_no_cash_next_steps(tmp_path):
    (tmp_path / "dead").mkdir()
    (tmp_path / "nocash").mkdir()
    # 有 key 但 LLM 挂了：不能落到 completed_full（指去 adding-assets 的普通 buy）
    dead = {"profile": _NOKEY["profile"], "env": {"LLM_API_KEY": "sk-fake", "LLM_BASE_URL": "http://127.0.0.1:9",
                                                   "EMAIL_SENDER": "a@example.com", "EMAIL_PASSWORD": "x"}}
    r = _json(_run_init(tmp_path / "dead", dead, "--allow-llm-origin", "http://127.0.0.1:9"))
    assert "LLM parse failed" in r["holdings_parse_note"]
    assert "--existing-position" in r["next_step"] and "adding-assets" not in r["next_step"]
    assert r["cash_recorded"] == {"CNY": 50000.0}
    # 没给 current_assets：不能说"只录了现金"
    r = _json(_run_init(tmp_path / "nocash", {"profile": {"name": "B", "holdings_description": "510300 3000股"},
                                              "env": {"DEEPSEEK_API_KEY": ""}}))
    assert r["cash_recorded"] == {} and "只录了现金" not in r["next_step"]


def test_v1_portfolio_writes_refused_until_doctor_command_converts(tmp_path, monkeypatch):
    # #191 修复前的 init 留下 v1 扁平 portfolio.md：status 现金恒 0。
    # 写入（buy --existing-position 不查现金会成功）以前会在 commit 时 pop 掉 cash_cny 并盖 v2 → 现金永久丢失。
    mem = tmp_path / "memory"
    mem.mkdir()
    (mem / "user.md").write_text("---\nname: user\ntype: user\ndisplay_name: T\n---\n", encoding="utf-8")
    (mem / "strategy.md").write_text("---\nname: strategy\ntype: strategy\n---\n", encoding="utf-8")
    (mem / "portfolio.md").write_text("---\nname: portfolio\ntype: state\ncash_cny: 50000\naud_cash: 0\n---\n",
                                      encoding="utf-8")
    v1_bytes = (mem / "portfolio.md").read_bytes()
    env = {k: v for k, v in os.environ.items() if not k.startswith(("INVEST_", "LLM_", "DEEPSEEK_"))}
    env_home = dict(env, INVEST_HOME=str(tmp_path))

    def cli(*argv):
        return subprocess.run([sys.executable, "-c", "from openinvest.cli import main; main()", *argv],
                              capture_output=True, text=True, env=env_home)

    buy = ("buy", "--symbol", "510300.SS", "--units", "3000", "--price", "4.2", "--kind", "etf",
           "--existing-position")
    out = cli(*buy)
    assert out.returncode == 1 and "v1" in out.stdout + out.stderr
    import openinvest.connectors.mcp_server as m
    monkeypatch.setattr(m, "_pm", lambda: PortfolioManager(MemoryStore(mem)))
    assert m.record_existing_position(symbol="510300.SS", units=3000, price=4.2, kind="etf")["status"] == "error"
    assert m.deposit(amount=1, currency="CNY")["status"] == "error"
    assert (mem / "portfolio.md").read_bytes() == v1_bytes

    check = next(c for c in _json(cli("doctor"))["checks"] if c["name"] == "portfolio_schema")
    assert check["status"] == "needs_migration"
    cmd = check["hint"].split("`")[1]
    assert cmd in out.stdout + out.stderr  # 拒绝信息给的就是 doctor 那条命令（MCP-only agent 看不到 doctor）
    assert subprocess.run(["bash", "-c", cmd], capture_output=True, env=env).returncode == 0
    assert cli(*buy).returncode == 0
    pm = PortfolioManager(MemoryStore(mem))
    assert pm.cash_amount("CNY") == 50000.0
    assert [(h["symbol"], h["units"]) for h in pm.holdings] == [("510300.SS", 3000.0)]


def test_init_names_fund_it_could_not_convert(tmp_path, fake_llm, monkeypatch):
    """无有效净值时保留待核信息，拒绝写入零份额基金。"""
    monkeypatch.setitem(_LLM_REPLY, "value", {"cash": {}, "holdings": [
        {"symbol": "FUND:123456", "kind": "fund", "units": 0, "avg_cost": 0,
         "market_value": 10000, "pnl": 500, "display_name": "Demo Fund"}]})
    # 死代理让 eastmoney 两个 https 源秒失败（不碰真实网络）；本地假 LLM 走 NO_PROXY
    for var in ("HTTPS_PROXY", "https_proxy"):   # urllib 小写优先，两个都钉
        monkeypatch.setenv(var, "http://127.0.0.1:9")
    out = _run_init(tmp_path, {"profile": {"name": "T", "holdings_description": "123456 持有金额 1 万，收益 500"},
                               "env": {"LLM_API_KEY": "sk-fake", "LLM_BASE_URL": fake_llm}}, "--allow-llm-origin", fake_llm.removesuffix("/v1"))
    assert out.returncode == 0, out.stderr
    r = _json(out)
    assert "fund not converted: FUND:123456" in r["holdings_parse_note"]
    assert r["next_step"].startswith("**1 只持仓被拒")
    assert r["holdings_count"] == 0 and not r["user_review_required"]
    assert "FUND:123456" in r["rejected_holdings"]
    assert "delete_holding" not in r["holdings_parse_note"]
    assert r["parsed_holdings_for_user_review"]["warnings"]
    pm = PortfolioManager(MemoryStore(tmp_path / "memory"))
    assert list(pm.holdings) == []


def test_init_amount_only_stock_does_not_reserve_symbol(tmp_path):
    payload = {"profile": {"name": "T", "holdings_v2": {
        "cash": {"CNY": 850}, "holdings": [
            {"symbol": "510300", "kind": "etf", "market_value": 10000},
            {"symbol": "ABC", "kind": "equity", "units": 0},
            {"symbol": "ABC", "kind": "equity", "units": 0.25},
        ]}}, "env": {}}
    response = _json(_run_init(tmp_path, payload))
    assert response["holdings_count"] == 1 and response["user_review_required"]
    assert set(response["rejected_holdings"]) == {"510300.SS", "ABC"}
    pm = PortfolioManager(MemoryStore(tmp_path / "memory"))
    assert [(h["symbol"], h["units"]) for h in pm.holdings] == [("ABC", 0.25)]
    assert pm.cash_amount("CNY") == 850


def test_force_invalid_retry_preserves_cash_and_accepts_later_units(tmp_path):
    initial = {"profile": {"name": "T", "current_assets": {"cash_cny": 910}}, "env": {}}
    assert _run_init(tmp_path, initial).returncode == 0
    store = MemoryStore(tmp_path / "memory")
    before = store.path_of("portfolio").read_bytes()
    row = {"symbol": "510300", "kind": "etf", "market_value": 10000}
    payload = {"profile": {"name": "T", "holdings_v2": {"holdings": [row]}}, "env": {}}
    failed = _json(_run_init(tmp_path, payload, "--force"))
    assert failed["holdings_count"] == 0 and "510300.SS" in failed["rejected_holdings"]
    assert "overwritten" not in failed["holdings_parse_note"]
    assert store.path_of("portfolio").read_bytes() == before
    row.update(units=25, avg_cost=400)
    corrected = _json(_run_init(tmp_path, payload, "--force"))
    assert corrected["holdings_count"] == 1
    pm = PortfolioManager(store)
    assert pm.cash_amount("CNY") == 910
    assert [(h["symbol"], h["units"]) for h in pm.holdings] == [("510300.SS", 25)]


def test_parse_without_cash_keeps_current_assets_cash(tmp_path, fake_llm, monkeypatch):
    # 持仓描述里没提现金（doctor hint 把现金单独问、填 current_assets）：解析结果 cash={} 不能把现金清空
    monkeypatch.setitem(_LLM_REPLY, "value", {"cash": {}, "holdings": _PARSED["holdings"]})
    key_env = {"LLM_API_KEY": "sk-fake", "LLM_BASE_URL": fake_llm}
    (tmp_path / "fresh").mkdir()
    (tmp_path / "force").mkdir()
    r = _json(_run_init(tmp_path / "fresh", {"profile": _NOKEY["profile"], "env": key_env}, "--allow-llm-origin", fake_llm.removesuffix("/v1")))
    assert r["user_review_required"] is True and r["cash_recorded"] == {"CNY": 50000.0}
    # no-key → 配 key 后 init --force（no-key 话术推荐的路径）：已录现金不能被抹掉
    assert _json(_run_init(tmp_path / "force", _NOKEY))["cash_recorded"] == {"CNY": 50000.0}
    r = _json(_run_init(tmp_path / "force", {"profile": _NOKEY["profile"], "env": key_env}, "--force", "--allow-llm-origin", fake_llm.removesuffix("/v1")))
    assert r["user_review_required"] is True and r["cash_recorded"] == {"CNY": 50000.0}
    pm = PortfolioManager(MemoryStore(tmp_path / "force" / "memory"))
    assert [(h["symbol"], h["units"]) for h in pm.holdings] == [("510300.SS", 3000.0)]


def test_handwritten_v2_without_schema_version_is_not_v1(tmp_path):
    # QUICK_START §3.1 的手写 v2 模板不写 schema_version：doctor 不能判成 v1，
    # 它给的转换命令（以及写入）也绝不能把 cash 清掉。
    mem = tmp_path / "memory"
    mem.mkdir()
    (mem / "user.md").write_text("---\nname: user\ntype: user\ndisplay_name: T\n---\n", encoding="utf-8")
    (mem / "strategy.md").write_text("---\nname: strategy\ntype: strategy\n---\n", encoding="utf-8")
    (mem / "portfolio.md").write_text(
        "---\nname: portfolio\ntype: state\ncash:\n  CNY: 30000.0\nholdings: []\n---\n", encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("INVEST_", "LLM_", "DEEPSEEK_"))}
    env_home = dict(env, INVEST_HOME=str(tmp_path))

    def cli(*argv):
        return subprocess.run([sys.executable, "-c", "from openinvest.cli import main; main()", *argv],
                              capture_output=True, text=True, env=env_home)

    check = next(c for c in _json(cli("doctor"))["checks"] if c["name"] == "portfolio_schema")
    assert check["status"] == "ok"
    conv = subprocess.run([sys.executable, "-m", "openinvest.migrate_portfolio_to_holdings"],
                          capture_output=True, text=True, env=env_home)
    assert conv.returncode == 0
    assert cli("deposit", "--amount", "100", "--currency", "CNY").returncode == 0
    pm = PortfolioManager(MemoryStore(mem))
    assert pm.cash_amount("CNY") == 30100.0


def test_force_without_key_applies_corrected_cash(tmp_path):
    # 无 key 重跑 --force 改了现金：组合还没动过时新现金要落库（migrate 有 run-once 闸不会重写）
    base = {"profile": {"name": "T", "current_assets": {"cash_cny": 50000}}, "env": {}}
    assert _run_init(tmp_path, base).returncode == 0
    fixed = {"profile": {"name": "T", "current_assets": {"cash_cny": 60000}}, "env": {}}
    out = _run_init(tmp_path, fixed, "--force")
    assert out.returncode == 0, out.stderr
    assert PortfolioManager(MemoryStore(tmp_path / "memory")).cash_amount("CNY") == 60000.0


@pytest.mark.parametrize("case", ["parsed", "backfilled", "deposited"])
def test_force_on_real_portfolio_without_write_reports_unchanged(tmp_path, fake_llm, case):
    # 组合已有持仓/流水时，无 key（或没东西可写）的 --force 什么都不写。以前话术说"只录了现金"
    # 并让 agent 把描述里的仓位全部 --existing-position 补录 → status 里已有的被重复计数。
    key_env = {"LLM_API_KEY": "sk-fake", "LLM_BASE_URL": fake_llm}
    assert _run_init(tmp_path, {"profile": _NOKEY["profile"],
                                "env": key_env if case == "parsed" else {}}, "--allow-llm-origin", fake_llm.removesuffix("/v1")).returncode == 0
    if case == "parsed":
        # 下面的 --force 测的是无 key：去掉第一次写进 .env 的 key（.env 里有 key 时 init 会直接用）
        envf = tmp_path / ".env"
        envf.write_text("".join(ln for ln in envf.read_text(encoding="utf-8").splitlines(True)
                                if not ln.startswith("LLM_")), encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("INVEST_", "LLM_", "DEEPSEEK_"))}
    extra = {"backfilled": ["buy", "--symbol", "510300.SS", "--units", "3000", "--price", "4.2",
                            "--kind", "etf", "--existing-position"],
             "deposited": ["deposit", "--amount", "100", "--currency", "CNY"]}.get(case)
    if extra:
        assert subprocess.run([sys.executable, "-c", "from openinvest.cli import main; main()", *extra],
                              capture_output=True, env=dict(env, INVEST_HOME=str(tmp_path))).returncode == 0
    before = (tmp_path / "memory" / "portfolio.md").read_bytes()
    # 改过的现金；deposited 不带持仓描述（"没有可写入的持仓"那条路）
    profile = {"name": "T", "current_assets": {"cash_cny": 60000}}
    if case != "deposited":
        profile["holdings_description"] = _NOKEY["profile"]["holdings_description"]
    r = _json(_run_init(tmp_path, {"profile": profile, "env": {}}, "--force"))
    assert (tmp_path / "memory" / "portfolio.md").read_bytes() == before
    assert r["holdings_parse_note"].startswith("existing portfolio left unchanged")
    assert "既没写 current_assets 现金" in r["holdings_parse_note"]
    assert "只录了" not in r["holdings_parse_note"] + r["next_step"]
    assert r["cash_recorded"] == {} and r["user_review_required"] is False
    assert "先跑 `run.sh status`" in r["next_step"] and "绝不要再加" in r["next_step"]


def test_init_non_dict_cash_reports_instead_of_crashing(tmp_path):
    payload = {"profile": {"name": "T", "current_assets": {"cash_cny": 1000},
                           "holdings_v2": {"cash": [{"CNY": 5}], "holdings": []}}, "env": {}}
    out = _run_init(tmp_path, payload)
    assert out.returncode == 0, out.stderr
    assert "v2 write failed" in _json(out).get("holdings_parse_note", "")


def test_force_reonboarding_updates_profile_only(tmp_path):
    # init --force 重新 onboarding：名字/风险偏好要真写进 user.md（以前 migrate 有 run-once 闸，
    # 改了也回 ok 但 user.md 不变），策略/跟踪/持仓/流水一律不动，也不能叫 agent 去跑会清空持仓的
    # `migrate_profile --force`。
    first = {"profile": {"name": "Alice", "risk_tolerance": "Conservative", "current_assets": {"cash_cny": 50000},
                         "investment_strategy": {"target_allocation_stock": 0.5, "target_allocation_cash": 0.5,
                                                 "max_single_invest_cny": 5000}}, "env": {}}
    assert _run_init(tmp_path, first).returncode == 0
    env = {k: v for k, v in os.environ.items() if not k.startswith(("INVEST_", "LLM_", "DEEPSEEK_"))}
    for argv in (["track_asset", "--symbol", "AAPL", "--max-single-invest-cny", "3000"],
                 ["buy", "--symbol", "AAPL", "--units", "10", "--price", "150", "--kind", "equity",
                  "--existing-position"]):
        out = subprocess.run([sys.executable, "-c", "from openinvest.cli import main; main()", *argv],
                             capture_output=True, text=True, env=dict(env, INVEST_HOME=str(tmp_path)))
        assert out.returncode == 0, out.stdout + out.stderr
    mem = tmp_path / "memory"
    kept = {n: (mem / n).read_bytes() for n in ("strategy.md", "portfolio.md", "portfolio_history.jsonl")}

    again = {"profile": {**first["profile"], "name": "Alice2", "risk_tolerance": "Aggressive",
                         "investment_strategy": {"target_allocation_stock": 0.8, "target_allocation_cash": 0.2,
                                                 "max_single_invest_cny": 20000}}, "env": {}}
    r = _json(_run_init(tmp_path, again, "--force"))
    assert "migrate_profile --force" not in r["migrate_stderr"] + r["next_step"]
    user = MemoryStore(mem).read("user")
    assert (user.metadata["display_name"], user.metadata["risk_tolerance"]) == ("Alice2", "Aggressive")
    assert "\n- **姓名**: Alice2\n- **风险偏好**: Aggressive\n" in f"\n{user.body}\n"
    assert {n: (mem / n).read_bytes() for n in kept} == kept
    assert "strategy.md unchanged" in r["profile_note"]  # payload 带策略但没落库：要明说，别让 agent 报成已应用

    before = (mem / "user.md").read_bytes()
    r = _json(_run_init(tmp_path, {"profile": {"name": "X", "risk_tolerance": "high"}, "env": {}}, "--force"))
    assert (mem / "user.md").read_bytes() == before
    assert "user.md unchanged" in r["profile_note"]


def test_write_v2_portfolio_suffixes_bare_a_share_codes():
    # init 的 holdings 落盘同 buy：A 股裸码补后缀，kind=fund 保留裸码（进程内调，conftest 已隔离 MEMORY_ROOT）
    from openinvest.skill_cmds.lifecycle_cmds import _write_v2_portfolio
    _write_v2_portfolio({"CNY": 1000}, [
        {"symbol": "510300", "kind": "etf", "units": 100, "avg_cost": 4.0},
        {"symbol": "000001", "kind": "fund", "units": 50, "avg_cost": 1.0},
    ], fresh=True)
    assert [h["symbol"] for h in MemoryStore().read("portfolio").get("holdings")] == ["510300.SS", "000001"]



def test_init_rechecks_fallback_under_lock_after_concurrent_deposit():
    from openinvest.skill_cmds.lifecycle_cmds import _write_v2_portfolio

    store = MemoryStore()
    store.write("user", "user", {"display_name": "T"}, "")
    store.write("strategy", "strategy", {"target_assets": []}, "")
    store.write("portfolio", "state", {"schema_version": 2, "cash": {"CNY": 910}, "holdings": []}, "")
    pm = PortfolioManager(store)
    # Another caller made a legitimate change after init decided the portfolio was fresh.
    pm.deposit_cash("CNY", 5, idempotency_key="concurrent-deposit")
    before = store.path_of("portfolio").read_bytes()
    with pytest.raises(RuntimeError):
        _write_v2_portfolio({}, [{"symbol": "AAA", "units": 5}], fresh=True)
    assert store.path_of("portfolio").read_bytes() == before
    assert PortfolioManager(store).cash_amount("CNY") == 915


def test_init_refuses_concurrent_position_and_legacy_cash():
    from openinvest.skill_cmds.lifecycle_cmds import _write_v2_portfolio

    store = MemoryStore()
    for payload in [
        {"cash_cny": 910, "ndq_shares": 3},
        {"schema_version": 2, "cash": {"CNY": 410}, "ledger_idempotency_keys": ["K"],
         "holdings": [{"symbol": "FUND:123456", "kind": "fund", "units": 0, "cost_currency": "CNY",
                       "extra": {"pending_orders": [{"amount": 500, "status": "placed"}]}}]},
    ]:
        store.write("portfolio", "state", payload, "keep")
        before = store.path_of("portfolio").read_bytes()
        with pytest.raises(RuntimeError):
            _write_v2_portfolio({}, [{"symbol": "AAA", "units": 5}], fresh=True)
        assert store.path_of("portfolio").read_bytes() == before


@pytest.mark.parametrize("value", [0, "0"])
def test_force_preserves_omitted_currency_and_honours_explicit_zero(value):
    from openinvest.skill_cmds.lifecycle_cmds import _write_v2_portfolio

    store = MemoryStore()
    store.write("portfolio", "state", {"schema_version": 2, "cash": {"CNY": 910}, "holdings": [],
                                         "private_note": "kept"}, "")
    _write_v2_portfolio({"AUD": 5}, [{"symbol": "ETF", "units": 0}], fresh=True)
    assert store.read("portfolio").get("cash") == {"CNY": 910, "AUD": 5}
    _write_v2_portfolio({"CNY": value}, [{"symbol": "ETF", "units": 1}], fresh=True)
    result = store.read("portfolio")
    assert result.get("cash") == {"CNY": 0, "AUD": 5}
    assert result.get("private_note") == "kept"


def test_init_counts_only_booked_positions_and_retains_each_rejection(tmp_path):
    rows = [{"symbol": "GC=F", "units": 0}, {"symbol": "GC=F", "units": 1, "unit_label": "oz",
                                               "cost_currency": "USD"}, {"symbol": "GC=F", "units": 0}]
    payload = {"profile": {"name": "T", "holdings_v2": {"holdings": rows}}}
    out = _json(_run_init(tmp_path, payload))
    assert out["holdings_count"] == 0 and not out["user_review_required"]
    assert "overwritten" not in out["holdings_parse_note"]
    assert set(out["rejected_holdings"]) == {"GC=F", "row 2", "row 3"}
    rows[:] = [{"symbol": "510300", "units": 0}, {"symbol": "510300", "units": 1},
               {"symbol": "510300.SS", "units": 2}]
    out = _json(_run_init(tmp_path, payload, "--force"))
    assert out["holdings_count"] == 1 and len(out["rejected_holdings"]) == 2
    pm = PortfolioManager(MemoryStore(tmp_path / "memory"))
    assert [(h["symbol"], h["units"]) for h in pm.holdings] == [("510300.SS", 1)]


def test_interactive_cash_distinguishes_unanswered_and_zero(monkeypatch):
    from openinvest.skill_cmds.lifecycle_cmds import _interactive_prompt

    for answers, expected in [
        (["test", "", "", "", "余额宝5万、AUD现金800", "", ""], {}),
        (["", "", "", "", "", "0", "", ""], {"aud_cash": 0}),
        (["test", "", "", "", "", "", "", ""], {}),
    ]:
        replies = iter(answers)
        monkeypatch.setattr("builtins.input", lambda _: next(replies))
        assert _interactive_prompt()["profile"]["current_assets"] == expected


def test_force_model_placeholder_cannot_erase_balance(tmp_path, fake_llm, monkeypatch):
    payload = {"profile": {"name": "T", "holdings_description": "现金 910 元，AUD 800"},
               "env": {"LLM_API_KEY": "sk-fake", "LLM_BASE_URL": fake_llm}}
    flags = ("--allow-llm-origin", fake_llm.removesuffix("/v1"))
    monkeypatch.setitem(_LLM_REPLY, "value", {"cash": {"CNY": 910, "AUD": 800}, "holdings": []})
    first = _json(_run_init(tmp_path, payload, *flags))
    assert first["cash_recorded"] == {"CNY": 910, "AUD": 800}
    store = MemoryStore(tmp_path / "memory")
    before = store.path_of("portfolio").read_bytes()
    payload["profile"]["holdings_description"] = "ETF 市值 10000 元"
    monkeypatch.setitem(_LLM_REPLY, "value", {"cash": {"CNY": 0, "AUD": "0"}, "holdings": [{"symbol": "ETF"}]})
    retry = _json(_run_init(tmp_path, payload, "--force", *flags))
    assert retry["cash_recorded"] == {} and store.path_of("portfolio").read_bytes() == before
    explicit = {"profile": {"name": "T", "current_assets": {"cash_cny": 0}}}
    cleared = _json(_run_init(tmp_path, explicit, "--force"))
    assert cleared["cash_recorded"] == {"CNY": 0}
    assert PortfolioManager(store).cash_amount("AUD") == 800



def test_first_zero_cash_is_explicit_in_receipt(tmp_path):
    data = {"profile": {"name": "T", "current_assets": {"cash_cny": 0}}}
    reply = _json(_run_init(tmp_path, data))
    assert reply["cash_recorded"] == {"CNY": 0}
    assert "现金没录上" not in reply["next_step"]


def test_init_rejects_boolean_cash_when_ledger_exists():
    from openinvest.skill_cmds.lifecycle_cmds import _write_v2_portfolio

    store = MemoryStore()
    store.write("portfolio", "state", {"schema_version": 2, "cash": {"CNY": 100}, "holdings": []}, "")
    before = store.path_of("portfolio").read_bytes()
    with pytest.raises(ValueError, match="CNY"):
        _write_v2_portfolio({"CNY": False}, [], fresh=True)
    assert store.path_of("portfolio").read_bytes() == before
