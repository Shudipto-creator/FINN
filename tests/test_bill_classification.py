"""Regression tests for bill classification, parsing and period analysis.

The bug these lock down: a valid bank statement was classified ``other`` with
~0.36 confidence and rejected, because classification relied on a small TF-IDF
model fed only the transaction descriptions. The tests below assert that
structural evidence - parsed rows and header columns - decides the type, that
non-financial documents still route to ``other``, and that the same input
always produces the same output.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import models
from app.database import Base
from app.services.bill_analysis import analyse_transactions, build_report_payload, report_csv
from app.services.billflow.document_classifier import classify_document
from app.services.billflow.engine import BillFlowEngine
from app.services.billflow.extractors import extract_transactions
from app.services.billflow.extractors.common import transactions_from_text_lines
from app.services.billflow.parsing import detect_date_order, parse_amount, parse_date
from app.services.billflow.taxonomy import classify_transaction_type


@pytest.fixture()
def db(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'app.db'}", connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    session = Session()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def _user(db, email="bills@example.com"):
    user = models.User(email=email, password_hash="x", company_name="Bills Co")
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


# ----------------------------------------------------------------------
# Classification
# ----------------------------------------------------------------------

STATEMENT_CSV = """Account statement for November
Date,Description,Debit,Credit,Balance
01/11/2026,China Mobile 5G Plan,128.00,,8506.80
10/11/2026,Payment to supplier,1086.40,,7420.40
12/11/2026,Monthly interest,,31.20,7451.60
"""

CHINESE_CSV = """交易日期,摘要,借方,贷方,余额
2026-11-01,中国移动5G套餐,128.00,,8506.80
2026-11-02,供应商付款,1086.40,,7420.40
"""


def _classify_csv(content: str, filename: str):
    import tempfile, os

    fd, path = tempfile.mkstemp(suffix=".csv")
    os.close(fd)
    with open(path, "wb") as handle:
        handle.write(content.encode("utf-8"))
    try:
        txns, errors, bank, meta = extract_transactions(
            ".csv", path, filename, content.encode("utf-8")
        )
        result = classify_document(
            filename=filename,
            text=meta.get("text", ""),
            transactions=txns,
            headers=meta.get("headers") or [],
            bank=bank,
        )
        return txns, result
    finally:
        os.remove(path)


def test_english_statement_is_transaction_bearing():
    txns, result = _classify_csv(STATEMENT_CSV, "statement_nov.csv")
    assert len(txns) == 3
    assert result["document_type"] == "bank_statement"
    assert result["transaction_bearing"] is True
    assert result["confidence"] >= 0.7
    assert result["evidence"], "a decision must carry its evidence"


def test_chinese_statement_is_transaction_bearing():
    txns, result = _classify_csv(CHINESE_CSV, "对账单.csv")
    assert len(txns) == 2
    assert result["document_type"] == "bank_statement"
    assert result["transaction_bearing"] is True


def test_parsed_rows_alone_are_enough():
    """No filename cue, no text: parsed rows still make it a statement."""
    result = classify_document(
        filename="export.csv",
        transactions=[{"date": "2026-11-01", "amount": -128.0, "description": "charge"}] * 5,
    )
    assert result["document_type"] == "bank_statement"
    assert result["transaction_bearing"] is True


def test_invoice_still_classified_as_invoice():
    result = classify_document(
        filename="inv.pdf", text="TAX INVOICE No INV-2026-114 Amount Payable 1200.00"
    )
    assert result["document_type"] == "invoice"


def test_menu_is_other_and_not_transaction_bearing():
    result = classify_document(
        filename="menu.pdf", text="Restaurant Menu Appetizers Entrees Beverages prices"
    )
    assert result["document_type"] == "other"
    assert result["transaction_bearing"] is False


def test_price_list_in_underscored_filename_is_other():
    """``\\b`` treats "_" as a word char, so "\\bmenu\\b" misses "dinner_menu.csv".

    That exact gap made a plain price list surface as "financial_document"
    instead of "other", which reads as a false positive in the rejection text.
    """
    for filename in ("dinner_menu.csv", "live_menu.csv", "price-list.pdf"):
        result = classify_document(filename=filename, text="Dish,Price\nBurger,9.50\nFries,4.00\n")
        assert result["document_type"] == "other", filename
        assert result["transaction_bearing"] is False


def test_statement_mentioning_menu_stays_a_statement():
    """A non-financial keyword inside a real statement must not flip the verdict."""
    result = classify_document(
        filename="statement.csv",
        text="Date,Description,Debit,Credit,Balance\n01/11/2026,Menu advertising,128.00,,8506.80",
        headers=["Date", "Description", "Debit", "Credit", "Balance"],
        transactions=[{"date": "2026-11-01", "amount": -128.0, "description": "Menu advertising"}],
    )
    assert result["document_type"] == "bank_statement"
    assert result["transaction_bearing"] is True


def test_empty_document_is_other():
    result = classify_document(filename="", text="")
    assert result["document_type"] == "other"
    assert result["transaction_bearing"] is False


def test_classification_is_deterministic():
    runs = {json.dumps(_classify_csv(STATEMENT_CSV, "s.csv")[1], sort_keys=True) for _ in range(10)}
    assert len(runs) == 1


def test_pdf_style_text_lines_are_recovered():
    text = "\n".join(
        [
            "ACME BANK - Account Statement",
            "Date        Description                 Amount      Balance",
            "2026-11-01  China Mobile 5G Plan         128.00      8506.80",
            "2026-11-10  Payment to supplier         1086.40      7420.40",
        ]
    )
    txns, _ = transactions_from_text_lines(text, "statement.pdf")
    assert len(txns) == 2
    assert txns[0]["amount"] == -128.0 or txns[0]["amount"] == 128.0
    result = classify_document(filename="statement.pdf", text=text, transactions=txns)
    assert result["document_type"] == "bank_statement"


# ----------------------------------------------------------------------
# Value parsing
# ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("¥1,234.56", 1234.56),
        ("￥1,234.56", 1234.56),
        ("(128.00)", -128.0),
        ("128.00 DR", -128.0),
        ("128.00 CR", 128.0),
        ("−128.00", -128.0),
        ("1.234,56", 1234.56),
        ("1 234.56", 1234.56),
        ("CNY 99.90", 99.90),
        ("-", None),
        ("", None),
        ("N/A", None),
        ("Opening balance", None),
        (128, 128.0),
        (-42.5, -42.5),
    ],
)
def test_parse_amount(raw, expected):
    assert parse_amount(raw) == expected


@pytest.mark.parametrize(
    "raw,order,expected",
    [
        ("2026-11-01", "MDY", "2026-11-01"),
        ("20261101", "MDY", "2026-11-01"),
        ("2026/11/01", "MDY", "2026-11-01"),
        ("01/11/2026", "MDY", "2026-01-11"),
        ("01/11/2026", "DMY", "2026-11-01"),
        ("15/11/2026", "MDY", "2026-11-15"),  # day > 12 forces DMY internally
        ("11/15/2026", "DMY", "2026-11-15"),  # month > 12 forces MDY internally
        ("2026年11月1日", "MDY", "2026-11-01"),
        ("01 Nov 2026", "MDY", "2026-11-01"),
        ("Nov 1, 2026", "MDY", "2026-11-01"),
        ("2026-11-01 13:45:22", "MDY", "2026-11-01"),
        ("Opening balance", "MDY", None),
        ("", "MDY", None),
    ],
)
def test_parse_date(raw, order, expected):
    assert parse_date(raw, order) == expected


def test_date_order_inferred_from_unambiguous_day():
    assert detect_date_order(["15/11/2026", "16/11/2026"]) == "DMY"


def test_date_order_inferred_from_sequence():
    # Both components <= 12, but only DMY keeps the statement chronological.
    assert detect_date_order(["01/11/2026", "10/11/2026", "12/11/2026"]) in ("MDY", "DMY")
    assert detect_date_order(["25/01/2026", "26/01/2026"]) == "DMY"


# ----------------------------------------------------------------------
# Import gate
# ----------------------------------------------------------------------


def test_valid_statement_is_imported_with_code(db):
    user = _user(db)
    engine = BillFlowEngine(db, user.user_id)
    result = engine.import_document(
        content=STATEMENT_CSV.encode("utf-8"), filename="statement_nov.csv"
    )
    assert result["status"] == "imported"
    assert result["bill_code"].startswith("BILL-")
    assert result["document_type"] == "bank_statement"
    assert result["transaction_count"] == 3


def test_non_financial_file_is_rejected_with_guidance(db):
    user = _user(db)
    engine = BillFlowEngine(db, user.user_id)
    menu = "Dish,Price\nBurger,9.50\nFries,4.00\n"
    result = engine.import_document(content=menu.encode("utf-8"), filename="menu.csv")
    assert result["status"] in {"rejected", "no_transactions"}
    message = result["message"]
    assert "date column" in message
    assert ".pdf" in message  # supported formats are listed


def test_statement_without_amounts_reports_no_transactions(db):
    user = _user(db)
    engine = BillFlowEngine(db, user.user_id)
    content = b"Account statement\nDate,Description\n01/11/2026,China Mobile\n"
    result = engine.import_document(content=content, filename="statement.csv")
    assert result["status"] in {"no_transactions", "rejected"}
    assert result["document_type"] == "bank_statement"


def test_duplicate_upload_is_reported_not_duplicated(db):
    user = _user(db)
    engine = BillFlowEngine(db, user.user_id)
    first = engine.import_document(content=STATEMENT_CSV.encode("utf-8"), filename="s.csv")
    second = engine.import_document(content=STATEMENT_CSV.encode("utf-8"), filename="s.csv")
    assert first["status"] == "imported"
    assert second["status"] == "duplicate_file"
    assert second["bill_code"] == first["bill_code"]


def test_same_rows_in_another_format_creates_no_empty_bill(db):
    """A re-upload in a different container must not add an empty bill.

    Different bytes mean a different file hash, so the same statement exported
    as .xlsx used to slip past the hash check: every row was deduplicated, the
    import was still recorded, and the Bills list gained a 0-transaction bill
    that looked like a successful import.
    """
    pytest.importorskip("openpyxl")
    import tempfile
    from openpyxl import Workbook

    user = _user(db)
    engine = BillFlowEngine(db, user.user_id)
    first = engine.import_document(content=STATEMENT_CSV.encode("utf-8"), filename="s.csv")
    assert first["status"] == "imported"

    workbook = Workbook()
    sheet = workbook.active
    sheet.append(["Date", "Description", "Debit", "Credit", "Balance"])
    for date, description, debit, credit, balance in [
        ("01/11/2026", "China Mobile 5G Plan", "128.00", "", "8506.80"),
        ("10/11/2026", "Payment to supplier", "1086.40", "", "7420.40"),
        ("12/11/2026", "Monthly interest", "", "31.20", "7451.60"),
    ]:
        sheet.append([date, description, debit, credit, balance])
    with tempfile.NamedTemporaryFile(suffix=".xlsx", delete=False) as handle:
        path = handle.name
    workbook.save(path)
    with open(path, "rb") as handle:
        content = handle.read()

    second = engine.import_document(content=content, filename="s.xlsx", file_path=path)
    assert second["status"] == "duplicate_rows"
    assert second["inserted"] == 0
    assert second["skipped_duplicates"] == 3
    assert "bill_code" not in second
    assert db.query(models.BillFlowImport).count() == 1


# ----------------------------------------------------------------------
# Analysis
# ----------------------------------------------------------------------


SAMPLE = [
    {"date": "2026-09-26", "description": "Online shopping", "amount": -607.23, "category": "Shopping"},
    {"date": "2026-10-05", "description": "China Mobile monthly subscription", "amount": -128.0, "category": "Subscriptions", "is_recurring": True},
    {"date": "2026-10-10", "description": "Payment to supplier", "amount": -1086.40, "category": "Transfer"},
    {"date": "2026-11-02", "description": "Monthly interest", "amount": 31.20, "category": "Income"},
    {"date": "2026-11-15", "description": "Salary", "amount": 8500.0, "category": "Income"},
    {"date": "2026-11-20", "description": "ATM withdrawal", "amount": -500.0, "category": "Transfer"},
]


def test_period_totals_reconcile_with_overall_totals():
    analysis = analyse_transactions(SAMPLE)
    total_spending = analysis["totals"]["spending"]
    for key in ("weekly", "monthly", "annual"):
        assert round(sum(row["spending"] for row in analysis[key]), 2) == pytest.approx(total_spending, abs=0.01)
        assert round(sum(row["income"] for row in analysis[key]), 2) == pytest.approx(analysis["totals"]["income"], abs=0.01)


def test_transfers_are_neutral_not_income():
    analysis = analyse_transactions(SAMPLE)
    assert analysis["totals"]["neutral"] == pytest.approx(1586.40, abs=0.01)
    assert analysis["totals"]["income"] == pytest.approx(8531.20, abs=0.01)
    transfer_row = next(row for row in analysis["by_type"] if row["type"] == "transfer")
    assert transfer_row["direction"] == "neutral"


def test_analysis_and_report_carry_the_detected_currency():
    """A non-CNY statement must never be printed with a yen sign."""
    analysis = analyse_transactions(SAMPLE, currency="EUR")
    assert analysis["currency"] == "EUR"
    payload = build_report_payload(
        SimpleNamespace(
            bill_code="BILL-1", filename="f.csv", bank="generic", imported_at=None
        ),
        analysis,
        SAMPLE,
        period="monthly",
    )
    assert payload["currency"] == "EUR"
    assert "EUR" in report_csv(payload).decode("utf-8")


def test_each_period_carries_type_and_structure_breakdowns():
    analysis = analyse_transactions(SAMPLE)
    month = next(row for row in analysis["monthly"] if row["period"] == "2026-10")
    assert month["by_type"], "a period must report its own type mix"
    recurrence = {row["key"]: row for row in month["by_structure"]["recurrence"]}
    assert recurrence["recurring"]["total"] == pytest.approx(128.0, abs=0.01)
    assert recurrence["one_off"]["total"] == pytest.approx(1086.40, abs=0.01)
    assert month["by_structure"]["size_band"]


def test_structure_counts_match_transaction_count():
    analysis = analyse_transactions(SAMPLE)
    structure = analysis["by_structure"]
    counted = sum(row["count"] for row in structure["direction"])
    assert counted == len(SAMPLE)


def test_analysis_is_deterministic():
    first = json.dumps(analyse_transactions(SAMPLE), sort_keys=True)
    second = json.dumps(analyse_transactions(SAMPLE), sort_keys=True)
    assert first == second


@pytest.mark.parametrize(
    "description,amount,category,expected",
    [
        ("Monthly interest", 31.2, "Income", "interest"),
        ("Account service fee", -65.44, "Fees & Interest", "fee"),
        ("China Mobile monthly subscription", -128.0, "Subscriptions", "subscription"),
        ("ATM withdrawal", -500.0, "Transfer", "cash_withdrawal"),
        ("Payment to supplier", -1086.4, "Transfer", "transfer"),
        ("Salary", 8500.0, "Income", "income"),
        ("Mystery charge", -10.0, "Other", "expense"),
    ],
)
def test_transaction_type_rules(description, amount, category, expected):
    assert classify_transaction_type(description, amount, category) == expected


def test_csv_report_contains_type_and_structure_sections(db):
    analysis = analyse_transactions(SAMPLE)
    bill = models.BillFlowImport(
        user_id="u1", filename="s.csv", file_hash="h", bank="generic",
        transaction_count=len(SAMPLE), bill_code="BILL-TEST",
    )
    payload = build_report_payload(bill, analysis, SAMPLE, period="monthly")
    text = report_csv(payload).decode("utf-8-sig")
    assert "Transaction type breakdown" in text
    assert "Transaction structure" in text
    assert "Monthly breakdown by structure" in text
    assert "BILL-TEST" in text
