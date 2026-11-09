"""Zero-trust document audit: detection accuracy and tamper reporting.

The requirement is that any statement can be uploaded - any layout, currency or
language - and that every field is then verified rather than trusted. These
tests pin down the four questions the audit has to answer, one section each:

* **What is it?** document type from structural evidence, not the file name.
* **What language, currency and number format?** detected from the body.
* **What was read?** the layout and row counts that were actually used.
* **Can it be trusted?** a finding per deformity, inconsistency, missing field
  or tampering signal, each with a severity and the rows it cites.

Every test injects a fixed reference date so a run in 2030 asserts the same
things as a run today.
"""

from __future__ import annotations

import json
import os
import tempfile
import zipfile
from datetime import date

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import models
from app.database import Base
from app.services.billflow.audit import audit_document, audit_is_trustworthy
from app.services.billflow.currency import detect_currency
from app.services.billflow.engine import BillFlowEngine
from app.services.billflow.extractors import extract_transactions
from app.services.billflow.fileprobe import probe_file, reader_extension, sniff_type
from app.services.billflow.integrity import audit_integrity
from app.services.billflow.locale import detect_language, script_profile
from app.services.billflow.parsing import (
    detect_decimal_style,
    normalise_numerals,
    parse_amount,
)

#: Fixed reference date. The future-date check compares against it, so pinning
#: it keeps the suite meaningful instead of expiring on a calendar boundary.
TODAY = date(2026, 11, 20)


# ----------------------------------------------------------------------
# Harness
# ----------------------------------------------------------------------


def _audit(content, filename: str = "statement.csv", today=TODAY):
    """Run the real pipeline: extract, then audit, exactly as an upload does."""
    if isinstance(content, str):
        content = content.encode("utf-8")
    suffix = "." + filename.rsplit(".", 1)[-1]
    handle, path = tempfile.mkstemp(suffix=suffix)
    os.close(handle)
    with open(path, "wb") as stream:
        stream.write(content)
    try:
        txns, errors, bank, meta = extract_transactions(suffix, path, filename, content)
    finally:
        os.remove(path)
    audit = audit_document(
        filename=filename,
        text=meta.get("text", ""),
        transactions=txns,
        headers=meta.get("headers") or [],
        bank=bank,
        meta=meta,
        file_info=meta.get("file_info"),
        today=today,
    )
    return txns, audit, errors


def _codes(audit) -> dict:
    """``{finding code: severity}`` - the shape most assertions want."""
    return {item["code"]: item["severity"] for item in audit["integrity"]["findings"]}


#: A statement whose running balance reconciles exactly: every transition
#: satisfies previous + amount == balance. Nothing should be reported but the
#: unlabelled currency.
CLEAN = """Account statement
Date,Description,Debit,Credit,Balance
2026-11-01,China Mobile 5G Plan,128.00,,4872.00
2026-11-02,Starbucks Coffee,42.50,,4829.50
2026-11-05,Salary,,5000.00,9829.50
"""


# ----------------------------------------------------------------------
# Language
# ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "body,expected",
    [
        ("Date,Description,Debit,Credit,Balance\n2026-11-01,Coffee,42.50,,100.00", "en"),
        ("Fecha,Descripción,Importe,Saldo\n01/11/2026,Café,42,50,100,00", "es"),
        ("Datum,Beschreibung,Betrag,Saldo\n01.11.2026,Kaffee,42,50,100,00", "de"),
        ("Date,Libellé,Montant,Solde\n01/11/2026,Café,42,50,100,00", "fr"),
        ("Дата,Назначение,Сумма,Остаток\n01.11.2026,Кофе,128,00,8506,80", "ru"),
        ("取引日,摘要,出金,残高\n2026-11-01,コーヒー,42.50,100.00", "ja"),
        ("거래일,적요,출금,잔액\n2026-11-01,커피,42.50,100.00", "ko"),
        ("交易日期,摘要,借方,余额\n2026-11-01,咖啡,42.50,100.00", "zh"),
        ("التاريخ,الوصف,المبلغ\n2026-11-01,قهوة,128.00", "ar"),
        ("दिनांक,विवरण,राशि\n01/11/2026,कॉफी,42.50", "hi"),
        ("วันที่,รายการ,จำนวนเงิน\n01/11/2026,กาแฟ,42.50", "th"),
        ("תאריך,תיאור,סכום\n01/11/2026,קפה,42.50", "he"),
    ],
)
def test_language_is_detected_from_the_body(body, expected):
    assert detect_language(body)["code"] == expected


