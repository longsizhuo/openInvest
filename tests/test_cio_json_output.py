"""P1 — CIO JSON Output 路径：parse_cio_memo(fields=...) 与 regex 同口径，
负 alloc 保号（治 TRIM 被吞那类 regex bug），sanity checks 照旧生效，
worker_brief backstop 在 JSON 模式（CIO 输出不回显哨兵）下仍能强制 HOLD。
+ supports_json_output 门控（默认尝试 + env 优雅覆盖，非 provider==）。"""
import json
import os

import pytest

from openinvest.core.committee.cio_parse import parse_cio_memo, strict_cio_json
from openinvest.core.committee.reasoning_quality import alternative_contract
from openinvest.core.committee.scenarios import apply_scenario_validation, narrative_schema_errors, validate_scenarios
from openinvest.utils.llm import supports_json_output


def test_fields_basic_same_shape_as_regex():
    fields = {"verdict": "accumulate", "confidence": 0.7, "dominant_view": "quant",
              "suggested_alloc_cny": 5000, "trim_reason": None}
    r = parse_cio_memo("(json mode raw)", fields=fields)
    assert r["verdict"] == "ACCUMULATE"      # 大写归一
    assert r["confidence"] == 0.7
    assert r["dominant_view"] == "quant"
    assert r["alloc_cny"] == 5000


def test_fields_preserve_negative_alloc():
    # P1 的核心价值：JSON 保住负号，不再靠 regex（曾把 TRIM 负 alloc 吞掉）
    fields = {"verdict": "TRIM", "confidence": 0.6, "suggested_alloc_cny": -5000,
              "trim_reason": "stop_loss", "reentry_price": 950,
              "reentry_condition": "跌破 ¥950", "expected_path": "回踩后再加"}
    r = parse_cio_memo("(json)", fields=fields, current_price=1000.0)
    assert r["verdict"] == "TRIM"
    assert r["alloc_cny"] == -5000
    assert r["reentry_price"] == 950.0


def test_fields_confidence_shadow_does_not_rewrite_action():
    # Confidence is not a calibrated event probability or a directional veto.
    r = parse_cio_memo("(json)", fields={"verdict": "BUY", "confidence": 0.99,
                                         "suggested_alloc_cny": 3000})
    assert r["verdict"] == "BUY"
    assert r["alloc_cny"] == 3000
    assert r["_legacy_confidence_rule_shadow"]["applied"] is False


def test_fields_worker_unavailable_backstop_via_brief():
    # JSON 输出可不回显失败标记，解析仍检查原始角色简报。
    fields = {"verdict": "BUY", "confidence": 0.9, "suggested_alloc_cny": 8000}
    brief = "QUANT: ...\nRISK: [WORKER_UNAVAILABLE] reason=retry_exhausted\n"
    r = parse_cio_memo("(json, 无哨兵)", fields=fields, worker_brief=brief)
    assert r["verdict"] == "UNCLEAR" and r["decision_status"] == "DATA_UNTRUSTED"
    assert r["_raw_proposal"]["verdict"] == "BUY"
    assert r["confidence"] == 0 and r["alloc_cny"] == 0


def test_fields_accept_explicit_unclear_without_creating_an_action():
    result = parse_cio_memo("(json)", fields={"verdict": "UNCLEAR", "confidence": 0, "suggested_alloc_cny": 8000})
    assert result["verdict"] == result["_raw_proposal"]["verdict"] == "UNCLEAR"
    assert result["alloc_cny"] == 0 and result["decision_status"] == "REVIEW_REQUIRED"


def test_fields_garbage_degrades_not_crash():
    # 字段类型异常 → 退化到默认值，不抛
    r = parse_cio_memo("x", fields={"verdict": None, "confidence": "abc",
                                    "suggested_alloc_cny": "not a number"})
    assert r["verdict"] == "UNCLEAR"
    assert r["confidence"] == 0.0
    assert r["alloc_cny"] == 0
    assert {"code": "proposal_schema_invalid", "path": "confidence"} in narrative_schema_errors(r["_raw_proposal"])


