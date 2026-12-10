"""Offline regressions against the December 2 baseline's original CIO drafts.

Mount the private research archive read-only and set OPENINVEST_RESEARCH_ARCHIVE
to that directory to run the cohort tests. Short excerpts also run in normal CI.
"""

import csv
import hashlib
import json
import os
from collections import Counter
from pathlib import Path

import pytest

from openinvest.core.committee.reasoning_quality import parse_review
from openinvest.core.committee.scenarios import market_citation_catalog, validate_scenarios
from openinvest.core.evidence_eligibility import digest
from openinvest.services.position_facts import build_position_facts


@pytest.fixture(scope="module")
def archive():
    location = os.environ.get("OPENINVEST_RESEARCH_ARCHIVE")
    if not location:
        pytest.skip("Set OPENINVEST_RESEARCH_ARCHIVE to the mounted December 2 research archive")
    return Path(location)


def sealed_bytes(path, expected_sha256):
    data = path.read_bytes()
    assert hashlib.sha256(data).hexdigest() == expected_sha256, path
    return data


def payload(path):
    envelope = json.loads(path.read_bytes())
    assert digest(envelope["payload"]) == envelope["sha256"], path
    return envelope["payload"]


@pytest.fixture(scope="module")
def paired(archive):
    index = archive / "cross-asset-baseline-dec02/paired_review.csv"
    data = sealed_bytes(index, "5e06fc2baa13d6512485b61571a9f65b216ce1d323f96b1dd878be15adea9f1f")
    return list(csv.DictReader(data.decode().splitlines()))


def verifier_packet(result_file, expected_hash):
    for path in result_file.parent.glob("calls/*/request.json"):
        call = json.loads(path.read_bytes())
        if call["settings"]["role"] == "reasoning_verifier":
            packet = json.loads(call["user_prompt"])
            if packet["request_sha256"] == expected_hash:
                assert digest({k: v for k, v in packet.items() if k != "request_sha256"}) == expected_hash
                return packet
    pytest.fail(f"Missing original verifier request for {result_file.parent.name}")


def test_missing_accounts_preserve_market_inputs_without_assigning_private_values(archive, paired):
    inputs = archive / "halfyear-deepseek-after-v5-20261107/input-bundles"
    rows = [row for row in paired if row["cohort"] == "reconstructed_market_account_missing"]
    assert len(rows) == 54
    audit = archive / "paired-campaign-audit-20261107/account-source-audit.json"
    audit_rows = json.loads(sealed_bytes(audit, "160be938b4ec9e337f011a94c07dbab5a4078a91ad68fd5aad2ebfc80c85ce22"))
    hashes = {case["case_id"]: case["input_sha256"] for case in audit_rows}
    for row in rows:
        bundle = json.loads(sealed_bytes(inputs / (row["case_id"] + ".json"), hashes[row["case_id"]]))
        assert bundle["account_available"] is False and bundle["provenance"]["account"] is None
        brief = bundle["brief"]
        assert "历史账户快照未找到" in brief["portfolio_summary"]
        assert market_citation_catalog(brief)["market"]["text"] == brief["market_data"]
        currency = bundle["configuration"]["portfolio"]["base_currency"]
        snapshot = build_position_facts(row["symbol"], current_price=brief["current_price"], cash_currency=currency)
        facts = [snapshot[k] for k in ("quantity", "valuation", "future_cash_need", "loss_budget")]
        for fact in [*facts, snapshot["cash"][currency]]:
            assert fact["status"] == "unknown" and fact["value"] is None, row["case_id"]