@pytest.mark.parametrize("body,direction", [("قهوة, 128.00", "rtl"), ("Coffee 128.00", "ltr")])
def test_direction_follows_the_script(body, direction):
    assert detect_language(body)["direction"] == direction


def test_detection_returns_evidence_and_a_chinese_name():
    result = detect_language("交易日期,摘要,借方,余额\n2026-11-01,咖啡,42.50")
    assert result["evidence"], "a detection must say why"
    assert result["name"] == "Chinese"
    assert result["name_zh"] == "中文"


def test_filename_is_only_a_weak_hint():
    """A file named ``_fr`` but written in German must be read as German."""
    german = "Datum,Beschreibung,Betrag,Saldo\n01.11.2026,Kaffee,42,50,100,00"
    plain = detect_language(german, "statement_fr.csv")
    assert plain["code"] == "de"
    assert plain["confidence"] > 0.5  # the body outvotes the name


def test_script_profile_shares_sum_to_one():
    profile = script_profile("Hello 你好 こんにちは")
    assert sum(profile.values()) == pytest.approx(1.0, abs=0.01)


def test_empty_document_yields_unknown_language_without_crashing():
    result = detect_language("")
    assert result["code"] == "en"  # documented default
    assert result["confidence"] <= 0.4


# ----------------------------------------------------------------------
# Currency
# ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "body,expected",
    [
        ("Total CNY 1,234.56", "CNY"),
        ("Total ¥1,234.56", "CNY"),
        ("Total €1.234,56", "EUR"),
        ("Total £50.00", "GBP"),
        ("Total ₩12,000", "KRW"),
        ("Total ₹1,500.00", "INR"),
        ("Total ₽1 234,56", "RUB"),
        ("Total ฿500.00", "THB"),
        ("Total 500 US dollars", "USD"),
        # Money context makes a lower-case or bracketed code count; plain
        # prose never does (see the false-positive tests below).
        ("Transaction Date,Description,Amount (usd)\n2024-01-05,COFFEE,4.50", "USD"),
        ("日期,摘要,金额(RMB)\n2024-01-05,咖啡,4.50", "CNY"),
        ("total 1,234.56 eur spent", "EUR"),
        ("Balance [gbp] 100.00", "GBP"),
        ("Total RMB 128.00", "CNY"),
    ],
)
def test_currency_from_symbol_code_or_name(body, expected):
    assert detect_currency(body)["code"] == expected


def test_symbol_shared_by_two_currencies_is_resolved_by_language():
    assert detect_currency("Total ¥1,000", language="zh")["code"] == "CNY"
    assert detect_currency("Total ¥1,000", language="ja")["code"] == "JPY"


def test_ambiguous_word_without_context_is_not_reported_as_detected():
    """``$``/``dollar`` alone is not proof: eleven currencies use it."""
    result = detect_currency("Total 500 dollars")
    assert result["detected"] is False
    assert "USD" in result["candidates"]


def test_a_word_that_is_also_an_iso_code_is_not_mistaken_for_currency():
    """A statement saying "try again" must not be read as Turkish lira."""
    assert detect_currency("Please try again later")["code"] != "TRY"
    assert detect_currency("Opening 100.00")["code"] != "PEN"


def test_declared_currency_outranks_the_body_and_rmb_is_normalised():
    assert detect_currency("Total 100.00", declared="RMB")["code"] == "CNY"


def test_two_currencies_are_reported_as_mixed():
    result = detect_currency("100.00 USD\n50.00 EUR")
    assert result["code"] in {"USD", "EUR"}
    assert result["mixed"], "the other currency must be reported as mixed"