@pytest.mark.parametrize(("field", "invalid", "output_field", "safe_value"), [
    ("suggested_alloc_cny", [1200], "alloc_cny", 0),
    ("suggested_alloc_cny", {"amount": 1200}, "alloc_cny", 0),
    ("suggested_alloc_cny", True, "alloc_cny", 0),
    ("suggested_alloc_cny", False, "alloc_cny", 0),
    ("suggested_alloc_cny", None, "alloc_cny", 0),
    ("suggested_alloc_cny", "约 1200，尚未核定", "alloc_cny", 0),
    ("suggested_alloc_cny", 1200.9, "alloc_cny", 0),
    ("suggested_alloc_cny", "1200.9", "alloc_cny", 0),
    ("suggested_alloc_cny", "12,00", "alloc_cny", 0),
    ("confidence", [], "confidence", 0.0),
    ("confidence", {}, "confidence", 0.0),
    ("confidence", True, "confidence", 0.0),
    ("confidence", None, "confidence", 0.0),
    ("reentry_price", True, "reentry_price", None),
    ("reentry_price", [950], "reentry_price", None),
])
def test_invalid_json_numeric_fields_reach_proposal_validation(field, invalid, output_field, safe_value):
    wire = {"verdict": "BUY", "suggested_alloc_cny": 1200, "confidence": 0.7, field: invalid}
    proposal = parse_cio_memo("Fixture", fields=strict_cio_json(json.dumps(wire)))
    raw = proposal["_raw_proposal"]
    assert raw[output_field] == safe_value
    assert raw["_invalid_json_fields"] == [field]

    validation = validate_scenarios(None, [], fields=raw)
    assert validation["errors"] == [{"code": "proposal_schema_invalid", "path": field}]
    apply_scenario_validation(proposal, validation)
    assert proposal["decision_status"] == "REVIEW_REQUIRED"
    assert proposal["alloc_cny"] == 0


def test_explicit_numeric_strings_are_accepted():
    proposal = parse_cio_memo("Fixture", fields={
        "verdict": "BUY", "suggested_alloc_cny": "1,200", "confidence": "0.7", "reentry_price": "950",
    })
    assert (proposal["alloc_cny"], proposal["confidence"], proposal["reentry_price"]) == (1200, 0.7, 950)
    assert "_invalid_json_fields" not in proposal["_raw_proposal"]


@pytest.mark.parametrize("lang", ["en", "zh"])
def test_json_prompt_has_one_parseable_wire_example(monkeypatch, lang):
    from openinvest.capabilities.committee.cio import build_cio_prompt

    monkeypatch.setenv("INVEST_LANG", lang)
    prompt = build_cio_prompt({"symbol": "SYNTHETIC"}, json_mode=True)
    assert "VERDICT:" not in prompt and "ALTERNATIVES_JSON:" not in prompt and "EXECUTION_PLAN:" not in prompt
    example = strict_cio_json(prompt[prompt.index('\n{\n'):prompt.index('\n}\n') + 2])
    assert all("reentry_condition" not in option for option in example["alternatives"])
    raw = parse_cio_memo(example["memo"], fields=example)["_raw_proposal"]
    assert alternative_contract(raw) == {"valid": True}
    assert not validate_scenarios(None, example["scenario_analysis"], memo=example["memo"], fields=raw)["errors"]


def test_json_allocation_aliases_cannot_pick_a_value_by_key_order():
    proposal = parse_cio_memo("Fixture", fields={
        "verdict": "BUY", "confidence": 0.7, "suggested_alloc_cny": 2000, "suggested_alloc_usd": 100,
    })
    assert proposal["alloc_cny"] == 0
    assert proposal["_raw_proposal"]["_duplicate_protocol_fields"] == ["suggested_alloc_cny", "suggested_alloc_usd"]


def test_fields_verdict_restricted_to_enum():
    # JSON 和文本路径均拒绝未声明的方向。
    base = {"confidence": 0.7, "suggested_alloc_cny": 5000}
    for v in ("STRONG_BUY", "BUY|ACCUMULATE|HOLD|TRIM|SELL", "买入"):
        assert parse_cio_memo("(json)", fields={**base, "verdict": v})["verdict"] == "UNCLEAR"
    # 带空白的合法值归一后照常进 sanity/防御层（旧实现 'BUY ' 绕过快崩防御降级）
    r = parse_cio_memo("(json)", fields={**base, "verdict": " buy "}, defense_flag_on=True)
    assert r["verdict"] == "ACCUMULATE"
    assert r["_defense_downgrade"] == "buy_to_accumulate"


def test_supports_json_output_default_and_override():
    old = os.environ.pop("INVEST_FORCE_JSON_OUTPUT", None)
    try:
        assert supports_json_output() is True          # 默认尝试（非 provider==）
        os.environ["INVEST_FORCE_JSON_OUTPUT"] = "0"
        assert supports_json_output() is False          # 优雅关
        os.environ["INVEST_FORCE_JSON_OUTPUT"] = "1"
        assert supports_json_output() is True
    finally:
        os.environ.pop("INVEST_FORCE_JSON_OUTPUT", None)
        if old is not None:
            os.environ["INVEST_FORCE_JSON_OUTPUT"] = old


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
    print("ok")
