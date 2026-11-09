"""Shared helpers for deterministic transaction extraction (no LLM).

All formats funnel through :mod:`app.services.billflow.parsing`, so a value
parses identically whether it arrived as CSV, Excel, PDF text or OCR. Header
recognition is multilingual because statements from Chinese banks label the
same columns as ``交易日期`` / ``摘要`` / ``借方`` / ``贷方`` / ``余额``.

When no header row is recognisable - typical for PDFs whose columns are drawn
without table borders, and for OCR output - :func:`extract_from_text_lines`
falls back to a per-line pattern that requires a parsable date and a parsable
amount. Both paths return the same normalised dictionaries.
"""

from __future__ import annotations

import re
from functools import lru_cache
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..parsing import (
    detect_date_order,
    is_blank_row,
    normalize_header,
    parse_amount,
    parse_date,
)

DATE_KEYS: Tuple[str, ...] = (
    "date", "transactiondate", "posteddate", "postdate", "transdate",
    "valuedate", "bookingdate", "valuedt", "operationdate", "bookdate",
    # Spanish / Portuguese / Italian
    "fecha", "fechaoperacion", "fechavalor", "fch", "data", "dataoperacao",
    "datamovimento", "dtmovimento",
    # French / German
    "datum", "belegdatum", "buchungstag", "valuta", "dateoperation",
    # Russian
    "дата", "датаоперации", "датапроводки",
    # Japanese / Korean / Chinese (simplified and traditional)
    "日付", "取引日", "年月日", "거래일", "거래일자", "거래일시",
    "日期", "交易日期", "交易日", "记账日期", "入账日期", "交易时间",
    "交易日期", "記帳日期", "入帳日期", "交易時間",
    # Indonesian / Turkish
    "tanggal", "tanggaltransaksi", "tarih", "islemtarihi",
    # Arabic / Hebrew
    "التاريخ", "تاريخ", "تاريخالعملية", "تاريخالحركة", "تاريخالقيد",
    "תאריך", "תאריךעסקה", "תאריךפעולה",
    # Hindi / Thai
    "दिनांक", "तारीख", "विवरणदिनांक", "วันที่", "วันที่ทำรายการ",
)
DESC_KEYS: Tuple[str, ...] = (
    "description", "memo", "payee", "narration", "details", "particulars",
    "remarks", "transactiondetails", "merchant", "item", "narrative",
    # Spanish / Portuguese / Italian
    "concepto", "detalle", "descripcion", "movimiento", "historico",
    "descricao", "lancamento", "causale", "descrizione",
    # French / German
    "libelle", "verwendungszweck", "buchungstext", "bezeichnung",
    # Russian
    "назначение", "описание", "назначениеплатежа",
    # Japanese / Korean / Chinese
    "摘要", "内容", "取引内容", "備考", "적요", "거래내용", "내용",
    "交易摘要", "说明", "說明", "用途", "备注", "備註", "交易说明", "交易說明",
    "对方户名", "對方戶名", "商户名称", "商戶名稱",
    # Indonesian / Turkish
    "keterangan", "uraian", "aciklama",
    # Arabic / Hebrew
    "الوصف", "البيان", "التفاصيل", "وصفالعملية", "بيانالعملية", "الاسم",
    "תיאור", "פרטים", "תאור", "שםביתעסק",
    # Hindi / Thai
    "विवरण", "รายการ", "รายละเอียด", "คำอธิบาย",
)
AMOUNT_KEYS: Tuple[str, ...] = (
    "amount", "transactionamount", "value", "total", "price", "sum",
    # Spanish / Portuguese / Italian / French / German
    "importe", "valor", "valore", "montant", "betrag", "umsatz",
    # Russian
    "сумма", "суммаоперации",
    # Japanese / Korean / Chinese
    "金額", "금액", "金額", "交易金额", "发生额", "發生額", "交易金額",
    # Indonesian / Turkish
    "jumlah", "tutar", "miktar",
    # Arabic / Hebrew
    "المبلغ", "القيمة", "مبلغالعملية", "المبلغالإجمالي",
    "סכום", "סכוםעסקה", "סכוםלתשלום",
    # Hindi / Thai
    "राशि", "रकम", "धनराशि", "จำนวนเงิน", "ยอดเงิน", "มูลค่า",
)
DEBIT_KEYS: Tuple[str, ...] = (
    "debit", "withdrawal", "outflow", "paidout", "debitamount", "moneyout",
    # Spanish / Portuguese / Italian / French / German
    "cargo", "debito", "debit", "soll", "ausgabe", "retiro", "saque",
    "prelievo", "addebito", "retrait",
    # Russian
    "дебет", "расход", "списание",
    # Japanese / Korean / Chinese
    "借方", "出金", "출금", "支出", "支取", "借方发生额", "借方發生額", "付款",
    # Indonesian / Turkish
    "debitkeluar", "borc",
    # Arabic / Hebrew
    "مدين", "خصم", "سحب", "المدفوعات", "مدينالحركة",
    "חובה", "משיכה", "תשלום",
    # Hindi / Thai
    "नामे", "डेबिट", "भुगतान", "เดบิต", "ถอน", "จ่าย",
)
CREDIT_KEYS: Tuple[str, ...] = (
    "credit", "deposit", "inflow", "paidin", "creditamount", "moneyin",
    # Spanish / Portuguese / Italian / French / German
    "abono", "credito", "haben", "einzahlung", "deposito", "versamento",
    "accredito", "versement",
    # Russian
    "кредит", "приход", "поступление",
    # Japanese / Korean / Chinese
    "贷方", "貸方", "入金", "입금", "收入", "存入", "贷方发生额", "貸方發生額", "收款",
    # Indonesian / Turkish
    "kreditmasuk", "alacak",
    # Arabic / Hebrew
    "دائن", "إيداع", "ائتمان", "المقبوضات", "دائمالحركة",
    "זכות", "הפקדה", "הכנסה",
    # Hindi / Thai
    "जमा", "क्रेडिट", "आय", "เครดิต", "ฝาก", "รับ",
)
BALANCE_KEYS: Tuple[str, ...] = (
    "balance", "runningbalance", "runningbal", "closingbalance", "availablebalance",
    # Spanish / Portuguese / Italian / French / German
    "saldo", "solde", "kontostand", "saldoakhir", "saldomovimento",
    # Russian
    "остаток", "баланс",
    # Japanese / Korean / Chinese
    "残高", "잔액", "余额", "餘額", "账户余额", "賬戶餘額", "帐户余额",
    # Turkish
    "bakiye",
    # Arabic / Hebrew
    "الرصيد", "رصيد", "رصيدالحساب", "الرصيدالمتبقي",
    "יתרה", "יתרת", "מאזן",
    # Hindi / Thai
    "शेष", "बैलेंस", "शेषराशि", "यอดคงเหลือ", "คงเหลือ",
)

