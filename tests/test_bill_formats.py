"""One statement, four containers: CSV, XLSX, DOCX and PDF must agree.

The requirement is "consistent results across all supported bill formats", so
these tests build the *same* statement as each format and assert the parsed
ledger is identical: same rows, same dates, same signed amounts, same
descriptions. They also lock down two parsing bugs found while doing it:

* the trailing number on a statement line is the running *balance*, so taking
  the last number as the amount imported balances and inflated spending;
* a PDF text layer that collapses column spacing makes the whole header arrive
  as one cell, which was accepted as a header and turned the file into
  "no transaction rows" instead of falling back to line scanning.
"""

from __future__ import annotations

import os
import tempfile

import pytest

from app.services.billflow.extractors import extract_transactions
from app.services.billflow.extractors.common import (
    detect_header_row,
    transactions_from_text_lines,
)

#: The single source of truth every format is generated from.
ROWS = [
    ("2026-11-01", "China Mobile 5G Plan Monthly subscription", 128.00, None, 8506.80),
    ("2026-11-05", "Starbucks Coffee", 42.50, None, 8464.30),
    ("2026-11-12", "Monthly interest", None, 31.20, 8495.50),
    ("2026-11-18", "Transfer to savings account", 300.00, None, 8195.50),
    ("2026-11-20", "ATM withdrawal", 500.00, None, 7695.50),
]
HEADERS = ["Date", "Description", "Debit", "Credit", "Balance"]


def _normalise(txns):
    """(date, amount, description) with whitespace collapsed."""
    return [
        (t["date"], round(float(t["amount"]), 2), " ".join(str(t["description"]).split()))
        for t in txns
    ]


def _write(suffix: str, build) -> tuple[str, bytes]:
    handle, path = tempfile.mkstemp(suffix=suffix)
    os.close(handle)
    build(path)
    with open(path, "rb") as handle:
        content = handle.read()
    return path, content


def _build_csv(path: str) -> None:
    lines = [",".join(HEADERS)]
    for date, description, debit, credit, balance in ROWS:
        cells = [date, description, f"{debit:.2f}" if debit else "", f"{credit:.2f}" if credit else "", f"{balance:.2f}"]
        lines.append(",".join(f'"{c}"' if "," in c else c for c in cells))
    with open(path, "w", encoding="utf-8", newline="") as handle:
        handle.write("\n".join(lines))


def _build_xlsx(path: str) -> None:
    pytest.importorskip("openpyxl")
    from openpyxl import Workbook

    workbook = Workbook()
    sheet = workbook.active
    sheet.append(["Account statement"])
    sheet.append(HEADERS)
    for row in ROWS:
        sheet.append(list(row))
    workbook.save(path)


def _build_docx(path: str) -> None:
    pytest.importorskip("docx")
    from docx import Document

    document = Document()
    document.add_heading("Account statement", 1)
    table = document.add_table(rows=1, cols=len(HEADERS))
    for index, name in enumerate(HEADERS):
        table.rows[0].cells[index].text = name
    for row in ROWS:
        cells = table.add_row().cells
        for index, value in enumerate(row):
            cells[index].text = "" if value is None else str(value)
    document.save(path)


def _build_pdf(path: str) -> None:
    pytest.importorskip("reportlab")
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas

    pdf = canvas.Canvas(path, pagesize=A4)
    y = 800
    pdf.drawString(30, y, "Account statement")
    y -= 20
    pdf.drawString(30, y, "Date   Description   Debit   Credit   Balance")
    y -= 20
    for date, description, debit, credit, balance in ROWS:
        line = f"{date}   {description}   {debit if debit else ''}   {credit if credit else ''}   {balance}"
        pdf.drawString(30, y, line)
        y -= 20
    pdf.save()


@pytest.mark.parametrize(
    "suffix,builder",
    [
        (".csv", _build_csv),
        (".xlsx", _build_xlsx),
        (".docx", _build_docx),
        (".pdf", _build_pdf),
    ],
)
def test_every_format_yields_the_same_ledger(suffix, builder):
    path, content = _write(suffix, builder)
    try:
        txns, errors, _bank, _meta = extract_transactions(suffix, path, f"statement{suffix}", content)
    finally:
        os.remove(path)

    assert errors == [], f"{suffix} reported {errors}"
    assert len(txns) == len(ROWS), f"{suffix} parsed {len(txns)} of {len(ROWS)} rows"
    assert _normalise(txns) == [
        ("2026-11-01", -128.0, "China Mobile 5G Plan Monthly subscription"),
        ("2026-11-05", -42.5, "Starbucks Coffee"),
        ("2026-11-12", 31.2, "Monthly interest"),
        ("2026-11-18", -300.0, "Transfer to savings account"),
        ("2026-11-20", -500.0, "ATM withdrawal"),
    ], suffix


def test_balance_is_never_imported_as_the_amount():
    """The old scan took the final number, i.e. the balance, as the amount."""
    text = (
        "2026-11-01 China Mobile 5G Plan 128.00 8506.80\n"
        "2026-11-05 Starbucks Coffee 42.50 8464.30\n"
    )
    txns, _errors = transactions_from_text_lines(text, "s.pdf")
    amounts = [round(t["amount"], 2) for t in txns]
    assert amounts == [-128.0, -42.5]
    assert 8506.8 not in [abs(a) for a in amounts]


def test_credit_is_positive_and_debit_is_negative_even_without_balance_column():
    text = (
        "2026-11-01 Coffee 42.50\n"
        "2026-11-12 Salary 8500.00\n"
    )
    txns, _errors = transactions_from_text_lines(text, "s.pdf")
    by_description = {t["description"]: t["amount"] for t in txns}
    assert by_description["Coffee"] == -42.5
    assert by_description["Salary"] == 8500.0


def test_multi_column_line_uses_the_reconciling_amount():
    """debit, credit and balance on one line: only one number reconciles."""
    text = (
        "2026-11-01 Opening 0.00 0.00 1000.00\n"
        "2026-11-02 Payment 128.00 0.00 872.00\n"
    )
    txns, _errors = transactions_from_text_lines(text, "s.pdf")
    payment = [t for t in txns if t["description"] == "Payment"]
    assert len(payment) == 1
    assert payment[0]["amount"] == -128.0


def test_single_cell_header_is_not_a_header():
    """A collapsed PDF line must not be mistaken for a five-column header."""
    rows = [["Date Description Debit Credit Balance"], ["2026-11-01 Coffee 42.50 8506.80"]]
    assert detect_header_row(rows) is None


def test_real_two_column_header_is_still_detected():
    rows = [["Date", "Description", "Amount"], ["2026-11-01", "Coffee", "42.50"]]
    found = detect_header_row(rows)
    assert found is not None
    index, colmap = found
    assert index == 0
    assert colmap["date"] == 0
    assert colmap["amount"] == 2
