"""One entry point that answers "what is this document, and can I trust it?".

The audit is composed rather than inferred: classification, language, currency,
number format, layout and integrity each decide their own question with their
own evidence, and this module only packs their answers into a single payload.

That structure matters for explainability. A user who is told "we could not
verify this statement" can open the payload and see exactly which check failed,
which rows it cited and what value it expected - instead of a single opaque
confidence number.
"""

from __future__ import annotations

from datetime import date
from typing import Any, Dict, List, Optional, Sequence

from .currency import CURRENCY_NAMES, detect_currency
from .document_classifier import classify_document
from .integrity import audit_integrity
from .locale import detect_language, localise_number_format

#: Currency a language implies when the document names none. Used only when
#: rows exist, and always reported as an inference rather than a detection.
_LANGUAGE_CURRENCY: Dict[str, str] = {
    "zh": "CNY",
    "ja": "JPY",
    "ko": "KRW",
    "ru": "RUB",
    "th": "THB",
    "hi": "INR",
    "he": "ILS",
}

#: Number formatting each language conventionally uses, used to explain a
#: detected convention when the document itself is too short to show one.
_LOCALE_DECIMAL: Dict[str, str] = {
    "de": "comma",
    "fr": "comma",
    "es": "comma",
    "pt": "comma",
    "it": "comma",
    "ru": "comma",
    "id": "comma",
    "tr": "comma",
    "zh": "dot",
    "ja": "dot",
    "ko": "dot",
    "en": "dot",
}

#: Document types in Chinese. The headline is prose, so it cannot borrow the
#: UI's label map; it carries both languages itself.
_DOC_LABELS_ZH: Dict[str, str] = {
    "bank_statement": "银行对账单",
    "invoice": "发票",
    "profit_loss": "利润表",
    "balance_sheet": "资产负债表",
    "cash_flow_statement": "现金流量表",
    "tax_document": "税务文件",
    "financial_document": "财务文件",
    "other": "文件",
}


def _layout(
    meta: Dict[str, Any],
    headers: Sequence[str],
    bank: Optional[str],
) -> Dict[str, Any]:
    columns: Dict[str, str] = {}
    raw_columns = meta.get("columns") or {}
    if isinstance(raw_columns, dict):
        for role, index in raw_columns.items():
            if isinstance(index, int) and 0 <= index < len(headers):
                columns[str(role)] = str(headers[index])
    return {
        "strategy": meta.get("strategy") or "unknown",
        "header_columns": list(headers),
        "mapped_columns": columns,
        "rows_seen": int(meta.get("rows_seen") or 0),
        "rows_parsed": int(meta.get("rows_parsed") or 0),
        "bank_layout": bank or "generic",
        "header_missing_amount": bool(meta.get("header_missing_amount")),
    }


def _summary(
    document_type: str,
    currency: Dict[str, Any],
    language: Dict[str, Any],
    integrity: Dict[str, Any],
    rows: int,
) -> Dict[str, Any]:
    verdict = integrity.get("verdict")
    counts = integrity.get("counts") or {}
    actionable = sum(
        counts.get(severity, 0) for severity in ("critical", "high", "medium", "low")
    )
    doc_label = document_type.replace("_", " ")
    doc_label_zh = _DOC_LABELS_ZH.get(document_type, "文件")
    currency_label = currency.get("code") or "unknown currency"
    language_zh = language.get("name_zh") or "文档"

    if verdict == "suspect":
        headline = f"{actionable} issue(s) suggest this {doc_label} should not be trusted as-is."
        headline_zh = f"发现 {actionable} 个问题，这份{doc_label_zh}不宜直接采信。"
    elif verdict == "review":
        headline = f"Read {rows} row(s); {actionable} item(s) need a human check."
        headline_zh = f"已读取 {rows} 行，有 {actionable} 项需要人工确认。"
    else:
        headline = f"Read {rows} row(s) from a {language.get('name', 'document')} {doc_label}; all checks passed."
        headline_zh = f"已从{language_zh}{doc_label_zh}中读取 {rows} 行，所有校验通过。"

    return {
        "headline": headline,
        "headline_zh": headline_zh,
        "verdict": verdict,
        "score": integrity.get("score"),
        "actionable_count": actionable,
        "currency": currency_label,
        "language": language.get("code"),
        "rows": rows,
    }


