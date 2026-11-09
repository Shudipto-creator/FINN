"""Format-specific extractors returning normalised transactions *plus* evidence.

Every extractor returns ``(transactions, errors, bank, meta)``. ``meta`` carries
the header cells, the mapped column roles, the extraction strategy, how many
candidate rows were seen versus parsed, and the container facts collected by
:mod:`app.services.billflow.fileprobe`. That is what lets classification run on
what the document *contains*, and what lets the audit explain how it was read.

PDF and DOCX are read twice on purpose: first as tables, then as plain text.
Statements are frequently laid out without table borders, and a table-only
reader returned zero rows for them - which previously looked like an
unsupported document instead of a missed layout.

The reader is chosen from the file's magic bytes, not from its name. A
``statement.pdf`` that is really a CSV is read as a CSV, and the mismatch is
reported by the audit instead of failing as an unreadable PDF.
"""

from __future__ import annotations

from typing import Any, Dict, List, Tuple

from .common import (
    detect_header_row,
    rows_to_transactions,
    text_to_rows,
    transactions_from_text_lines,
)
from ..fileprobe import reader_extension
from ..parsing import decode_bytes

#: Cap on text handed to the classifier; enough for headers and a few rows.
_MAX_META_TEXT = 20_000
#: Hard cap on the text we will scan for a statement body.
_MAX_BODY_TEXT = 400_000

ExtractionResult = Tuple[List[Dict[str, Any]], List[str], str, Dict[str, Any]]


def _meta(headers: List[str], text: str, **extra: Any) -> Dict[str, Any]:
    meta: Dict[str, Any] = {
        "headers": [h for h in headers if h],
        "text": (text or "")[:_MAX_BODY_TEXT],
    }
    meta.update(extra)
    return meta


#: Reader diagnostics the audit consumes but the UI never renders. Kept in one
#: place so adding a check does not mean editing every extractor.
_DIAGNOSTIC_KEYS = ("wide_rows", "wide_row_numbers", "date_order_analysis")


def _diagnostics(stats: Dict[str, Any]) -> Dict[str, Any]:
    """Reader diagnostics, forwarded verbatim when the reader produced them."""
    return {key: stats[key] for key in _DIAGNOSTIC_KEYS if key in stats}


def _column_roles(headers: List[str]) -> Dict[str, int]:
    """Map role -> column index for the layout summary."""
    found = detect_header_row([headers])
    if found is None:
        return {}
    _index, colmap = found
    return {role: index for role, index in colmap.items() if index is not None}


def extract_from_csv(file_path: str, filename: str, content: bytes) -> ExtractionResult:
    from app.services.billflow.csv_importer import parse_bank_csv

    parsed = parse_bank_csv(content, filename)
    transactions = parsed.get("transactions", [])
    bank = parsed.get("bank", "generic")
    for txn in transactions:
        txn.setdefault("bank", bank)
    headers = parsed.get("headers", [])
    stats = parsed.get("stats", {})
    text = decode_bytes(content)
    return (
        transactions,
        parsed.get("errors", []),
        bank,
        _meta(
            headers,
            text,
            strategy=stats.get("strategy") or "table",
            rows_seen=stats.get("rows_seen", len(transactions)),
            rows_parsed=len(transactions),
            **_diagnostics(stats),
            columns=stats.get("columns") or _column_roles(headers),
            date_order=stats.get("date_order"),
            has_balance_column=stats.get("has_balance_column"),
            header_missing_amount=bool(headers) and not stats.get("has_amount_column", True),
        ),
    )


def _rows_from_excel(file_path: str) -> Tuple[List[List[Any]], List[str]]:
    """Return rows and the first header candidate found in the workbook."""
    from app.utils.excel_parser import extract_data_from_excel

    data = extract_data_from_excel(file_path)
    if "error" in data:
        raise ValueError(data["error"])
    rows: List[List[Any]] = []
    headers: List[str] = []
    for sheet in data.get("sheets", []):
        sheet_headers = sheet.get("headers", [])
        if sheet_headers and not headers:
            headers = [str(h) for h in sheet_headers]
        rows.append(sheet_headers)
        for record in sheet.get("data", []):
            rows.append([record.get(h) for h in sheet_headers])
    return rows, headers


