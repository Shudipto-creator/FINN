"""Deterministic, evidence-first classification of uploaded bills.

Why this replaces "ask a TF-IDF model"
--------------------------------------
The previous implementation fed a 33-sentence synthetic corpus to a TF-IDF +
logistic-regression model and took the argmax. Real statements share almost no
vocabulary with that corpus, so a perfectly valid bank statement scored about
0.36 on ``other`` and was rejected with "Document classified as 'other'". The
model had no way to notice the strongest available evidence: the parser had
*already extracted dated transactions from it*.

Classification here is therefore structural first and lexical second:

1. Structure (authoritative). Rows parsed with a date and an amount, a header
   carrying date/amount or debit/credit columns, a balance column, a recognised
   bank layout. A document we successfully read transactions from is a
   transaction document; that is a fact, not a prediction.
2. Lexicon (supporting). Multilingual statement vocabulary — English, plus the
   Chinese headers and labels that appear on statements this app targets.
3. Negative cues (only when nothing above fires). Menus, résumés, itineraries
   and similar non-financial documents still route to ``other``.

Every input produces the same output on every run: the scoring is pure, there
is no model, no sampling, and no iteration-order dependence. The returned
``evidence`` list is the audit trail used by the UI and the logs, so a
rejection can always be explained instead of asserted.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Mapping, Optional, Sequence

#: Types this module can return. Kept aligned with the ML classifier's set so
#: stored values remain comparable across the two code paths.
DOCUMENT_TYPES: tuple[str, ...] = (
    "bank_statement",
    "invoice",
    "profit_loss",
    "balance_sheet",
    "cash_flow_statement",
    "tax_document",
    "financial_document",
    "other",
)

#: Types that describe a document whose rows are transactions.
TRANSACTION_TYPES: frozenset[str] = frozenset({"bank_statement"})

#: Above this structural score the document is treated as a statement
#: regardless of what the lexicon says; below it, the lexicon can win.
_STRUCTURAL_OVERRIDE = 0.55

# Strong, unambiguous statement phrases. Chinese entries matter because a
# statement exported from a domestic bank carries no English at all.
_STATEMENT_PHRASES = re.compile(
    r"bank\s+statement|account\s+statement|statement\s+of\s+account"
    r"|transaction\s+(?:history|detail|details|record)"
    r"|account\s+(?:history|activity)"
    r"|对账单|对帐单|银行流水|交易明细|账户明细|收支明细|流水账|账单明细",
    re.IGNORECASE,
)

# Weaker column/label vocabulary. Each hit adds a little; many hits compound.
_STATEMENT_TOKENS: tuple[tuple[str, str], ...] = (
    (r"\bdebit\b|借方", "debit"),
    (r"\bcredit\b|贷方", "credit"),
    (r"\bwithdrawal\b|支出|支取", "withdrawal"),
    (r"\bdeposit\b|存入|收入", "deposit"),
    (r"\bbalance\b|余额", "balance"),
    (r"\btransaction\b|交易", "transaction"),
    (r"\bdescription\b|\bnarration\b|摘要|用途", "description"),
    (r"\bvalue\s*date\b|\bposting\s*date\b|\bbooking\s*date\b|记账日期|交易日", "date"),
)

# Competing document families. Each entry is (type, phrase regex).
_COMPETING_PHRASES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "cash_flow_statement",
        re.compile(
            r"cash\s+flow\s+statement|statement\s+of\s+cash\s+flows"
            r"|cash\s+from\s+operations|自由现金流|现金流量表",
            re.IGNORECASE,
        ),
    ),
    (
        "profit_loss",
        re.compile(
            r"profit\s+and\s+loss|\bincome\s+statement\b|\bp\s*&\s*l\b"
            r"|gross\s+profit|\bebitda\b|利润表|损益表",
            re.IGNORECASE,
        ),
    ),
    (
        "balance_sheet",
        re.compile(
            r"\bbalance\s+sheet\b|total\s+assets|shareholders?.{0,3}s?\s+equity"
            r"|资产负债表",
            re.IGNORECASE,
        ),
    ),
    (
        "tax_document",
        re.compile(
            r"\btax\s+invoice\b|\bgst\s+return\b|\bgstr\b|\btds\b|\bvat\s+return\b"
            r"|纳税申报|完税证明|增值税",
            re.IGNORECASE,
        ),
    ),
    (
        "invoice",
        re.compile(
            r"\binvoice\s*(?:no|number|#)|tax\s+invoice|amount\s+(?:due|payable)"
            r"|\bbill\s+to\b|发票|开票",
            re.IGNORECASE,
        ),
    ),
)

# Documents that must still land on "other". Only consulted when there is no
# structural and no financial evidence at all.
_NON_FINANCIAL_PHRASES = re.compile(
    r"restaurant\s+menu|appetizers?\b|entrees?\b"
    r"|curriculum\s+vitae|\bresume\b|work\s+experience"
    r"|rental\s+agreement|tenant|landlord"
    r"|travel\s+itinerary|boarding\s+pass"
    r"|recipe\b|ingredients\b|servings\b"
    r"|syllabus|course\s+outline|bibliography"
    # ``\b`` treats "_" as a word character, so "\bmenu\b" never matches the
    # very common "dinner_menu.csv". Guard on letters only.
    r"|(?<![a-z])menu(?![a-z])|(?<![a-z])price[\s_-]*list(?![a-z])"
    r"|菜谱|菜单|价目表|简历|行程单|租房合同",
    re.IGNORECASE,
)

#: A money token: currency-marked, or a plain decimal with two places.
_MONEY_RE = re.compile(
    r"(?:[¥￥$€£]\s?\d[\d,]*(?:\.\d{1,2})?)|(?:\b\d{1,3}(?:,\d{3})+(?:\.\d{2})\b)"
    r"|(?:\b\d+\.\d{2}\b)"
)
#: A date token in the shapes statements actually use.
_DATE_RE = re.compile(
    r"\b\d{4}[-/.]\d{1,2}[-/.]\d{1,2}\b"
    r"|\b\d{1,2}[-/.]\d{1,2}[-/.]\d{2,4}\b"
    r"|\b\d{4}年\d{1,2}月\d{1,2}日\b"
    r"|\b\d{1,2}\s+(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\s+\d{2,4}\b",
    re.IGNORECASE,
)


def _clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return max(low, min(high, value))


def _first_rows(transactions: Optional[Sequence[Mapping[str, Any]]]) -> int:
    return len(transactions) if transactions else 0


def _structural_score(
    transactions: Optional[Sequence[Mapping[str, Any]]],
    headers: Optional[Sequence[str]],
    bank: Optional[str],
) -> tuple[float, List[str]]:
    """Score the machine-readable evidence and explain each contribution."""
    score = 0.0
    evidence: List[str] = []
    rows = _first_rows(transactions)

    if rows >= 1:
        score += 0.60
        evidence.append(f"parsed {rows} dated transaction row(s)")
    if rows >= 5:
        score += 0.10
        evidence.append("row count is consistent with a statement body")

    if headers:
        normalised = [re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", str(h).lower()) for h in headers]
        joined = "|".join(normalised)
        has_date = any(k in joined for k in ("date", "日期", "交易日", "记账"))
        has_amount = any(
            k in joined for k in ("amount", "金额", "发生额", "debit", "credit", "借方", "贷方")
        )
        has_debit_credit = any(k in joined for k in ("debit", "credit", "借方", "贷方"))
        has_balance = any(k in joined for k in ("balance", "余额"))
        if has_date and has_amount:
            score += 0.12
            evidence.append("header carries date and amount columns")
        if has_debit_credit:
            score += 0.10
            evidence.append("header carries separate debit/credit columns")
        if has_balance:
            score += 0.05
            evidence.append("header carries a running balance column")

    if bank and str(bank).lower() not in ("", "generic", "unknown"):
        score += 0.05
        evidence.append(f"recognised bank layout: {bank}")

    return _clamp(score), evidence


def _lexical_score(text: str, filename: str) -> tuple[float, List[str]]:
    """Score statement vocabulary in the document text and file name."""
    score = 0.0
    evidence: List[str] = []
    blob = f"{filename or ''}\n{text or ''}"

    if _STATEMENT_PHRASES.search(blob):
        score += 0.30
        evidence.append("statement wording found in the document")
    elif re.search(r"statement|对账|流水", blob, re.IGNORECASE):
        score += 0.12
        evidence.append("the word 'statement' appears in the text")

    hits = [label for pattern, label in _STATEMENT_TOKENS if re.search(pattern, blob, re.IGNORECASE)]
    if hits:
        score += min(0.15, 0.03 * len(hits))
        evidence.append("statement columns/labels: " + ", ".join(sorted(set(hits))))

    # A text body dense in dates *and* money is transactional even when no
    # header was recognised (common with PDFs and OCR output).
    dates = len(_DATE_RE.findall(text or ""))
    monies = len(_MONEY_RE.findall(text or ""))
    if dates >= 3 and monies >= 3:
        score += 0.12
        evidence.append(f"text contains {dates} dates and {monies} amounts")

    return _clamp(score, 0.0, 0.45), evidence


def _competing_scores(text: str, filename: str) -> Dict[str, float]:
    blob = f"{filename or ''}\n{text or ''}"
    scores: Dict[str, float] = {}
    for doc_type, pattern in _COMPETING_PHRASES:
        if pattern.search(blob):
            scores[doc_type] = 0.55
    return scores


def _confidence(strength: float, winner: str) -> float:
    """Map evidence strength to a confidence that is honest about weak input."""
    if winner == "other":
        # "other" is a conclusion of absence; never claim high certainty for it.
        return round(_clamp(0.45 + 0.25 * strength, 0.45, 0.70), 3)
    return round(_clamp(0.45 + 0.55 * strength, 0.45, 0.99), 3)


def classify_document(
    *,
    filename: str = "",
    text: str = "",
    transactions: Optional[Sequence[Mapping[str, Any]]] = None,
    headers: Optional[Sequence[str]] = None,
    bank: Optional[str] = None,
) -> Dict[str, Any]:
    """Classify a bill and report the evidence behind the decision.

    Args:
        filename: Original upload name; a useful cue on its own.
        text: Extracted document text (full body, not just descriptions).
        transactions: Rows the extractor already parsed. This is the strongest
            signal available and is treated as authoritative.
        headers: Header cells of the parsed table, when known.
        bank: Layout name from the importer ("chase", "generic", ...).

    Returns:
        ``document_type``, ``confidence``, ``transaction_bearing``, ``evidence``,
        ``scores`` and ``method``.
    """
    structural, structural_evidence = _structural_score(transactions, headers, bank)
    lexical, lexical_evidence = _lexical_score(text, filename)
    competing = _competing_scores(text, filename)

    scores: Dict[str, float] = dict(competing)
    statement_score = _clamp(structural + lexical)
    if statement_score > 0:
        # The statement hypothesis owns the structural evidence; a competing
        # family only keeps its own lexical score.
        scores["bank_statement"] = round(max(statement_score, scores.get("bank_statement", 0.0)), 4)

    evidence: List[str] = structural_evidence + lexical_evidence

    if not scores:
        # No financial evidence. Distinguish "plainly not financial" from
        # "financial but unstructured" so a bare CSV of numbers still imports
        # far enough to produce a useful error message.
        if _NON_FINANCIAL_PHRASES.search(f"{filename}\n{text}"):
            evidence.append("non-financial document wording detected")
            return {
                "document_type": "other",
                "confidence": _confidence(0.4, "other"),
                "transaction_bearing": False,
                "evidence": evidence,
                "scores": {},
                "method": "structural+lexicon",
            }
        if _MONEY_RE.search(text or "") or _DATE_RE.search(text or ""):
            evidence.append("dates or amounts present without transaction structure")
            return {
                "document_type": "financial_document",
                "confidence": _confidence(0.35, "financial_document"),
                "transaction_bearing": False,
                "evidence": evidence,
                "scores": {"financial_document": 0.35},
                "method": "structural+lexicon",
            }
        evidence.append("no financial or transaction signals")
        return {
            "document_type": "other",
            "confidence": _confidence(0.0, "other"),
            "transaction_bearing": False,
            "evidence": evidence,
            "scores": {},
            "method": "structural+lexicon",
        }

    winner = max(sorted(scores), key=lambda name: scores[name])
    best = scores[winner]

    # A confirmed transaction body outranks a competing headline. An invoice
    # *is* transaction-bearing, but a document we parsed statement rows from and
    # that also says "invoice" is still a statement unless the invoice wording
    # is overwhelming.
    if structural >= _STRUCTURAL_OVERRIDE and winner != "bank_statement":
        if best < structural + 0.10:
            evidence.append(
                f"structural evidence ({structural:.2f}) outweighs '{winner}' wording ({best:.2f})"
            )
            winner = "bank_statement"
            best = structural

    # "Transaction-bearing" has to be earned. A stray 0.05 from a layout hint
    # must not be enough, or a price list becomes a "statement" and the user
    # gets a confusing "recognised but empty" instead of an honest rejection.
    transaction_bearing = bool(
        _first_rows(transactions) > 0
        or structural >= _STRUCTURAL_OVERRIDE
        or (winner == "bank_statement" and statement_score >= 0.30)
    )

    return {
        "document_type": winner,
        "confidence": _confidence(best, winner),
        "transaction_bearing": transaction_bearing,
        "evidence": evidence[:6],
        "scores": {name: round(value, 3) for name, value in sorted(scores.items())},
        "method": "structural+lexicon",
    }


__all__ = [
    "DOCUMENT_TYPES",
    "TRANSACTION_TYPES",
    "classify_document",
]
