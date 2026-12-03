"""Check categorical personal-account assertions in CIO prose against the sealed field.

Scenario magnitudes and market liquidity remain available to the market assessment.
More ambiguous language, including the interpretation of a user declaration, goes
to the independent verifier together with the original proposal and scoped sources.
"""
from __future__ import annotations

import re

from openinvest.core.committee.cio_parse import proposal_text_fields, protocol_field, strict_cio_json


_CURRENCY_NAMES = {"人民币": "CNY", "美元": "USD", "澳元": "AUD", "港元": "HKD",
                   "欧元": "EUR", "日元": "JPY", "英镑": "GBP", "新台币": "TWD"}
_CURRENCY_TOKEN = r"(?<![A-Za-z])(?-i:[A-Z]{3})(?![A-Za-z])|" + "|".join(_CURRENCY_NAMES)
_CASH_NEED = re.compile(
    r"(?:没有|并无|无|不存在)(?:任何|近期|短期|迫切|紧急|额外|未来|当前|的)*"
    rf"(?:(?:{_CURRENCY_TOKEN})\s*)?(?:流动性需求|用款(?:需求|需要|计划)|现金(?:需求|需要)|资金(?:需求|用途|需要))"
    r"|(?:流动性需求|用款需求|现金需求)(?:为零|为0|不存在)"
    r"|(?:用户|账户|您|你)(?:近期|短期|目前)?(?:无需|不需要|不用)(?:用款|用钱|动用资金|动用现金)"
    r"|\b(?:no|does(?:n't| not) have (?:any|a))\s+(?:(?:near[- ]term|immediate|upcoming|future)\s+)*"
    r"(?:cash|liquidity|funding) needs?\b", re.I)
_LOSS_CAPACITY = re.compile(
    r"(?:用户|投资者|账户|你|您)(?:在压力情景下)?(?:仍然?|还|也|并|不|无法)?"
    r"(?:能|可(?:以)?|愿意|能够|足以|不能|难以|无法)(?:继续)?(?:承受|承担|接受|吸收)"
    r"(?=[^，。；;!?\n]*(?:损|亏|冲击|波动|回撤|风险|敞口))"
    r"|(?:风险|亏损|损失)承受(?:能)?力(?:有限|不足|充足|较强|较弱)"
    r"|(?:不(?:可|能)承受的(?:尾部风险|亏损)|敞口[^，,。；;\n]{0,20}(?:降|减|缩)[至到][“\"']?可承受)"
    r"|(?:不让|不能让|不允许)(?:单次)?(?:回撤|亏损|损失)超过(?:账户)?现金(?:总额|余额)?"
    r"|\b(?:the (?:user|account|investor)|you)\s+(?:can(?:not|'t)?|could|is able to|is willing to)\s+"
    r"(?:afford|tolerate|bear|absorb|withstand|handle|accept)\b"
    r"(?=[^.;!?\n]*(?:loss|risk|shock|drawdown|volatility|decline|drop|lose))", re.I)
_NO_POSITION = re.compile(
    r"(?:账户|用户|您|你)(?:目前|当前)?(?:没有|无|未持有)(?:任何)?\s*(?:该标的|该产品|此标的|持仓|(?-i:[A-Z][A-Z0-9.=:-]*))"
    r"|^(?:当前)?(?:没有|无)持仓|\b(?:the (?:user|account)|you) (?:has|have|holds?) no (?:holdings?|position)\b", re.I)
_NO_CASH = re.compile(
    rf"(?:账户|用户|您|你)(?:的)?(?:(?:{_CURRENCY_TOKEN})\s*)?(?:可用)?现金(?:余额)?(?:为零|为0)"
    r"|(?:账户|用户|您|你)(?:没有|无)现金(?!需求|需要|流)|\b(?:the (?:user|account)|you) (?:has|have) no cash\b(?! needs?)", re.I)
_ZERO_VALUATION = re.compile(
    r"(?:账户估值|账户市值|持仓市值)(?:为|等于)(?:零|0)|\b(?:account|position|portfolio) value is zero\b", re.I)
# Restrict qualification to the clause that governs the matched assertion.
_NONASSERTING = re.compile(
    r"(?:如果|倘若|假如|若|是否|能否|除非|有待确认|待确认|不能(?:据此)?(?:假设|推[定断]|认定|断言|宣称|说|证明)|"
    r"不(?:代表|等于|意味着|是|假设|能说明|证明|能把.*解释成|从.*推断)|"
    r"(?:不能|无法)(?:反推|宣称|声称|证明|判断|确认|断言|推断)|"
    r"(?:未|无|没有|缺少)(?:任何)?证据(?:表明|显示|证明|说明)|尚未(?:确认|证实))"
    r"|\b(?:whether|if|unless|cannot (?:assert|conclude|infer|assume)|no evidence (?:that|of)|"
    r"does not (?:show|imply|mean|establish)|unknown (?:if|whether))\b", re.I)
