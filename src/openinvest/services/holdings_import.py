"""holdings_import —— 自由文本 / CSV 持仓描述 → 结构化 v2 持仓（单一可信源）。

供各入口复用，避免解析与入账规则漂移：
  - onboarding：scripts/skill_cmds/lifecycle_cmds.py:cmd_init（re-export 本模块的
    _HOLDINGS_PARSE_SYSTEM_PROMPT / _parse_holdings_with_llm，保持历史 monkeypatch 命中）
  - Web API：connectors/web_api/routers/holdings_write.py:POST /api/holdings/import
  - CLI：scripts/skill.py `import` 子命令
  - MCP：`import_holdings` 解析结构化行或粘贴的 CSV，共用持仓归一化与入账规则

设计：parse 只读不写（返回预览给用户确认）；commit 走 with_portfolio_tx 且**非破坏**
（只加 portfolio 里还没有的 symbol、cash 只填当前为 0 的币种），重复导入幂等、不覆盖已有数据。
"""
from __future__ import annotations

import csv
import io
import json
import math
from datetime import date, datetime
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, ValidationError, field_validator

from openinvest.core.portfolio_manager import _DuplicateKey, _duplicate, gold_booking
from openinvest.core.schemas import Holding
from openinvest.services.symbol_map import canonical_symbol, resolve_symbol

MAX_IMPORT_ROWS = 500
MAX_IMPORT_BYTES = 256 * 1024

_HOLDINGS_PARSE_SYSTEM_PROMPT = """你是金融数据解析助手。把用户的自然语言持仓描述解析成严格 JSON。

输出 schema（无 markdown 无解释）：
{
  "cash": {"<currency_code>": <number>},
  "holdings": [
    {
      "symbol": "<yfinance ticker>",
      "kind": "<stock|etf|fund|metal|crypto|bond|other>",
      "units": <positive number or null>,
      "unit_label": "<股|份|克|个|盎司>",
      "avg_cost": <number>,
      "market_value": <number, optional>,
      "market_value_date": "<YYYY-MM-DD, optional>",
      "pnl": <number, optional>,
      "cost_currency": "<currency_code>",
      "channel": "<券商/银行渠道，没说就 '未指定'>",
      "display_name": "<易读名>"
    }
  ]
}

Symbol 映射规则：
- 沪市股票/ETF: 6 位代码 + .SS  (510300 → 510300.SS, 600519 → 600519.SS)
- 深市: 6 位 + .SZ
- 港股: 5 位 + .HK
- 美股: 直接 ticker (AAPL, TSLA)
- 澳股: ticker + .AX (NDQ.AX)
- 加密: 大写 + -USD (BTC-USD, ETH-USD)
- 黄金/纸黄金/积存金: GC=F (浙商/工行/招行积存金都映射到 GC=F，渠道写银行名)
  黄金按用户给的币种 / 单位**原样输出**（GC=F 入账要求 CNY/克；USD/盎司会被拒并提示用户按 CNY/克补录），**不要自行换算汇率**，没给单位就留空
- 中国场外公募基金: FUND:<六位基金代码>（例如 123456 → FUND:123456），kind=fund；
  绝对不要追加 .SS/.SZ。用户只给“持有金额/持仓收益”而没给份额和成本时，
  原样输出 market_value 和 pnl，有市值日期时提供 market_value_date，units 填 null，avg_cost 填 0。
  未提供持仓收益时省略 pnl，不要填 0。后端会核对币种和单位净值。
  pnl 只取“持有收益/持仓收益”（相对当前持有成本），不要用“累计收益”（含已赎回和分红）。
- 货币基金/余额宝/朝朝宝/银行理财: 不放 holdings，并入 cash

币种规则：
- 用户没说币种 → CNY
- 美元/USD → USD; 澳元/AUD → AUD; 港元/HKD → HKD

数值规则：
- 用户没说均价 → avg_cost: 0
- 用户没说渠道 → channel: "未指定"
- 没有提供实际持有数量时，units 填 null，保留原始金额。不要将金额当数量，不要猜测数量
- 场外基金仅可由后端用已取得的有效净值换算。观察名单、尚未确认的基金订单不作为持仓导入

输入可能是自然语言，也可能是 CSV / 表格粘贴 —— 都按上面规则解析。
只输出 JSON 对象本身。"""


