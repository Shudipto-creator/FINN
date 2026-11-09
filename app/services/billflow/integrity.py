"""Zero-trust validation of an extracted document.

Everything upstream - the extension, the declared header, the parsed rows, the
detected currency - is treated as untrusted input. This module re-checks it and
returns findings a human can act on, rather than silently importing whatever
came out of the parser.

Three kinds of problem are separated, because they need different responses:

* **Deformities** - the document could not be read as intended (missing header,
  rows whose amount is unreadable, columns merged by the PDF text layer).
* **Inconsistencies** - the document contradicts itself (balance chain does not
  reconcile, declared totals differ from the rows, mixed currencies, duplicate
  rows, dates after today).
* **Tampering / security signals** - the file or its content shows signs of
  having been altered or of carrying executable payloads (incremental PDF
  updates, JavaScript or auto-actions in a PDF, macro-enabled Office files,
  spreadsheet formula injection, bidi overrides that can relabel a number).

Every finding carries a stable ``code``, a severity, the category, a bilingual
message, and the evidence (rows, values, offsets) that produced it. The
aggregate is a score and a verdict, plus an explicit checklist of what was and
was not verified - a check that was skipped is never reported as a pass.
"""

from __future__ import annotations

import re
from datetime import date, datetime
from typing import Any, Dict, List, Optional, Sequence

from .parsing import analyse_date_order, normalise_numerals, parse_amount

#: How much each finding costs the integrity score.
_SEVERITY_WEIGHT = {"critical": 25, "high": 12, "medium": 5, "low": 2, "info": 0}

_CATEGORY_LABELS = {
    "structure": "Document structure",
    "fields": "Field integrity",
    "arithmetic": "Arithmetic consistency",
    "dates": "Date consistency",
    "currency": "Currency consistency",
    "security": "File and content security",
    "duplicates": "Duplicate content",
}

#: Cap on the number of rows quoted in a single finding, so a systematically
#: broken file reports one finding with ``total`` instead of 500 findings.
_MAX_ROWS_QUOTED = 5