_UNCONFIRMED = re.compile(r"^(?:的?(?:数据|资料|信息|证据|记录|金额与时间表)|被提供)|直接证据$|(?:未知|不明|有待确认|尚未证实|仍待确认|并不确定)[”\"’']?$|\b(?:is|remains) (?:unknown|unconfirmed)$", re.I)
_CLAUSE_BREAK = re.compile(r"[，。；;！!\n]|(?<!\d),|,(?!\d)|(?:但是|然而|但|\bbut\b)|\.(?=\s|$)|(?<=[?？])\s*")
_PUBLIC_SUBJECT = re.compile(r"(?:市场|央行|银行体系|公司|企业)(?:目前|近期)?$|\b(?:the (?:market|company|issuer|fund|bank)) (?:has |faces )?$", re.I)


def mask_public_cash_fields(text):
    """Preserve offsets, while excluding cash needs attributed to a public subject."""
    return _CASH_NEED.sub(lambda match: " " * len(match[0]) if _PUBLIC_SUBJECT.search(text[:match.start()])
                          else match[0], text)


def _narrative(memo, fields):
    for name, value in fields.items():
        if name != "market_citations" and not name.startswith("_"):
            yield from proposal_text_fields(value, "fields." + name)
    for line in (memo or "").splitlines():
        entry = protocol_field(line)
        if entry and entry[0].endswith("_JSON"):
            name = entry[0][:-5].lower()
            if name not in fields and name != "market_citations":
                try:
                    value = strict_cio_json(entry[1])
                except ValueError:
                    continue  # The protocol validator reports malformed JSON at this location.
                yield from proposal_text_fields(value, "protocol." + name)
        elif not entry or entry[0].lower() not in fields:
            yield "memo", line


def _is_supported_absence(field, position, text):
    fact = position.get(field) or {}
    if field in ("cash", "quantity", "valuation"):
        if position.get("ledger_domain") in {"paper_simulation", "broker_paper"} and not re.search(r"纸面|模拟|\bpaper\b", text, re.I):
            return False
    currencies = {_CURRENCY_NAMES.get(token, token) for token in re.findall(_CURRENCY_TOKEN, text)}
    if field == "cash":
        # Only an explicitly named currency has a matching balance.
        if len(currencies) != 1:
            return False
        fact = fact.get(next(iter(currencies))) or {}
    if field in ("quantity", "valuation"):
        # One line of a position ledger cannot certify the entire portfolio.
        product = fact.get("product") or position.get("symbol")
        if not product or re.search(r"(?:所有|其他|全部|任何)|\b(?:all|any other)\b", text, re.I):
            return False
        named = re.findall(r"(?<![a-zA-Z])[A-Z][A-Z0-9.=:^-]*(?![a-zA-Z])", text)
        if named:
            if set(named) != {product}:
                return False
        elif not re.search(r"(?:该|本|此)(?:标的|产品)|this (?:asset|product)", text, re.I):
            return False
    if not fact.get("source_ref") or fact.get("status") not in {"explicitly_absent", "verified_zero"}:
        return False
    if fact["status"] == "verified_zero" and fact.get("value") != 0:
        return False
    if field != "future_cash_need":
        return True
    if fact["status"] == "verified_zero" and currencies != {fact.get("currency")}:
        return False
    # Match the actual scope of the declaration, not a substring of a wider
    # period (e.g. "this month and next month" against "this month").
    scope = fact.get("scope")
    if not scope or scope not in text:
        return False
    remainder = _CASH_NEED.sub("", text, count=1).replace(scope, "", 1)
    remainder = re.sub(_CURRENCY_TOKEN, "", remainder)
    remainder = re.sub(r"用户|本人|账户|在|范围内|已确认|确认|明确|申明|声明|"
                       r"\b(?:the|user|account|has|have|during|for|in|confirmed)\b", "", remainder, flags=re.I)
    return not remainder.strip(" \t:：()（）[]【】、的")


def unsupported_account_claims(memo, fields, position):
    errors = []
    for path, text in _narrative(memo, fields):
        for clause in _CLAUSE_BREAK.split(text):
            statement = clause.strip()
            if statement.endswith(("?", "？")):
                continue
            for field, pattern in (("future_cash_need", _CASH_NEED), ("loss_budget", _LOSS_CAPACITY),
                                   ("quantity", _NO_POSITION), ("cash", _NO_CASH), ("valuation", _ZERO_VALUATION)):
                for match in pattern.finditer(statement):
                    prefix = statement[:match.start()]
                    if (_NONASSERTING.search(prefix) or _UNCONFIRMED.search(statement[match.end():])
                            or _PUBLIC_SUBJECT.search(prefix)):
                        continue
                    # A numerical budget supports a comparison to that budget.
                    # It cannot certify a person's willingness or ability to bear risk.
                    if field != "loss_budget" and _is_supported_absence(field, position, statement):
                        continue
                    errors.append({"code": "unsupported_account_claim", "field": field, "path": path,
                                   "claim_quote": statement, "source_id": "account." + field})
                    break
    return errors
