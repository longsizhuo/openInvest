"""INVEST_API_BASE 远端模式 —— skill.py 子命令的统一 HTTP 分发（hub-and-spoke）

设计：
- 表驱动路由：command → handler；输出与本地模式同形状的 JSON（agent / SKILL.md
  协议零感知），错误也映射回 CLI 同款 {"status": "error", "error", "hint"}
- 本地白名单：live_prices / correlate 纯 yfinance、不碰 memory → 返回 False 继续本地跑
- 远端禁用：init（数据在 hub）/ event_check --recall|--live → 结构化 error + hint
- 命令既不在路由表也不在白名单 → 显式报错。**默认拒绝**：新加的子命令必须显式
  归类，避免远端模式下意外读写客户端本地 memory/
- 鉴权 header：INVEST_API_TOKEN → Authorization: Bearer；CF_ACCESS_CLIENT_ID/SECRET →
  CF-Access-Client-Id/Secret（Cloudflare Tunnel + Service Token 部署）。token 不打日志

钩子在 scripts/skill.py:main()：parse_args 之后、args.func 之前——必须发生在任何
MemoryStore()/PortfolioManager() 实例化前（MemoryStore.__init__ 会 mkdir memory/，
客户端机器不应产生该目录）。
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
import uuid
from typing import Any, Callable, Dict, Optional

import requests
from openinvest.utils.symbols import safe_symbol

# 纯本地命令：远端模式下照常本地跑。live_prices / correlate 不碰 memory/；
# maintenance 是 operator 清理本机数据目录（不实例化 MemoryStore，目录不存在就报 0、不创建）
LOCAL_WHITELIST = {"live_prices", "correlate", "maintenance", "research_bundle", "research-cache"}

# 远端禁用命令 → (error, hint)
DISABLED = {
    "init": (
        "远端模式下 init 已禁用——数据在 hub 上，客户端不需要 onboarding",
        "本机 .env 只需要 INVEST_API_BASE（+ INVEST_API_TOKEN / CF service token），"
        "然后跑 `run.sh doctor` 验证连通。要重置数据去 hub 机器上跑 `run.sh init`。",
    ),
    "brief": (
        "远端模式下 brief 已禁用——账本在 hub 上，本机没有可摘要的数据",
        "spoke 直接连 hub 的 remote MCP（status 等工具）即可；brief 只给本机插件钩子用。",
    ),
    "service": (
        "远端模式下 service 已禁用——调度器跟数据一起跑在 hub 上，客户端本机没有账本可盯",
        "去 hub 机器上跑 `run.sh service install`（或 hub 已有的 invest-scheduler 服务）。",
    ),
}

_POLL_INTERVAL_S = 2
_POLL_MAX_S = 20 * 60   # 与 hub SSE 上限对齐（20 min）


def _print_json(obj: Any, *, ascii_only: bool = False) -> None:
    """与 scripts/skill.py._print_json 同款：直写原始 stdout"""
    real_stdout = getattr(sys, "__stdout__", sys.stdout)
    real_stdout.write(json.dumps(obj, ensure_ascii=ascii_only, indent=2, default=str))
    real_stdout.write("\n")
    real_stdout.flush()


def _api_base() -> str:
    return os.getenv("INVEST_API_BASE", "").strip().rstrip("/")


def _headers() -> Dict[str, str]:
    h: Dict[str, str] = {}
    token = os.getenv("INVEST_API_TOKEN", "").strip()
    if token:
        h["Authorization"] = f"Bearer {token}"
    cf_id = os.getenv("CF_ACCESS_CLIENT_ID", "").strip()
    cf_secret = os.getenv("CF_ACCESS_CLIENT_SECRET", "").strip()
    if cf_id and cf_secret:
        h["CF-Access-Client-Id"] = cf_id
        h["CF-Access-Client-Secret"] = cf_secret
    return h


def _die(err: Dict[str, Any]) -> None:
    _print_json(err)
    sys.exit(1)


def _with_idem(err: Dict[str, Any], key: Optional[str]) -> Dict[str, Any]:
    """"hub 可能已入账、但客户端不知道"的错误（超时 / 连不上 / 5xx / Tunnel 502-524）都回显
    本次幂等键：agent 带同一个 key 重试，hub 只记一次（ADR-016）。生成新 uuid4 重试才会双记。"""
    if key:
        err["idempotency_key"] = key
        err["hint"] += (
            f" 这笔写操作可能已在 hub 入账：重试请带 --idempotency-key {key}，hub 同 key 只记一次"
            f"（hub 须为支持幂等键的版本——`run.sh doctor` 的 hub `version` ≥ 0.45.1；"
            f"旧 hub 忽略该字段，重试会双记）。"
        )
    return err


def _request(
    method: str,
    path: str,
    *,
    json_body: Optional[Dict[str, Any]] = None,
    params: Optional[Dict[str, Any]] = None,
    timeout: float = 30,
    ok_404: bool = False,
    idempotency_key: Optional[str] = None,
) -> requests.Response:
    """发请求 + 统一错误映射。基础设施错误（连不上/401/5xx）直接 _die 退出；
    业务 4xx 交给 caller 处理（400 detail 多数映射回 CLI 的 status=error）。
    此处的 idempotency_key 供决策反馈接口使用。四个账本写命令只走 _post_ledger。"""
    base = _api_base()
    url = f"{base}{path}"
    try:
        r = requests.request(
            method, url, json=json_body, params=params,
            headers=_headers(), timeout=timeout,
        )
    except requests.exceptions.RequestException as e:
        _die(_with_idem({
            "status": "error",
            "error": f"无法连接 hub {base}: {type(e).__name__}: {e}",
            "hint": (
                "检查 INVEST_API_BASE 是否正确、hub 上 invest-web 服务是否在跑"
                "（hub 机器: systemctl status invest-web）、网络/Tunnel 是否通。"
            ),
        }, idempotency_key))
    if r.status_code == 401:
        _die({
            "status": "error",
            "error": "hub 鉴权失败（401）",
            "hint": (
                "hub 开了 INVEST_API_TOKEN——在本机 .env 设同名 INVEST_API_TOKEN；"
                "走 Cloudflare Access 的话设 CF_ACCESS_CLIENT_ID/CF_ACCESS_CLIENT_SECRET。"
            ),
        })
    if r.status_code == 404 and ok_404:
        return r
    if r.status_code == 503:
        _die(_with_idem({
            "status": "error",
            "error": _detail(r) or "hub 返回 503（memory 未初始化或服务降级）",
            "hint": "去 hub 机器上跑 `run.sh doctor` / `run.sh init` 完成 onboarding。",
        }, idempotency_key))
    if r.status_code >= 500:
        # 事务已提交、随后 append_history/_reload 抛 500，或 Tunnel 502/524 吞掉成功响应：
        # hub 很可能已记账，同样回显 key（#432 评审第 2 条）
        _die(_with_idem({
            "status": "error",
            "error": f"hub 内部错误 HTTP {r.status_code}: {_detail(r) or r.text[:200]}",
            "hint": "看 hub 日志：journalctl -u invest-web -n 100",
        }, idempotency_key))
    # 400 留给调用方（业务错误，CLI 同款 error JSON）；其余 4xx（403 Cloudflare Access 拦截、
    # 404 端点不存在、422 请求体不合法……）原先落到 raise_for_status 抛 traceback（#414 评审）
    if r.status_code >= 400 and r.status_code != 400:
        _die({
            "status": "error",
            "error": f"hub 拒绝了请求 HTTP {r.status_code}: {_detail(r) or r.text[:200]}",
            "hint": "403 多半是 Cloudflare Access 凭据不对（CF_ACCESS_CLIENT_ID/SECRET）；"
                    "404 / 422 多半是 hub 版本比本机旧，先升级 hub",
        })
    return r


def _detail(r: requests.Response) -> str:
    try:
        return str(r.json().get("detail", ""))
    except Exception:  # noqa: BLE001
        return ""


def _print_response_or_die(r: requests.Response) -> None:
    """2xx → 原样打印 body（与本地输出同形状）；400 → CLI 同款 error JSON + exit 1"""
    if r.status_code == 400:
        _die({"status": "error", "error": _detail(r) or r.text[:200]})
    r.raise_for_status()
    _print_json(r.json())


# ---------- 各命令 handler ----------

def _h_status(_: argparse.Namespace) -> None:
    _print_response_or_die(_request("GET", "/api/skill/status", timeout=60))


def _h_strategy(_: argparse.Namespace) -> None:
    _print_response_or_die(_request("GET", "/api/skill/strategy"))


def _reject_remote_research_ref(args: argparse.Namespace, tool: str) -> None:
    if getattr(args, "research_bundle_ref", None) is not None:
        _die({"status": "error", "error": f"旧版 REST 的 {tool} 不支持 --research-bundle-ref",
              "hint": f"在缓存研究包的实例运行 CLI，或将该引用传给该实例的 MCP {tool} 工具。"})


def _h_user_action_plan(args: argparse.Namespace) -> None:
    _reject_remote_research_ref(args, "user_action_plan")
    _print_response_or_die(_request("GET", "/api/user_action_plan", timeout=120))


def _h_user_alpha_scoreboard(args: argparse.Namespace) -> None:
    _print_response_or_die(_request("GET", "/api/user_alpha_scoreboard", params={
        "days": args.days, "window_days": args.window_days,
    }))


def _h_record_execution(args: argparse.Namespace) -> None:
    _print_response_or_die(_request("POST", "/api/decisions/execution", json_body={
        "decision_id": args.decision_id, "executed": not args.rejected, "reason": args.reason,
        "trade_ids": args.trade_ids, "reported_fills": args.reported_fills, "fill_status": args.fill_status, "context_id": args.context_id,
        "plan_ref": args.plan_ref, "idempotency_key": args.idempotency_key,
    }, idempotency_key=args.idempotency_key))


def _h_record_feedback(args: argparse.Namespace) -> None:
    _print_response_or_die(_request("POST", "/api/decisions/feedback", json_body={
        "decision_id": args.decision_id, "feedback_status": args.feedback_status, "reason": args.reason,
        "display_confirmed": args.display_confirmed, "context_id": args.context_id,
        "plan_ref": args.plan_ref, "idempotency_key": args.idempotency_key,
    }, idempotency_key=args.idempotency_key))


def _h_set_allocations(args: argparse.Namespace) -> None:
    from openinvest.skill_cmds.strategy_cmds import allocation_changes
    try:
        body = allocation_changes(args)
    except (OSError, ValueError) as exc:
        _die({"status": "error", "error": str(exc)})
    if body["action_plan_policy"] is not None:
        body["action_plan_policy"] = body["action_plan_policy"].model_dump()
    _print_response_or_die(_request("PUT", "/api/strategy/allocations", json_body=body))


def _h_confirm_position_limits(args: argparse.Namespace) -> None:
    _print_response_or_die(_request("PUT", "/api/position_limits", json_body={
        "symbol": args.symbol, "held_units": args.held_units, "sellable_units": args.sellable_units,
        "currency": args.currency, "lot_size": args.lot_size, "kind": args.kind, "observed_at": args.observed_at.isoformat(),
    }))


def _h_history(args: argparse.Namespace) -> None:
    _print_response_or_die(_request("GET", "/api/skill/history", params={"n": args.n}))


def _h_what_if(args: argparse.Namespace) -> None:
    _print_response_or_die(_request("POST", "/api/skill/what_if", json_body={
        "symbol": args.symbol, "pct": args.pct, "price": args.price,
        "gold_price": args.gold_price, "gold_pct": args.gold_pct,
        "ndq_price": args.ndq_price, "ndq_pct": args.ndq_pct,
        "audcny": args.audcny,
    }, timeout=120))


def _h_doctor(_: argparse.Namespace) -> None:
    """hub 的 doctor 结果 + 客户端远端段（连通性/鉴权方式），让 agent 一眼看清两端状态"""
    r = _request("GET", "/api/doctor", timeout=30)
    r.raise_for_status()
    out = r.json()
    auth_mode = "none"
    if os.getenv("INVEST_API_TOKEN", "").strip():
        auth_mode = "bearer_token"
    elif os.getenv("CF_ACCESS_CLIENT_ID", "").strip():
        auth_mode = "cf_service_token"
    out["remote"] = {
        "mode": "remote",
        "api_base": _api_base(),
        "hub_reachable": True,
        "auth": auth_mode,
        "note": "以上 checks 是 hub 视角（hub 的 memory/.env/LLM key）；本机只是客户端，"
                "不需要 memory/ 与 LLM key。",
    }
    _print_json(out)


# PortfolioManager 的成功回执。拒绝混用操作字段或夹带未知调试信息。
_LEDGER_RESULT_FIELDS = {
    "deposit": {"currency", "amount_deposited", "new_balance", "cny_total"},
    "withdraw": {"currency", "amount_withdrawn", "new_balance", "cny_total"},
    "buy": {"symbol", "units_added", "price", "currency", "cost_cny_estimate", "action",
            "funding_source", "warning", "note"},
    "sell": {"symbol", "units_sold", "price", "remaining_units", "proceeds_cny_estimate"},
}


def _receipt_fields(pairs: list[tuple[str, Any]]) -> Dict[str, Any]:
    """拒绝同名字段，避免后一个 status 或金额覆盖前一个。"""
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate field in ledger receipt")
    return fields


def _matches_ledger_receipt(command: str, sent: Dict[str, Any], reply: Any) -> bool:
    """只核对本接口实际回传的字段。duplicate 仅表示键已存在，不证明请求参数相同。"""
    if not isinstance(reply, dict) or "error" in reply or "detail" in reply:
        return False
    key = sent["idempotency_key"]
    if reply.get("status") == "duplicate":
        return reply.get("idempotency_key") == key
    if reply.get("status") != "ok" or reply.get("idempotency_key", key) != key:
        return False
    if reply.keys() - {"status", "idempotency_key"} - _LEDGER_RESULT_FIELDS[command]:
        return False

    def number(field: str) -> bool:
        value = reply.get(field)
        return type(value) is int or (isinstance(value, float) and math.isfinite(value))

    for name in ("cny_total", "cost_cny_estimate", "proceeds_cny_estimate"):
        if name in reply and not number(name):
            return False
    for name in ("action", "funding_source", "warning", "note"):
        if name in reply and (not isinstance(reply[name], str) or not reply[name].isprintable()):
            return False
    if command in ("deposit", "withdraw"):
        amount = "amount_deposited" if command == "deposit" else "amount_withdrawn"
        return (
            reply.get("currency") == sent["currency"].upper()
            and number(amount) and reply[amount] == sent["amount"]
            and number("new_balance")
        )

    from openinvest.services.symbol_map import canonical_symbol

    units = "units_added" if command == "buy" else "units_sold"
    symbol = reply.get("symbol")
    if not isinstance(symbol, str) or not symbol.strip() or not symbol.isprintable():
        return False
    kind = sent.get("kind")
    if canonical_symbol(symbol, kind) != canonical_symbol(sent["symbol"], kind):
        return False
    if not (number(units) and reply[units] == sent["units"] and number("price") and reply["price"] == sent["price"]):
        return False
    # PortfolioManager 的两个估算字段都直接回传原币浮点乘积，仅现金余额舍入到分。
    # 兼容省略这些字段的精简回执。回传时按同一乘法核对，不换汇、不舍入。
    estimate = "cost_cny_estimate" if command == "buy" else "proceeds_cny_estimate"
    if estimate in reply and reply[estimate] != sent["units"] * sent["price"]:
        return False
    if command == "sell":
        return number("remaining_units") and reply["remaining_units"] >= 0
    # /api/skill/buy 没有资金来源参数，固定使用 PortfolioManager.buy 的默认扣款方式。
    if "funding_source" in reply and reply["funding_source"] != "cash_deduct":
        return False
    currency = reply.get("currency")
    return (
        isinstance(currency, str) and currency.isalpha()
        and currency == sent.get("currency", currency).upper()
    )


def _post_ledger(args: argparse.Namespace, body: Dict[str, Any]) -> None:
    """账本 POST 只发一次。普通 HTTP 错误处理会回显响应正文，不适用于账本诊断。"""
    path = f"/api/skill/{args.cmd}"
    key = getattr(args, "idempotency_key", None) or str(uuid.uuid4())
    body["idempotency_key"] = key
    try:
        response = requests.request(
            "POST", _api_base() + path, json=body, headers=_headers(), timeout=30,
            allow_redirects=False,  # 307/308 会带原请求体再次 POST
        )
    except (requests.exceptions.RequestException, ValueError):
        # 传输或 Location 解析异常可能含 URL、凭据和正文。离开异常上下文再输出。
        response = None
    code = response.status_code if response is not None else None

    # JSON 的默认非 ASCII 输出不会转义 DEL / C1、双向控制符或 Unicode 行分隔符。
    ascii_only = not (key.isascii() and key.isprintable())
    if response is not None and code == 200:
        try:
            reply = json.loads(response.content, object_pairs_hook=_receipt_fields)
        except (ValueError, RecursionError):
            reply = None
        if _matches_ledger_receipt(args.cmd, body, reply):
            if reply["status"] == "duplicate":
                # 旧 hub 的自由文本可能建议换键重发。只能确认该键已存在。
                reply = {"status": "duplicate", "idempotency_key": key}
            _print_json(reply, ascii_only=ascii_only)
            return

    # 不保存载荷或其指纹。原键只放在结构化字段里，禁止插入提示或拼成可执行命令。
    rejection = None
    if code in (401, 403, 404, 422):
        rejection = f"hub 拒绝请求（HTTP {code}）。"
    elif code == 400:
        # 路由把整个写入过程中的 ValueError 都转为 400。只确认本地可证的参数错误。
        if args.cmd in ("buy", "sell"):
            if body["units"] <= 0 or body["price"] <= 0:
                rejection = "units / price 必须 > 0"
        elif body["amount"] <= 0:
            rejection = "amount 必须 > 0"
    _print_json({
        "status": "error", "error": rejection or "账本写入结果不确定。",
        "write_outcome": "rejected" if rejection else "unknown", "retryable": False,
        "http_status": code, "idempotency_key": key, "request": {"method": "POST", "path": path},
        "hint": "请保留原键和原请求，核对同一账本，勿自动重发。此版 hub 仅保留最近 500 个键，不比对参数。",
    }, ascii_only=ascii_only)
    sys.exit(1)


def _h_deposit(args: argparse.Namespace) -> None:
    _post_ledger(args, {"currency": args.currency, "amount": float(args.amount)})


def _h_withdraw(args: argparse.Namespace) -> None:
    _post_ledger(args, {"currency": args.currency, "amount": float(args.amount)})


def _h_buy(args: argparse.Namespace) -> None:
    if getattr(args, "existing_position", False):
        # /api/skill/buy 没有这个字段——静默转发会在 hub 上扣现金，宁可拒绝
        _die({
            "status": "error",
            "error": "--existing-position 暂不支持远端模式（INVEST_API_BASE 已设置）",
            "hint": "在 hub 机器上跑 `run.sh buy ... --existing-position`，"
                    "或用 remote MCP 的 `record_existing_position` 工具。",
        })
    body = {
        "symbol": args.symbol, "units": float(args.units), "price": float(args.price),
        "kind": args.kind, "unit_label": args.unit_label,
    }
    # 不写 --currency 就不带这个键（不发 null）：新 hub 按持仓币种记；还没升级的 hub
    # 回落到它自己的默认 CNY，至少不会因为 null 校验失败而 422
    if args.currency:
        body["currency"] = args.currency
    _post_ledger(args, body)


def _h_sell(args: argparse.Namespace) -> None:
    _post_ledger(args, {
        "symbol": args.symbol, "units": float(args.units), "price": float(args.price),
    })


def _h_delete_holding(args: argparse.Namespace) -> None:
    _print_response_or_die(_request("POST", "/api/skill/delete_holding", json_body={
        "symbol": args.symbol, "force": bool(args.force),
    }))


def _h_prepare_committee(args: argparse.Namespace) -> None:
    _reject_remote_research_ref(args, "prepare_committee")
    # prepare 在 hub 拉 2y 行情 + 事实块，秒级到几十秒
    _print_response_or_die(_request(
        "POST", "/api/committee/prepare",
        json_body={"symbol": args.symbol}, timeout=180,
    ))


def _h_save_committee(args: argparse.Namespace) -> None:
    raw = sys.stdin.read()
    if not raw.strip():
        _print_json({"error": "empty stdin"})   # 与本地行为一致（exit 0）
        return
    # provider / model 只在 host 传了才带（旧 hub 忽略未知字段；新 hub 缺省 = claude / unknown）
    body = {"symbol": args.symbol, "transcript": raw}
    for k in ("provider", "model"):
        if getattr(args, k, None):
            body[k] = getattr(args, k)
    _print_response_or_die(_request("POST", "/api/committee/save", json_body=body, timeout=120))


def _h_event_check(args: argparse.Namespace) -> None:
    if args.recall:
        _die({
            "status": "error",
            "error": "远端模式不支持 event_check --recall（事件库在 hub 上）",
            "hint": "去 hub 机器上跑 `run.sh event_check --recall SYM`。",
        })
    if args.live:
        _die({
            "status": "error",
            "error": "远端模式不支持 event_check --live（hub 的 cron 每 30 分钟已自动跑 live 链路）",
            "hint": "手动扫描用不带 --live 的 event_check（等价 hub 的 POST /api/events/check）。",
        })
    # 注意：hub 端点返回的是 EventCheckResponse 摘要（fetched/new_events/triggered），
    # 比本地 dry-run 的完整 dump 精简——agent 要细节可以追问 /api/events/recent
    _print_response_or_die(_request("POST", "/api/events/check", timeout=180))


def _h_explain_decision(args: argparse.Namespace) -> None:
    """转发 hub 现有的单条决议端点，拼成本地 explain_decision 同形状。
    该端点不带 path snapshot（web API 不再新增端点）→ path_snapshot 恒为 None；
    要 snapshot 用 hub 的 remote MCP explain_decision。"""
    from openinvest.core.decision_ledger import parse_committee_text, parse_decision_id
    if "/" not in args.decision_id:
        _die({"status": "error", "error": "The legacy REST hub only serves day/symbol transcripts.",
              "hint": "Use explain_decision on the hub's remote MCP for a decision UUID."})
    try:
        date, symbol = parse_decision_id(args.decision_id)
    except ValueError as e:
        _die({"status": "error", "error": str(e)})
    r = _request("GET", f"/api/committee_sessions/{date}/{safe_symbol(symbol)}",
                 timeout=15, ok_404=True)
    if r.status_code == 404:
        _die({"status": "error", "error": f"decision {args.decision_id} not found on hub"})
    r.raise_for_status()
    body = r.json()
    md = body.get("content") or ""
    parsed = parse_committee_text(md)
    if not parsed:
        _die({"status": "error", "error": f"decision {args.decision_id} has no verdict on hub"})
    _print_json({
        "decision_id": args.decision_id,
        **{k: parsed[k] for k in ("verdict", "confidence", "alloc_cny", "alloc_currency")},
        "confidence_lookup": body.get("confidence_lookup"),   # 旧 hub 没这个字段 → None
        "transcript_markdown": md,
        "path_snapshot": None,
    })


def _hub_today(symbol_tz_fallback: bool = True) -> str:
    """用 hub 的 /api/health 时间戳推"今天"——避免客户端/hub 时区错位导致同日 cache 失效"""
    r = _request("GET", "/api/health", timeout=15)
    r.raise_for_status()
    ts = str(r.json().get("timestamp", ""))
    if len(ts) >= 10:
        return ts[:10]
    from datetime import datetime
    return datetime.now().strftime("%Y-%m-%d")


def _h_run_committee(args: argparse.Namespace) -> None:
    """Direct 路径远端化：触发 hub 跑 → 轮询 → 输出与本地 run_committee 同款字段

    LLM key 只在 hub 的 .env；进度打 stderr，最终 JSON 打 stdout。
    """
    _reject_remote_research_ref(args, "run_committee")
    symbol = args.symbol
    safe_sym = safe_symbol(symbol)

    # Stage 0：同日 cache（hub 日期口径）。--force 跳过
    if not args.force:
        today = _hub_today()
        r = _request(
            "GET", f"/api/committee_sessions/{today}/{safe_sym}",
            timeout=15, ok_404=True,
        )
        if r.status_code == 200:
            from openinvest.core.decision_ledger import parse_input_health

            body = r.json()
            text = body.get("content", "")
            health = parse_input_health(text)
            if "## Input Health" not in text or (health and health.get("research_view") is None):
                from openinvest.capabilities.committee.i18n import bilingual
                _print_json({
                    "status": "cached",
                    "reason": bilingual(
                        "今天已经跑过这个资产了；用 --force 重跑",
                        "This asset already ran today; pass --force to rerun.",
                    ),
                    "transcript_path": f"(hub) memory/.committee/{today}/{safe_sym}.md",
                    "transcript_md": text,
                    # 与 fresh 路径 / 本地 CLI 同款；旧 hub 没这个字段 → None
                    "confidence_lookup": body.get("confidence_lookup"),
                })
                return

    # 触发
    r = _request("POST", "/api/committee/run", json_body={
        "symbols": [symbol],
        "max_debate_rounds": args.max_rounds,
        "note": "skill remote",
    })
    r.raise_for_status()
    task_id = r.json()["task_id"]
    print(f"[remote] committee task {task_id} 已在 hub 排队，轮询中…", file=sys.stderr)

    # 轮询
    deadline = time.time() + _POLL_MAX_S
    last_phase = ""
    final: Optional[Dict[str, Any]] = None
    while time.time() < deadline:
        s = _request("GET", f"/api/committee/{task_id}", timeout=15)
        s.raise_for_status()
        status = s.json()
        phase = str(status.get("phase") or status.get("status") or "")
        if phase != last_phase:
            last_phase = phase
            print(f"[remote] {phase}", file=sys.stderr)
        if status.get("status") in ("done", "error"):
            final = status
            break
        time.sleep(_POLL_INTERVAL_S)

    if final is None:
        _die({
            "status": "error",
            "error": f"hub 委员会超过 {_POLL_MAX_S // 60} 分钟未完成（task {task_id}）",
            "hint": f"稍后查 GET {_api_base()}/api/committee/{task_id}，或看 hub 日志。",
        })
    if final.get("status") == "error":
        _die({
            "status": "error",
            "error": f"hub 委员会失败: {final.get('error')}",
            "hint": "检查 hub 的 LLM key / 行情数据；hub 日志: journalctl -u invest-web",
        })

    by_asset = ((final.get("result") or {}).get("by_asset") or {})
    asset_result = by_asset.get(symbol) or {}
    if asset_result.get("error"):
        _die({
            "status": "error",
            "error": asset_result["error"],
            "hint": "session 内单资产失败，检查 hub 的行情数据 / LLM key",
        })

    gui_url = _api_base()
    today = _hub_today()
    # 用 hub 实际跑委员会时的语言（result.language），而不是本机的 get_invest_lang()——
    # remote hub 模式下 cio_memo/verdict 是 hub 生成的，语言由 hub 自己的 INVEST_LANG 决定，
    # 跟本机配置可能不一致；next_step 提示必须跟着 memo 实际语言走，否则同一响应里两种语言。
    # hub 没回传 language 字段 = hub 还没升级到这个 i18n 版本，那种旧 hub 固定只输出
    # 中文 cio_memo，所以 fallback 到 "zh" 而不是本机配置——本机配置只描述本机意图，
    # 不代表旧 hub 真的能生成英文。
    hub_lang = (final.get("result") or {}).get("language")
    if hub_lang not in ("zh", "en"):
        hub_lang = "zh"
    if hub_lang == "en":
        next_step = (
            "⚠️ The `cio_memo` field is a Markdown string. Render it directly as Markdown instead of printing the full JSON blob.\n\n"
            "A verdict has been generated. If the user agrees, guide them through these steps:\n"
            f"1) Record the trade in openInvest first (easiest path: open {gui_url} in a browser and use the holdings page; "
            "or run remote-mode `run.sh buy/sell ...`, which writes to the hub automatically)\n"
            "2) Open the real broker or banking app and place the order using the alloc_cny amount from the verdict (currency in alloc_currency, CNY if absent) "
            "(openInvest does not connect to exchanges; it only produces decisions)\n"
            "3) Return to openInvest and mark the execution outcome\n\n"
            "**Do not write to memory/ directly.** In remote mode the local machine does not even own the memory/ directory; "
            "all state changes must go through run.sh write commands or the hub API."
        )
    else:
        next_step = (
            "⚠️ `cio_memo` 字段是 Markdown 字符串，**直接当 Markdown 渲染给用户看**，"
            "不要把整个 JSON 原样打印。\n\n"
            "已生成 verdict。如果用户同意，告诉他按下面三步走：\n"
            f"1) 在 openInvest 里登记这笔（最方便：浏览器开 {gui_url} → 持仓页；"
            "或远端模式直接 `run.sh buy/sell ...`，写入自动落 hub）\n"
            "2) 打开自己的证券 App / 银行 App，按 verdict 里的 alloc_cny 金额（币种见 alloc_currency，缺省 CNY）真实下单"
            "（openInvest 不接交易所，只做决策）\n"
            "3) 回 openInvest 标记成交\n\n"
            "**不要直接写 memory/**——远端模式下本机根本没有 memory/，"
            "所有状态变更必须走 run.sh 写命令或 hub API。"
        )
    _print_json({
        "status": "ok",
        "verdict": asset_result.get("verdict", {}),
        # 给用户看这个，不是 verdict.confidence（CIO 自报）；旧 hub 没这个字段 → None
        "confidence_lookup": asset_result.get("confidence_lookup"),
        "cio_memo": asset_result.get("cio_memo") or "",
        "transcript_path": f"(hub) memory/.committee/{today}/{safe_sym}.md",
        "next_step": next_step,
    })


_HANDLERS: Dict[str, Callable[[argparse.Namespace], None]] = {
    "status": _h_status,
    "strategy": _h_strategy,
    "user_action_plan": _h_user_action_plan,
    "user_alpha_scoreboard": _h_user_alpha_scoreboard,
    "record_execution": _h_record_execution,
    "record_feedback": _h_record_feedback,
    "confirm_position_limits": _h_confirm_position_limits,
    "set_allocations": _h_set_allocations,
    "history": _h_history,
    "what_if": _h_what_if,
    "doctor": _h_doctor,
    "deposit": _h_deposit,
    "withdraw": _h_withdraw,
    "buy": _h_buy,
    "sell": _h_sell,
    "delete_holding": _h_delete_holding,
    "prepare_committee": _h_prepare_committee,
    "save_committee": _h_save_committee,
    "run_committee": _h_run_committee,
    "event_check": _h_event_check,
    "explain_decision": _h_explain_decision,
}


def maybe_dispatch_remote(args: argparse.Namespace) -> bool:
    """远端模式总入口。True = 已远端处理（或已报错退出）；False = 本地白名单命令，继续本地跑"""
    cmd = getattr(args, "cmd", None) or ""
    if cmd in LOCAL_WHITELIST:
        return False
    if cmd in DISABLED:
        err, hint = DISABLED[cmd]
        _die({"status": "error", "error": err, "hint": hint})
    handler = _HANDLERS.get(cmd)
    if handler is None:
        # 默认拒绝：新子命令必须显式归类（路由 / 白名单 / 禁用），防止远端模式下
        # 静默读写客户端本地 memory/ 造成两份账本
        _die({
            "status": "error",
            "error": f"子命令 {cmd} 尚未支持远端模式（INVEST_API_BASE 已设置）",
            "hint": "去 hub 机器上跑；或 unset INVEST_API_BASE 在本机跑（会用本机 memory/）。",
        })
    handler(args)
    return True
