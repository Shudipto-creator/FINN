"""Bank CSV import with layout detection (Chase / Amex / BoA / Chinese banks / generic).

Parsing is delegated to :mod:`app.services.billflow.parsing` and
:mod:`app.services.billflow.extractors.common`, which are shared with the
Excel, PDF, DOCX and OCR paths. That removes a class of bug where the same
statement imported from CSV and from PDF produced different values.
"""

from __future__ import annotations

import csv
import hashlib
import io
from typing import Any, Dict, List, Optional, Tuple

from .extractors.common import detect_header_row, rows_to_transactions, transactions_from_text_lines
from .parsing import decode_bytes, normalize_header

__all__ = [
    "deduplicate_transactions",
    "detect_bank",
    "file_hash",
    "parse_bank_csv",
]


def detect_bank(headers: List[str]) -> str:
    """Identify the statement layout from its header cells."""
    normalized = [normalize_header(h) for h in headers]
    joined = "|".join(normalized)

    if "transactiondate" in normalized and "postdate" in normalized and "description" in normalized:
        return "chase"
    if "cardmember" in normalized or ("reference" in normalized and "date" in normalized and "amount" in normalized):
        return "amex"
    if "runningbal" in joined or "runningbalance" in joined:
        return "bank_of_america"
    if any(key in joined for key in ("交易日期", "借方", "贷方", "余额")):
        return "cn_bank"
    return "generic"


def file_hash(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _decode(content: bytes) -> str:
    """Decode CSV bytes using the shared, BOM-aware decoder."""
    return decode_bytes(content)


def _candidate_row_sets(text: str) -> List[List[List[str]]]:
    """Parse the text under every plausible delimiter, best guess first.

    ``csv.Sniffer`` is a heuristic and it fails on short or mixed files: a
    Korean export with three semicolon-separated rows was read as a single
    column, so the header looked missing and the whole statement was rejected.
    Trying the sniffed dialect first and then the common delimiters costs a few
    milliseconds and removes that failure mode.
    """
    candidates: List[List[List[str]]] = []
    order: List[str] = []
    try:
        dialect = csv.Sniffer().sniff(text[:8192], delimiters=",;\t|")
        order.append(str(dialect.delimiter))
    except csv.Error:
        pass
    for delimiter in (",", ";", "\t", "|"):
        if delimiter not in order:
            order.append(delimiter)

    for delimiter in order:
        try:
            rows = [row for row in csv.reader(io.StringIO(text), delimiter=delimiter)]
        except csv.Error:
            continue
        if rows:
            candidates.append(rows)
    return candidates


def parse_bank_csv(content: bytes, filename: str = "") -> Dict[str, Any]:
    """Parse a bank CSV into normalised transaction dicts.

    Returns ``bank``, ``headers``, ``transactions``, ``preview``, ``errors`` and
    the detected date range. ``headers`` is returned so the caller can feed the
    structural classifier without re-parsing the file.
    """
    text = _decode(content)
    base = {
        "bank": "unknown",
        "filename": filename,
        "file_hash": file_hash(content),
        "headers": [],
        "transactions": [],
        "preview": [],
        "errors": [],
        "date_range_start": None,
        "date_range_end": None,
    }
    if not text.strip():
        base["errors"] = ["The file is empty."]
        return base

    stats: Dict[str, Any] = {}
    candidates = _candidate_row_sets(text)
    # Prefer the parse that actually exposes a header; otherwise keep the one
    # with the most columns, which is the least likely to have merged cells.
    rows = candidates[0] if candidates else []
    found = detect_header_row(rows)
    if found is None:
        for candidate in candidates[1:]:
            candidate_found = detect_header_row(candidate)
            if candidate_found is not None:
                rows, found = candidate, candidate_found
                break
        else:
            if candidates:
                rows = max(candidates, key=lambda item: max((len(row) for row in item), default=0))

    if found is None:
        # No recognisable header: fall back to line scanning, which still
        # recovers rows from pipe-delimited and space-aligned exports.
        transactions, errors = transactions_from_text_lines(
            text, filename, "generic", stats=stats
        )
        base.update(
            stats=stats,
            transactions=transactions,
            preview=transactions[:5],
            errors=errors or ["No header row with a date and an amount column was found."],
            date_range_start=min((t["date"] for t in transactions), default=None),
            date_range_end=max((t["date"] for t in transactions), default=None),
        )
        return base

    header_index, colmap = found
    headers = [str(cell).strip() if cell is not None else "" for cell in rows[header_index]]
    bank = detect_bank(headers)
    transactions, errors = rows_to_transactions(
        rows[header_index + 1:], colmap, filename, bank, stats=stats
    )
    stats["columns"] = {role: index for role, index in colmap.items() if index is not None}
    stats["has_amount_column"] = any(
        colmap.get(role) is not None for role in ("amount", "debit", "credit")
    )

    base.update(
        stats=stats,
        bank=bank,
        headers=headers,
        transactions=transactions,
        preview=transactions[:5],
        errors=errors,
        date_range_start=min((t["date"] for t in transactions), default=None),
        date_range_end=max((t["date"] for t in transactions), default=None),
    )
    return base


def deduplicate_transactions(
    candidates: List[Dict[str, Any]],
    existing_keys: set,
) -> Tuple[List[Dict[str, Any]], int]:
    """Drop transactions already present (date + amount + description)."""
    fresh = []
    duplicates = 0
    seen = set(existing_keys)
    for txn in candidates:
        key = txn.get("external_key") or f"{txn['date']}|{txn['amount']}|{txn['description'].lower()}"
        if key in seen:
            duplicates += 1
            continue
        seen.add(key)
        fresh.append(txn)
    return fresh, duplicates