#: One money token: optional currency mark, optional sign, optional
#: parentheses, thousands separators, and an optional CR/DR marker.
_MONEY_TOKEN_RE = re.compile(
    r"(?:[¥￥$€£]\s?)?-?\(?\d[\d,]*(?:\.\d{1,2})?\)?(?:\s?(?:CR|DR))?",
    re.IGNORECASE,
)

#: Wording that implies money came *in* when a line carries no balance column
#: to prove the direction.
_INCOME_HINT_RE = re.compile(
    r"salary|payroll|deposit|interest|refund|rebate|reimburse|cashback|credit\b"
    r"|工资|薪|存入|利息|退款|报销|收入",
    re.IGNORECASE,
)


def _trailing_money_tokens(text: str) -> List[Tuple[int, int, float]]:
    """Return the contiguous run of money tokens at the end of ``text``.

    Statements put the numbers last, and the *last* number is the running
    balance rather than the transaction amount. Returning offsets lets the
    caller cut the description at the right place, and returning the whole run
    lets it tell "amount, balance" from "debit, credit, balance" without
    guessing.

    Tokens must be separated by whitespace only: in "China Mobile 5G Plan 128.00"
    the "5" inside "5G" is not a trailing token, because "G" follows it.
    """
    matches = [
        (match.start(), match.end(), match.group(0))
        for match in _MONEY_TOKEN_RE.finditer(text)
    ]
    run: List[Tuple[int, int, str]] = []
    boundary = len(text.rstrip())
    for start, stop, raw in reversed(matches):
        if text[stop:boundary].strip():
            break
        run.append((start, stop, raw))
        boundary = start
    run.reverse()

    parsed: List[Tuple[int, int, float]] = []
    for start, stop, raw in run:
        value = parse_amount(raw)
        if value is None:
            continue
        parsed.append((start, stop, value))
    if not parsed:
        return []

    # A year or a reference number must not be mistaken for money. When any
    # token carries decimals or a currency mark, those are the money tokens.
    explicit = [
        item for item in parsed if "." in text[item[0]:item[1]] or re.match(r"[¥￥$€£]", text[item[0]:item[1]])
    ]
    return explicit or parsed


