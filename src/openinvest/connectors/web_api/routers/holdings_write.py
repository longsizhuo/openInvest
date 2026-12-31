"""holdings_write 路由 — 从 web_api.py 按 tag 拆分（行为不变）。"""
from __future__ import annotations

import logging
from typing import Any, Dict

from fastapi import APIRouter, Body, Depends, HTTPException

from openinvest.core.portfolio_manager import PortfolioManager, assert_no_in_transit

from openinvest.connectors.web_api.models import (
    HoldingCreateRequest,
    HoldingPatchRequest,
    HoldingsImportRecipient,
    HoldingsImportRequest,
    HoldingsImportResponse,
    HoldingV2,
    PositionLimitsRequest,
)
from openinvest.connectors.web_api.deps import get_pm

log = logging.getLogger("web_api")
from openinvest.connectors.web_api.routers.read import _build_holding_v2

router = APIRouter()


@router.put("/api/position_limits", tags=["holdings_write"])
def put_position_limits(body: PositionLimitsRequest, pm: PortfolioManager = Depends(get_pm)) -> dict:
    """记录券商观察到的可卖数量与每手数量。"""
    try:
        return pm.confirm_position_limits(**body.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/api/holdings/import/recipient", response_model=HoldingsImportRecipient, tags=["holdings_write"])
def holdings_import_recipient() -> HoldingsImportRecipient:
    """Display the destination before the client sends any holdings."""
    from openinvest.services.holdings_import import holdings_origin
    from openinvest.utils.llm import get_llm_config_safe
    _, base_url, _, _ = get_llm_config_safe()
    try:
        return HoldingsImportRecipient(origin=holdings_origin(base_url))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/api/holdings/import", response_model=HoldingsImportResponse, tags=["holdings_write"])
def import_holdings(
    body: HoldingsImportRequest = Body(...), pm: PortfolioManager = Depends(get_pm)
) -> HoldingsImportResponse:
    """自由文本/CSV 持仓描述 → LLM 解析成结构化持仓。GUI 小白粘贴券商持仓、agent 批量录入都走这。

    两种操作都需要 allow_llm_origin 与当前服务来源一致，否则返回 403。
    commit=false（默认）：只返回解析预览，**不落盘**（让用户/GUI 先确认）。
    commit=true：**非破坏**写入 —— 只加 portfolio 里还没有的 symbol、cash 只填当前为 0 的币种，
    已存在的 symbol / 已有余额的币种跳过并在 summary 里报告，绝不覆盖真实数据（重复导入幂等）。
    需要后端配 LLM key（无 key → 400）。等价 CLI `run.sh import`。
    """
    from openinvest.services.holdings_import import CashImportError, HoldingsConsentRequired, commit_parsed, parse_holdings

    try:
        parsed = parse_holdings(body.content, allow_llm_origin=body.allow_llm_origin)
    except HoldingsConsentRequired as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as e:  # 无 LLM key
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:  # noqa: BLE001  LLM 调用/解析失败
        raise HTTPException(status_code=502, detail=f"LLM 解析失败: {e}")

    try:
        summary = commit_parsed(pm, parsed) if body.commit else None
    except CashImportError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    committed = summary is not None and summary.get("status") != "validation_failed"
    return HoldingsImportResponse(parsed=parsed, committed=committed, summary=summary)


@router.post("/api/holdings", response_model=HoldingV2, tags=["holdings_write"])
def add_holding(body: HoldingCreateRequest = Body(...), pm: PortfolioManager = Depends(get_pm)) -> HoldingV2:
    """新增持仓（任意 yfinance symbol）。symbol 已存在 → 409"""
    new_holding = body.model_dump(exclude_none=True)
    new_holding["cost_currency"] = str(new_holding["cost_currency"]).upper()

    with pm.with_portfolio_tx() as p:
        holdings = list(p.get("holdings") or [])
        if any(h.get("symbol") == body.symbol for h in holdings):
            raise HTTPException(status_code=409, detail=f"symbol {body.symbol} 已存在；用 PUT 更新或先 DELETE")
        holdings.append(new_holding)
        p["holdings"] = holdings
    pm._reload()

    h = pm.holdings.find(body.symbol)
    if h is None:  # 防御
        raise HTTPException(status_code=500, detail="新增后读不到，数据可能撕裂")
    return _build_holding_v2(h)


@router.put("/api/holdings/{symbol}", response_model=HoldingV2, tags=["holdings_write"])
def update_holding(symbol: str, body: HoldingPatchRequest = Body(...), pm: PortfolioManager = Depends(get_pm)) -> HoldingV2:
    """部分字段更新单个 holding（仅传非空字段会被改写）"""
    patch = body.model_dump(exclude_none=True)
    if not patch:
        raise HTTPException(status_code=400, detail="patch 必须含至少一个字段")
    if "cost_currency" in patch:
        patch["cost_currency"] = str(patch["cost_currency"]).upper()

    with pm.with_portfolio_tx() as p:
        holdings = list(p.get("holdings") or [])
        target = next((h for h in holdings if h.get("symbol") == symbol), None)
        if target is None:
            raise HTTPException(status_code=404, detail=f"symbol {symbol} 不存在")
        target.update(patch)
        p["holdings"] = holdings
    pm._reload()
    h = pm.holdings.find(symbol)
    if h is None:
        raise HTTPException(status_code=500, detail="更新后读不到")
    return _build_holding_v2(h)


@router.delete("/api/holdings/{symbol}", tags=["holdings_write"])
def delete_holding(symbol: str, pm: PortfolioManager = Depends(get_pm)) -> Dict[str, Any]:
    """删除持仓。units > 0 时拒绝（避免数据丢失），用户必须先卖光或显式 set units=0；
    场外基金还有在途申购单时也拒绝（现金已扣、订单只存在这一行里，删了钱就凭空消失，ADR-027）"""
    with pm.with_portfolio_tx() as p:
        holdings = list(p.get("holdings") or [])
        target = next((h for h in holdings if h.get("symbol") == symbol), None)
        if target is None:
            raise HTTPException(status_code=404, detail=f"symbol {symbol} 不存在")
        if not target.get("is_tracking_only") and float(target.get("units", 0) or 0) > 0:
            raise HTTPException(
                status_code=400,
                detail=f"{symbol} 持仓 {target.get('units')} > 0，请先卖光或显式 set units=0",
            )
        try:
            assert_no_in_transit(target, symbol)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        p["holdings"] = [h for h in holdings if h.get("symbol") != symbol]
    pm._reload()
    return {"ok": True, "deleted": symbol}
