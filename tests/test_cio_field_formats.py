"""CIO memo 字段解析容忍 LLM 的常见写法：货币符号、千分位、正负号、markdown 加粗、句末句号。

旧正则 SUGGESTED_ALLOC_xxx: (-?\\d+) 把 10,000 读成 10、¥800 读成 0（存档里有 3 次带 ¥ 的金额被记成 0）；
CONFIDENCE 的 [\\d.]+ 把 "0.72." 的句号吃进去，float 抛错整轮作废。JSON 金额只接受整数和明确的整数字符串。
"""
from __future__ import annotations

import json

import pytest

from openinvest.core.committee import parse_cio_memo
from openinvest.core.config import reset_config


@pytest.fixture(autouse=True)
def _reset_config():
    reset_config()
    yield
    reset_config()


def _memo(alloc: str) -> str:
    return f"VERDICT: ACCUMULATE\nCONFIDENCE: 0.6\nDOMINANT_VIEW: quant\nSUGGESTED_ALLOC_CNY: {alloc}\n"


@pytest.mark.parametrize("raw,expected", [
    ("5000", 5000), ("10,000", 10000), ("¥800", 800), ("¥5,000", 5000), ("-3,000", -3000),
    ("-¥78,000", -78000), ("¥-3000", -3000), ("+5000", 5000), ("**5000**", 5000),
    ("−2000", -2000), ("5000 元", 5000), ("0", 0), ("N/A", 0),
    # 全角 ￥ / 币种前缀（基准币种 AUD 时 LLM 常写 A$ / AUD）
    ("￥5,000", 5000), ("A$5,000", 5000), ("AUD 5,000", 5000), ("AUD5000", 5000),
    ("-A$3,000", -3000), ("**AUD 5,000**", 5000),
    # 值为空、下一行是编号/无序列表：不能跨行读成 1 / -3000
    ("\n1. 执行计划", 0), ("\n- 3000 元分批买入", 0),
])
def test_alloc_text_formats(raw, expected):
    assert parse_cio_memo(_memo(raw))["alloc_cny"] == expected


@pytest.mark.parametrize("raw,expected", [
    (5000, 5000), (0, 0), (-5000, -5000), ("5000", 5000), ("5,000", 5000),
    ("-3,000", -3000), ("+5,000", 5000),
])
def test_alloc_json_values(raw, expected):
    fields = {"verdict": "ACCUMULATE" if expected >= 0 else "TRIM", "confidence": 0.5, "dominant_view": "macro", "suggested_alloc_cny": raw}
    if expected < 0:fields["exit_intent"]="risk_reduction"
    proposal = parse_cio_memo("(json)", fields=fields)
    assert proposal["alloc_cny"] == expected
    assert "_invalid_json_fields" not in proposal["_raw_proposal"]


@pytest.mark.parametrize("raw", [
    5000.0, float("nan"), float("inf"), "1e4", "¥-3,000", "￥5,000", "AUD 5,000",
])
def test_alloc_json_rejects_non_integer_formats(raw):
    proposal = parse_cio_memo("(json)", fields={"verdict": "ACCUMULATE", "suggested_alloc_cny": raw})
    assert proposal["alloc_cny"] == 0
    assert proposal["_raw_proposal"]["_invalid_json_fields"] == ["suggested_alloc_cny"]


def test_alloc_unparseable_warns(caplog):
    """字段存在但读不出数字 → 0 且打 warning（别悄悄落成 0）；两条路径都覆盖。"""
    with caplog.at_level("WARNING", logger="openinvest.core.committee.cio_parse"):
        assert parse_cio_memo(_memo("约五千"))["alloc_cny"] == 0
        fields = {"verdict": "HOLD", "confidence": 0.5, "dominant_view": "macro", "suggested_alloc_cny": "N/A"}
        proposal = parse_cio_memo("(json)", fields=fields)
        assert proposal["alloc_cny"] == 0
        assert proposal["_raw_proposal"]["_invalid_json_fields"] == ["suggested_alloc_cny"]
    assert "金额字段读不出数字" in caplog.text
    assert "JSON 金额字段不是整数" in caplog.text


def test_confidence_trailing_period_parses():
    r = parse_cio_memo("VERDICT: HOLD\nCONFIDENCE: 0.72.\nDOMINANT_VIEW: risk\nSUGGESTED_ALLOC_CNY: 0")
    assert r["confidence"] == 0.72