def test_amount_magnitude_breaks_a_shared_symbol_tie():
    """Everyday charges in the hundreds of thousands print like that only in
    high-denomination currencies: ¥350,000 of normal spending is yen."""
    result = detect_currency("Total ¥350,000", amounts=[320_000, 410_000])
    assert result["code"] == "JPY"


# ----------------------------------------------------------------------
# Numbers and dates
# ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("١٢٣", 123.0),                    # Arabic-Indic digits
        ("١٢٨٫٥٠", 128.5),                # Arabic decimal separator U+066B
        ("١٬٢٣٤٫٥٦", 1234.56),            # Arabic thousands separator U+066C
        ("１，２３４．５６", 1234.56),      # full-width digits
        ("1'234.56", 1234.56),             # Swiss apostrophe grouping
        ("1,23,456.78", 123456.78),        # Indian lakh grouping
        ("1.234.567", 1234567.0),          # dot grouping, no decimals
        ("1 234,56", 1234.56),             # space grouping, comma decimals
        ("-1.234,56", -1234.56),
        ("1,234.56 DR", -1234.56),
        ("(1,234.56)", -1234.56),
    ],
)
def test_amount_parsing_across_locales(raw, expected):
    assert parse_amount(raw) == pytest.approx(expected)


def test_numerals_are_normalised_before_parsing():
    assert normalise_numerals("١٢٣٫٤٥") == "123.45"


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("2026. 11. 08.", "2026-11-08"),
        ("2026년 11월 8일", "2026-11-08"),
        ("2026年11月8日", "2026-11-08"),
        ("08.11.2026", "2026-11-08"),
        ("8 novembre 2026", "2026-11-08"),
        ("08 Kasım 2026", "2026-11-08"),
    ],
)
def test_year_first_and_localised_dates(raw, expected):
    _txns, audit, _errors = _audit(
        f"Date,Description,Amount\n{raw},Coffee,42.50\n", filename="s.csv"
    )
    assert audit["layout"]["rows_parsed"] == 1, raw


def test_decimal_style_is_reported_from_the_body():
    assert detect_decimal_style("Betrag 1.234,56")["style"] == "comma"
    assert detect_decimal_style("Amount 1,234.56")["style"] == "dot"


def test_language_style_disagreement_is_explained():
    """German text with dot decimals is noted, not silently accepted."""
    _txns, audit, _errors = _audit(
        "Datum,Beschreibung,Betrag\n01.11.2026,Kaffee,1,234.56\n"
    )
    assert audit["number_format"].get("note")


# ----------------------------------------------------------------------
# Layout
# ----------------------------------------------------------------------


def test_labelled_columns_are_used_when_present():
    _txns, audit, _errors = _audit(CLEAN)
    layout = audit["layout"]
    assert layout["strategy"] == "table"
    assert layout["rows_seen"] == 3
    assert layout["rows_parsed"] == 3
    assert layout["mapped_columns"]["debit"] == "Debit"
    assert layout["mapped_columns"]["credit"] == "Credit"
    assert layout["mapped_columns"]["balance"] == "Balance"


def test_unlabelled_text_falls_back_to_line_scanning():
    text = (
        "ACME BANK\n"
        "2026-11-01 Coffee 42.50 4829.50\n"
        "2026-11-02 Tea 12.00 4817.50\n"
    )
    txns, audit, _errors = _audit(text, filename="statement.txt")
    assert audit["layout"]["strategy"] in {"line_scan", "unknown"}
    assert len(txns) == 2


def test_unicode_headers_in_every_supported_script_map_to_columns():
    """Alias matching normalises both sides, so combining marks cannot break it."""
    for header in (
        "التاريخ,الوصف,المبلغ\n2026-11-01,قهوة,128.00",
        "दिनांक,विवरण,राशि\n01/11/2026,कॉफी,42.50",
        "วันที่,รายการ,จำนวนเงิน\n01/11/2026,กาแฟ,42.50",
        "תאריך,תיאור,סכום\n01/11/2026,קפה,42.50",
    ):
        txns, _audit_result, _errors = _audit(header)
        assert len(txns) == 1, header