def extract_from_excel(file_path: str, filename: str, content: bytes = b"") -> ExtractionResult:
    rows, headers = _rows_from_excel(file_path)
    found = detect_header_row(rows)
    if found is None:
        return (
            [],
            ["No header row with a date and an amount column was found in the workbook."],
            "generic",
            _meta(headers, "", strategy="none", rows_seen=len(rows), rows_parsed=0),
        )
    index, colmap = found
    header_row = [str(c).strip() for c in rows[index] if c is not None]
    stats: Dict[str, Any] = {}
    transactions, errors = rows_to_transactions(
        rows[index + 1:], colmap, filename, "generic", stats=stats
    )
    text = "\n".join(" | ".join(map(str, row)) for row in rows[:200])
    return (
        transactions,
        errors,
        "generic",
        _meta(
            header_row,
            text,
            strategy="table",
            rows_seen=stats.get("rows_seen", len(transactions)),
            rows_parsed=len(transactions),
            **_diagnostics(stats),
            columns={role: i for role, i in colmap.items() if i is not None},
            date_order=stats.get("date_order"),
            has_balance_column=stats.get("has_balance_column"),
            header_missing_amount=colmap.get("amount") is None
            and colmap.get("debit") is None
            and colmap.get("credit") is None,
        ),
    )


def extract_from_pdf(file_path: str, filename: str, content: bytes = b"") -> ExtractionResult:
    from app.utils.pdf_parser import extract_text_from_pdf

    data = extract_text_from_pdf(file_path)
    if "error" in data:
        raise ValueError(data["error"])
    text = data.get("text", "") or ""

    # Pass 1: real tables, which preserve column boundaries best.
    rows: List[List[str]] = []
    for table in data.get("tables", []):
        for line in str(table.get("data", "")).splitlines():
            rows.append([cell.strip() for cell in line.split("|")])

    found = detect_header_row(rows) if rows else None
    if found is not None:
        index, colmap = found
        header_row = [str(c).strip() for c in rows[index] if c]
        stats: Dict[str, Any] = {}
        transactions, errors = rows_to_transactions(
            rows[index + 1:], colmap, filename, "generic", stats=stats
        )
        if transactions:
            return (
                transactions,
                errors,
                "generic",
                _meta(
                    header_row,
                    text,
                    strategy="table",
                    rows_seen=stats.get("rows_seen", len(transactions)),
                    rows_parsed=len(transactions),
                    **_diagnostics(stats),
                    columns={role: i for role, i in colmap.items() if i is not None},
                    date_order=stats.get("date_order"),
                    has_balance_column=stats.get("has_balance_column"),
                ),
            )

    # Pass 2: plain text. Covers borderless tables and scanned text layers.
    stats = {}
    transactions, errors = transactions_from_text_lines(text, filename, "generic", stats=stats)
    if transactions:
        return (
            transactions,
            errors,
            "generic",
            _meta(
                [],
                text,
                strategy="line_scan",
                rows_seen=stats.get("rows_seen", len(transactions)),
                rows_parsed=len(transactions),
                **_diagnostics(stats),
                columns={},
                has_balance_column=stats.get("has_balance_column"),
            ),
        )

    header_hint = text_to_rows(text)[:1]
    headers = header_hint[0] if header_hint else []
    return (
        [],
        ["No transaction rows with a date and an amount were found in this PDF."],
        "generic",
        _meta(headers, text, strategy="none", rows_seen=0, rows_parsed=0),
    )


