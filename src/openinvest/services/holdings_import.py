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
from typing import Any, Dict, List, Optional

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
      "units": <number>,
      "unit_label": "<股|份|克|个|盎司>",
      "avg_cost": <number>,
      "market_value": <number, optional>,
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
  原样输出 market_value 和 pnl，units/avg_cost 先填 0，后端会按最新单位净值换算。
  pnl 只取“持有收益/持仓收益”（相对当前持有成本），不要用“累计收益”（含已赎回和分红）。
- 货币基金/余额宝/朝朝宝/银行理财: 不放 holdings，并入 cash

币种规则：
- 用户没说币种 → CNY
- 美元/USD → USD; 澳元/AUD → AUD; 港元/HKD → HKD

数值规则：
- 用户没说均价 → avg_cost: 0
- 用户没说渠道 → channel: "未指定"
- 缺字段就用合理默认，不要抛错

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
    return _parse_holdings_with_llm(content, api_key=api_key, base_url=base_url, model=model)


_KIND_MAP = {"stock": "equity"}  # parser 出 "stock"，HoldingV2 schema 要 "equity"
_VALID_KINDS = {"equity", "etf", "metal", "crypto", "bond", "fund", "other"}


def _first_number(h: Dict[str, Any], *keys: str) -> float:
    for key in keys:
        value = h.get(key)
        if value is None or value == "":
            continue
        try:
            return float(value)
        except (TypeError, ValueError):
            continue
    return 0.0


def enrich_fund_holdings(parsed: Dict[str, Any]) -> Dict[str, Any]:
    """规范化场外基金 symbol，并由“持有金额 + P&L + 最新净值”反推份额/均价。

    只改变 ``kind=fund`` 的条目。净值源失败时保留 0 份，绝不编造份额；每只没换算成的
    基金在 ``warnings`` 里点名（init / import / POST /api/holdings/import 都原样带出），
    agent 才会告诉用户，而不是默默入账一只市值 0 的基金。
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
        h["cost_currency"] = "CNY"
        h["unit_label"] = str(h.get("unit_label") or "份")

        units = _first_number(h, "units")
        avg_cost = _first_number(h, "avg_cost")
        market_value = _first_number(
            h, "market_value", "current_value", "holding_amount", "market_value_cny",
        )
        pnl = _first_number(h, "pnl", "pnl_cny", "holding_pnl")
        if units <= 0 and market_value > 0:
            snap = fetch_fund_nav(h["symbol"])
            if snap is not None and snap.nav > 0:
                units = market_value / snap.nav
                cost_basis = market_value - pnl
                avg_cost = cost_basis / units if cost_basis > 0 else 0.0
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
                    f"{market_value:,.2f} CNY 没换算成份额——最新净值取不到（lsjz 和 pingzhongdata 都失败），"
                    "units=0，入账后市值显示 0。告诉用户；问基金 App 里的持有份额和成本价，"
                    f"已入账的先 `run.sh delete_holding --symbol {sym} --force`，再 `run.sh buy --symbol {sym} "
                    "--kind fund --unit-label 份 --units <份额> --price <成本价> --existing-position` 重录（都不动现金）"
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
        "units": float(h.get("units") or 0),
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


def _plan_import(portfolio: Any, parsed: Dict[str, Any]) -> tuple[Dict[str, Any], Dict[str, Any]]:
    from openinvest.utils.eastmoney_fund import canonical_fund_symbol

    holdings = list(portfolio.get("holdings") or [])
    existing = {str(h.get("symbol")) for h in holdings}
    existing_funds = {canonical_fund_symbol(str(h.get("symbol") or "")) for h in holdings
                      if h.get("kind") == "fund"}
    additions: List[Dict[str, Any]] = []
    skipped: List[str] = []
    rejected: Dict[str, str] = {}
    for row in parsed.get("holdings") or []:
        norm = _normalize_holding(row)
        symbol = norm["symbol"]
        if not symbol:
            continue
        if symbol in existing_funds or resolve_symbol(symbol, holdings, norm["kind"]) in existing:
            skipped.append(symbol)
            continue
        try:
            _apply_gold_booking(norm)
        except ValueError as exc:
            rejected[symbol] = str(exc)
            continue
        holdings.append(norm)
        existing.add(symbol)
        additions.append(norm)

    cash = dict(portfolio.get("cash") or {})
    cash_set: Dict[str, float] = {}
    cash_skipped: Dict[str, float] = {}
    for ccy, amt in (parsed.get("cash") or {}).items():
        c = str(ccy).upper()
        if float(cash.get(c, 0) or 0) > 0:
            cash_skipped[c] = float(amt or 0)
        else:
            cash[c] = round(float(amt or 0), 2)
            cash_set[c] = cash[c]

    return {"holdings": holdings, "cash": cash}, {
        "added_holdings": [h["symbol"] for h in additions],
        "added_rows": [{k: h[k] for k in ("symbol", "kind", "units", "avg_cost", "cost_currency")}
                       for h in additions],
        "skipped_holdings": skipped,
        "rejected_holdings": rejected,
        "cash_set": cash_set,
        "cash_skipped": cash_skipped,
    }


def commit_parsed(
    pm: Any, parsed: Dict[str, Any], *, dry_run: bool = False, idempotency_key: str | None = None,
) -> Dict[str, Any]:
    """Plan from a snapshot for previews and from the locked ledger for commits.

    Existing holdings and positive cash balances are preserved. Legacy CLI and REST callers
    still receive gold row rejections and can commit the remaining rows.
    """
    if dry_run:
        _, summary = _plan_import(pm.portfolio, parsed)
        return summary
    transaction = pm._ledger_tx(idempotency_key) if idempotency_key else pm.with_portfolio_tx()
    try:
        with transaction as portfolio:
            updates, summary = _plan_import(portfolio, parsed)
            portfolio.update(**updates)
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

    @field_validator("units", "avg_cost", mode="before")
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