# ----------------------------------------------------------------------
# Integrity: clean documents stay clean
# ----------------------------------------------------------------------


def test_reconciled_statement_gets_a_clean_verdict():
    _txns, audit, _errors = _audit(CLEAN)
    assert audit["integrity"]["verdict"] == "clean"
    assert audit["integrity"]["score"] >= 95
    assert "balance_chain_broken" not in _codes(audit)
    assert audit["transaction_bearing"] is True
    assert audit["document_type"] == "bank_statement"


def test_checks_are_reported_per_check_not_as_one_pass():
    _txns, audit, _errors = _audit(CLEAN)
    checks = {item["name"]: item["status"] for item in audit["integrity"]["checks"]}
    assert set(checks) == {
        "document_structure",
        "field_completeness",
        "balance_reconciliation",
        "totals_reconciliation",
        "currency_consistency",
        "content_sanitisation",
        "file_container",
    }
    assert checks["balance_reconciliation"] == "pass"
    # Nothing was compared, so the check says so instead of claiming a pass.
    assert checks["totals_reconciliation"] == "skipped"


def test_every_check_carries_a_chinese_detail():
    _txns, audit, _errors = _audit(CLEAN)
    for check in audit["integrity"]["checks"]:
        assert check["detail"], check["name"]
        assert check["detail_zh"], check["name"]


# ----------------------------------------------------------------------
# Integrity: tampering and deformities
# ----------------------------------------------------------------------


def test_edited_balance_breaks_the_chain_and_the_verdict():
    """The strongest tamper signal: an amount no longer explains the balance."""
    tampered = CLEAN.replace("9829.50", "9999.50")
    _txns, audit, _errors = _audit(tampered)
    codes = _codes(audit)
    assert codes.get("balance_chain_broken") == "high"
    assert audit["integrity"]["verdict"] == "review"
    finding = next(
        item for item in audit["integrity"]["findings"] if item["code"] == "balance_chain_broken"
    )
    assert finding["rows"] == [3]
    assert "9,999.50" in finding["detail"]


def test_totals_that_do_not_add_up_are_reported():
    body = (
        "Date,Description,Debit,Credit,Balance\n"
        "2026-11-01,Coffee,42.50,,4829.50\n"
        "2026-11-03,Salary,,5000.00,9829.50\n"
        "Total debits,1000.00\n"
    )
    _txns, audit, _errors = _audit(body)
    assert _codes(audit).get("totals_mismatch") == "high"


def test_mixed_currencies_are_reported_as_high():
    _txns, audit, _errors = _audit(
        "Date,Description,Amount\n2026-11-01,Coffee,42.50 USD\n2026-11-03,Tea,12.00 EUR\n"
    )
    assert _codes(audit).get("mixed_currencies") == "high"


def test_a_row_without_an_amount_is_never_silently_dropped():
    """A dated row that produced no transaction is a figure the user cannot see."""
    body = (
        "Date,Description,Debit,Credit,Balance\n"
        "2026-11-01,Coffee,42.50,,4829.50\n"
        "2026-11-02,Mystery charge,,,\n"
    )
    txns, audit, _errors = _audit(body)
    assert len(txns) == 1
    assert "rows_skipped" in _codes(audit)
    finding = next(
        item for item in audit["integrity"]["findings"] if item["code"] == "rows_skipped"
    )
    assert finding["row_count"] == 1


def test_a_row_with_a_delimiter_collision_is_flagged_as_ragged():
    """A comma-decimal file that also uses commas as delimiters is misaligned.

    Nothing here can be read correctly - "128,00,8506,80" is six cells for a
    four-column header - so the audit must say the row is ragged rather than
    silently keep the wrong columns.
    """
    body = (
        "Дата,Назначение,Сумма,Остаток\n"
        "01.11.2026,Кофе,128,00,8506,80\n"
        "02.11.2026,Зарплата,50000,00,58506,80\n"
    )
    _txns, audit, _errors = _audit(body)
    assert _codes(audit).get("column_count_mismatch") == "low"
    # The shifted columns also break the balance arithmetic, which is the
    # stronger signal and must not be suppressed.
    assert _codes(audit).get("balance_chain_broken") == "high"