@pytest.mark.parametrize("reason", ["wait_for_entry_quote", "wait_for_market_evidence", "wait_for_edge"])
@pytest.mark.parametrize("json_mode", [False, True])
def test_hold_reason_survives_both_protocols_and_is_retained_before_a_worker_failure(reason, json_mode):
    text = f"VERDICT: HOLD\nCONFIDENCE: 0.7\nHOLD_REASON: {reason}\nSUGGESTED_ALLOC_CNY: 0"
    fields = {"verdict": "HOLD", "confidence": 0.7, "hold_reason": reason, "suggested_alloc_cny": 0} if json_mode else None
    normal = parse_cio_memo(text, fields=fields)
    assert normal["verdict"] == "HOLD"
    assert normal["hold_reason"] == normal["_raw_proposal"]["hold_reason"] == reason

    degraded = parse_cio_memo(text, fields=fields, worker_brief="RISK: [WORKER_UNAVAILABLE] reason=retry_exhausted")
    assert degraded["verdict"] == "UNCLEAR" and degraded["hold_reason"] == "worker_unavailable"
    assert degraded["_raw_proposal"]["hold_reason"] == reason


def test_markdown_bold_fields():
    r = parse_cio_memo(
        "**VERDICT**: **ACCUMULATE**\n**CONFIDENCE:** 0.6\nDOMINANT_VIEW: **quant**\n"
        "**SUGGESTED_ALLOC_CNY**: **¥5,000**\n"
    )
    assert (r["verdict"], r["confidence"], r["dominant_view"], r["alloc_cny"]) == (
        "ACCUMULATE", 0.6, "quant", 5000)

@pytest.mark.parametrize(("previous", "actual"), [("HOLD", "ACCUMULATE"), ("BUY", "HOLD"), ("HOLD", "SELL")])
def test_only_explicit_fields_supply_the_current_proposal(previous, actual):
    amount = -100 if actual == "SELL" else 0 if actual == "HOLD" else 100
    raw = (f'Last review cited "VERDICT: {previous}, CONFIDENCE: 0.1, SUGGESTED_ALLOC_CNY: 999".\n'
           f'PREVIOUS_VERDICT: {previous}\n**VERDICT:** **{actual}**\r\n'
           f'CONFIDENCE: 0.7\nSUGGESTED_ALLOC_CNY: {amount}')
    parsed = parse_cio_memo(raw, unavailable_workers=[])
    assert parsed["raw"] == raw
    assert parsed["_raw_proposal"]["verdict"] == parsed["verdict"] == actual
    assert parsed["_raw_proposal"]["alloc_cny"] == amount and parsed["confidence"] == 0.7
    assert parsed["alloc_cny"] == amount


@pytest.mark.parametrize("memo", [
    "Previous VERDICT: HOLD.", "PREVIOUS_VERDICT: BUY", "> VERDICT: SELL",
    "VERDICT: HOLDING", "VERDICT: BUY | ACCUMULATE | HOLD | TRIM | SELL",
    "VERDICT:\nBUY", "VERDICT: N/A\n- **VERDICT:** BUY", "VERDICT: BUY\nVERDICT: HOLD",
])
def test_missing_ambiguous_or_echoed_direction_is_unclear(memo):
    parsed = parse_cio_memo(memo + "\nSUGGESTED_ALLOC_CNY: 100")
    assert parsed["decision_status"] == "REVIEW_REQUIRED" and parsed["alloc_cny"] == 0
    assert parsed["_raw_proposal"]["alloc_cny"] == 100
    assert parsed["verdict"] == parsed["_raw_proposal"]["verdict"] == "UNCLEAR"
    if memo.count("VERDICT:") > 1:
        assert "VERDICT" in parsed["_duplicate_protocol_fields"]


_REASSESSMENT = {
    "next_bank_posting": True,
    "conditions": [],
    "logic": "all",
    "expires_at": "2026-12-02T20:00:00+08:00",
    "change_reason": "Check whether the sell-side recovery survives the new posting with a usable entry ask.",
}