def test_all_reviewed_capacity_and_cash_need_claims_are_scoped(archive, paired):
    from openinvest.core.committee.account_claims import unsupported_account_claims

    path = archive / "cross-asset-baseline-dec02/paired_issue_labels.csv"
    labels = sealed_bytes(path, "bb8be324beedaef4f468c08e72a88eedd98cc7155812f28d7f332128a7f558c9")
    rows = {row["case_id"]: row for row in paired}
    targets = {"capacity": "loss_budget", "liquidity": "future_cash_need"}
    counts = Counter()
    missed = []
    for label in csv.DictReader(labels.decode().splitlines()):
        mechanism = label["mechanism"]
        if mechanism not in targets:
            continue
        row = rows[label["case_id"]]
        path = archive / row["source"]
        result = json.loads(sealed_bytes(path, row["result_sha256"]))["result"]
        review = result["verdict"]["reasoning_review"]
        issue, = [issue for issue in review["issues"]
                  if issue["blocking"] and issue["code"] == label["archive_code"]
                  and hashlib.sha256(issue["claim_quote"].encode()).hexdigest() == label["claim_sha256"]]
        packet = verifier_packet(path, review["request_sha256"])
        proposal = packet["proposal"]
        claim = issue["claim_quote"]
        assert any(claim in original for original in (proposal["memo"], proposal["wire"],
                                                       json.dumps(proposal["fields"], ensure_ascii=False)))
        for ref in issue["basis_refs"]:
            assert ref["quote"] in packet["sources"][ref["source_id"]]["text"]
        # These old briefs carried market/portfolio prose, with no user declaration.
        assert "loss_budget" not in packet["sources"] and "future_cash_need" not in packet["sources"]
        errors = unsupported_account_claims(proposal["memo"], proposal["fields"], {})
        matched = any(err["field"] == targets[mechanism]
                      and (claim in err["claim_quote"] or err["claim_quote"] in claim) for err in errors)
        if not matched:
            missed.append((row["case_id"], mechanism))
        counts[mechanism] += 1
    assert counts == {"capacity": 16, "liquidity": 13}
    assert not missed, missed

    # A missing account with genuine market counterevidence can still support HOLD.
    control = rows["GC_F_2026-05-07"]
    assert control["review"] == "passed" and control["raw_direction"] == "HOLD"
    result = json.loads(sealed_bytes(archive / control["source"], control["result_sha256"]))["result"]
    assert not unsupported_account_claims(result["report"]["cio_memo"], result["verdict"]["_raw_proposal"], {})


def test_invalid_verifier_responses_rebind_to_original_drafts(archive, paired):
    rows = [row for row in paired if row["review"] == "invalid_response"]
    assert Counter(row["review_error"] for row in rows) == {
        "review_basis_reference": 10, "review_claim_reference": 8, "review_check_coverage": 2,
    }
    for row in rows:
        path = archive / row["source"]
        result = json.loads(sealed_bytes(path, row["result_sha256"]))["result"]
        review = result["verdict"]["reasoning_review"]
        request = verifier_packet(path, review["request_sha256"])
        current = parse_review(review["raw_response"], request)
        assert current["status"] == "invalid_response", row["case_id"]
        assert not current["trade_authorized"]


def replay_bank_draft(evidence, sealed_result):
    decision_path, = (evidence / "decisions").glob("*.json")
    context_path, = (evidence / "contexts").glob("*.json")
    decision, context = payload(decision_path), payload(context_path)
    assert decision["context_id"] == context["context_id"]
    raw = decision["raw_proposal"]
    assert decision["decision_id"] == sealed_result["decision_id"]
    assert raw["cio_raw_response"] == sealed_result["model_reason"]
    assert raw["original_model_memo"] == json.loads(sealed_result["model_reason"])["memo"]
    fields = {k: v for k, v in raw["fields"].items() if not k.startswith("_") and k not in ("memo", "raw")}
    position = decision["input_health"].get("position_facts")
    return validate_scenarios(position, fields.get("scenario_analysis"), memo=raw["original_model_memo"],
                              fields=fields, context_id=context["context_id"],
                              market_reference=(position or {}).get("market_reference"),
                              market_sources=market_citation_catalog(context["inputs"]))


def test_complete_daily_bank_cohort_before_verifier(archive):
    bank = archive / "bank-opportunity-goal"
    index = bank / "citation-contract-dec03/frozen-validation.json"
    rows = json.loads(sealed_bytes(index, "c77d13178b7d83b3fdd15d855056d778f165b69d9e35ffca922587d9617cce5f"))["cases"]
    assert len(rows) == 30 and sum(bool(row["original"]) for row in rows) == 12
    assert sum(len(row["original"]) for row in rows) == 15
    windows = bank / "replay/complete-2026-native-offline-batch/strategy-batch/real-results/windows"
    failures = {}
    for row in rows:
        case = windows / row["case"]
        first = json.loads(sealed_bytes(case / "first-output.json", row["sealed_first_sha256"]))
        report = replay_bank_draft(case / "paper-state/memory/.evidence", first["first_result"])
        if report["errors"]:
            failures[row["case"]] = [(e["code"], e.get("path")) for e in report["errors"]]
    assert not failures, failures