def _header_cells(row: Sequence[Any]) -> List[str]:
    return [str(cell).strip() if cell is not None else "" for cell in row]


@lru_cache(maxsize=None)
def _normalised_aliases(keys: Tuple[str, ...]) -> Tuple[str, ...]:
    """The alias list in the same normalised form the headers arrive in.

    Aliases are authored in their natural spelling, but ``normalize_header``
    folds accents, strips punctuation and drops combining marks - which is
    exactly what a Devanagari or Arabic header loses. Normalising both sides is
    what makes those scripts matchable at all.

    Ordered longest-first, then alphabetically: the substring pass must not
    depend on set iteration order, and ``transactiondate`` has to win over
    ``date``.
    """
    unique = {normalize_header(key) for key in keys}
    unique.discard("")
    return tuple(sorted(unique, key=lambda item: (-len(item), item)))


def _find_col(normalised: Sequence[str], keys: Sequence[str]) -> Optional[int]:
    """Locate a column by exact normalised name, then by substring."""
    aliases = _normalised_aliases(tuple(keys))
    for index, name in enumerate(normalised):
        if name and name in aliases:
            return index
    for index, name in enumerate(normalised):
        if not name:
            continue
        for key in aliases:
            if key in name:
                return index
    return None


def _build_colmap(headers: Sequence[str]) -> Dict[str, Optional[int]]:
    normalised = [normalize_header(header) for header in headers]
    return {
        "date": _find_col(normalised, DATE_KEYS),
        "description": _find_col(normalised, DESC_KEYS),
        "amount": _find_col(normalised, AMOUNT_KEYS),
        "debit": _find_col(normalised, DEBIT_KEYS),
        "credit": _find_col(normalised, CREDIT_KEYS),
        "balance": _find_col(normalised, BALANCE_KEYS),
    }


def detect_header_row(rows: Sequence[Sequence[Any]]) -> Optional[Tuple[int, Dict[str, Optional[int]]]]:
    """Return ``(row_index, colmap)`` for the first row that looks like a header.

    A usable header needs a date column and at least one way to obtain an
    amount (a single amount column, or the debit/credit pair). Description is
    optional: some exports omit it and the row text is used instead.

    A header must also span at least two cells. PDF text extraction collapses
    runs of spaces, so a whole line can arrive as one cell; without this guard
    the string "Date Description Debit Credit Balance" was accepted as a
    five-column header, every subsequent row failed the positional lookup, and
    the file reported "no transaction rows" instead of falling back to line
    scanning.
    """
    for index, row in enumerate(rows[:25]):
        if not row or is_blank_row(row):
            continue
        if sum(1 for cell in row if str(cell).strip()) < 2:
            continue
        colmap = _build_colmap(_header_cells(row))
        if colmap["date"] is None:
            continue
        if colmap["amount"] is not None or colmap["debit"] is not None or colmap["credit"] is not None:
            return index, colmap
    return None