@pytest.mark.parametrize("verdict", ["BUY", "ACCUMULATE", "TRIM", "SELL"])
@pytest.mark.parametrize("structured", [False, True])
def test_reassessment_plan_is_optional_and_survives_both_protocols(verdict, structured):
    from openinvest.core.committee.cio_parse import strict_cio_json
    from openinvest.core.committee.scenarios import validate_scenarios
    from openinvest.services.position_facts import build_position_facts

    legacy = parse_cio_memo(f"VERDICT: {verdict}")
    assert "reassessment_plan" not in legacy and "reassessment_plan" not in legacy["_raw_proposal"]
    ordinary = {"conditions": [{"metric": "bank_bid", "op": ">", "value": 700, "unit": "CNY/g"}]}
    risk = {"conditions": [{"metric": "bank_bid", "op": "<", "value": 690, "unit": "CNY/g"}]}
    fields = {"verdict": verdict, "confidence": 0.6, "review_plan": ordinary,
              "risk_review_plan": risk, "reassessment_plan": _REASSESSMENT}
    if structured:
        raw = "Reassess only when a fresh posting arrives."
        parsed = parse_cio_memo(raw, fields=strict_cio_json(json.dumps(fields)))
    else:
        raw = (
            f"VERDICT: {verdict}\nCONFIDENCE: 0.6\nREVIEW_PLAN_JSON: {json.dumps(ordinary)}\n"
            f"RISK_REVIEW_PLAN_JSON: {json.dumps(risk)}\nREASSESSMENT_PLAN_JSON: {json.dumps(_REASSESSMENT)}"
        )
        parsed = parse_cio_memo(raw)
    proposal = parsed["_raw_proposal"]
    assert parsed["reassessment_plan"] == proposal["reassessment_plan"] == _REASSESSMENT
    assert proposal["review_plan"] == ordinary and proposal["risk_review_plan"] == risk
    assert not validate_scenarios(build_position_facts("BOT-CNY-GOLD"), [], memo=raw, fields=proposal)["errors"]


@pytest.mark.parametrize("verdict,plan,symbol", [
    ("HOLD", _REASSESSMENT, "BOT-CNY-GOLD"),
    ("UNCLEAR", _REASSESSMENT, "BOT-CNY-GOLD"),
    ("BUY", {}, "BOT-CNY-GOLD"),
    ("BUY", {**_REASSESSMENT, "next_bank_posting": 1}, "BOT-CNY-GOLD"),
    ("BUY", {**_REASSESSMENT, "conditions": [{"metric": "bank_ask"}]}, "BOT-CNY-GOLD"),
    ("SELL", {**_REASSESSMENT, "logic": "any"}, "BOT-CNY-GOLD"),
    ("TRIM", {**_REASSESSMENT, "change_reason": ""}, "BOT-CNY-GOLD"),
    ("TRIM", {**_REASSESSMENT, "expires_at": "2026-12-02T20:00:00"}, "BOT-CNY-GOLD"),
    ("ACCUMULATE", _REASSESSMENT, "GC=F"),
])
def test_invalid_reassessment_plan_withholds_qualified_action(verdict, plan, symbol):
    from openinvest.core.committee.scenarios import apply_scenario_validation, validate_scenarios
    from openinvest.services.position_facts import build_position_facts

    parsed = parse_cio_memo("", fields={"verdict": verdict, "confidence": 0.7,
                                      "suggested_alloc_cny": 1000, "reassessment_plan": plan})
    validation = validate_scenarios(build_position_facts(symbol), [], fields=parsed["_raw_proposal"])
    assert any(row.get("path", "").startswith("reassessment_plan") for row in validation["errors"])
    apply_scenario_validation(parsed, validation)
    assert parsed["alloc_cny"] == 0 and parsed["decision_status"] == "REVIEW_REQUIRED"


def test_malformed_text_reassessment_plan_is_not_discarded():
    from openinvest.core.committee.scenarios import validate_scenarios
    from openinvest.services.position_facts import build_position_facts

    raw = "VERDICT: BUY\nREASSESSMENT_PLAN_JSON: {unclosed"
    parsed = parse_cio_memo(raw)
    validation = validate_scenarios(build_position_facts("BOT-CNY-GOLD"), [], memo=raw, fields=parsed["_raw_proposal"])
    assert {"code": "invalid_protocol_json", "path": "reassessment_plan"} in validation["errors"]


def test_hold_can_request_one_posting_review_even_while_waiting_for_action_evidence():
    from openinvest.core.committee.scenarios import validate_scenarios
    from openinvest.services.position_facts import build_position_facts

    parsed = parse_cio_memo("", fields={"verdict": "HOLD", "hold_reason": "wait_for_market_evidence",
                                      "review_plan": _REASSESSMENT})
    validation = validate_scenarios(build_position_facts("BOT-CNY-GOLD"), [], fields=parsed["_raw_proposal"])
    assert validation["errors"] == []
    assert parsed["hold_reason"] == "wait_for_market_evidence"
    assert "reassessment_plan" not in parsed