def test_semicolon_delimited_comma_decimals_are_not_ragged():
    """The correct way to write that same statement: no finding, exact amounts."""
    body = (
        "Дата;Назначение;Сумма;Остаток\n"
        "01.11.2026;Кофе;128,00;8506,80\n"
        "02.11.2026;Зарплата;50000,00;58506,80\n"
    )
    txns, audit, _errors = _audit(body)
    assert [t["amount"] for t in txns] == [128.0, 50000.0]
    assert [t["balance"] for t in txns] == [8506.80, 58506.80]
    assert "column_count_mismatch" not in _codes(audit)
    assert "balance_chain_broken" not in _codes(audit)


def test_mass_skipping_escalates_to_medium():
    body = (
        "Date,Description,Debit,Credit,Balance\n"
        "2026-11-01,Coffee,42.50,,4829.50\n"
        "2026-11-02,Bad A,abc,,\n"
        "2026-11-03,Bad B,def,,\n"
        "2026-11-04,Bad C,ghi,,\n"
        "2026-11-05,Taxi,20.00,,4809.50\n"
    )
    _txns, audit, _errors = _audit(body)
    assert _codes(audit).get("rows_skipped") == "medium"


def test_duplicate_rows_are_flagged_not_deleted():
    _txns, audit, _errors = _audit(
        "Date,Description,Amount\n"
        "2026-11-01,Coffee,42.50\n"
        "2026-11-01,Coffee,42.50\n"
        "2026-11-03,Salary,5000.00\n"
    )
    assert _codes(audit).get("duplicate_rows_in_document") == "medium"


def test_future_dated_rows_are_reported_against_the_reference_date():
    _txns, audit, _errors = _audit("Date,Description,Amount\n2099-11-01,Coffee,42.50\n")
    assert _codes(audit).get("future_dated_rows") == "medium"


def test_chronological_drift_is_reported_once_it_is_a_pattern():
    body = (
        "Date,Description,Amount\n"
        "2026-11-05,Coffee,42.50\n2026-11-04,Tea,12.00\n2026-11-03,Bus,3.00\n"
        "2026-11-02,Book,15.00\n2026-11-01,Pen,2.00\n"
    )
    _txns, audit, _errors = _audit(body)
    assert _codes(audit).get("rows_out_of_order") == "low"


def test_a_document_with_no_rows_is_critical_not_merely_empty():
    _txns, audit, _errors = _audit("Account statement\nDate,Description\n2026-11-01,China Mobile\n")
    codes = _codes(audit)
    assert codes.get("no_transactions") == "critical"
    assert audit["integrity"]["verdict"] == "suspect"
    assert audit_is_trustworthy(audit) is False


def test_no_rows_does_not_also_report_an_assumed_date_order():
    _txns, audit, _errors = _audit("Account statement\nDate,Description\n2026-11-01,China Mobile\n")
    assert "date_order_assumed" not in _codes(audit)


def test_header_without_an_amount_column_is_reported():
    """Unit-level: the CSV reader needs an amount column, the PDF reader does not."""
    integrity = audit_integrity(
        transactions=[{"date": "2026-11-01", "description": "Coffee", "amount": -42.5}],
        headers=["Date", "Description"],
        extraction={"header_missing_amount": True, "rows_seen": 1, "rows_parsed": 1},
        today=TODAY,
    )
    assert {item["code"]: item["severity"] for item in integrity["findings"]}.get(
        "header_missing_amount"
    ) == "medium"


def test_text_recovered_rows_are_labelled_as_inferred_layout():
    integrity = audit_integrity(
        transactions=[{"date": "2026-11-01", "description": "Coffee", "amount": -42.5}],
        extraction={"strategy": "line_scan", "rows_seen": 1, "rows_parsed": 1},
        today=TODAY,
    )
    codes = {item["code"]: item["severity"] for item in integrity["findings"]}
    assert codes.get("layout_inferred") == "info"


