"""decisions 路由 — Decision Accounting 统一决策视图（issue #133 Decision 9）。

GET  /api/decisions            决议 ↔ 干预 ↔ 执行 ↔ 结果 读时 join + 采纳率汇总
POST /api/decisions/execution  宿主 Agent 回写执行/拒绝（executions.jsonl，幂等 ADR-016）
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, HTTPException, Query

from openinvest.connectors.web_api.models import (
    DecisionExecution,
    DecisionsResponse,
    DecisionsSummary,
    RecordExecutionRequest,
    RecordFeedbackRequest,
)

log = logging.getLogger("web_api")

router = APIRouter()


@router.get("/api/user_action_plan", tags=["decisions"])
def get_user_action_plan() -> dict:
    """当前账户的只读交易方案与风险复核。"""
    from openinvest.services.action_plan import build_action_plan
    return build_action_plan()


@router.get("/api/user_alpha_scoreboard", tags=["decisions"])
def get_user_alpha_scoreboard(days: int = Query(90, ge=1, le=3650),
                              window_days: int = Query(30)) -> dict:
    """同一窗口的系统、用户与被动持有净结果。"""
    from openinvest.services.user_alpha import user_alpha_scorecard
    if window_days not in (1, 7, 30):
        raise HTTPException(status_code=422, detail="window_days must be 1, 7 or 30")
    return user_alpha_scorecard(days=days, window_days=window_days)


@router.get("/api/decisions", response_model=DecisionsResponse, tags=["decisions"])
def get_decisions(days: int = Query(90, ge=1, le=3650)) -> DecisionsResponse:
    """统一决策视图：每条委员会决议 join 规则干预 / 用户执行 / 事后结果。最新在前。"""
    from openinvest.core.decision_ledger import list_decisions, summarize_decisions
    ds = list_decisions(days=days)
    return DecisionsResponse(
        count=len(ds),
        summary=DecisionsSummary(**summarize_decisions(ds)),
        decisions=ds,
    )


@router.post("/api/decisions/execution", response_model=DecisionExecution,
             tags=["decisions"])
def post_execution(body: RecordExecutionRequest) -> DecisionExecution:
    """记录用户对某决议的执行/拒绝 + 原因（Reason Loop 的存储端，采集在宿主 Agent）。"""
    from openinvest.core.decision_ledger import record_execution
    try:
        rec = record_execution(**body.model_dump(exclude_none=True))
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    return DecisionExecution(**{k: rec.get(k) for k in DecisionExecution.model_fields})


@router.post("/api/decisions/feedback", tags=["decisions"])
def post_feedback(body: RecordFeedbackRequest) -> dict:
    """记录用户对所见方案的表态，与是否成交独立。"""
    from openinvest.core.decision_ledger import record_feedback
    try:
        return record_feedback(**body.model_dump(exclude_none=True))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