def _finding(
    code: str,
    severity: str,
    category: str,
    message: str,
    message_zh: str,
    *,
    detail: str = "",
    rows: Optional[Sequence[int]] = None,
    field: Optional[str] = None,
    total: Optional[int] = None,
    evidence: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """Build one finding. Severity is validated so a typo cannot slip through."""
    if severity not in _SEVERITY_WEIGHT:
        raise ValueError(f"unknown severity: {severity}")
    quoted = list(rows or [])[:_MAX_ROWS_QUOTED]
    return {
        "code": code,
        "severity": severity,
        "category": category,
        "category_label": _CATEGORY_LABELS.get(category, category),
        "message": message,
        "message_zh": message_zh,
        "detail": detail,
        "rows": quoted,
        "row_count": total if total is not None else len(rows or []),
        "field": field,
        "evidence": list(evidence or []),
    }


def _money(value: float) -> str:
    return f"{value:,.2f}"


# ----------------------------------------------------------------------
# Structure and fields
# ----------------------------------------------------------------------


def _check_structure(
    transactions: Sequence[Dict[str, Any]],
    headers: Sequence[str],
    extraction: Dict[str, Any],
) -> List[Dict[str, Any]]:
    findings: List[Dict[str, Any]] = []
    if not transactions:
        findings.append(
            _finding(
                "no_transactions",
                "critical",
                "structure",
                "No transaction row could be read from this document.",
                "未能从该文档中读取任何交易记录。",
                detail="A statement needs at least one row with a readable date and amount.",
            )
        )
        return findings

    strategy = str(extraction.get("strategy") or "")
    if strategy == "line_scan":
        findings.append(
            _finding(
                "layout_inferred",
                "info",
                "structure",
                "Columns could not be aligned, so rows were recovered from the text pattern.",
                "无法对齐表格列，已按文本模式提取交易行。",
                detail="Column positions are unknown; values are still validated per row.",
            )
        )

    if headers and extraction.get("header_missing_amount"):
        findings.append(
            _finding(
                "header_missing_amount",
                "medium",
                "structure",
                "The header row has no amount, debit or credit column.",
                "表头中没有金额、借方或贷方列。",
                detail="Amounts were inferred from the row text instead of a labelled column.",
            )
        )

    seen = int(extraction.get("rows_seen") or 0)
    parsed = len(transactions)
    skipped = max(0, seen - parsed)
    # ``rows_seen`` counts only rows whose date parsed, so anything skipped here
    # had a transaction-shaped date and still produced no row. That is never
    # "nothing happened": it is a figure the reader could not see. It is always
    # reported, and escalates when it stops looking like a one-off.
    if skipped:
        systematic = skipped >= 3 and skipped / max(seen, 1) >= 0.2
        findings.append(
            _finding(
                "rows_skipped",
                "medium" if systematic else "low",
                "structure",
                f"{skipped} of {seen} candidate rows could not be read and were skipped.",
                f"{seen} 行候选中 {skipped} 行无法读取，已被跳过。",
                total=skipped,
                detail="Rows that carry a date but no readable amount are usually misaligned columns.",
            )
        )

    wide = int(extraction.get("wide_rows") or 0)
    if wide:
        findings.append(
            _finding(
                "column_count_mismatch",
                "low",
                "structure",
                f"{wide} row(s) carry more cells than the header defines.",
                f"有 {wide} 行的单元格数量多于表头定义。",
                rows=[int(item) for item in extraction.get("wide_row_numbers") or []],
                total=wide,
                detail=(
                    "Usually the delimiter colliding with a decimal or thousands "
                    "separator; check that the amounts in those rows are complete."
                ),
            )
        )

    errors = [str(item) for item in (extraction.get("errors") or [])]
    if errors:
        findings.append(
            _finding(
                "extraction_errors",
                "low",
                "structure",
                f"{len(errors)} row-level reading problem(s) were reported by the parser.",
                f"解析器报告了 {len(errors)} 个行级读取问题。",
                total=len(errors),
                detail="; ".join(errors[:3]),
                evidence=errors[:3],
            )
        )
    return findings


def _check_fields(transactions: Sequence[Dict[str, Any]]) -> tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Verify every field of every row, and count what could be confirmed."""
    findings: List[Dict[str, Any]] = []
    missing_amount: List[int] = []
    zero_amount: List[int] = []
    missing_description: List[int] = []
    description_is_amount: List[int] = []
    unparsable_date: List[int] = []

    verified = 0
    total_fields = 0
    for index, txn in enumerate(transactions):
        row_number = index + 1
        amount = txn.get("amount")
        description = str(txn.get("description") or "").strip()
        txn_date = str(txn.get("date") or "").strip()

        total_fields += 3
        if amount is None:
            missing_amount.append(row_number)
        elif float(amount) == 0:
            zero_amount.append(row_number)
        else:
            verified += 1

        if txn_date and len(txn_date) == 10:
            verified += 1
        else:
            unparsable_date.append(row_number)

        if description and len(description) >= 2:
            verified += 1
            # A description that is only a number means the columns shifted and
            # the amount column was read as text (or vice versa).
            if parse_amount(description) is not None and len(description) <= 14:
                description_is_amount.append(row_number)
        else:
            missing_description.append(row_number)

    if missing_amount:
        findings.append(
            _finding(
                "row_missing_amount",
                "high",
                "fields",
                f"{len(missing_amount)} row(s) have no readable amount.",
                f"有 {len(missing_amount)} 行没有可读取的金额。",
                rows=missing_amount,
                field="amount",
                total=len(missing_amount),
            )
        )
    if unparsable_date:
        findings.append(
            _finding(
                "row_invalid_date",
                "high",
                "fields",
                f"{len(unparsable_date)} row(s) have an unreadable date.",
                f"有 {len(unparsable_date)} 行的日期无法识别。",
                rows=unparsable_date,
                field="date",
                total=len(unparsable_date),
            )
        )
    if description_is_amount:
        findings.append(
            _finding(
                "description_is_amount",
                "high",
                "fields",
                f"{len(description_is_amount)} row(s) have a number where the description should be.",
                f"有 {len(description_is_amount)} 行的摘要位置出现了数字。",
                rows=description_is_amount,
                field="description",
                total=len(description_is_amount),
                detail="This usually means the columns shifted by one position.",
            )
        )
    if zero_amount:
        findings.append(
            _finding(
                "zero_amount_rows",
                "medium",
                "fields",
                f"{len(zero_amount)} row(s) have an amount of exactly zero.",
                f"有 {len(zero_amount)} 行的金额为零。",
                rows=zero_amount,
                field="amount",
                total=len(zero_amount),
            )
        )
    if missing_description:
        findings.append(
            _finding(
                "row_missing_description",
                "low",
                "fields",
                f"{len(missing_description)} row(s) have no description.",
                f"有 {len(missing_description)} 行没有摘要。",
                rows=missing_description,
                field="description",
                total=len(missing_description),
            )
        )

    fields = {
        "total": total_fields,
        "verified": verified,
        "unverified": max(0, total_fields - verified),
        "missing": len(missing_amount) + len(missing_description) + len(unparsable_date),
        "coverage": round(verified / total_fields, 4) if total_fields else 0.0,
    }
    return findings, fields


# ----------------------------------------------------------------------
# Dates
# ----------------------------------------------------------------------


def _check_dates(
    transactions: Sequence[Dict[str, Any]],
    extraction: Dict[str, Any],
    today: date,
) -> List[Dict[str, Any]]:
    findings: List[Dict[str, Any]] = []

    analysis = extraction.get("date_order_analysis")
    # Only meaningful when rows were actually read: an empty document has no
    # order to assume, and reporting one buries the real finding.
    if transactions and isinstance(analysis, dict) and not analysis.get("proven", True):
        findings.append(
            _finding(
                "date_order_assumed",
                "low",
                "dates",
                "Day and month order could not be proven from the document; month-first was assumed.",
                "无法根据文档确认日/月顺序，已按“月在前”处理。",
                detail="Every date in this document has both components at or below 12.",
            )
        )

    future_rows: List[int] = []
    for index, txn in enumerate(transactions):
        raw = str(txn.get("date") or "")
        try:
            parsed = date.fromisoformat(raw)
        except ValueError:
            continue
        if parsed > today:
            future_rows.append(index + 1)
    if future_rows:
        findings.append(
            _finding(
                "future_dated_rows",
                "medium",
                "dates",
                f"{len(future_rows)} transaction(s) are dated after today.",
                f"有 {len(future_rows)} 笔交易的日期晚于今天。",
                rows=future_rows,
                field="date",
                total=len(future_rows),
                detail=f"Reference date: {today.isoformat()}",
            )
        )

    ordered = [
        str(txn.get("date") or "") for txn in transactions if str(txn.get("date") or "")
    ]
    if len(ordered) >= 4:
        backwards = sum(1 for previous, current in zip(ordered, ordered[1:]) if current < previous)
        if backwards and backwards / max(len(ordered) - 1, 1) >= 0.1:
            findings.append(
                _finding(
                    "rows_out_of_order",
                    "low",
                    "dates",
                    f"{backwards} row(s) appear out of chronological order.",
                    f"有 {backwards} 行的日期顺序与前后不一致。",
                    total=backwards,
                    detail="Some banks sort by value date rather than posting date; usually harmless.",
                )
            )
    return findings


# ----------------------------------------------------------------------
# Arithmetic
# ----------------------------------------------------------------------


def _check_balance_chain(transactions: Sequence[Dict[str, Any]]) -> tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Reconcile every running-balance transition, row by row.

    This is the strongest tamper signal a statement carries: an edited amount
    no longer explains the change in the balance column. It is also the only
    way to recover the sign of an amount that has no debit/credit column.
    """
    balances = [txn.get("balance") for txn in transactions]
    indices = [index for index, value in enumerate(balances) if value is not None]
    stats = {"checked": 0, "matched": 0, "breaks": 0, "available": len(indices) >= 2}

    if len(indices) < 2:
        return [], stats

    breaks: List[Dict[str, Any]] = []
    for previous_index, current_index in zip(indices, indices[1:]):
        previous = float(balances[previous_index])
        current = float(balances[current_index])
        # Every amount between the two balances contributes; rows without a
        # balance of their own (continuation lines) are included in the delta.
        between = transactions[previous_index + 1 : current_index + 1]
        delta = round(sum(float(txn.get("amount") or 0) for txn in between), 2)
        expected = round(previous + delta, 2)
        stats["checked"] += 1
        if abs(expected - current) <= 0.01:
            stats["matched"] += 1
            continue
        breaks.append(
            {
                "row": current_index + 1,
                "previous_balance": previous,
                "change": delta,
                "expected": expected,
                "actual": current,
                "difference": round(current - expected, 2),
            }
        )
    stats["breaks"] = len(breaks)

    if not breaks:
        return [], stats

    findings: List[Dict[str, Any]] = []
    ratio = len(breaks) / max(stats["checked"], 1)
    rows = [item["row"] for item in breaks]
    detail = "; ".join(
        f"row {item['row']}: {_money(item['previous_balance'])} "
        f"{'+' if item['change'] >= 0 else '-'}{_money(abs(item['change']))} "
        f"= {_money(item['expected'])}, statement shows {_money(item['actual'])}"
        for item in breaks[:3]
    )

    if ratio >= 0.25 or len(breaks) >= 5:
        findings.append(
            _finding(
                "balance_chain_broken",
                "high",
                "arithmetic",
                f"The running balance does not reconcile on {len(breaks)} of {stats['checked']} transitions.",
                f"在 {stats['checked']} 次余额衔接中有 {len(breaks)} 次无法对账。",
                rows=rows,
                total=len(breaks),
                detail=detail,
                evidence=[f"difference {_money(item['difference'])}" for item in breaks[:3]],
            )
        )
    else:
        findings.append(
            _finding(
                "balance_break_isolated",
                "medium",
                "arithmetic",
                f"The running balance jumps on {len(breaks)} row(s).",
                f"余额在 {len(breaks)} 行处出现跳变。",
                rows=rows,
                total=len(breaks),
                detail=detail + ". An isolated break often means rows are missing from the export, "
                "but it is also what an edited amount looks like.",
                evidence=[f"difference {_money(item['difference'])}" for item in breaks[:3]],
            )
        )
    return findings, stats


_DECLARED_TOTALS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    (
        "debits",
        re.compile(
            r"(?:total|sum)\s+(?:of\s+)?(?:debits?|withdrawals?|payments?\s+out|outflows?|money\s+out)"
            r"|(?:借方|支出|付款|转出)(?:合计|总计|小计|总额)",
            re.IGNORECASE,
        ),
        "debit",
    ),
    (
        "credits",
        re.compile(
            r"(?:total|sum)\s+(?:of\s+)?(?:credits?|deposits?|payments?\s+in|inflows?|money\s+in)"
            r"|(?:贷方|收入|存入|转入)(?:合计|总计|小计|总额)",
            re.IGNORECASE,
        ),
        "credit",
    ),
    (
        "closing",
        re.compile(
            r"closing\s+balance|ending\s+balance|final\s+balance|balance\s+at\s+end"
            r"|期末余额|期末结余|结余",
            re.IGNORECASE,
        ),
        "balance",
    ),
    (
        "opening",
        re.compile(
            r"opening\s+balance|beginning\s+balance|balance\s+at\s+start|previous\s+balance"
            r"|期初余额|上期余额|上期结余",
            re.IGNORECASE,
        ),
        "balance",
    ),
)