def _parse_holdings_with_llm(
    description: str,
    api_key: str,
    base_url: Optional[str] = None,
    model: Optional[str] = None,
    extra_headers: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """调 LLM（默认 DeepSeek，可换千问/智谱）把"510300 ETF 3000股 4.2元 + 余额宝 5万"
    这种自然语言转成 v2 持仓 JSON。

    返回 {"cash": {...}, "holdings": [...]}.
    出错时抛异常，让调用方决定回退策略（onboarding 不阻塞、API 转 502）。

    base_url / model 不传 → 走 utils.llm 默认值（LLM_*，fallback DEEPSEEK_*）
    """
    from openai import DefaultHttpxClient, OpenAI

    from openinvest.utils.llm import (
        get_llm_config_safe,
        json_object_kwargs,
        needs_thinking_disabled,
        openai_client_kwargs,
        sampling_kwargs,
    )
    _ak, _bu, _m, _p = get_llm_config_safe()
    base_url = base_url or _bu
    model = model or _m

    # Keep the approved request on its original endpoint, including on 307/308.
    transport = DefaultHttpxClient(base_url=base_url, follow_redirects=False)
    # DeepSeek v4 默认 thinking 模式，关掉走旧 chat 行为；千问/智谱不需要
    extra_body = {}
    if needs_thinking_disabled(model):
        extra_body["thinking"] = {"type": "disabled"}
    with transport:
        client = OpenAI(**openai_client_kwargs(
            api_key, base_url, extra_headers=extra_headers, http_client=transport,
        ))
        resp = client.chat.completions.create(
            model=model,
            messages=[
                {"role": "system", "content": _HOLDINGS_PARSE_SYSTEM_PROMPT},
                {"role": "user", "content": description},
            ],
            **sampling_kwargs(model, 0.0),
            **json_object_kwargs(model),
            extra_body=extra_body or None,
        )
    raw = resp.choices[0].message.content or "{}"
    parsed = json.loads(raw)
    # 兜底归一化：保证两个顶层 key 都在
    parsed.setdefault("cash", {})
    parsed.setdefault("holdings", [])
    return enrich_fund_holdings(parsed)


class HoldingsConsentRequired(ValueError):
    """Approval applies only to one request to the displayed model origin."""


def holdings_origin(base_url: str) -> str:
    # Use the same URL parser as the SDK. Never return credentials, paths or queries.
    from httpx import URL, InvalidURL
    try:
        url = URL(base_url)
        if url.scheme in {"https", "http"} and url.host and not url.userinfo:
            return f"{url.scheme}://{url.netloc.decode('ascii')}"
    except (InvalidURL, ValueError, UnicodeError):
        pass
    raise ValueError("模型服务地址无效，请检查 LLM_BASE_URL")


def require_holdings_consent(base_url: str, approved: Optional[str]) -> None:
    origin = holdings_origin(base_url)
    if approved != origin:
        raise HoldingsConsentRequired(
            f"解析会将完整持仓文本（含数量、成本及现金）发送到 {origin}，预览也需要发送。"
            f"仅在用户明确同意本次发送后，CLI 才可添加 --allow-llm-origin {origin}，"
            "或在 API 中提供 allow_llm_origin。也可以使用结构化持仓录入。"
        )


def parse_holdings(content: str, *, allow_llm_origin: Optional[str] = None) -> Dict[str, Any]:
    """freeform 文本 / CSV → {cash, holdings} 预览。Key 从 utils.llm 配置解析。

    无 LLM key → ValueError（调用方转 400 / 报错，不静默吞）。
    """
    from openinvest.utils.llm import get_llm_config_safe
    api_key, base_url, model, _ = get_llm_config_safe()
    if not api_key:
        raise ValueError("未配置 LLM_API_KEY / DEEPSEEK_API_KEY，无法解析持仓文本")
    require_holdings_consent(base_url, allow_llm_origin)
    parsed = _parse_holdings_with_llm(content, api_key=api_key, base_url=base_url, model=model)
    # Preview must identify unbookable rows even without an initialized ledger.
    _, rejected = importable_holdings(parsed.get("holdings") or [])
    parsed.pop("rejected_holdings", None)
    if rejected:
        parsed["rejected_holdings"] = rejected
    return parsed


_KIND_MAP = {"stock": "equity"}  # parser 出 "stock"，HoldingV2 schema 要 "equity"
_VALID_KINDS = {"equity", "etf", "metal", "crypto", "bond", "fund", "other"}


def _first_number(h: Dict[str, Any], *keys: str) -> float | None:
    for key in keys:
        value = h.get(key)
        if value is None or value == "" or isinstance(value, bool):
            continue
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            continue
        if math.isfinite(number):
            return number
    return None


def _positive_units(value: Any) -> float:
    """Validate actual positions at import only. Tracking and pending orders have separate rules."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ValueError("expected positive units")
    try:
        units = float(value)
    except (ValueError, OverflowError):
        raise ValueError("expected positive units") from None
    if not math.isfinite(units) or units <= 0:
        raise ValueError("expected positive units")
    return units


def _fund_amount_only(value: Any) -> bool:
    """A missing quantity or a zero placeholder, never a negative or malformed quantity."""
    if value is None or value == "":
        return True
    if isinstance(value, bool):
        return False
    try:
        return float(value) == 0
    except (TypeError, ValueError, OverflowError):
        return False


def importable_holdings(
    rows: list[dict[str, Any]],
) -> tuple[list[tuple[int, dict[str, Any]]], dict[str, str]]:
    """Keep valid rows independent, including a later correction of a rejected row."""
    valid, rejected = [], {}
    for index, row in enumerate(rows, 1):
        if not str(row.get("symbol") or "").strip():
            rejected[f"row {index}"] = "缺少标的代码，未入账。"
            continue
        if str(row.get("kind")).lower() == "fund" and str(row.get("cost_currency") or "CNY").upper() != "CNY":
            key = str(row["symbol"])
            rejected[key if key not in rejected else f"row {index}"] = "场外基金只支持人民币计价，未入账。"
            continue
        try:
            units = _positive_units(row.get("units"))
        except ValueError:
            symbol = canonical_symbol(str(row.get("symbol") or ""), row.get("kind"))
            key = symbol if symbol and symbol not in rejected else f"row {index}"
            rejected[key] = "持仓数量缺失或无效，未入账。请补充大于 0 的实际股数、份额或克数，金额不能代替数量。"
            continue
        valid.append((index, {**row, "units": units}))
    return valid, rejected


def _matching_nav_date(nav_date: str, supplied: str | None) -> bool:
    try:
        day = date.fromisoformat(nav_date)
    except (TypeError, ValueError):
        return False
    return day <= datetime.now(ZoneInfo("Asia/Shanghai")).date() and (supplied is None or supplied == nav_date)


def enrich_fund_holdings(parsed: Dict[str, Any]) -> Dict[str, Any]:
    """规范化场外基金 symbol，并由“持有金额 + P&L + 最新净值”反推份额/均价。

    只改变 ``kind=fund`` 的条目。净值源失败时保留原始输入供用户核对，
    在 ``warnings`` 中点名该基金，未换算成功的行不能入账。
    """
    from openinvest.utils.eastmoney_fund import (
        canonical_fund_symbol,
        fetch_fund_nav,
    )

    out = dict(parsed)
    enriched: List[Dict[str, Any]] = []
    warnings: List[str] = []
    for raw in parsed.get("holdings") or []:
        h = dict(raw)
        kind = _KIND_MAP.get(str(h.get("kind") or "").lower(), str(h.get("kind") or "").lower())
        if kind != "fund":
            enriched.append(h)
            continue

        h["symbol"] = canonical_fund_symbol(str(h.get("symbol") or ""))
        h["proxy_kind"] = "eastmoney_fund"
        h["cost_currency"] = str(h.get("cost_currency") or "CNY").strip().upper()
        h["unit_label"] = str(h.get("unit_label") or "份")

        market_value = _first_number(
            h, "market_value", "current_value", "holding_amount", "market_value_cny",
        )
        pnl = _first_number(h, "pnl", "pnl_cny", "holding_pnl")
        # Only the documented missing/zero placeholder can be inferred from a fund NAV.
        if _fund_amount_only(h.get("units")) and market_value is not None and market_value > 0:
            cost_basis = market_value - pnl if pnl is not None else 0
            eligible = h["cost_currency"] == "CNY" and math.isfinite(cost_basis) and cost_basis > 0
            snap = fetch_fund_nav(h["symbol"]) if eligible else None
            units = 0.0
            if (snap is not None and not snap.is_stale and math.isfinite(snap.nav) and snap.nav > 0
                    and _matching_nav_date(snap.nav_date, h.get("market_value_date"))):
                units = market_value / snap.nav
            avg_cost = cost_basis / units if units > 0 else 0.0
            if (math.isfinite(units) and round(units, 6) > 0 and math.isfinite(avg_cost)
                    and round(avg_cost, 6) > 0):
                h["unit_label"] = "份"
                h["units"] = round(units, 6)
                h["avg_cost"] = round(avg_cost, 6)
                h["nav_at_import"] = snap.nav
                h["nav_date_at_import"] = snap.nav_date
                h["market_value_at_import"] = round(market_value, 2)
                h["pnl_at_import"] = round(pnl, 2)
            else:
                sym = h["symbol"]
                warnings.append(
                    f"fund not converted: {sym}（{h.get('display_name') or sym}）持有金额 "
                    f"{market_value:,.2f} {h['cost_currency']} 没有换算出有效份额，未入账。请核对基金 App 的实际份额和成本价后重新导入。"
                )
        enriched.append(h)
    out["holdings"] = enriched
    if warnings:
        out["warnings"] = warnings
    return out


def _normalize_holding(h: Dict[str, Any]) -> Dict[str, Any]:
    """parser 输出 → portfolio 存储 shape（对齐 HoldingCreateRequest 字段 + kind 映射）。"""
    sym = str(h.get("symbol") or "").strip()
    kind = _KIND_MAP.get(str(h.get("kind") or "").lower(), str(h.get("kind") or "").lower())
    if kind not in _VALID_KINDS:
        kind = "other"
    if kind == "fund":
        from openinvest.utils.eastmoney_fund import canonical_fund_symbol
        sym = canonical_fund_symbol(sym)
    else:
        sym = canonical_symbol(sym)   # A 股裸码补 .SS / .SZ，否则入账后行情查不到
    return {
        "symbol": sym,
        "kind": kind,
        "units": _positive_units(h.get("units")),
        "unit_label": str(h.get("unit_label") or ("份" if kind == "fund" else "股")),
        "avg_cost": float(h.get("avg_cost") or 0),
        "cost_currency": str(h.get("cost_currency") or "CNY").upper(),
        "channel": str(h.get("channel") or "未指定"),
        "display_name": str(h.get("display_name") or sym),
        "proxy_kind": str(h.get("proxy_kind") or ("eastmoney_fund" if kind == "fund" else "direct")),
    }


def _apply_gold_booking(holding: Dict[str, Any]) -> None:
    holding.update(gold_booking(holding["symbol"], holding["cost_currency"], holding["unit_label"],
                                None, existing=True) or {})


class CashImportError(ValueError):
    """Invalid or ambiguous currency data; safe to present as a rejected import."""


def currency_keys(cash: dict[str, Any]) -> dict[str, str]:
    """Match legacy currency aliases without collapsing distinct stored balances."""
    if not isinstance(cash, dict):
        raise CashImportError("现金应按币种提供。")
    keys = {}
    for key, amount in cash.items():
        currency = str(key).strip().upper()
        if not currency or currency in keys:
            raise CashImportError(f"现金币种为空或重复，无法安全合并 {currency}")
        if isinstance(amount, bool):
            raise CashImportError(f"{currency} 现金不能使用布尔值。")
        try:
            value = float(amount)
        except (TypeError, ValueError, OverflowError):
            raise CashImportError(f"{currency} 现金金额无效。") from None
        if not math.isfinite(value):
            raise CashImportError(f"{currency} 现金金额无效。")
        keys[currency] = key
    return keys


def _plan_import(
    portfolio: Any, rows: list[tuple[int, dict[str, Any]]], cash_input: dict[str, Any],
    rejected: dict[str, str],
) -> tuple[Dict[str, Any], Dict[str, Any]]:
    from openinvest.utils.eastmoney_fund import canonical_fund_symbol

    holdings = list(portfolio.get("holdings") or [])
    existing = {str(h.get("symbol")): h for h in holdings}
    existing_funds = {canonical_fund_symbol(str(h.get("symbol") or "")): h for h in holdings
                      if h.get("kind") == "fund"}
    additions: List[Dict[str, Any]] = []
    skipped: List[str] = []
    zero_conflicts: List[str] = []
    for index, row in rows:
        norm = _normalize_holding(row)
        symbol = norm["symbol"]
        if not symbol:
            continue
        previous = existing_funds.get(symbol) or existing.get(resolve_symbol(symbol, holdings, norm["kind"]))
        if previous is not None:
            skipped.append(symbol)
            # An old zero can also be a watch or an unsettled order. Never overwrite it.
            if float(previous.get("units", 0)) == 0:
                zero_conflicts.append(symbol)
            continue
        try:
            _apply_gold_booking(norm)
        except ValueError as exc:
            rejected[symbol if symbol not in rejected else f"row {index}"] = str(exc)
            continue
        holdings.append(norm)
        existing[symbol] = norm
        additions.append(norm)

    cash = dict(portfolio.get("cash") or {})
    cash_set: Dict[str, float] = {}
    cash_skipped: Dict[str, float] = {}
    stored_keys = currency_keys(cash)
    for c, raw_key in currency_keys(cash_input).items():
        amt = cash_input[raw_key]
        key = stored_keys.get(c, c)
        if float(cash.get(key, 0) or 0) != 0:
            cash_skipped[c] = float(amt or 0)
        else:
            amount = round(float(amt or 0), 2)
            if amount == 0 and (rejected or zero_conflicts):
                continue
            if key != c:
                del cash[key]  # Only replace the alias when filling its zero balance.
            cash[c] = amount
            cash_set[c] = amount

    summary: Dict[str, Any] = {
        "added_holdings": [h["symbol"] for h in additions],
        "added_rows": [{k: h[k] for k in ("symbol", "kind", "units", "avg_cost", "cost_currency")}
                       for h in additions],
        "skipped_holdings": skipped,
        "rejected_holdings": rejected,
        "cash_set": cash_set,
        "cash_skipped": cash_skipped,
    }
    if zero_conflicts:
        summary["skipped_zero_units"] = zero_conflicts
    if (rejected or zero_conflicts) and not additions and not cash_set:
        summary["status"] = "validation_failed"
    return {"holdings": holdings, "cash": cash}, summary


class _NothingToBook(Exception):
    """Abort the locked transaction so a failed import doesn't consume its retry key."""


def commit_parsed(
    pm: Any, parsed: Dict[str, Any], *, dry_run: bool = False, idempotency_key: str | None = None,
) -> Dict[str, Any]:
    """Plan from a snapshot for previews and from the locked ledger for commits.

    Existing holdings and nonzero cash balances are preserved. Legacy CLI and REST callers
    still receive gold row rejections and can commit the remaining rows.
    """
    rows, rejected = importable_holdings(parsed.get("holdings") or [])
    cash = parsed.get("cash") or {}
    # Reject an amount-only batch before opening a write transaction or consuming a retry key.
    if not rows and rejected and not cash:
        _, summary = _plan_import({}, rows, cash, rejected)
        return summary
    if dry_run:
        _, summary = _plan_import(pm.portfolio, rows, cash, rejected)
        return summary
    transaction = pm._ledger_tx(idempotency_key) if idempotency_key else pm.with_portfolio_tx()
    try:
        with transaction as portfolio:
            updates, summary = _plan_import(portfolio, rows, cash, rejected)
            if summary.get("status") == "validation_failed":
                raise _NothingToBook
            portfolio.update(**updates)
    except _NothingToBook:
        return summary
    except _DuplicateKey:
        return _duplicate(idempotency_key)
    pm._reload()
    return summary


class HoldingsInputError(ValueError):
    """Invalid in-memory request, with a public error code as its message."""


class _ImportRow(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, allow_inf_nan=False)

    symbol: str
    units: float
    avg_cost: float = 0.0
    kind: str | None = None
    unit_label: str | None = None
    cost_currency: str | None = None
    channel: str | None = None
    display_name: str | None = None

    @field_validator("units", mode="before")
    @classmethod
    def _check_units(cls, value: Any) -> float:
        return _positive_units(value)

    @field_validator("avg_cost", mode="before")
    @classmethod
    def _check_number(cls, value: Any) -> Any:
        if isinstance(value, bool):
            raise ValueError("expected a number")
        return value


def _csv_import_rows(text: str) -> list[dict[str, str]]:
    reader = csv.reader(io.StringIO(text.removeprefix("\ufeff"), newline=""), strict=True)
    rows = []
    try:
        columns = [field.strip().lower() for field in next(reader, [])]
        fields = set(columns)
        if len(fields) != len(columns) or not {"symbol", "units"} <= fields <= set(_ImportRow.model_fields):
            raise HoldingsInputError("invalid_csv_header")
        for cells in reader:
            if not cells:
                continue
            if len(rows) == MAX_IMPORT_ROWS:
                raise HoldingsInputError("too_many_rows")
            if len(cells) != len(columns):
                raise HoldingsInputError("invalid_csv_column_count")
            rows.append({key: value for key, value in zip(columns, cells) if value.strip()})
    except csv.Error as exc:
        raise HoldingsInputError("invalid_csv") from exc
    return rows


def _bounded_import_rows(rows: list[dict[str, Any]] | None, csv_text: str | None) -> list[dict[str, Any]]:
    if (rows is None) == (csv_text is None):
        raise HoldingsInputError("provide_rows_or_csv_text")
    if rows is not None and not isinstance(rows, list):
        raise HoldingsInputError("invalid_rows")
    if rows is not None and len(rows) > MAX_IMPORT_ROWS:
        raise HoldingsInputError("too_many_rows")
    if csv_text is not None and not isinstance(csv_text, str):
        raise HoldingsInputError("invalid_csv_text")
    try:
        payload = csv_text if csv_text is not None else json.dumps(rows, ensure_ascii=False, separators=(",", ":"))
        payload_size = len(payload.encode("utf-8"))
    except (TypeError, ValueError, RecursionError) as exc:
        raise HoldingsInputError("invalid_input_encoding") from exc
    if payload_size > MAX_IMPORT_BYTES:
        raise HoldingsInputError("payload_too_large")
    records = _csv_import_rows(csv_text) if csv_text is not None else rows
    if not records:
        raise HoldingsInputError("empty_import")
    return records


def parse_import_rows(
    rows: list[dict[str, Any]] | None, csv_text: str | None,
) -> tuple[Dict[str, Any], list[Dict[str, Any]]]:
    """Validate literal MCP data before taking a write lock, without a file or LLM."""
    from openinvest.utils.eastmoney_fund import extract_fund_code

    normalized = []
    errors = []
    for i, record in enumerate(_bounded_import_rows(rows, csv_text), start=1):
        try:
            row = _ImportRow.model_validate(record)
            raw = row.model_dump()
            kind = (row.kind or ("fund" if row.symbol.upper().startswith("FUND:") else "other")).lower()
            if kind not in _VALID_KINDS and kind not in _KIND_MAP:
                errors.append({"row": i, "field": "kind", "code": "invalid_kind"})
                continue
            if (kind == "fund" or row.symbol.upper().startswith("FUND:")) and (
                kind != "fund" or extract_fund_code(row.symbol) is None
            ):
                errors.append({"row": i, "field": "symbol", "code": "invalid_fund_symbol"})
                continue
            if kind == "fund" and (row.cost_currency or "CNY").upper() != "CNY":
                errors.append({"row": i, "field": "cost_currency", "code": "fund_requires_cny"})
                continue
            raw["kind"] = kind
            holding = _normalize_holding(raw)
            Holding.model_validate(holding)
        except ValidationError as exc:
            for error in exc.errors(include_input=False, include_context=False, include_url=False):
                field = error["loc"][0] if error["loc"] else None
                errors.append({"row": i, "code": error["type"],
                               **({"field": field} if field in _ImportRow.model_fields else {})})
            continue
        try:
            _apply_gold_booking(holding)
        except ValueError:
            errors.append({"row": i, "code": "gold_requires_cny_per_gram"})
            continue
        normalized.append(holding)
    return {"holdings": normalized}, errors