def audit_document(
    *,
    filename: str = "",
    text: str = "",
    transactions: Optional[Sequence[Dict[str, Any]]] = None,
    headers: Optional[Sequence[str]] = None,
    bank: Optional[str] = None,
    meta: Optional[Dict[str, Any]] = None,
    file_info: Optional[Dict[str, Any]] = None,
    declared_currency: Optional[str] = None,
    today: Optional[date] = None,
) -> Dict[str, Any]:
    """Audit one uploaded document and return the full evidence bundle.

    Args:
        filename: Upload name. Used as a weak hint only.
        text: Extracted body.
        transactions: Rows the extractor produced, including the running
            balance where the document has one.
        headers: Header cells of the parsed table.
        bank: Recognised layout name.
        meta: Extractor metadata (strategy, rows seen, mapped columns).
        file_info: Container facts from the sniffer (real type, security
            signals, metadata timestamps).
        declared_currency: Currency asserted by an upstream layer, if any.
        today: Reference date for the future-date check; injectable so tests are
            deterministic.

    Returns:
        A JSON-safe dict with ``document_type``, ``language``, ``currency``,
        ``number_format``, ``layout``, ``integrity`` and ``summary``.
    """
    meta = dict(meta or {})
    headers = list(headers or [])
    transactions = list(transactions or [])

    language = detect_language(text, filename)
    amounts = [float(t.get("amount") or 0) for t in transactions]
    # Header cells carry currency markers ("Amount (USD)", "金额(RMB)") that
    # some extractors never fold into the body text (DOCX tables pass none),
    # so the scan below sees the header line as well as the body.
    currency_body = text or ""
    if headers:
        header_line = " | ".join(str(h) for h in headers if h)
        if header_line and header_line not in currency_body:
            currency_body = f"{currency_body}\n{header_line}" if currency_body else header_line
    currency = detect_currency(
        currency_body,
        language=str(language.get("code") or ""),
        amounts=amounts,
        declared=declared_currency,
    )

    # A document can name no currency at all yet still be obviously Chinese
    # yuan. That is an inference, not a detection, so it is labelled as one and
    # the audit reports it as a low-severity item rather than a clean pass.
    if not currency.get("code") and transactions:
        inferred = _LANGUAGE_CURRENCY.get(str(language.get("code") or ""))
        if inferred:
            currency = {
                "code": inferred,
                "name": CURRENCY_NAMES.get(inferred, inferred),
                "symbol": None,
                "confidence": 0.5,
                "candidates": [inferred],
                "mixed": [],
                "evidence": [
                    f"no currency is printed; {inferred} inferred from the document language"
                ],
                "detected": True,
                "inferred": True,
            }

    number_format = localise_number_format(text)
    classified_language = str(language.get("code") or "")
    expected_style = _LOCALE_DECIMAL.get(classified_language)
    if expected_style and expected_style != number_format["style"]:
        number_format = dict(number_format)
        number_format["language_style"] = expected_style
        number_format["note"] = (
            f"the document language usually writes {expected_style} decimals; "
            f"the body shows {number_format['style']}"
        )

    classification = classify_document(
        filename=filename,
        text=text,
        transactions=transactions,
        headers=headers,
        bank=bank,
    )

    integrity = audit_integrity(
        transactions=transactions,
        text=text,
        headers=headers,
        extraction=meta,
        file_info=file_info,
        currency=currency,
        today=today,
    )

    document_type = str(classification.get("document_type") or "financial_document")
    return {
        "document_type": document_type,
        "confidence": float(classification.get("confidence") or 0.0),
        "transaction_bearing": bool(classification.get("transaction_bearing")),
        "classification_evidence": list(classification.get("evidence") or []),
        "scores": dict(classification.get("scores") or {}),
        "language": language,
        "currency": currency,
        "number_format": number_format,
        "layout": _layout(meta, headers, bank),
        "integrity": integrity,
        "summary": _summary(document_type, currency, language, integrity, len(transactions)),
        "method": "structural+lexicon+integrity",
    }


def audit_is_trustworthy(audit: Optional[Dict[str, Any]]) -> bool:
    """True when the document has no critical or high-severity finding.

    Used by callers that need a boolean rather than the full report - for
    example the chat, which summarises a bill before answering questions about
    it.
    """
    if not audit:
        return True
    integrity = audit.get("integrity") or {}
    counts = integrity.get("counts") or {}
    return not counts.get("critical") and not counts.get("high")


def audit_findings_for(severity: str, audit: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Findings at one severity, for a UI that groups by severity."""
    if not audit:
        return []
    return [
        finding
        for finding in (audit.get("integrity") or {}).get("findings") or []
        if finding.get("severity") == severity
    ]


__all__ = ["audit_document", "audit_findings_for", "audit_is_trustworthy"]