_MONEY_IN_LINE_RE = re.compile(
    r"-?\(?\d[\d,.'\s]*\d(?:[.,]\d{1,2})?\)?"
)


def _declared_totals(text: str) -> Dict[str, float]:
    """Money amounts explicitly labelled as totals, opening or closing balance."""
    found: Dict[str, float] = {}
    for line in (text or "").splitlines():
        for name, pattern, _kind in _DECLARED_TOTALS:
            if name in found:
                continue
            match = pattern.search(line)
            if not match:
                continue
            tail = line[match.end():]
            money = _MONEY_IN_LINE_RE.search(tail)
            if not money:
                continue
            value = parse_amount(normalise_numerals(money.group(0)))
            if value is not None:
                found[name] = abs(value)
    return found


def _check_totals(
    transactions: Sequence[Dict[str, Any]],
    text: str,
) -> tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Compare declared totals and balances with the rows that were parsed."""
    findings: List[Dict[str, Any]] = []
    declared = _declared_totals(text)
    stats: Dict[str, Any] = {"declared": declared, "checked": 0, "matched": 0}

    if not declared or not transactions:
        return findings, stats

    debits = round(sum(-a for a in (float(t.get("amount") or 0) for t in transactions) if a < 0), 2)
    credits = round(sum(a for a in (float(t.get("amount") or 0) for t in transactions) if a > 0), 2)

    def compare(label: str, expected: float, actual: float, code: str, en: str, zh: str) -> None:
        stats["checked"] += 1
        tolerance = max(0.02, abs(expected) * 0.0005)
        if abs(expected - actual) <= tolerance:
            stats["matched"] += 1
            return
        findings.append(
            _finding(
                code,
                "high",
                "arithmetic",
                f"{en} The document states {_money(expected)} but the rows total {_money(actual)}.",
                f"{zh} 文档标注为 {_money(expected)}，而明细合计为 {_money(actual)}。",
                detail=f"difference {_money(round(actual - expected, 2))}",
            )
        )

    if "debits" in declared:
        compare("debits", declared["debits"], debits, "totals_mismatch", "Total debits do not match.", "支出合计与明细不符。")
    if "credits" in declared:
        compare("credits", declared["credits"], credits, "totals_mismatch", "Total credits do not match.", "收入合计与明细不符。")

    balances = [float(t["balance"]) for t in transactions if t.get("balance") is not None]
    if balances:
        if "closing" in declared:
            compare(
                "closing",
                declared["closing"],
                balances[-1],
                "closing_balance_mismatch",
                "Closing balance does not match the last row.",
                "期末余额与最后一行的余额不符。",
            )
        if "opening" in declared:
            first_amount = float(transactions[0].get("amount") or 0)
            first_balance_index = next(
                (i for i, t in enumerate(transactions) if t.get("balance") is not None), None
            )
            if first_balance_index is not None:
                implied = round(
                    float(transactions[first_balance_index]["balance"])
                    - sum(float(t.get("amount") or 0) for t in transactions[: first_balance_index + 1]),
                    2,
                )
                compare(
                    "opening",
                    declared["opening"],
                    implied,
                    "opening_balance_mismatch",
                    "Opening balance does not match the first row.",
                    "期初余额与第一行的余额不符。",
                )
    return findings, stats


# ----------------------------------------------------------------------
# Currency, duplicates, sanitisation
# ----------------------------------------------------------------------


def _check_currency(
    transactions: Sequence[Dict[str, Any]],
    currency: Dict[str, Any],
) -> List[Dict[str, Any]]:
    findings: List[Dict[str, Any]] = []
    if not transactions:
        return findings

    mixed = [code for code in (currency.get("mixed") or []) if code]
    if mixed:
        findings.append(
            _finding(
                "mixed_currencies",
                "high",
                "currency",
                "The document mixes more than one currency: "
                + ", ".join([str(currency.get("code") or "?")] + mixed)
                + ".",
                "文档中混用了多种货币："
                + "、".join([str(currency.get("code") or "?")] + mixed)
                + "。",
                detail="Totals across currencies cannot be compared until they are separated.",
                evidence=[str(item) for item in currency.get("evidence") or []][:3],
            )
        )

    if not currency.get("code"):
        findings.append(
            _finding(
                "currency_undetected",
                "low",
                "currency",
                "No currency could be identified, so amounts cannot be checked against a currency.",
                "无法识别币种，金额无法按币种校验。",
                detail="No ISO code, currency name or symbol was found in the document text.",
                evidence=[str(item) for item in currency.get("evidence") or []][:3],
            )
        )
    elif currency.get("inferred"):
        findings.append(
            _finding(
                "currency_inferred",
                "low",
                "currency",
                f"No currency is printed; {currency.get('code')} was inferred from the language.",
                f"文档未标注币种，已按语言推断为 {currency.get('code')}。",
                detail="Confirm the account currency before relying on the totals.",
                evidence=[str(item) for item in currency.get("evidence") or []][:3],
            )
        )
    elif float(currency.get("confidence") or 0) < 0.55:
        findings.append(
            _finding(
                "currency_ambiguous",
                "low",
                "currency",
                f"The currency is ambiguous; {currency.get('code')} was assumed.",
                f"币种不明确，暂按 {currency.get('code')} 处理。",
                detail="Candidates: " + ", ".join(currency.get("candidates") or []),
                evidence=[str(item) for item in currency.get("evidence") or []][:3],
            )
        )
    return findings


def _check_duplicates(transactions: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    seen: Dict[tuple, int] = {}
    duplicates: List[int] = []
    for index, txn in enumerate(transactions):
        key = (
            str(txn.get("date") or ""),
            round(float(txn.get("amount") or 0), 2),
            str(txn.get("description") or "").strip().lower(),
        )
        if key in seen:
            duplicates.append(index + 1)
        else:
            seen[key] = index
    if not duplicates:
        return []
    return [
        _finding(
            "duplicate_rows_in_document",
            "medium",
            "duplicates",
            f"{len(duplicates)} row(s) repeat an earlier row exactly.",
            f"有 {len(duplicates)} 行与前面的行完全重复。",
            rows=duplicates,
            total=len(duplicates),
            detail="Identical date, amount and description. Often a real repeat charge, sometimes a copied row.",
        )
    ]


_BIDI_CONTROLS = "\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069"

#: Characters that occupy no width. A run of them in prose is a copy-paste
#: artefact, but even one inside a parsed value can split a keyword or pad an
#: amount so stored and displayed text disagree - so the two cases are counted
#: separately instead of sharing one threshold.
_INVISIBLE = "\u200b\u200c\u200d\ufeff\u00ad"


def _check_sanitisation(
    text: str,
    transactions: Sequence[Dict[str, Any]] = (),
) -> List[Dict[str, Any]]:
    """Look for characters that hide or reorder content."""
    findings: List[Dict[str, Any]] = []
    body = text or ""

    bidi = sum(1 for char in body if char in _BIDI_CONTROLS)
    if bidi:
        findings.append(
            _finding(
                "bidi_override",
                "high",
                "security",
                f"{bidi} bidirectional control character(s) are present.",
                f"文档中存在 {bidi} 个双向控制字符。",
                total=bidi,
                detail="These can make a stored amount render differently from the value that was parsed.",
            )
        )

    hidden = sum(1 for char in body if char in _INVISIBLE)
    # A zero-width character inside a description, amount or date escaped the
    # extractor and now sits in the ledger, where it is far more suspicious than
    # the same character in surrounding prose.
    tainted: List[int] = []
    for index, txn in enumerate(transactions):
        for field in ("description", "date", "amount", "balance"):
            value = txn.get(field)
            if isinstance(value, str) and any(char in _INVISIBLE for char in value):
                tainted.append(index + 1)
                break

    if tainted:
        findings.append(
            _finding(
                "hidden_characters",
                "medium",
                "security",
                f"{len(tainted)} row(s) contain zero-width characters inside a stored value.",
                f"有 {len(tainted)} 行的字段中包含零宽字符。",
                rows=tainted,
                total=len(tainted),
                detail="Usually a copy-paste artefact; occasionally used to break keyword or duplicate checks.",
            )
        )
    elif hidden >= 3:
        findings.append(
            _finding(
                "hidden_characters",
                "low",
                "security",
                f"{hidden} zero-width or soft-hyphen character(s) are present.",
                f"文档中存在 {hidden} 个零宽字符或软连字符。",
                total=hidden,
                detail="Usually a copy-paste artefact; occasionally used to break keyword checks.",
            )
        )

    if "\x00" in body:
        findings.append(
            _finding(
                "nul_bytes",
                "medium",
                "security",
                "The extracted text contains NUL bytes, which indicates binary content.",
                "提取的文本中包含 NUL 字符，说明含有二进制内容。",
            )
        )
    return findings


# ----------------------------------------------------------------------
# File-level checks (supplied by the extractor layer)
# ----------------------------------------------------------------------


def _check_file(file_info: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Report container-level problems detected while opening the file."""
    if not file_info:
        return []
    findings: List[Dict[str, Any]] = []

    declared = str(file_info.get("declared_extension") or "").lower()
    sniffed = str(file_info.get("sniffed_type") or "").lower()
    if declared and sniffed and file_info.get("type_mismatch"):
        findings.append(
            _finding(
                "extension_mismatch",
                "high",
                "security",
                f"The file is named {declared} but its contents are {sniffed}.",
                f"文件扩展名为 {declared}，但内容实际为 {sniffed}。",
                detail="Readers were chosen from the real content type, not the name.",
            )
        )

    for item in file_info.get("security_signals") or []:
        code = str(item.get("code") or "security_signal")
        severity = str(item.get("severity") or "medium")
        findings.append(
            _finding(
                code,
                severity,
                "security",
                str(item.get("message") or "A security signal was found in the file."),
                str(item.get("message_zh") or "文件中发现安全风险信号。"),
                detail=str(item.get("detail") or ""),
                total=int(item.get("count") or 0) or None,
            )
        )
    return findings