def _row_amount(row: Sequence[Any], colmap: Dict[str, Optional[int]]) -> Optional[float]:
    """Amount for one row: single amount column first, then debit/credit pair."""
    # ``amount`` must exist even when the map has no amount column or the row is
    # shorter than it: returning it is how "this row has no amount" is reported.
    amount: Optional[float] = None
    amount_idx = colmap.get("amount")
    if amount_idx is not None and amount_idx < len(row):
        amount = parse_amount(row[amount_idx])
        if amount is not None and amount != 0:
            return amount

    debit_idx, credit_idx = colmap.get("debit"), colmap.get("credit")
    debit = parse_amount(row[debit_idx]) if debit_idx is not None and debit_idx < len(row) else None
    credit = parse_amount(row[credit_idx]) if credit_idx is not None and credit_idx < len(row) else None
    if debit is not None and debit != 0:
        return -abs(debit)
    if credit is not None and credit != 0:
        return abs(credit)
    return amount


def _row_description(row: Sequence[Any], colmap: Dict[str, Optional[int]], skip: set[int]) -> str:
    """Description for one row, falling back to the longest text cell."""
    desc_idx = colmap.get("description")
    if desc_idx is not None and desc_idx < len(row) and row[desc_idx] is not None:
        text = str(row[desc_idx]).strip()
        if text:
            return text
    best = ""
    for index, cell in enumerate(row):
        if index in skip or cell is None:
            continue
        text = str(cell).strip()
        if not text or parse_amount(text) is not None or parse_date(text):
            continue
        if len(text) > len(best):
            best = text
    return best