def test_rows_missing_a_description_or_holding_an_amount_are_reported():
    integrity = audit_integrity(
        transactions=[
            {"date": "2026-11-01", "description": "", "amount": -42.5},
            {"date": "2026-11-02", "description": "128.00", "amount": -128.0},
            {"date": "2026-11-03", "description": "Coffee", "amount": 0},
        ],
        extraction={"rows_seen": 3, "rows_parsed": 3},
        today=TODAY,
    )
    codes = {item["code"]: item["severity"] for item in integrity["findings"]}
    assert codes.get("row_missing_description") == "low"
    # High, not low: a numeric description means the columns shifted, so the
    # amounts in that row are probably attached to the wrong fields.
    assert codes.get("description_is_amount") == "high"


# ----------------------------------------------------------------------
# Integrity: hidden content
# ----------------------------------------------------------------------


def test_a_zero_width_character_inside_a_value_is_medium():
    """One is enough here: it changes the stored value, not just the prose."""
    txns, audit, _errors = _audit(
        "Date,Description,Amount\n2026-11-01,Cof\u200bfee,42.50\n"
    )
    assert txns[0]["description"] == "Cof\u200bfee"
    assert _codes(audit).get("hidden_characters") == "medium"


def test_a_single_zero_width_character_in_prose_is_not_noise():
    _txns, audit, _errors = _audit(
        "Account\u200bstatement\nDate,Description,Amount\n2026-11-01,Coffee,42.50\n"
    )
    assert "hidden_characters" not in _codes(audit)


def test_a_run_of_zero_width_characters_in_prose_is_reported_softly():
    _txns, audit, _errors = _audit(
        "Account\u200b\u200b\u200bstatement\nDate,Description,Amount\n2026-11-01,Coffee,42.50\n"
    )
    assert _codes(audit).get("hidden_characters") == "low"


def test_bidirectional_override_is_high_severity():
    _txns, audit, _errors = _audit(
        "Date,Description,Amount\n2026-11-01,Salary\u202e50.00,42.50\n"
    )
    assert _codes(audit).get("bidi_override") == "high"
    assert audit["integrity"]["verdict"] == "suspect"


# ----------------------------------------------------------------------
# Integrity: the file itself
# ----------------------------------------------------------------------


def test_content_decides_the_reader_not_the_extension():
    assert sniff_type(b"%PDF-1.4\n") == "pdf"
    assert sniff_type(b"PK\x03\x04rest") == "zip"
    assert sniff_type(b"Date,Description\n2026-11-01,Coffee\n") == "text"
    assert reader_extension("statement.pdf", b"a,b,c\n1,2,3\n")[0] == ".txt"


def test_a_mislabelled_extension_is_reported_as_high():
    _txns, audit, _errors = _audit(CLEAN, filename="statement.pdf")
    assert _codes(audit).get("extension_mismatch") == "high"
    assert audit["integrity"]["verdict"] == "suspect"


def test_a_pdf_with_a_second_revision_is_flagged():
    """Incremental updates keep the previous bytes, so edits can be hidden."""
    content = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF\n2 0 obj\n<<>>\nendobj\n%%EOF\n"
    info = probe_file("statement.pdf", content)
    codes = {signal["code"] for signal in info["security_signals"]}
    assert "pdf_incremental_updates" in codes


def test_a_macro_bearing_workbook_is_flagged():
    handle, path = tempfile.mkstemp(suffix=".xlsm")
    os.close(handle)
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("xl/vbaProject.bin", b"\x00" * 32)
    try:
        with open(path, "rb") as stream:
            content = stream.read()
    finally:
        os.remove(path)
    codes = {signal["code"] for signal in probe_file("book.xlsm", content)["security_signals"]}
    assert codes & {"macro_enabled", "macro_capable_format"}


def test_csv_formula_injection_is_flagged():
    info = probe_file("statement.csv", b"Date,Description,Amount\n2026-11-01,=1+1,42.50\n")
    codes = {signal["code"] for signal in info["security_signals"]}
    assert "csv_formula_injection" in codes