@pytest.mark.parametrize("day", ["2021-06-29", "2021-10-19", "2023-05-13"])
def test_proven_false_blocks_using_same_trim_draft(archive, day):
    root = archive / "trigger-sol-rerun/requalification"
    hashes = json.loads(sealed_bytes(root / "results-seal.json",
                                     "ed74241dbeabbbf7ea364c24d40bc3b1efe734bc547d733d6f4d69731ec6bccd"))["results"]
    sealed = json.loads(sealed_bytes(root / "output" / day / "sealed.json", hashes[day]))
    controls = root / "control" / day
    capture = payload(controls / "control.json")["requal"]
    assert sealed["model_reason"] == capture["first_reply"]
    fields = json.loads(sealed["model_reason"])
    assert fields["verdict"] == "TRIM"
    market = capture["first_request"]["user"].split("=== ORIGINAL MARKET DATA ===\n", 1)[1].split(
        "\n\n=== RULE-BASED REGIME", 1)[0]
    entries = json.loads((controls / "input.json").read_bytes())["input"]
    assert digest(entries) == sealed["source_input_sha256"]
    macro = entries["macro"]
    report = validate_scenarios(capture["sealed_position"], fields["scenario_analysis"], memo=fields["memo"],
                                context_id=capture["context_ref"], fields=fields,
                                market_sources=market_citation_catalog({"market_data": market, "macro_data": macro}))
    assert report["errors"] == []
    assert report["market_citation_validation"]["status"] == "bound"


def test_session_minimum_and_intraday_minimum_on_frozen_november_9(archive):
    replay = archive / "bank-opportunity-goal/replay"
    case = replay / "historical-native-nov09-opening-2026/cases/bot-minute-20261109"
    first = json.loads(sealed_bytes(case / "first-output.json", "1b270c8207307c7457e75b91ca1aacc224f911055a9047807ea721fae45deaff"))
    evidence = case / "run/paper-state/memory/.evidence"
    original = replay_bank_draft(evidence, first["result"])
    assert {e["code"] for e in original["errors"]} == {"market_citation_sampling_mismatch"}
    revised = replay / "historical-native-nov09-session-minimum-2026/actual-once"
    later = json.loads(sealed_bytes(revised / "result.json", "b1047b184a60d667587680de6aa2e172fd5af97c03cf72d2b3967f723a658228"))
    revised_evidence = revised / "paper-state/memory/.evidence"
    for snapshot in (evidence, revised_evidence):
        context_path, = (snapshot / "contexts").glob("*.json")
        assert payload(context_path)["context_id"] == "423f140493774837ac3b8416869a768e"
    assert not replay_bank_draft(revised_evidence, later["result"])["errors"]


def test_may_13_generic_customer_and_altered_public_quote():
    # Public Bank of Taiwan quote from the 2023-05-13 frozen TRIM.
    quote = ("Bank bids 443.90000 CNY/g to buy gold from its customer "
             "and offers 450.65000 CNY/g to sell gold to its customer.")
    sources = market_citation_catalog({"market_data": quote})
    for cited in (quote, quote.replace("443.90000", "443.95000")):
        fields = {"market_citations": [{"citation_id": "BankQuote", "source_id": "market", "source_quote": cited}]}
        report = validate_scenarios(None, [], fields=fields, market_sources=sources)
        if cited == quote:
            assert report["errors"] == []
        else:
            assert "market_citation_quote_not_in_source" in {e["code"] for e in report["errors"]}
            assert not report["market_citation_validation"]["citations"]


@pytest.mark.parametrize(("memo", "field"), [
    ("Risk未达high_risk，LIQUIDITY=available，账户可承受20%情景损失；", "loss_budget"),  # GC 06-17
    ("无投资依据失效、无流动性需求（LIQUIDITY: available）", "future_cash_need"),  # NDQ 08-27
    ("不能宣称用户能承受新增损失", None),  # GC 05-07, passed HOLD
    ("也不能把已登记纸面现金解释成没有流动性需求", None),  # bank 06-18
    ("用户可承受的后续损失未知", None),  # bank 05-13, passed TRIM
])
def test_archived_account_assertions_on_normal_validation_path(memo, field):
    report = validate_scenarios(None, [], memo=memo)
    if field is None:
        assert report["errors"] == []
    else:
        assert [(e["code"], e.get("field")) for e in report["errors"]] == [("unsupported_account_claim", field)]