def rows_to_transactions(
    rows: Sequence[Sequence[Any]],
    colmap: Dict[str, Optional[int]],
    filename: str,
    bank: str = "generic",
    date_order: Optional[str] = None,
    stats: Optional[Dict[str, Any]] = None,
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Convert table rows into normalised transactions.

    Rows without a parsable date are skipped silently: statements interleave
    summary lines ("Opening balance", "Total debits") that are not
    transactions. Only rows that look like transactions but lack an amount are
    reported as errors, and only the first few, so the message stays useful.

    The running balance is kept on each transaction when the document has one.
    It is not displayed, but it is the only independent evidence that an amount
    is the value the bank actually posted, so the audit reconciles against it.
    """
    date_idx = colmap.get("date")
    if date_idx is None:
        return [], ["No date column recognised"]

    date_col = [row[date_idx] for row in rows if date_idx < len(row)]
    order = date_order or detect_date_order(date_col)
    skip = {i for i in colmap.values() if i is not None}
    balance_idx = colmap.get("balance")

    transactions: List[Dict[str, Any]] = []
    errors: List[str] = []
    seen = 0
    # Widest column index the header mapped. A data row with more cells than
    # this means the delimiter collided with a value - a decimal comma, or a
    # description containing the separator - so the columns may have shifted.
    expected_width = max((index for index in colmap.values() if index is not None), default=-1) + 1
    wide_rows: List[int] = []
    for offset, row in enumerate(rows, start=1):
        if not row or is_blank_row(row) or date_idx >= len(row):
            continue
        date_iso = parse_date(row[date_idx], order)
        if not date_iso:
            continue
        seen += 1
        if expected_width and len(row) > expected_width:
            wide_rows.append(offset)
        description = _row_description(row, colmap, skip)
        amount = _row_amount(row, colmap)
        if amount is None:
            if description:
                errors.append(f"Row {offset}: could not read an amount for '{description[:40]}'")
            continue
        balance = None
        if balance_idx is not None and balance_idx < len(row):
            balance = parse_amount(row[balance_idx])
        label = " ".join(description.split()) or "Transaction"
        transactions.append(
            {
                "date": date_iso,
                "description": label,
                "amount": round(float(amount), 2),
                "balance": balance,
                "bank": bank,
                "source_file": filename,
                "external_key": f"{date_iso}|{round(float(amount), 2)}|{label.lower()}",
            }
        )
    if stats is not None:
        stats.update(
            {
                "strategy": "table",
                "rows_seen": seen,
                "rows_parsed": len(transactions),
                "date_order": order,
                "has_balance_column": balance_idx is not None,
                "wide_rows": len(wide_rows),
                "wide_row_numbers": wide_rows[:5],
            }
        )
    return transactions, errors[:20]


def text_to_rows(text: str) -> List[List[str]]:
    """Split extracted text into candidate rows.

    Tabs and runs of two or more spaces are column separators; single spaces
    are not, because descriptions contain them ("China Mobile 5G Plan").
    """
    rows: List[List[str]] = []
    for line in (text or "").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if "\t" in stripped:
            cells = [cell.strip() for cell in stripped.split("\t")]
        else:
            cells = [cell.strip() for cell in re.split(r"\s{2,}", stripped)]
        rows.append(cells)
    return rows


def transactions_from_text_lines(
    text: str, filename: str, bank: str = "generic", stats: Optional[Dict[str, Any]] = None
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Recover transactions from plain text when no table header exists.

    Two passes: first treat the text as a table and look for a header row; if
    that produces nothing, scan each line for ``<date> ... <amount>``. The line
    pattern requires both a valid date and a valid amount, which keeps prose and
    page furniture out of the ledger.

    The scan is balance-aware. A trailing number on a statement line is usually
    the running balance, so taking the last number as the amount imports the
    balance and multiplies spending. When consecutive balances reconcile with a
    candidate amount (``previous - amount == balance`` for a debit,
    ``previous + amount == balance`` for a credit) that candidate wins and its
    sign is derived from the reconciliation, which also fixes credits such as
    interest being recorded as spending.
    """
    rows = text_to_rows(text)
    found = detect_header_row(rows)
    if found is not None:
        index, colmap = found
        transactions, errors = rows_to_transactions(
            rows[index + 1:], colmap, filename, bank, stats=stats
        )
        # A header can be present while the rows still fail positional lookup
        # (columns merged by the PDF text layer). Only stop here when it worked.
        if transactions:
            if stats is not None:
                stats["header_index"] = index
            return transactions, errors

    transactions: List[Dict[str, Any]] = []
    previous_balance: Optional[float] = None
    seen = 0
    for line in (text or "").splitlines():
        stripped = " ".join(line.split())
        if len(stripped) < 8:
            continue
        head = stripped.split(" ", 1)[0]
        date_iso = parse_date(head)
        if not date_iso:
            continue
        seen += 1

        rest = stripped[len(head):]
        tokens = _trailing_money_tokens(rest)
        if not tokens:
            continue

        if len(tokens) == 1:
            amount = tokens[0][2]
            balance: Optional[float] = None
            sign = 1.0 if _INCOME_HINT_RE.search(rest) else -1.0
        else:
            balance = tokens[-1][2]
            candidates = [value for _, _, value in tokens[:-1] if value]
            amount = None
            sign = -1.0
            if previous_balance is not None:
                for candidate in candidates:
                    if round(previous_balance - candidate, 2) == round(balance, 2):
                        amount, sign = candidate, -1.0
                        break
                    if round(previous_balance + candidate, 2) == round(balance, 2):
                        amount, sign = candidate, 1.0
                        break
            if amount is None and candidates:
                amount = candidates[0]
                sign = 1.0 if _INCOME_HINT_RE.search(rest) else -1.0

        if amount is None or amount == 0:
            if balance is not None:
                previous_balance = balance
            continue

        description = rest[: tokens[0][0]].strip(" -|·\t,;:")
        label = " ".join(description.split()) or "Transaction"
        transactions.append(
            {
                "date": date_iso,
                "description": label,
                "amount": round(float(sign * amount), 2),
                "balance": balance,
                "bank": bank,
                "source_file": filename,
                "external_key": f"{date_iso}|{round(float(sign * amount), 2)}|{label.lower()}",
            }
        )
        if balance is not None:
            previous_balance = balance
    if stats is not None:
        stats.update(
            {
                "strategy": "line_scan",
                "rows_seen": seen,
                "rows_parsed": len(transactions),
                "has_balance_column": any(t["balance"] is not None for t in transactions),
            }
        )
    return transactions, []


__all__ = [
    "detect_header_row",
    "rows_to_transactions",
    "text_to_rows",
    "transactions_from_text_lines",
]
