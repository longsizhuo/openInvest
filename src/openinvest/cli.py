"""统一 Skill 入口 - 复用 invest 项目本体的 capabilities/core 模块

设计要点：
- 不再复制 invest 主流程逻辑，所有 prompt / debate 编排都走项目里现有的代码
  (capabilities.committee 各角色, core.debate, core.memory_store)
- Skill 模式下"答辩"的 LLM 不是 DeepSeek，而是 Claude 自己
  → prepare_debate 吐出 prompt 给 Claude 看
  → Claude 在主对话里依次扮演 bull/bear/judge
  → save_debate 把 Claude 的 transcript 落地到 memory/.debate/
- 所有子命令都输出 JSON 或 markdown，给 Claude 读

子命令：
  status                持仓 + 实时价 + 浮盈（含 performance 业绩块）
  performance           真实账户业绩：TWR / XIRR / 最大回撤 / 年化波动 / vs 基准
  strategy              target_assets + Dreaming insights
  history [-n N]        近期交易 + 近期辩论
  what_if [...]         P&L 情景模拟
  rebalance_plan [...]  再平衡清单（目标配置 → 该买/卖多少，按整手，只出清单不下单）
  live_prices           ^VIX, ^TNX, USDCNY, AUDCNY, NDQ, GC=F 一次拉齐
  prepare_debate SYM    输出辩论 brief（含项目原生 bull/bear/judge prompt）
  save_debate SYM       把 stdin 上来的 transcript 落到 memory/.debate/

——————————————————————————————————————————————————————————————————————
重构说明（refactor/skill-cmds-pkg）：
本文件已退化为**薄壳 façade / dispatcher**。所有 cmd_*() 实现已逐字搬到
scripts/skill_cmds/ 子包（按职责拆 5 个子模块）：
  - skill_cmds/_helpers.py        共享工具 _print_json / _safe_close
  - skill_cmds/analysis_cmds.py   status / strategy / history / what_if / correlate
                                  / live_prices / event_check
  - skill_cmds/committee_cmds.py  prepare_committee / run_committee / save_committee
  - skill_cmds/portfolio_cmds.py  deposit / withdraw / buy / sell / delete_holding / _resolve_pm
  - skill_cmds/lifecycle_cmds.py  doctor / init / _parse_holdings_with_llm / _write_v2_portfolio
本文件下面用 `from scripts.skill_cmds.<子模块> import *` 把全部符号重新对齐回
scripts.skill.<name> 访问点（兼容历史 `from scripts.skill import X`）；并保留
main() + __main__ guard + ROOT + bootstrap 头，保证 `python -m scripts.skill` 入口零变。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, get_args

from openinvest.paths import INVEST_ROOT  # noqa: E402

ROOT = INVEST_ROOT

# 让 cmd_doctor 能看到 .env 里的 DEEPSEEK_API_KEY 等（_safe_close 等模块里也会
# 自己 load_dotenv，但 doctor 不依赖 utils 所以这里显式加一道）
try:
    from dotenv import load_dotenv  # noqa: E402
    load_dotenv(ROOT / ".env")
except ImportError:
    pass  # dotenv 尚未装时（极少见）跳过

from openinvest.core.memory_store import MemoryStore  # noqa: E402

# façade：把子包里各模块的 cmd_*() / helper / 常量 重新对齐回 scripts.skill.<name>。
# sys.path.insert 必须在这些 import 之前执行（裸跑 `python scripts/skill.py` 时
# 才能解析到包根）。各子模块各自定义 __all__（含下划线名），import * 才带得出。
from openinvest.skill_cmds._helpers import *  # noqa: E402,F401,F403
from openinvest.skill_cmds.analysis_cmds import *  # noqa: E402,F401,F403
from openinvest.skill_cmds.committee_cmds import *  # noqa: E402,F401,F403
from openinvest.skill_cmds.portfolio_cmds import *  # noqa: E402,F401,F403
from openinvest.skill_cmds.strategy_cmds import *  # noqa: E402,F401,F403
from openinvest.skill_cmds.lifecycle_cmds import *  # noqa: E402,F401,F403
from openinvest.skill_cmds.config_cmds import *  # noqa: E402,F401,F403
from openinvest.skill_cmds.maintenance_cmds import *  # noqa: E402,F401,F403
from openinvest.skill_cmds.service_cmds import *  # noqa: E402,F401,F403
from openinvest.skill_cmds.intel_cmds import *  # noqa: E402,F401,F403


# ---------- main ----------

class _JsonArgumentParser(argparse.ArgumentParser):
    """参数错误（缺必填项 / 子命令打错）也给 agent 一行结构化 JSON。

    argparse 默认只往 stderr 打 usage、stdout 为空——plugin run.sh 会把"没输出"当成
    拉包失败去提示查网络 / uv sync（#413 评审）。子 parser 经 add_subparsers 自动沿用本类。
    """

    def error(self, message: str):  # type: ignore[override]
        self.print_usage(sys.stderr)
        _print_json({"status": "error", "error": f"{self.prog}: {message}",
                     "hint": "参数不对：看上面的 usage，或查 skills/invest/references/tools.md"})
        sys.exit(2)


def main() -> None:
    # mcp 子命令最先分流：stdout 是 JSON-RPC 通道，不能进下面的重定向/argparse 输出
    if len(sys.argv) > 1 and sys.argv[1] == "mcp":
        # 摘掉子命令 token——mcp_server.main() 自己 argparse（--http），留着会
        # "unrecognized arguments: mcp"（0.32.0 实际打挂过 uvx 部署）
        sys.argv = [sys.argv[0], *sys.argv[2:]]
        from openinvest.connectors.mcp_server import main as _mcp_main
        _mcp_main()
        return

    # 把 sys.stdout 重定向到 stderr，让 utils/* 里的 print() noise 走 stderr。
    # _print_json 用 sys.__stdout__ 写真正的 JSON。
    sys.stdout = sys.stderr

    parser = build_parser()
    args = parser.parse_args()

    # 远端模式（hub-and-spoke）：INVEST_API_BASE 设置时子命令转发给远端 hub。
    # 必须在 args.func（任何 MemoryStore()/PortfolioManager() 实例化）之前分发——
    # MemoryStore.__init__ 会 mkdir memory/，客户端机器不应产生这个目录。
    import os
    if os.getenv("INVEST_API_BASE", "").strip():
        if args.cmd == "prepare_committee" and args.jawz_as_of is not None:
            parser.error("--jawz-as-of requires local prepare_committee; the remote hub API does not accept it")
        from openinvest.remote_dispatch import maybe_dispatch_remote
        if maybe_dispatch_remote(args):
            return

    from openinvest.core.portfolio_manager import MemoryNotInitialized
    try:
        args.func(args)
    except MemoryNotInitialized as e:
        # 没 init 的数据目录：给 agent 一句结构化原因，别让它看着 traceback 去重装依赖
        _print_json({"status": "error", "error": str(e),
                     "hint": "先跑 `run.sh doctor` 看缺什么，再用 invest-setup 初始化"})
        sys.exit(1)


def _add_idempotency_key(p: argparse.ArgumentParser) -> None:
    """账本写入共用幂等键（ADR-016）。键仍在去重记录中时，同键请求返回 duplicate。"""
    p.add_argument("--idempotency-key", default=None, metavar="KEY",
                   help="幂等键只比对键值，不比对参数。同一笔请求保留原键，另一笔（换标的、数量或金额）换新键。"
                        "远端存入、取出、买入、卖出未指定键时自动生成。结果未知时请保留原请求和回显的键，"
                        "先核对同一账本，勿自动重发。当前 hub 仅保留最近 500 个键。")


def _trade_ids(value: str) -> list[int | str]:
    refs = (item.strip() for item in value.split(","))
    return [ref if ref.startswith("history:") else int(ref) for ref in refs]


def build_parser() -> argparse.ArgumentParser:
    """全部子命令的 argparse 定义（tests/test_mcp_server.py 的 CLI↔MCP 对等测试也读它）。"""
    from openinvest.calc.research_evaluation import PRICE_MODELS
    from openinvest.core.decision_calc import FeedbackReason, FeedbackStatus, FillStatus

    parser = _JsonArgumentParser(prog="skill")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status").set_defaults(func=cmd_status)
    sub.add_parser("performance",
        help="真实账户业绩：TWR 30d/YTD/成立以来 + XIRR + 最大回撤 + 年化波动 + vs 基准（status 里同一块）"
    ).set_defaults(func=cmd_performance)
    sub.add_parser("strategy").set_defaults(func=cmd_strategy)
    p = sub.add_parser("brief", help="给宿主 Agent 的离线账本摘要（持仓 / 关注 / 今日裁决 / 待办 / 调度器），插件钩子注入用；不联网")
    p.add_argument("--text", action="store_true", help="输出一段纯文本（钩子直接当上下文），默认 JSON")
    p.set_defaults(func=cmd_brief)
    sub.add_parser("live_prices").set_defaults(func=cmd_live_prices)
    sub.add_parser("discipline", help="委员会纪律台账(不作为率+拦冲动+反事实损益)").set_defaults(func=cmd_discipline)
    p = sub.add_parser("user_action_plan", help="查看当前建议、整手数量、费用、交易前后风险和阻塞原因")
    p.add_argument("--research-bundle-ref", type=Path, help="本机 research_bundle get 输出的 JSON 引用文件")
    p.set_defaults(func=cmd_user_action_plan)
    p = sub.add_parser("user_alpha_scoreboard", help="按执行证据比较系统方案、用户操作与持有的净结果")
    p.add_argument("--days", type=int, default=90, help="回看决策的天数（1–3650）")
    p.add_argument("--window-days", type=int, choices=(1, 7, 30), default=30, help="比较窗口的日历天数")
    p.set_defaults(func=cmd_user_alpha_scoreboard)
    p = sub.add_parser("confirm_position_limits", help="记录券商显示的实际持仓数量、可卖数量和每手数量")
    p.add_argument("symbol")
    p.add_argument("--held-units", required=True, type=float)
    p.add_argument("--sellable-units", required=True, type=float)
    p.add_argument("--lot-size", required=True, type=int)
    p.add_argument("--currency", required=True)
    p.add_argument("--kind", required=True, choices=("equity", "etf"))
    p.add_argument("--observed-at", required=True, type=datetime.fromisoformat, help="观察这些券商数据的时间（含时区）")
    p.set_defaults(func=cmd_confirm_position_limits)

    p = sub.add_parser("decisions",
        help="统一决策视图：决议↔干预↔执行↔结果 join + 采纳率（等价 GET /api/decisions）")
    p.add_argument("--days", type=int, default=90, help="回看天数，默认 90")
    p.add_argument("--symbol", default=None, help="只看某标的（不分大小写）")
    p.add_argument("--verdict", default=None, help="只看某裁决，如 ACCUMULATE / HOLD / TRIM")
    p.add_argument("--limit", type=int, default=20,
                   help="最多列出最近 N 条（summary 仍按全部匹配算），0 = 全部，默认 20")
    p.set_defaults(func=cmd_decisions)

    p = sub.add_parser("explain_decision",
        help="单条决议完整回放：4 角色辩论全文 + CIO memo + path snapshot（等价 MCP explain_decision）")
    p.add_argument("decision_id", help='decisions 返回的 UUID，也接受能唯一定位的旧日期/标的键')
    p.set_defaults(func=cmd_explain_decision)

    p = sub.add_parser("record_execution",
        help="记录某条决议的实际执行声明和原因（等价 POST /api/decisions/execution）")
    p.add_argument("decision_id", help='decisions 返回的 UUID，也接受能唯一定位的旧日期/标的键')
    p.add_argument("--rejected", action="store_true", help="确认本决策未发生交易、维持原仓。只表态拒绝请用 record_feedback")
    p.add_argument("--reason", help="原因（估值过高/资金不足/不同意委员会/...），宿主 Agent 采集")
    p.add_argument("--trade-ids", type=_trade_ids, help="逗号分隔的 trades.db 整数 ID 或 history:<序号>")
    p.add_argument("--reported-fills", type=json.loads, help="自报成交的 JSON 数组，每笔含 side、units、price、currency、fee 和带时区的 executed_at")
    p.add_argument("--fill-status", choices=get_args(FillStatus))
    p.add_argument("--plan-ref", help="用户看到的 user_action_plan 行引用")
    p.add_argument("--context-id")
    p.add_argument("--idempotency-key")
    p.set_defaults(func=cmd_record_execution)
    p = sub.add_parser("record_feedback", help="记录用户对建议的反馈")
    p.add_argument("decision_id", help="decisions 返回的决议 ID")
    p.add_argument("feedback_status", choices=get_args(FeedbackStatus))
    p.add_argument("--reason", choices=get_args(FeedbackReason))
    p.add_argument("--display-confirmed", action=argparse.BooleanOptionalAction, default=None)
    p.add_argument("--plan-ref", help="用户看到的 user_action_plan 行引用")
    p.add_argument("--context-id")
    p.add_argument("--idempotency-key")
    p.set_defaults(func=cmd_record_feedback)
    sub.add_parser("doctor").set_defaults(func=cmd_doctor)

    p = sub.add_parser("init")
    p.add_argument("--from-stdin", action="store_true",
                   help="读 stdin 上的 JSON（Claude 模式），否则走交互 input()")
    p.add_argument("--force", action="store_true",
                   help="user_profile.json 已存在时也覆盖")
    p.add_argument("--allow-llm-origin", metavar="ORIGIN",
                   help="仅授权本次将持仓文本发往指定模型服务（协议、主机、端口）。预览也需授权")
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("history")
    p.add_argument("-n", type=int, default=10)
    p.set_defaults(func=cmd_history)

    p = sub.add_parser("what_if",
        help="P&L 情景模拟（任意 yfinance symbol 涨跌）",
    )
    # 通用参数（推荐）：--symbol + --pct/--price 配对使用
    p.add_argument("--symbol", help="持仓里的 yfinance symbol，如 510300.SS / AAPL / BTC-USD")
    p.add_argument("--pct", type=float, help="该 symbol 涨跌百分比，如 -5 表示跌 5%%")
    p.add_argument("--price", type=float, help="该 symbol 的情景绝对价（与 --pct 二选一）")
    # 旧参数（兼容）：仅对 NDQ.AX 黄金生效
    p.add_argument("--gold-price", type=float, help="兼容旧参数：黄金克价绝对值 CNY/g")
    p.add_argument("--gold-pct", type=float, help="兼容旧参数：黄金涨跌百分比")
    p.add_argument("--ndq-price", type=float, help="兼容旧参数：NDQ.AX 价格 AUD")
    p.add_argument("--ndq-pct", type=float, help="兼容旧参数：NDQ.AX 涨跌百分比")
    p.add_argument("--audcny", type=float, help="情景 AUDCNY 汇率")
    p.set_defaults(func=cmd_what_if)

    p = sub.add_parser("correlate",
        help="跨资产关联分析（任意 yfinance symbol，无金额建议）"
             "—— 用户问'X 和 Y 有啥关联'、'X 趋势像 Y 吗'")
    p.add_argument("--symbols", required=True,
                   help="逗号分隔，至少 2 个，如 'NDQ.AX,0700.HK,510300.SS'")
    p.add_argument("--period", default="6mo",
                   help="yfinance period, e.g. 3mo/6mo/1y/2y，默认 6mo")
    p.add_argument("--with-llm", action="store_true",
                   help="可选：调 DeepSeek 给一句话中文总结（需要 DEEPSEEK_API_KEY）")
    p.set_defaults(func=cmd_correlate)

    p = sub.add_parser("research_bundle", help="发布公共研究整包，或获取已签名的版本并预览账户方案")
    bundle = p.add_subparsers(dest="operation", required=True)
    publish = bundle.add_parser("publish", help="从本地带可得时间的收盘行情归档构建并签名，写入静态发布目录")
    publish.add_argument("archive", type=Path, help="公共资产池与逐条收盘行情的 JSON 归档")
    publish.add_argument("--version", required=True, help="资产池内唯一的不可变发布版本")
    publish.add_argument("--author", required=True, help="研究包作者标识")
    publish.add_argument("--expires-at", required=True, help="含时区的 ISO 8601 失效时刻")
    publish.add_argument("--signing-key", type=Path, required=True, help="本地未加密的 Ed25519 PKCS#8 PEM 私钥文件")
    publish.add_argument("--output-dir", type=Path, required=True, help="静态发布目录，写入 <资产池>/<版本>.json")
    publish.add_argument("--model", action="append", choices=PRICE_MODELS,
                         help="可重复指定价格模型，第一个模型提供签名包的 return_distribution 字段")
    fetch = bundle.add_parser("get", help="下载指定投资范围和版本的整包，输出不可变引用")
    fetch.add_argument("universe_id")
    fetch.add_argument("version")
    resolve = bundle.add_parser("resolve", help="按用途解析已缓存的签名包")
    resolve.add_argument("bundle_ref", type=Path, help="get 输出的 JSON 引用文件")
    resolve.add_argument("--use", choices=["audit", "evaluate", "advice"], required=True)
    preview = bundle.add_parser("preview", help="使用 advice 视图、本地账户快照和用户约束生成只读方案")
    preview.add_argument("bundle_ref", type=Path)
    preview.add_argument("account_snapshot", type=Path)
    preview.add_argument("user_policy", type=Path)
    for operation in (publish, fetch, resolve, preview):
        operation.add_argument("--as-of", required=True, type=datetime.fromisoformat,
                               help="含时区的 ISO 8601 研究时点")
        operation.set_defaults(func=cmd_research_bundle)

    p = sub.add_parser("research-cache", help="预热、导出和合并共享的 Chronos-Bolt 研究缓存")
    cache = p.add_subparsers(dest="operation", required=True)
    warm = cache.add_parser("warm", help="按最新已收盘日线填充 Chronos-Bolt 区间")
    warm.add_argument("--symbols", nargs="+", metavar="SYMBOL", help="空格分隔的标的代码")
    warm.add_argument("--preset", choices=["core50"], help="加入 50 个常用上市标的")
    warm.add_argument("--device", choices=["auto", "cpu", "cuda"], default="cpu", help="推理设备，默认 cpu")
    warm.add_argument("--export-dir", type=Path, help="预热后将所选标的的有效记录导出到此目录")
    warm.add_argument("--allow-partial", action="store_true", help="当部分标的不可用时仍允许导出")
    warm.set_defaults(func=cmd_warm_research_cache)
    export = cache.add_parser("export", help="导出当前有效的 Chronos-Bolt 记录和校验清单")
    export.add_argument("--out-dir", type=Path, required=True, help="导出目录")
    export.add_argument("--symbols", nargs="+", metavar="SYMBOL", help="仅导出指定标的")
    export.set_defaults(func=cmd_export_research_cache)
    merge = cache.add_parser("merge", help="校验导出文件并原子合入 Chronos-Bolt 记录")
    merge.add_argument("input_dir", type=Path, help="包含导出文件的目录")
    merge.add_argument("--allowed-symbols", nargs="+", metavar="SYMBOL", help="允许导入的标的白名单")
    merge.set_defaults(func=cmd_merge_research_cache)

    p = sub.add_parser("prepare_committee")
    p.add_argument("symbol")
    p.add_argument("--provider", default="agent")
    p.add_argument("--model", default="")
    p.add_argument("--research-bundle-ref", type=Path, help="本机 research_bundle get 输出的 JSON 引用文件")
    p.add_argument("--jawz-as-of", metavar="YYYY-MM-DD",
                   help="本地准备委员会时附上指定日期的 Jawz 宏观状态。委员会行情仍取当前原生数据源")
    p.set_defaults(func=cmd_prepare_committee)

    p = sub.add_parser("save_committee")
    p.add_argument("--reasoning-review-file",help="提交第一次收卷返回的核验请求所对应的独立JSON，不改原始transcript")
    p.add_argument("symbol")
    p.add_argument("--context-id", default="", help="本次 prepare 返回的 context_id；禁止按标的猜最近一次输入")
    p.add_argument(
        "--provider", default=None,
        help="实际扮演 4 角色的 agent 品牌（claude/hermes/...），写进 transcript "
             "**Provider** 行。不传默认 claude（历史兼容）。",
    )
    p.add_argument(
        "--model", default=None,
        help="实际扮演 4 角色的模型名（如 claude-haiku-5-5），写进 Input Health 的 model，"
             "复盘按 provider:model 分桶。host 应该传；不传记 unknown。",
    )
    p.set_defaults(func=cmd_save_committee)

    p = sub.add_parser(
        "run_committee",
        help="Direct 路径：调 DeepSeek 一键跑完委员会（任意 agent 可用，"
             "不依赖 Claude Code 的 Agent 工具）。需要 DEEPSEEK_API_KEY。",
    )
    p.add_argument("symbol")
    p.add_argument("--research-bundle-ref", type=Path, help="本机 research_bundle get 输出的 JSON 引用文件")
    p.add_argument(
        "--force", action="store_true",
        help="即使今天已经跑过也重新跑（默认会读 cache 不重复消耗 token）",
    )
    p.add_argument(
        "--max-rounds", type=int, default=1, dest="max_rounds",
        help="辩论总轮数上限（含 Round 1），默认 1 = 只跑 Round 1、不做 cross-challenge（同 daily_report cron）",
    )
    p.set_defaults(func=cmd_run_committee)

    p = sub.add_parser(
        "daily_report",
        help="完整日报管道（多资产委员会+Gemini 第二意见+翻译官+纪律台账），stdout "
             "输出邮件同款 markdown，不发邮件——宿主 agent 侧 cron 原样投递用。"
             "需要 DEEPSEEK_API_KEY。",
    )
    p.add_argument("--only-actionable", action="store_true", help="普通全 HOLD 日报静默；质量告警和失败仍输出")
    p.set_defaults(func=cmd_daily_report)
    from openinvest.skill_cmds.committee_cmds import cmd_quality_status
    sub.add_parser("quality_status", help="查看独立质量告警、洞察资格和学习发布门禁").set_defaults(func=cmd_quality_status)
    p=sub.add_parser('operational_reconcile',help='核对有原件哈希绑定的运维处置；默认只预览，不授予来源或学习资格')
    p.add_argument('--plan-file',required=True)
    p.add_argument('--apply',action='store_true')
    p.add_argument('--operator')
    p.add_argument('--bootstrap-dispatches',action='store_true',help='核对旧确认派发的精确输入版本，绑定相同原文原因，绝不宣称分析已完成')
    p.set_defaults(func=cmd_operational_reconcile)

    sub.add_parser(
        "autopilot_daily",
        help="模拟账户一站式日流程：daily_report(不发邮件) → paper_autopilot(按当日裁决模拟成交，"
             "需 autopilot.enabled) → verdict_review。给独立 INVEST_HOME 的 cron 用；输出 JSON。",
    ).set_defaults(func=cmd_autopilot_daily)

    p = sub.add_parser(
        "ibkr_autopilot",
        help="盈透实盘 autopilot（**下真单**，需 ibkr.enabled；ibkr.dry_run 默认只试算）。"
             "pick=LLM 选 ≤5 只美股/ETF 写进 target_assets（周一）；decide=LLM 参考委员会裁决定当日订单；"
             "submit=按当日订单挂限价单；reconcile=收盘后按成交记账 + 对账；"
             "daily=pick→daily_report(不发邮件)→decide→submit→verdict_review；committee=只跑委员会日报；"
             "status/news/brief=只读（常驻会话用 brief 看上下文，pick --picks / decide --orders 交自己写的 JSON）。"
             "给独立盈透 INVEST_HOME 的 cron 用；输出 JSON。",
    )
    p.add_argument("phase", choices=["pick", "decide", "submit", "reconcile", "daily", "committee", "status",
                                      "news", "news_check", "brief"])
    p.add_argument("--force", action="store_true", help="pick 不等周一，现在就重选名单")
    p.add_argument("--picks", help='pick：常驻会话自己写的名单 JSON {"picks":[{"symbol","why"}],"note"}（不调 LLM）')
    p.add_argument("--orders", help='decide：常驻会话自己写的订单 JSON {"orders":[{"symbol","side","usd","why"}],"note"}（不调 LLM）')
    p.add_argument("--orders-file", help="decide：从文件读订单 JSON（常驻会话推荐，免 shell 引号）")
    p.add_argument("--picks-file", help="pick：从文件读名单 JSON")
    p.add_argument("--batch", type=int, default=1, help="decide / submit 批次：1=当天第一批，2,3…=追加（上限 ibkr.max_batches_per_day，默认 4）")
    p.add_argument("--kind", choices=["decide", "pick"], default="decide", help="brief：看哪一步的上下文")
    p.add_argument("--symbols", help="news：逗号分隔的标的（默认名单 + 持仓 + SPY）")
    p.add_argument("--days", type=int, default=2, help="news：回看天数")
    p.add_argument("--article", help="news：PROVIDER:ID 取一篇正文")
    p.set_defaults(func=cmd_ibkr_autopilot)

    # ============ 写操作子命令（Agent 用） ============
    p = sub.add_parser("deposit", help="存入现金（任意币种）")
    p.add_argument("--currency", "-c", required=True, help="币种 (CNY/AUD/USD/HKD/...)")
    p.add_argument("--amount", "-a", type=float, required=True, help="存入金额（正数）")
    _add_idempotency_key(p)
    p.set_defaults(func=cmd_deposit)

    p = sub.add_parser("withdraw", help="取出现金（任意币种），余额不足报错")
    p.add_argument("--currency", "-c", required=True, help="币种")
    p.add_argument("--amount", "-a", type=float, required=True, help="取出金额（正数）")
    _add_idempotency_key(p)
    p.set_defaults(func=cmd_withdraw)

    p = sub.add_parser("buy", help="加仓 / 建新仓（已有 symbol → 加权平均成本；新 → 建仓）")
    p.add_argument("--symbol", required=True,
                   help="yfinance symbol（如 510300.SS / AAPL / BTC-USD）。黄金 GC=F 必须按 人民币/克 记："
                        "-c CNY --kind metal --unit-label 克，price = CNY/克，其余口径会被拒绝")
    p.add_argument("--units", type=float, required=True, help="买入数量（黄金 = 克数）")
    p.add_argument("--price", type=float, required=True, help="单价（与 currency 同币种；黄金 = CNY/克）")
    p.add_argument("--currency", "-c", default=None,
                   help="计价币种；不填 = 已有持仓沿用其币种、新建仓 CNY；与已有持仓币种不一致会报错；GC=F 只接受 CNY")
    p.add_argument("--kind", choices=["equity", "etf", "metal", "crypto", "bond", "fund", "other"],
                   default="equity", help="资产类型，默认 equity")
    p.add_argument("--unit-label", default="股", help="单位（股/克/oz/coin），默认 '股'")
    p.add_argument("--existing-position", action="store_true",
                   help="补录用系统前就持有的仓位：不扣现金（funding_source=external_funding，"
                        "history source 带 ':existing_position'）")
    _add_idempotency_key(p)
    p.set_defaults(func=cmd_buy)

    p = sub.add_parser("sell", help="减仓（units 减，cost_avg 不变，按 holding 的 cost_currency 还现金）")
    p.add_argument("--symbol", required=True)
    p.add_argument("--units", type=float, required=True, help="卖出数量")
    p.add_argument("--price", type=float, required=True, help="卖出单价")
    _add_idempotency_key(p)
    p.set_defaults(func=cmd_sell)

    def _activity_flags(p: argparse.ArgumentParser) -> None:
        p.add_argument("--trade-date", default=None, metavar="YYYY-MM-DD",
                       help="发生日（分红到账日 / 除权日…），缺省今天；账户业绩按它入账，补记历史请传真实日期")
        p.add_argument("--note", default=None, help="备注")
        _add_idempotency_key(p)

    p = sub.add_parser("record_dividend",
        help="记分红（现金 +税后净额，持仓不变；--reinvest = DRIP 再买入）或利息（--kind interest）。内部流，不算外部现金流")
    p.add_argument("--kind", choices=["dividend", "interest"], default="dividend", help="dividend（默认）或 interest（货币基金 / 现金利息）")
    p.add_argument("--symbol", default=None, help="标的（分红必填；利息可空 = 账户级）")
    p.add_argument("--amount", "-a", type=float, required=True, help="税前总额（利息 = 到账金额），> 0")
    p.add_argument("--currency", "-c", required=True, help="现金到账币种")
    p.add_argument("--tax-withheld", type=float, default=0.0, help="已被预扣的税（现金只记 amount − 此值），默认 0")
    p.add_argument("--reinvest", action="store_true", help="DRIP：把净额再买入该标的（追加一条 source=drip 的 buy）")
    p.add_argument("--reinvest-price", type=float, default=None,
                   help="再投资单价；不填取行情库当日原始收盘价（需先 backfill_raw_close）")
    _activity_flags(p)
    p.set_defaults(func=cmd_record_dividend)

    p = sub.add_parser("record_fee", help="记费用（--kind fee）或税（--kind tax）：现金 −金额，账户成本，不算外部现金流")
    p.add_argument("--kind", choices=["fee", "tax"], default="fee", help="fee（默认）或 tax（红利税补缴等）")
    p.add_argument("--symbol", default=None, help="可空 = 账户级")
    p.add_argument("--amount", "-a", type=float, required=True, help="金额（正数），> 0")
    p.add_argument("--currency", "-c", required=True, help="币种")
    _activity_flags(p)
    p.set_defaults(func=cmd_record_fee)

    p = sub.add_parser("record_split", help="记拆股 / 并股：units × ratio、avg_cost ÷ ratio，现金不变")
    p.add_argument("--symbol", required=True)
    p.add_argument("--ratio", type=float, required=True, help="新 / 旧：10 拆 1 → 10；10 合 1 → 0.1")
    p.add_argument("--ledger-only", action="store_true",
                   help="只补流水、不动快照份数 / 成本：快照已经是拆股后口径时用（手动改过份数；或除权日之后的买卖已按拆股后口径记）。"
                        "账本里有该标的在除权日当天或之后的份数变动而不加它 → 拒绝")
    _activity_flags(p)
    p.set_defaults(func=cmd_record_split)

    p = sub.add_parser("record_return_of_capital", help="记退回本金：现金 +金额，avg_cost 降低 金额/持仓量（不是收益）")
    p.add_argument("--symbol", required=True)
    p.add_argument("--amount", "-a", type=float, required=True, help="金额，> 0")
    p.add_argument("--currency", "-c", required=True, help="币种（须同持仓计价币种）")
    _activity_flags(p)
    p.set_defaults(func=cmd_record_return_of_capital)

    p = sub.add_parser('record_balance_observation',help='记录原始余额观察：市值/原生数量/每单位平均成本分开，不反推旧成交')
    p.add_argument('--reference-symbol',required=True)
    p.add_argument('--as-of',required=True,help='余额所对应的带时区ISO时刻，不是今天读到消息的时刻')
    group=p.add_mutually_exclusive_group(required=True)
    group.add_argument('--source-text');group.add_argument('--source-text-file')
    p.add_argument('--source-locator',required=True)
    p.add_argument('--idempotency-key',required=True)
    p.add_argument('--reported-value',type=float);p.add_argument('--value-currency')
    p.add_argument('--reported-quantity',type=float);p.add_argument('--quantity-unit');p.add_argument('--native-instrument')
    p.add_argument('--reported-cost',type=float,help='原生每单位平均成本；不是总成本，不按份额或代理价格推算')
    p.add_argument('--cost-currency')
    p.set_defaults(func=cmd_record_balance_observation)

    p = sub.add_parser("place_fund_order",
        help="场外基金申购第一段：现金 −金额，订单记在途（总资产按面值含它，不会假跌）；份额等定价日净值公布后确认。"
             "预计确认日按周一到周五估计、延迟按基金类型（QDII / FOF 更慢）")
    p.add_argument("--symbol", required=True, help="FUND:<六位代码>（裸六位也认）")
    p.add_argument("--amount", "-a", type=float, required=True, help="申购金额（人民币，现在就扣现金），> 0")
    p.add_argument("--currency", "-c", default="CNY", help="币种，场外基金 = CNY（默认）")
    p.add_argument("--order-ts", default=None, metavar="ISO",
                   help="下单时刻，北京时间 ISO（如 2026-10-19T14:30:00），缺省现在；15:00 前按当日净值、之后按下一交易日。补记请传真实时刻")
    p.add_argument("--note", default=None, help="备注")
    _add_idempotency_key(p)
    p.set_defaults(func=cmd_place_fund_order)

    p = sub.add_parser("confirm_fund_order",
        help="场外基金申购第二段：在途单按定价日净值换成份额（fund_confirm job 每晚自动做；手动用于填净值 / 申购费 / 提前确认）。"
             "已确认的重复调用返回 already_confirmed，不重复入账；净值没公布返回 pending_nav")
    p.add_argument("--order-id", required=True, help="place_fund_order 返回的 order_id（status 的 pending_fund_orders 里也有）")
    p.add_argument("--nav", type=float, default=None, help="确认用的单位净值；不填取定价日已公布的净值")
    p.add_argument("--fee", type=float, default=None, help="实际申购费；未知则省略，真实零费用显式填 0。没有实际 NAV 和费用时只记录投影")
    p.set_defaults(func=cmd_confirm_fund_order)

    p = sub.add_parser("cancel_fund_order",
        help="撤销在途申购单（券商侧没成交 / 你撤了单）：金额退回现金。只有在途的能撤，已确认的拒绝（要卖用 sell）")
    p.add_argument("--order-id", required=True, help="在途单的 order_id")
    p.set_defaults(func=cmd_cancel_fund_order)

    p = sub.add_parser("delete_holding", help="删除持仓行（units 必须 0 或加 --force）")
    p.add_argument("--symbol", required=True)
    p.add_argument("--force", action="store_true", help="units > 0 也强删")
    p.set_defaults(func=cmd_delete_holding)

    # ---- strategy 写操作（issue #179：读写对等，与 MCP 工具同名同语义）----
    p = sub.add_parser("set_allocations", help="改股票/现金目标配比（两者和必须 ≈1）和/或按标的的目标权重 --target-pct、报警线 --alert")
    p.add_argument("--stock", type=float, default=None, help="股票目标比例 0~1（与 --cash 一起传）")
    p.add_argument("--action-plan-policy", type=Path, help="替换方案约束与已确认的券商比例费用（JSON 文件）")
    p.add_argument("--cash", type=float, default=None, help="现金目标比例 0~1（与 --stock 一起传）")
    p.add_argument("--target-pct", action="append", metavar="SYMBOL=PCT", default=None,
                   help="按标的设目标权重（占总资产的 0~1 小数，可重复，如 --target-pct 510300.SS=0.3；"
                        "SYMBOL=none 清掉）。symbol 须已在跟踪列表；各标的之和 ≤ 股票目标")
    p.add_argument("--alert", action="append", metavar="SYMBOL:RULE=VALUE", default=None,
                   help="按标的设报警线（可重复，如 --alert GC=F:price_below=900 --alert GC=F:day_drop_pct=2）。"
                        "RULE ∈ price_above / price_below / day_drop_pct / day_rise_pct / drawdown_from_cost_pct；"
                        "*_pct 是百分点（3 = 3%%）。SYMBOL:RULE=none 清掉这一条，SYMBOL=none 清空该标的全部。"
                        "只有服务端设了 INVEST_EVENT_ALERT=1 才会真发出去")
    p.set_defaults(func=cmd_set_allocations)

    p = sub.add_parser(
        "track_asset",
        help="跟踪标的（upsert 幂等：不存在新建 / 已存在只更新传入字段）。新建不带 --max-single-invest-cny 时沿用策略的单次入场上限",
    )
    p.add_argument("--symbol", required=True, help="yfinance symbol（如 AAPL / GC=F / 510300.SS）")
    p.add_argument("--display-name", default=None, help="人类可读名")
    p.add_argument("--channel", default=None, help="交易渠道（如 CommSec / 浙商积存金）")
    p.add_argument("--max-single-invest-cny", type=float, default=None,
                   help="单笔投入上限 CNY（0~1,000,000；新建必填）")
    p.add_argument("--price-offset-pct", type=float, default=None, help="报价偏移 -0.1~0.1")
    p.add_argument("--sell-fee-pct", type=float, default=None, help="卖出费率 0~0.05")
    p.add_argument("--target-pct", type=float, default=None,
                   help="目标权重（占总资产的 0~1 小数，0.3 = 30%%）；rebalance_plan 读它。各标的之和须 ≤ 股票目标，"
                        "超了拒绝并报出当前合计")
    p.add_argument("--alert-price-above", type=float, default=None, help="价格线：现价 ≥ 该价时报警（口径同 status 的 current_price）")
    p.add_argument("--alert-price-below", type=float, default=None, help="价格线：现价 ≤ 该价时报警（须小于 --alert-price-above）")
    p.add_argument("--alert-day-drop-pct", type=float, default=None, help="最新日线跌幅（相对前收）达到该百分点时报警（3 = 3%%；每个交易日只报一次）")
    p.add_argument("--alert-day-rise-pct", type=float, default=None, help="最新日线涨幅（相对前收）达到该百分点时报警（3 = 3%%；每个交易日只报一次）")
    p.add_argument("--alert-drawdown-from-cost-pct", type=float, default=None,
                   help="持仓较成本浮亏达到该百分点时报警（10 = 10%%；仅持有的标的）。清除某条用 set_allocations --alert SYMBOL:RULE=none；"
                        "报警只有服务端设了 INVEST_EVENT_ALERT=1 才会真发出去")
    p.set_defaults(func=cmd_track_asset)

    p = sub.add_parser("untrack_asset", help="移除跟踪标的（允许删到空列表）")
    p.add_argument("--symbol", required=True)
    p.set_defaults(func=cmd_untrack_asset)

    p = sub.add_parser(
        "rebalance_plan",
        help="再平衡清单：对照 strategy.md 的目标配置，算该买 / 卖多少（按整手；只出清单不下单，由你执行）",
    )
    p.add_argument("--mode", choices=["cash_only", "sell_to_rebalance", "hybrid"], default="hybrid",
                   help="cash_only 只用多余现金买、从不卖；hybrid（默认）先用现金、不够才卖超配；"
                        "sell_to_rebalance 超配一律卖回目标")
    p.add_argument("--band-pct", dest="band_pct", type=float, default=5.0,
                   help="漂移带（百分点，默认 5）：偏离目标不超过它就不动")
    p.add_argument("--target-vol", type=float, default=argparse.SUPPRESS,
                   help="按当前组合缩放至目标年化波动率（如 0.10），需传 --fee-bps")
    p.add_argument("--fee-bps", type=float, default=argparse.SUPPRESS,
                   help="每笔买卖的估计费率（基点，10 表示 0.1%%），已知免佣可填 0")
    p.add_argument("--frequency", choices=["daily", "weekly"], default=argparse.SUPPRESS,
                   help="组合风险收益区间，默认日频")
    p.add_argument("--shrinkage", type=float, default=argparse.SUPPRESS,
                   help="协方差向对角线收缩的比例，默认 0（样本协方差）")
    p.set_defaults(func=cmd_rebalance_plan)

    p = sub.add_parser(
        "import",
        help="自由文本/CSV 持仓描述 → LLM 解析成结构化持仓。默认只预览，--commit 才落盘（非破坏）。",
    )
    p.add_argument("--file", help="读文件（CSV/txt）")
    p.add_argument("--text", help="直接给文本（与 --file 二选一；都不给则读 stdin）")
    p.add_argument("--commit", action="store_true",
                   help="非破坏写入（只加新 symbol、cash 只填当前为 0 的币种）；默认只预览")
    p.add_argument("--allow-llm-origin", metavar="ORIGIN",
                   help="仅授权本次将持仓文本发往指定模型服务（协议、主机、端口）。预览也需授权")
    p.set_defaults(func=cmd_import_holdings)

    p = sub.add_parser(
        "ingest_event",
        help="把 agent 搜到的新闻投喂进事件账本（归一化+判级+入库，幂等；需后端 LLM key）",
    )
    p.add_argument("--title", required=True)
    p.add_argument("--url", required=True)
    p.add_argument("--snippet", help="摘要（可选，给归一化 LLM 更多上下文）")
    p.add_argument("--source", help="来源标注（如 caixin / 你的搜索渠道），入库为 agent:<source>")
    p.add_argument("--ts", help="事件时间 ISO 8601（可选）")
    p.add_argument("--ingested-by", dest="ingested_by", default="host-agent",
                   help="喂料 agent 身份（溯源，落 events.ingested_by；区别于 --source=新闻来源）")
    p.add_argument("--claim", help="你自己写的一句话事实（带上它 + --stance + --severity 就不需要后端模型）")
    p.add_argument("--stance", choices=["risk", "opportunity", "neutral"])
    p.add_argument("--severity", choices=["low", "mid", "high"])
    p.add_argument("--event-type", dest="event_type")
    p.add_argument("--symbols", help="受影响的 ticker，逗号分隔（如 GC=F,NDQ.AX）")
    p.add_argument("--entities", help="关键实体，逗号分隔")
    p.add_argument("--source-snapshot-id",help="绑定 pending_news 的原始来源快照，不改写原文")
    p.add_argument("--release-comparison", type=json.loads, metavar="JSON",
                   help="随 --claim 提交同口径实际值、发布前预期及逐字引文，可另附发行人指引对照")
    p.set_defaults(func=cmd_ingest_event)

    p = sub.add_parser("pending_news",
                       help="agent 模式：后端抓到但没归一化的新闻（等你结构化后 ingest_event）")
    p.add_argument("--limit", type=int, default=30)
    p.add_argument("--dismiss", nargs="*", default=[], metavar="URL", help="判定无关的 url，不再出现")
    p.add_argument("--dismiss-source-ids",nargs="*",default=[],help="仅略过已审核的来源版本，更正仍可进入待办")
    p.add_argument("--include-expired",action="store_true",help="查看仍未处理的过期来源，供核对恢复")
    p.add_argument("--dismiss-expired",action="store_true",help="批量结清已过期的待处理新闻快照并写审计回执（不动 48h 内活跃项）")
    p.add_argument("--older-than-hours",type=float,default=48.0,help="与 --dismiss-expired 配合，只结清早于该小时数的过期项（最少 48）")
    p.add_argument("--reason",default="expired_backlog_cleanup",help="与 --dismiss-expired 配合的审计原因")
    p.add_argument("--operator",default="operator",help="与 --dismiss-expired 配合的操作者标识")
    p.add_argument("--dry-run",action="store_true",help="与 --dismiss-expired 配合，仅预览数量不落盘")
    p.set_defaults(func=cmd_pending_news)

    p=sub.add_parser("collect_news",help="保存原始新闻快照与逐来源覆盖水位，不调用模型")
    p.add_argument("--since",help="首次运行的显式起点，ISO时间须含时区")
    p.add_argument("--overlap-hours",type=float,default=24)
    p.add_argument("--max-pages",type=int,default=20)
    p.add_argument("--max-seconds",type=float,default=90)
    p.add_argument("--inspect-pending",action="store_true",help="只读列举待核对的原始来源候选，不抓取")
    p.set_defaults(func=cmd_collect_news)

    p=sub.add_parser("event_history",help="只读核对当前合格事件和来源，不作为去重否决或扫描水位")
    p.add_argument("--hours",type=int,default=48)
    p.add_argument("--limit",type=int,default=100)
    p.set_defaults(func=cmd_event_history)
    p=sub.add_parser("source_snapshot",help="只读查询本实例某一版本的原始来源与采集凭证，不授予学习资格")
    p.add_argument("snapshot_id")
    p.set_defaults(func=cmd_source_snapshot)

    p=sub.add_parser("committee_review",help="只读取回本实例已保存的完整原提案与绑定核验请求，不重新生成委员会")
    p.add_argument("context_id")
    p.set_defaults(func=cmd_committee_review)

    p = sub.add_parser("pending_committees",
                       help="agent 模式：事件 / 价格触发、等你跑的委员会重跑请求")
    p.set_defaults(func=cmd_pending_committees)

    p = sub.add_parser(
        "news_sources",
        help="新闻源清单：默认列出（默认+额外）；--add NAME URL 加源（live probe 校验）；--remove NAME_OR_URL 删额外源",
    )
    p.add_argument("--add", nargs=2, metavar=("NAME", "URL"))
    p.add_argument("--remove", metavar="NAME_OR_URL")
    p.set_defaults(func=cmd_news_sources)

    p = sub.add_parser(
        "event_check",
        help="事件层（第一层）—— 拉多源新闻 / 归一化 / 入库 / 触发委员会 + 邮件。"
             "默认 dry-run（只入库，不发邮件不触委员会）。"
             "--live 才真发；--recall SYM 测 RAG 召回。",
    )
    p.add_argument("--live", action="store_true",
                   help="真发邮件 + POST /api/committee/run。不加这个默认 dry-run。")
    p.add_argument("--recall", metavar="SYMBOL",
                   help="只测 event_store.recall(SYMBOL)，不抓新源")
    p.set_defaults(func=cmd_event_check)

    p = sub.add_parser(
        "kb",
        help="OKF 知识库 Wiki（memory/kb/）：export 编译 / sync qmd 索引 / search 检索 / ingest 入库 / lint 校验",
    )
    kb_sub = p.add_subparsers(dest="kb_action", required=True)
    kb_exp = kb_sub.add_parser("export", help="将 ledger / decisions / reviews / interventions 编译进 memory/kb/")
    kb_exp.add_argument("--include-unverified", action="store_true", help="包含 audit_only 未认证准确率页")
    kb_exp.set_defaults(func=cmd_kb)

    kb_sync = kb_sub.add_parser("sync", help="用 qmd 建立/更新 memory/kb/ 索引（未安装时返回提示）")
    kb_sync.add_argument("--embed", action="store_true", help="同步运行 qmd embed 生成向量")
    kb_sync.set_defaults(func=cmd_kb)

    kb_search = kb_sub.add_parser("search", help="混合检索知识库 Wiki（支持角色隔离）")
    kb_search.add_argument("query", help="检索关键词")
    kb_search.add_argument("--symbol", dest="symbols", action="append", help="按标的过滤（可多次传入）")
    kb_search.add_argument("--role", choices=["macro", "quant", "risk", "cio"], help="按 4 角色隔离视图过滤")
    kb_search.add_argument("--top-k", type=int, help="返回条数上限")
    kb_search.add_argument("--no-qmd", action="store_true", help="跳过 qmd CLI，仅用本地确定性打分")
    kb_search.set_defaults(func=cmd_kb)

    kb_ing = kb_sub.add_parser("ingest", help="将研报/主题笔记/复盘教训写入 memory/kb/")
    kb_ing.add_argument("--title", required=True, help="页面标题")
    kb_ing.add_argument("--content", help="正文 Markdown 内容")
    kb_ing.add_argument("--file", help="从本地文件读取正文 Markdown")
    kb_ing.add_argument("--doc-type", default="kb-report",
                        choices=["kb-ticker", "kb-accuracy", "kb-lesson", "kb-report", "kb-theme"])
    kb_ing.add_argument("--symbol", dest="symbols", action="append", help="关联标的（可多次传入）")
    kb_ing.add_argument("--tag", dest="tags", action="append", help="标签（可多次传入）")
    kb_ing.add_argument("--visibility", default="public_asset",
                        choices=["public_macro", "public_asset", "private_portfolio"])
    kb_ing.add_argument("--published-at", help="发布时间（ISO 8601）")
    kb_ing.add_argument("--source-url", default="", help="来源 URL")
    kb_ing.set_defaults(func=cmd_kb)

    kb_lint = kb_sub.add_parser("lint", help="校验 memory/kb/ 的 OKF frontmatter 与链接完整性")
    kb_lint.set_defaults(func=cmd_kb)

    p = sub.add_parser(
        "radar",
        help="TrendRadar 热点雷达只读适配：brief 聚合+私库交叉打分 / status 查看配置与数据源状态",
    )
    radar_sub = p.add_subparsers(dest="radar_action", required=True)
    r_brief = radar_sub.add_parser("brief", help="拉取 TrendRadar + calendar.yml 热点简报并按需私库打分")
    r_brief.add_argument("--symbol", dest="symbols", action="append", help="按标的过滤（可多次传入）")
    r_brief.add_argument("--role", choices=["macro", "quant", "risk", "cio"], help="按 4 角色隔离视图过滤")
    r_brief.add_argument("--public-only", action="store_true", help="跳过私库持仓/策略交叉打分")
    r_brief.add_argument("--window-hours", type=int, help="回看时间窗口（小时）")
    r_brief.add_argument("--top-k", type=int, help="返回主题上限")
    r_brief.add_argument("--trendradar-path", help="覆盖 TrendRadar SQLite 路径或目录")
    r_brief.set_defaults(func=cmd_radar)

    r_status = radar_sub.add_parser("status", help="查看 intel 配置、TrendRadar DB 与 qmd 状态")
    r_status.set_defaults(func=cmd_radar)

    p = sub.add_parser(
        "discover-supply-chain",
        help="从 SEC 公告发现供应链主题关联标的（需配置 OPENINVEST_SEC_USER_AGENT）",
        description="按 SEC EDGAR Fair Access 要求设置 OPENINVEST_SEC_USER_AGENT，"
                    "使用可打印 ASCII，包含应用标识和实际可联系的邮箱。",
    )
    p.add_argument("theme", help='例如 "800G optical transceiver" 或 "900MHz spectrum"')
    p.add_argument("--exclude-watchlist", action=argparse.BooleanOptionalAction, default=True,
                   help="实时查询默认排除当前持仓与关注标的。历史查询不读取当前账本，结果注明未过滤。")
    p.add_argument("--max-candidates", type=int, default=10, help="候选上限（1–25）")
    p.add_argument("--as-of", help="美东公告日（YYYY-MM-DD，含当日）或带时区的 ISO 时间戳（仅已结束的美东公告日）")
    p.add_argument("--json", action="store_true", dest=argparse.SUPPRESS, help="输出 JSON（默认）")
    p.set_defaults(func=cmd_discover_supply_chain)

    p = sub.add_parser("import-form4", help="导入 Form 4，只有 --from-sec 联网，不访问账本")
    inputs = p.add_mutually_exclusive_group(required=True)
    inputs.add_argument("file", nargs="?", help="本地 JSONL，每行包括 accession、filed_at 和 xml")
    inputs.add_argument("--edgar", metavar="FILE", help="本地 EDGAR 完整申报 .txt")
    inputs.add_argument("--from-sec", nargs=2, metavar=("CIK", "ACCESSION"),
                        help="从 SEC 获取一份完整申报，需配置 OPENINVEST_SEC_USER_AGENT")
    p.add_argument("--filed-at", help="导入完整申报时必填，已核实的公开时间，须带时区")
    p.set_defaults(func=cmd_import_form4)

    p = sub.add_parser("scan-form4", help="按美东申报日扫描 SEC 全市场 Form 4，默认筛选 3 亿至 100 亿美元（不含上限）")
    p.add_argument("day", help="已结束的美东申报日 YYYY-MM-DD")
    source = p.add_mutually_exclusive_group()
    source.add_argument("--index", help="本地 EDGAR master 日索引，与 --filings-dir 配套，默认按实际观测时间")
    source.add_argument("--index-archive", help="离线核对 YYYY-MM-DD.idx.gz 和同名 .idx.json，按日索引时间保守回放")
    p.add_argument("--filings-dir", help="存放完整申报的本地目录，每个编号只能有一个 .txt 或 .txt.gz 文件")
    p.add_argument("--filed-times", help="已核实的公开时间 JSONL，每行含 accession、filed_at")
    p.add_argument("--limit", type=int, help="本轮最多尝试的未处理申报数，默认处理整个索引")
    p.add_argument("--as-of", help="用于查询本地候选的带时区截止时间，禁止实时补价")
    price = p.add_mutually_exclusive_group()
    price.add_argument("--caps", help="本地历史市值快照 JSONL，必须标明 USD、观测时刻和来源")
    price.add_argument("--refresh-caps", action="store_true", help="核对当前 SEC 代码归属后用 yfinance 查询候选市值")
    p.add_argument("--min-cap-usd", type=int, help="市值下限（含，默认 300000000）")
    p.add_argument("--max-cap-usd", type=int, help="市值上限（不含，默认 10000000000）")
    p.set_defaults(func=cmd_scan_form4)

    p = sub.add_parser("backfill-form4", help="从本地 SEC 季度 ZIP 和公开时间证据回填历史买入")
    p.add_argument("quarters", nargs="+", metavar="ZIP", help="SEC 季度 Form 3/4/5 原始 ZIP，可指定多个")
    p.add_argument("--start", required=True, help="起始申报日 YYYY-MM-DD，建议包含预热期")
    p.add_argument("--end", required=True, help="结束申报日（含）")
    p.add_argument("--filed-times", help="已核实的首次公开时刻 JSONL，每行含 accession 和 filed_at")
    p.add_argument("--index-dir", help="本地日索引和修改时间回执目录，仅用于保守的日频回放")
    p.add_argument("--filings-dir", help="核对完整申报原件，按编号读取 .txt 或 .txt.gz，缺少原件不入库")
    p.add_argument("--plan-originals", action="store_true", help="只输出待核对的原件编号和 SEC 地址，不联网、不写库")
    p.set_defaults(func=cmd_backfill_form4)

    p = sub.add_parser("backtest-form4", help="离线计算集中买入后 30/90 个日历日相对基准的超额收益")
    p.add_argument("--start", required=True, help="首个信号日（美东 YYYY-MM-DD）")
    p.add_argument("--end", required=True, help="最后信号日（含）")
    p.add_argument("--as-of", required=True, help="收益结算截止日（已结束的美东日期）")
    p.add_argument("--sessions", required=True, help="完整美股交易日历，每行一个日期")
    p.add_argument("--prices", required=True, help="本地美元复权收盘价 CSV，基准留空发行人 CIK")
    p.add_argument("--benchmark", default="IWM", help="基准代码，默认 IWM")
    sizing = p.add_mutually_exclusive_group(required=True)
    sizing.add_argument("--caps", help="历史时点市值 JSONL")
    sizing.add_argument("--all-caps", action="store_true", help="不限制市值，仅用于对照")
    p.add_argument("--min-cap-usd", type=int, help="美元市值下限（含）")
    p.add_argument("--max-cap-usd", type=int, help="美元市值上限（不含）")
    p.add_argument("--window-days", type=int, default=7)
    p.add_argument("--min-score", type=int, default=2)
    p.add_argument("--allow-index-times", action="store_true", help="允许按 SEC 日索引时间回放，默认仅用核实的公开时间")
    p.add_argument("--common-stock-originals", help="按原件中明确的普通股名称重算买家和触发日，需提供完整申报目录")
    p.add_argument("--amendment-quarters", nargs="+", help="修订对照用的季度包，按日索引时间暂停采信可能被修订的原申报")
    p.add_argument("--index-dir", help="修订对照用的 SEC 日索引归档目录，须同时指定季度包并允许日索引时间")
    p.add_argument("--details", action="store_true", help="列出每次触发、依据、入选情况和收益")
    p.set_defaults(func=cmd_backtest_form4)

    p = sub.add_parser("discovery-radar", help="检索本地 Form 4 集中买入记录，结果仅供研究")
    p.add_argument("--as-of", help="带时区的披露截止时间（含该时刻）")
    p.add_argument("--window-days", type=int, default=7, help="美东交易和披露日历窗口（1–90）")
    p.add_argument("--min-score", type=int, default=2, help="最少独立高管或董事人数（2–100）")
    p.add_argument("--signal-type", action="append", choices=["form4_cluster"], dest="signal_types")
    p.add_argument("--min-cap-usd", type=int, help="美元市值下限（含），启用后排除缺失或过期快照")
    p.add_argument("--max-cap-usd", type=int, help="美元市值上限（不含），启用后排除缺失或过期快照")
    p.set_defaults(func=cmd_discovery_radar)

    p = sub.add_parser(
        "config",
        help="读/改可经 API 配置的白名单参数（concentration_lens / risk_profile / "
             "gold_defense_dca / dreaming.llm_verify）。等价 GET/PUT /api/config。",
    )
    p.add_argument("--set", nargs=2, metavar=("KEY", "VALUE"),
                   help="设一条 override，如 --set verdict.concentration_lens_enabled false")
    p.add_argument("--clear", metavar="KEY", help="删一条 override，回退 env/yaml/默认")
    p.set_defaults(func=cmd_config)

    p = sub.add_parser(
        "maintenance",
        help="运维清理（operator 用，非 agent 日常）：cleanup = memory/ 的 *.bak.<ts> 保留策略 + 遗留 *.lock；默认 dry-run",
    )
    msub = p.add_subparsers(dest="maintenance_cmd", required=True)
    c = msub.add_parser("cleanup", help="清理 memory/ 的 *.bak.<ts> 与遗留 *.lock（默认 dry-run，只数不删）")
    g = c.add_mutually_exclusive_group()
    g.add_argument("--dry-run", action="store_true", help="只打印将删除的数量（默认行为）")
    g.add_argument("--apply", action="store_true", help="真删")
    c.add_argument("--keep", type=int, default=20, help="每个 family 至少保留最新 N 份（默认 20）")
    c.add_argument("--days", type=int, default=7, help="mtime 在 N 天内的一律保留（默认 7）；与 --keep 取并集")
    c.set_defaults(func=cmd_maintenance)

    p = sub.add_parser(
        "service",
        help="把后台调度器（新闻 / 价格哨兵 / 净值快照 / 备份）装成开机自启的用户级服务（systemd --user / launchd）。"
             "不装也行：openinvest-mcp 在宿主运行时会自动拉起内嵌调度器",
    )
    ssub = p.add_subparsers(dest="service_cmd", required=True)
    for name, desc in (("install", "写单元文件并启动（重跑 = 更新到当前版本）"),
                       ("uninstall", "停掉并删除单元文件"),
                       ("status", "是否已装 / 谁在跑调度器（daemon 还是 embedded）/ 版本是否一致")):
        ssub.add_parser(name, help=desc).set_defaults(func=cmd_service)

    p = sub.add_parser(
        "backfill_raw_close",
        help="给行情库已有行回填原始价 close_raw（联网拉 yfinance period=max，幂等）：账户估值读原始价，"
             "账本里的分红现金才不会和复权价里的分红算两次。默认持仓 + target_assets；场外基金 / 黄金克价代理不回填",
    )
    p.add_argument("--symbols", default=None, metavar="A,B",
                   help="逗号分隔的行情库 symbol（如 NDQ.AX,SPY）；不填 = 当前持仓 + target_assets")
    p.set_defaults(func=cmd_backfill_raw_close)
    return parser


if __name__ == "__main__":
    main()