# ----------------------------------------------------------------------
# Aggregation
# ----------------------------------------------------------------------


def _verdict(findings: Sequence[Dict[str, Any]], score: int) -> str:
    severities = {finding["severity"] for finding in findings}
    security = [f for f in findings if f["category"] == "security" and f["severity"] in ("critical", "high")]
    if "critical" in severities or security or score < 55:
        return "suspect"
    if score < 85 or "high" in severities or "medium" in severities:
        return "review"
    return "clean"


def _checklist(
    findings: Sequence[Dict[str, Any]],
    fields: Dict[str, Any],
    balances: Dict[str, Any],
    totals: Dict[str, Any],
    currency: Dict[str, Any],
    file_info: Optional[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Explicit record of what was verified, so 'pass' is never assumed."""
    def status_for(codes: Sequence[str], fallback: str) -> str:
        severities = [f["severity"] for f in findings if f["code"] in codes]
        if not severities:
            return fallback
        if any(item in ("critical", "high") for item in severities):
            return "fail"
        return "warn"

    def check(name: str, status: str, detail: str, detail_zh: str) -> Dict[str, Any]:
        # Both languages are emitted together: the caller renders ``detail`` or
        # ``detail_zh`` and never has to translate server prose itself.
        return {"name": name, "status": status, "detail": detail, "detail_zh": detail_zh}

    rows = fields.get("total", 0) // 3
    checks = [
        check(
            "document_structure",
            status_for(
                ("no_transactions", "header_missing_amount", "rows_skipped", "column_count_mismatch"),
                "pass",
            ),
            f"{rows} row(s) read" if fields.get("total") else "no rows",
            f"已读取 {rows} 行" if fields.get("total") else "未读到任何行",
        ),
        check(
            "field_completeness",
            status_for(
                ("row_missing_amount", "row_invalid_date", "description_is_amount", "zero_amount_rows"),
                "pass",
            ),
            f"{fields.get('verified', 0)}/{fields.get('total', 0)} fields verified",
            f"{fields.get('verified', 0)}/{fields.get('total', 0)} 个字段已核验",
        ),
        check(
            "balance_reconciliation",
            (
                status_for(("balance_chain_broken", "balance_break_isolated"), "pass")
                if balances.get("checked")
                else "skipped"
            ),
            (
                f"{balances.get('matched', 0)}/{balances.get('checked', 0)} transitions reconcile"
                if balances.get("checked")
                else "no running balance column"
            ),
            (
                f"{balances.get('matched', 0)}/{balances.get('checked', 0)} 处余额衔接一致"
                if balances.get("checked")
                else "文件没有余额列"
            ),
        ),
        check(
            "totals_reconciliation",
            (
                status_for(
                    ("totals_mismatch", "closing_balance_mismatch", "opening_balance_mismatch"), "pass"
                )
                if totals.get("checked")
                else "skipped"
            ),
            (
                f"{totals.get('matched', 0)}/{totals.get('checked', 0)} declared figures match"
                if totals.get("checked")
                else "no declared totals found"
            ),
            (
                f"{totals.get('matched', 0)}/{totals.get('checked', 0)} 项声明数字一致"
                if totals.get("checked")
                else "文件未声明合计"
            ),
        ),
        check(
            "currency_consistency",
            status_for(("mixed_currencies", "currency_undetected", "currency_ambiguous"), "pass"),
            str(currency.get("code") or "undetected"),
            str(currency.get("code") or "未识别"),
        ),
        check(
            "content_sanitisation",
            status_for(("bidi_override", "hidden_characters", "nul_bytes"), "pass"),
            "no hidden characters" if not any(
                f["category"] == "security" for f in findings
            ) else "see findings",
            "未发现隐藏字符" if not any(
                f["category"] == "security" for f in findings
            ) else "见下方问题清单",
        ),
        check(
            "file_container",
            status_for(("extension_mismatch",), "pass") if file_info else "skipped",
            (
                f"{str(file_info.get('sniffed_type') or 'unknown')} container"
                if file_info
                else "not inspected"
            ),
            (
                f"{str(file_info.get('sniffed_type') or '未知')} 容器"
                if file_info
                else "未检查"
            ),
        ),
    ]
    return checks


def audit_integrity(
    *,
    transactions: Sequence[Dict[str, Any]],
    text: str = "",
    headers: Optional[Sequence[str]] = None,
    extraction: Optional[Dict[str, Any]] = None,
    file_info: Optional[Dict[str, Any]] = None,
    currency: Optional[Dict[str, Any]] = None,
    today: Optional[date] = None,
) -> Dict[str, Any]:
    """Run every check and return findings, a score, a verdict and a checklist."""
    extraction = dict(extraction or {})
    currency = dict(currency or {})
    headers = list(headers or [])
    transactions = list(transactions or [])
    reference_day = today or datetime.now().date()

    if "date_order_analysis" not in extraction:
        extraction["date_order_analysis"] = analyse_date_order(
            [txn.get("date") for txn in transactions]
        )

    findings: List[Dict[str, Any]] = []
    findings += _check_file(file_info)
    findings += _check_structure(transactions, headers, extraction)
    field_findings, fields = _check_fields(transactions)
    findings += field_findings
    findings += _check_dates(transactions, extraction, reference_day)
    balance_findings, balances = _check_balance_chain(transactions)
    findings += balance_findings
    totals_findings, totals = _check_totals(transactions, text)
    findings += totals_findings
    findings += _check_currency(transactions, currency)
    findings += _check_duplicates(transactions)
    findings += _check_sanitisation(text, transactions)

    penalty = sum(_SEVERITY_WEIGHT[finding["severity"]] for finding in findings)
    score = max(0, min(100, 100 - penalty))
    counts = {severity: 0 for severity in _SEVERITY_WEIGHT}
    for finding in findings:
        counts[finding["severity"]] += 1

    order = {"critical": 0, "high": 1, "medium": 2, "low": 3, "info": 4}
    findings.sort(key=lambda item: (order[item["severity"]], item["code"]))

    return {
        "verdict": _verdict(findings, score),
        "score": score,
        "findings": findings,
        "counts": counts,
        "fields": fields,
        "balances": balances,
        "totals": totals,
        "checks": _checklist(findings, fields, balances, totals, currency, file_info),
    }


__all__ = ["audit_integrity"]
