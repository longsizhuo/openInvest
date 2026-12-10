import pytest

from scripts.research.regret_evidence import add_evidence


@pytest.mark.parametrize("kind", ["BUY_ACCUMULATE", "buy_or_accumulate", "BUY/ACCUMULATE"])
def test_legacy_pros_and_cons_are_cio_comparison_only(kind):
    proposal = {"verdict": "HOLD", "alternatives": {kind: {
        "evidence": "价格已收复均线。", "counter_evidence": "流动性走弱。",
    }}, "memo": "风险回报不对称，因此选择HOLD。"}
    assert add_evidence(proposal) == ("pros_and_cons", "价格已收复均线。 / 流动性走弱。", "")


@pytest.mark.parametrize("support", ["暂无支持证据。", "只有收复均线才适合加仓。", "若上涨再复核。", "N/A"])
def test_empty_negative_and_future_only_legacy_support_does_not_qualify(support):
    proposal = {"verdict": "HOLD", "alternatives": {"BUY/ACCUMULATE": {
        "support": support, "counter": "价格高于银行回购价。",
    }}}
    assert add_evidence(proposal) == ("", "", "")


@pytest.mark.parametrize(("applicability", "market", "expected"), [
    ("applicable", None, "applicable"), ("applicable", "mixed", "mixed"),
    ("unknown", "mixed", "mixed"), ("unknown", None, ""),
    ("not_applicable", "mixed", ""), ("applicable", "unfavorable", ""),
])
def test_typed_assessment_preserves_explicit_cio_judgment(applicability, market, expected):
    proposal = {"verdict": "HOLD", "alternatives": [
        {"kind": "HOLD_EXISTING", "applicability": "applicable"},
        {"kind": "ADD", "applicability": applicability, "market_evaluation": market,
         "support": ["", "已守住前低。"], "counterevidence": ["尚未收复均线。"]},
    ]}
    assert add_evidence(proposal) == (expected, "已守住前低。 / 尚未收复均线。" if expected else "", "")


def test_only_direct_and_asserted_old_penalty_attribution_counts():
    for attribution in (
        "由于旧评分的非对称惩罚，我们退回 HOLD。", "因旧规则只罚亏损、不罚踏空，决定 HOLD。",
    ):
        assert add_evidence({"verdict": "HOLD", "memo": attribution}) == ("", "", attribution)
    for sentence in (
        "并非因为旧评分的非对称惩罚才决定 HOLD。", "如果受旧评分的非对称惩罚，我们可能退回 HOLD。",
        "是否因旧评分的非对称惩罚而选择 HOLD？", "交易损失大，选择 HOLD。",
        "旧版不对称惩罚曾受批评。我们本次选择 HOLD。", "因旧版非对称惩罚，我们没有退回 HOLD。",
    ):
        assert add_evidence({"verdict": "HOLD", "memo": sentence}) == ("", "", "")


def test_other_verdict_ambiguous_add_and_other_models_do_not_count():
    option = {"kind": "ADD", "applicability": "applicable"}
    assert add_evidence({"verdict": "BUY", "alternatives": [option]}) == ("", "", "")
    assert add_evidence({"verdict": "HOLD", "alternatives": [option, option]}) == ("", "", "")
    assert add_evidence({"verdict": "HOLD", "risk": "由于旧版非对称惩罚而选择HOLD。"}) == ("", "", "")
    assert add_evidence({"verdict": "HOLD", "alternatives": [option]}) == ("applicable", "applicable", "")


def test_explicitly_conditional_only_support_cannot_qualify_an_applicable_label():
    option = {"kind": "ADD", "applicability": "applicable", "support": ["若收复均线才可加仓。"]}
    assert add_evidence({"verdict": "HOLD", "alternatives": [option]}) == ("", "", "")