def extract_from_docx(file_path: str, filename: str, content: bytes = b"") -> ExtractionResult:
    try:
        import docx
    except ImportError as exc:  # pragma: no cover - depends on optional dep
        raise ValueError("python-docx is not installed, so .docx statements cannot be read.") from exc

    document = docx.Document(file_path)
    rows: List[List[str]] = []
    for table in document.tables:
        for row in table.rows:
            rows.append([cell.text.strip() for cell in row.cells])

    found = detect_header_row(rows) if rows else None
    if found is not None:
        index, colmap = found
        header_row = [str(c).strip() for c in rows[index] if c]
        stats: Dict[str, Any] = {}
        transactions, errors = rows_to_transactions(
            rows[index + 1:], colmap, filename, "generic", stats=stats
        )
        if transactions:
            # The table cells are the document body: currency markers and
            # place names live in them. Passing "" starved the language and
            # currency detectors of every piece of evidence they need.
            body_text = "\n".join(" | ".join(str(cell) for cell in row) for row in rows[:200])
            return (
                transactions,
                errors,
                "generic",
                _meta(
                    header_row,
                    body_text,
                    strategy="table",
                    rows_seen=stats.get("rows_seen", len(transactions)),
                    rows_parsed=len(transactions),
                    **_diagnostics(stats),
                    columns={role: i for role, i in colmap.items() if i is not None},
                    has_balance_column=stats.get("has_balance_column"),
                ),
            )

    text = "\n".join(paragraph.text for paragraph in document.paragraphs)
    stats = {}
    transactions, errors = transactions_from_text_lines(text, filename, "generic", stats=stats)
    return (
        transactions,
        errors,
        "generic",
        _meta(
            [],
            text,
            strategy="line_scan" if transactions else "none",
            rows_seen=stats.get("rows_seen", 0),
            rows_parsed=len(transactions),
            **_diagnostics(stats),
            has_balance_column=stats.get("has_balance_column"),
        ),
    )


def extract_from_image(file_path: str, filename: str, content: bytes = b"") -> ExtractionResult:
    try:
        import pytesseract
        from PIL import Image
    except ImportError as exc:
        raise ValueError(
            "OCR support is not installed on this server, so image statements cannot be read. "
            "Upload the CSV or PDF export instead."
        ) from exc
    try:
        text = pytesseract.image_to_string(Image.open(file_path))
    except Exception as exc:  # noqa: BLE001 - OCR backends raise many types
        raise ValueError(f"OCR failed on this image: {exc}") from exc

    stats = {}
    transactions, errors = transactions_from_text_lines(text, filename, "generic", stats=stats)
    return (
        transactions,
        errors,
        "generic",
        _meta(
            [],
            text,
            strategy="ocr",
            rows_seen=stats.get("rows_seen", 0),
            rows_parsed=len(transactions),
            **_diagnostics(stats),
            has_balance_column=stats.get("has_balance_column"),
        ),
    )


_DISPATCH = {
    ".csv": extract_from_csv,
    ".txt": extract_from_csv,
    ".xlsx": extract_from_excel,
    ".xls": extract_from_excel,
    ".pdf": extract_from_pdf,
    ".docx": extract_from_docx,
    ".png": extract_from_image,
    ".jpg": extract_from_image,
    ".jpeg": extract_from_image,
}


def supported_extensions() -> List[str]:
    return sorted(_DISPATCH)


def extract_transactions(ext: str, file_path: str, filename: str, content: bytes) -> ExtractionResult:
    """Extract transactions from the uploaded file.

    The reader is selected from the content type when the file's real format
    contradicts its name, so a mislabelled upload still gets parsed and the
    mismatch is reported rather than silently ignored.

    Raises:
        ValueError: the extension is unsupported, or the reader for it failed.
    """
    extension = (ext or "").lower()
    reader_ext, file_info = reader_extension(filename, content)
    reader = _DISPATCH.get(reader_ext) or _DISPATCH.get(extension)
    if reader is None:
        raise ValueError(
            f"Unsupported file type '{extension or 'unknown'}'. "
            f"Supported types: {', '.join(supported_extensions())}."
        )
    transactions, errors, bank, meta = reader(file_path, filename, content)
    meta = dict(meta)
    meta["file_info"] = file_info
    meta["declared_extension"] = extension
    meta["reader_extension"] = reader_ext
    return transactions, errors, bank, meta


__all__ = ["extract_transactions", "supported_extensions"]