def test_a_probe_never_raises_on_junk():
    assert probe_file("x.bin", b"")["sniffed_type"] == "unknown"
    assert probe_file("", b"\x00\x01\x02")["size_bytes"] == 3


# ----------------------------------------------------------------------
# Reproducibility
# ----------------------------------------------------------------------


def test_the_same_bytes_always_produce_the_same_audit():
    first = json.dumps(_audit(CLEAN)[1], sort_keys=True, ensure_ascii=False)
    for _ in range(4):
        assert json.dumps(_audit(CLEAN)[1], sort_keys=True, ensure_ascii=False) == first


def test_the_audit_is_json_serialisable():
    _txns, audit, _errors = _audit(CLEAN)
    json.dumps(audit)  # must not raise: it is persisted in import metadata


# ----------------------------------------------------------------------
# Engine and API integration
# ----------------------------------------------------------------------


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


def _user(db, email="audit@example.com"):
    user = models.User(email=email, password_hash="x", company_name="Audit Co")
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def test_an_import_carries_its_audit_before_and_after_storage(db):
    user = _user(db)
    engine = BillFlowEngine(db, user.user_id)
    result = engine.import_document(content=CLEAN.encode("utf-8"), filename="statement.csv")

    assert result["status"] == "imported"
    assert result["audit"]["integrity"]["verdict"] == "clean"
    assert result["verdict"] == "clean"
    assert result["issue_count"] == len(result["audit"]["integrity"]["findings"])

    stored = (
        db.query(models.BillFlowImport)
        .filter(models.BillFlowImport.bill_code == result["bill_code"])
        .one()
    )
    assert stored.import_metadata["audit"]["integrity"]["verdict"] == "clean"


def test_a_tampered_import_keeps_the_evidence_it_was_flagged_on(db):
    user = _user(db)
    engine = BillFlowEngine(db, user.user_id)
    result = engine.import_document(
        content=CLEAN.replace("9829.50", "9999.50").encode("utf-8"), filename="s.csv"
    )
    assert result["status"] == "imported"  # tampering is reported, not blocked
    stored = (
        db.query(models.BillFlowImport)
        .filter(models.BillFlowImport.bill_code == result["bill_code"])
        .one()
    )
    codes = {
        item["code"] for item in stored.import_metadata["audit"]["integrity"]["findings"]
    }
    assert "balance_chain_broken" in codes


def test_a_rejected_upload_still_explains_itself(db):
    user = _user(db)
    engine = BillFlowEngine(db, user.user_id)
    result = engine.import_document(
        content=b"Dish,Price\nBurger,9.50\nFries,4.00\n", filename="menu.csv"
    )
    assert result["status"] in {"rejected", "no_transactions"}
    assert result["audit"], "a rejection must still carry the audit"
    assert result["audit"]["document_type"] == "other"


def test_the_detail_endpoint_helper_rebuilds_an_audit_when_none_was_stored(db):
    """Bills imported before the audit existed still get an answer."""
    from app.routers.billflow import _audit_for_bill

    user = _user(db)
    bill = models.BillFlowImport(
        user_id=user.user_id,
        filename="legacy.csv",
        file_hash="legacy-hash",
        bank="generic",
        transaction_count=2,
        bill_code="BILL-LEGACY",
        import_metadata={},
    )
    db.add(bill)
    db.commit()
    db.refresh(bill)

    db.add_all(
        [
            models.BillFlowTransaction(
                user_id=user.user_id,
                import_id=bill.import_id,
                date="2026-11-01",
                description="Coffee",
                amount=-42.50,
            ),
            models.BillFlowTransaction(
                user_id=user.user_id,
                import_id=bill.import_id,
                date="2026-11-02",
                description="Tea",
                amount=-12.00,
            ),
        ]
    )
    db.commit()

    audit, recomputed = _audit_for_bill(db, user.user_id, bill)
    assert recomputed is True
    assert audit["integrity"]["checks"]
    assert audit["document_type"]
