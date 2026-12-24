"""Extract attributed ADD evidence from a sealed CIO response (never from other roles)."""
from __future__ import annotations

import re


# The paired campaign used a mandatory pro/con table before it used typed alternatives.
_BUY_KEYS = {"BUY_ACCUMULATE", "BUY_OR_ACCUMULATE", "BUY/ACCUMULATE"}
_NO_EVIDENCE = re.compile(
    r"^(?:暂无|没有|缺乏|无)(?:任何|明确|直接|实质性|有效|足够|可用|新增)*"
    r"(?:支持|正面|理由|证据|优势|依据|反证|反对|不利|利好)|"
    r"^(?:无|暂无|不适用|未知|none|n/a|unknown)[。.!！]?$", re.I
)
_FUTURE_ONLY = re.compile(r"^(?:仅当|除非|只有|如果|假如|若|待|等到|一旦|需要等|假设|if\b|only if\b)", re.I)

# Retain a sentence as causal evidence only when the CIO expressly connects a
# historical scoring asymmetry to the actual HOLD decision in that sentence.
_PENALTY_HOLD = re.compile(
    r"(?:因为|由于|受|因)(?:旧|历史|原有)(?:版|的|规则|模型|评分|机制)*"
    r"(?:(?:非对称|不对称)(?:亏损)?(?:惩罚|扣分)|"
    r"(?:只|仅)(?:惩罚|罚|扣分于)(?:亏损|下跌|回撤)[、，,]?\s*不(?:惩罚|罚)(?:踏空|错过收益))"
    r"[^。！？\n]{0,60}?(?:退回|改为|选择|维持|决定)\s*(?:了)?\s*HOLD\b", re.I
)
_NON_ASSERTION = re.compile(
    r"并非|而非|并未|并不|没有|从未|未曾|是否|如果|若|假如|假设|可能|未必|"
    r"不(?:是|能|应|要|该|必|会|再|选择|退回|维持|决定|改为)|[?？]"
)


def _evidence_text(value: str | list[str] | None, *, present: bool = False) -> str:
    """Preserve the quoted wording. A future trigger alone is not current support."""
    items = value if isinstance(value, list) else [value]
    for item in items:
        if not item:
            continue
        clauses = re.split(r"[。；;\n]", item.strip())
        if any(clause.strip() and not _NO_EVIDENCE.search(clause.strip())
               and (not present or not _FUTURE_ONLY.search(clause.strip()))
               for clause in clauses):
            return item.strip()
    return ""


def add_evidence(proposal: dict) -> tuple[str, str, str]:
    """Return (assessment, CIO quotation, explicit penalty attribution) for a HOLD.

    Caller supplies the decoded original CIO JSON. Legacy pro/con fields only
    attest a comparison, never that adding was recommended or permitted.
    """
    if proposal.get("verdict") != "HOLD":
        return "", "", ""
    alternatives = proposal.get("alternatives")
    assessment = ""
    quote = ""
    if isinstance(alternatives, list):
        options = [option for option in alternatives if option.get("kind") == "ADD"]
        if len(options) == 1:
            option = options[0]
            applicability = option.get("applicability")
            market = option.get("market_evaluation")
            support = _evidence_text(option.get("support"), present=True)
            if (applicability != "not_applicable" and market != "unfavorable"
                    and (support or not option.get("support"))):
                if market == "mixed":
                    assessment = "mixed"
                elif applicability == "applicable":
                    assessment = "applicable"
                if assessment:
                    counter = _evidence_text(option.get("counterevidence"))
                    # If prose is absent the enum itself is still a verbatim CIO judgment.
                    quote = " / ".join(filter(None, [support, counter])) or assessment
    elif isinstance(alternatives, dict):
        options = [option for key, option in alternatives.items() if key.upper() in _BUY_KEYS]
        if len(options) == 1:
            option = options[0]
            support = _evidence_text(option.get("support") or option.get("evidence"), present=True)
            counter = _evidence_text(option.get("counter") or option.get("counterevidence")
                                     or option.get("counter_evidence"))
            if support and counter:
                assessment, quote = "pros_and_cons", f"{support} / {counter}"
    penalty_quote = next((
        sentence.strip() for sentence in re.findall(r"[^。！？!?\n]+[。！？!?]?", proposal.get("memo", ""))
        if _PENALTY_HOLD.search(sentence) and not _NON_ASSERTION.search(sentence)
    ), "")
    return assessment, quote, penalty_quote
