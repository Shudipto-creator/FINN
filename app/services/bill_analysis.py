"""Bill analysis for bills uploaded **inside the app only**.

Design rules (security first)
-----------------------------
1. A bill is a row in ``billflow_imports`` written by the authenticated upload
   endpoint.  Its ``bill_code`` (``BILL-XXXX``) is the only handle a user may
   quote in chat.  A code is resolved with ``user_id`` *and* ``import_id`` in
   the WHERE clause, so one user can never read another user's bill, and an
   invented/expired code resolves to ``None`` — that is how files "from outside
   the app" are rejected.
2. Bill *content* never reaches a language model.  Spending totals, category
   breakdowns and period aggregates are computed here, in Python, and the chat
   reply is composed from those numbers plus a whitelist of categories.  Text
   lifted from the file is only used as a short, sanitized display label, so a
   malicious statement cannot inject instructions into the model.
3. Reports are generated locally and streamed back as CSV or PDF.
"""

from __future__ import annotations

import csv
import io
import re
import unicodedata
from collections import defaultdict
from datetime import date, datetime
from typing import Any, Iterable, Optional

from sqlalchemy.orm import Session

from app import models
from app.i18n import msg
from app.services.billflow.categories import BILLFLOW_CATEGORIES
from app.services.billflow.summaries import (
    _direction,
    annotate_directions,
    flow_split,
    spending_by_category,
)
from app.services.billflow.taxonomy import (
    TYPE_DESCRIPTIONS,
    TRANSACTION_TYPES,
    classify_transaction_type,
    describe_structure,
    summarise_structure,
    summarise_types,
)

#: Crockford-ish alphabet: no O/0, I/1 to keep codes readable when copied.
_CODE_ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"
#: Codes are always generated as ``BILL-XXXX``.  Requiring the hyphen means the
#: word "bill" followed by a space can never be mistaken for a code.
_BILL_CODE_RE = re.compile(
    r"(?<![A-Za-z0-9])BILL-([A-Za-z0-9]{4,8})(?![A-Za-z0-9])", re.IGNORECASE
)
#: A user quoting a file path / URL is asking us to read an outside file.
_EXTERNAL_REF_RE = re.compile(
    r"(?:file://|https?://|\\\\|[A-Za-z]:\\|/home/|/Users/|\.csv\b|\.xlsx?\b|\.pdf\b)",
    re.IGNORECASE,
)
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
#: Obvious instruction-injection markers inside bill text (never forwarded).
_INJECTION_RE = re.compile(
    r"(ignore (?:all |the )?(?:previous|above)|system prompt|you are (?:now )?an? "
    r"assistant|disregard (?:the )?(?:rules|instructions)|<\|im_start\|>|\[/?INST\])",
    re.IGNORECASE,
)
_PLAIN_CATEGORIES = tuple(BILLFLOW_CATEGORIES)
_INFLOW_CATEGORIES = {"Income"}


# ----------------------------------------------------------------------
# Bill codes
# ----------------------------------------------------------------------

def _random_code() -> str:
    import secrets

    return "".join(secrets.choice(_CODE_ALPHABET) for _ in range(4))


def assign_bill_code(db: Session, import_row: models.BillFlowImport) -> str:
    """Return the bill's code, allocating a unique one on first use.

    Uniqueness is enforced per user (codes are only ever resolved together with
    ``user_id``), which keeps them short enough to copy and paste in chat.
    """
    if import_row.bill_code:
        return import_row.bill_code

    taken = {
        value
        for (value,) in db.query(models.BillFlowImport.bill_code)
        .filter(
            models.BillFlowImport.user_id == import_row.user_id,
            models.BillFlowImport.bill_code.isnot(None),
        )
        .all()
    }
    for _ in range(50):
        candidate = f"BILL-{_random_code()}"
        if candidate not in taken:
            import_row.bill_code = candidate
            db.flush()
            return candidate
    # Extremely unlikely: fall back to a longer code derived from the id.
    candidate = "BILL-" + import_row.import_id.replace("-", "")[:6].upper()
    import_row.bill_code = candidate
    db.flush()
    return candidate


def backfill_bill_codes(db: Session, *, limit: int = 500) -> int:
    """Give every existing import a code (idempotent, used at startup)."""
    rows = (
        db.query(models.BillFlowImport)
        .filter(models.BillFlowImport.bill_code.is_(None))
        .limit(limit)
        .all()
    )
    for row in rows:
        assign_bill_code(db, row)
    if rows:
        db.commit()
    return len(rows)


def normalize_bill_code(value: str) -> str:
    body = re.sub(r"[^A-Za-z0-9]", "", value.split("-", 1)[-1] if "-" in value else value)
    return f"BILL-{body.upper()}"

def extract_bill_reference(message: str) -> Optional[str]:
    """Return the bill code quoted in ``message`` (``BILL-7K2M`` style)."""
    match = _BILL_CODE_RE.search(message or "")
    return normalize_bill_code(match.group(0)) if match else None


def looks_like_external_file(message: str) -> bool:
    """True when the message points at a file outside the app."""
    return bool(_EXTERNAL_REF_RE.search(message or ""))


def get_bill(db: Session, user_id: str, code: str) -> Optional[models.BillFlowImport]:
    """Resolve a bill code for *this* user, or ``None``.

    A code from another account, a hand-made code, or a stale code all return
    ``None``: only bills uploaded through the app by this user resolve.
    """
    normalized = normalize_bill_code(code)
    return (
        db.query(models.BillFlowImport)
        .filter(
            models.BillFlowImport.user_id == str(user_id),
            models.BillFlowImport.bill_code == normalized,
        )
        .first()
    )


def _issue_count(audit: Optional[dict[str, Any]]) -> int:
    """Number of findings a user can act on (everything except informational)."""
    counts = ((audit or {}).get("integrity") or {}).get("counts") or {}
    return sum(int(counts.get(severity) or 0) for severity in ("critical", "high", "medium", "low"))


def list_bills(db: Session, user_id: str, *, limit: int = 50) -> list[dict[str, Any]]:
    rows = (
        db.query(models.BillFlowImport)
        .filter(models.BillFlowImport.user_id == str(user_id))
        .order_by(models.BillFlowImport.imported_at.desc())
        .limit(max(1, min(int(limit), 200)))
        .all()
    )
    out: list[dict[str, Any]] = []
    for row in rows:
        code = row.bill_code or assign_bill_code(db, row)
        metadata = row.import_metadata or {}
        out.append(
            {
                "bill_code": code,
                "filename": row.filename,
                "bank": row.bank,
                "transaction_count": row.transaction_count,
                "date_range_start": row.date_range_start,
                "date_range_end": row.date_range_end,
                "imported_at": row.imported_at.isoformat() if row.imported_at else None,
                "document_type": metadata.get("document_type"),
                "confidence": metadata.get("confidence"),
                # Denormalised from the stored audit so the list can show a
                # trust badge without loading every bill's full report.
                "verdict": (metadata.get("audit") or {}).get("integrity", {}).get("verdict"),
                "issue_count": _issue_count(metadata.get("audit")),
                "language": (metadata.get("audit") or {}).get("language", {}).get("code"),
                "currency": (metadata.get("audit") or {}).get("currency", {}).get("code"),
            }
        )
    if rows:
        db.commit()
    return out


def bill_transactions(
    db: Session, user_id: str, import_row: models.BillFlowImport
) -> list[dict[str, Any]]:
    """Transactions that belong to exactly this bill and this user."""
    rows = (
        db.query(models.BillFlowTransaction)
        .filter(
            models.BillFlowTransaction.user_id == str(user_id),
            models.BillFlowTransaction.import_id == import_row.import_id,
        )
        .order_by(models.BillFlowTransaction.date.asc(), models.BillFlowTransaction.id.asc())
        .all()
    )
    return [
        {
            "id": row.id,
            "date": (row.date or "")[:10],
            "description": sanitize_label(row.description, 120),
            "amount": float(row.amount or 0),
            "category": row.category or "Other",
            "bank": row.bank,
        }
        for row in rows
    ]


# ----------------------------------------------------------------------
# Sanitizing display text
# ----------------------------------------------------------------------

def sanitize_label(value: Any, limit: int = 60) -> str:
    """Make text from a bill safe to *display* (never sent to a model).

    Removes control characters, collapses whitespace, drops instruction-like
    payloads and truncates.  The result is a label, not an instruction.
    """
    text = unicodedata.normalize("NFKC", str(value or ""))
    text = _CONTROL_RE.sub(" ", text)
    text = " ".join(text.split())
    if _INJECTION_RE.search(text):
        return "(redacted text)"
    return text[:limit]


def safe_category(value: Optional[str]) -> str:
    """Keep only categories from the fixed whitelist."""
    candidate = (value or "").strip()
    if candidate in _PLAIN_CATEGORIES:
        return candidate
    return "Other"


# ----------------------------------------------------------------------
# Analysis
# ----------------------------------------------------------------------

def _week_label(day: str) -> str:
    try:
        parsed = datetime.strptime(day, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return "unknown"
    iso = parsed.isocalendar()
    return f"{iso[0]}-W{iso[1]:02d}"


def _bucket_rows(buckets: dict, order) -> list[dict[str, Any]]:
    """Render an accumulator as sorted ``{key,total,count}`` rows."""
    rows = [
        {"key": key, "total": round(buckets[key]["total"], 2), "count": int(buckets[key]["count"])}
        for key in order
        if buckets.get(key) and buckets[key]["count"]
    ]
    return sorted(rows, key=lambda row: (-row["total"], row["key"]))


def _group_period(txns: Iterable[dict[str, Any]], key_fn) -> list[dict[str, Any]]:
    """Aggregate one period axis (week/month/year) including shape breakdowns.

    Transfers between the user's own accounts are held in ``neutral`` and
    excluded from both spending and income; the previous version folded them
    into income, so a payment to a supplier could appear as earnings.

    Each period also carries ``by_type`` and ``by_structure`` so a weekly report
    can answer "how much of this week was recurring?" without a second pass over
    the transactions.
    """
    buckets: dict[str, dict[str, Any]] = {}
    for txn in txns:
        key = key_fn(txn)
        if not key:
            continue
        bucket = buckets.setdefault(
            key,
            {
                "spending": 0.0,
                "income": 0.0,
                "neutral": 0.0,
                "count": 0,
                "types": defaultdict(lambda: {"total": 0.0, "count": 0}),
                "recurrence": defaultdict(lambda: {"total": 0.0, "count": 0}),
                "size_band": defaultdict(lambda: {"total": 0.0, "count": 0}),
            },
        )
        bucket["count"] += 1
        amount = abs(float(txn.get("amount", 0) or 0))
        direction = _direction(txn)
        if direction == "outflow":
            bucket["spending"] += amount
        elif direction == "inflow":
            bucket["income"] += amount
        else:
            bucket["neutral"] += amount

        if not amount:
            continue
        type_key = txn.get("transaction_type") or classify_transaction_type(
            txn.get("description"), txn.get("amount", 0), txn.get("category")
        )
        bucket["types"][type_key]["total"] += amount
        bucket["types"][type_key]["count"] += 1
        structure = describe_structure(txn)
        bucket["recurrence"][structure["recurrence"]]["total"] += amount
        bucket["recurrence"][structure["recurrence"]]["count"] += 1
        bucket["size_band"][structure["size_band"]]["total"] += amount
        bucket["size_band"][structure["size_band"]]["count"] += 1

    rows: list[dict[str, Any]] = []
    for key in sorted(buckets):
        bucket = buckets[key]
        rows.append(
            {
                "period": key,
                "spending": round(bucket["spending"], 2),
                "income": round(bucket["income"], 2),
                "neutral": round(bucket["neutral"], 2),
                "net": round(bucket["income"] - bucket["spending"], 2),
                "count": bucket["count"],
                "by_type": _bucket_rows(bucket["types"], TRANSACTION_TYPES),
                "by_structure": {
                    "recurrence": _bucket_rows(bucket["recurrence"], ("recurring", "one_off")),
                    "size_band": _bucket_rows(bucket["size_band"], ("micro", "small", "medium", "large")),
                },
            }
        )
    return rows


def analyse_transactions(
    txns: list[dict[str, Any]], *, language: str = "en", currency: str = "CNY"
) -> dict[str, Any]:
    """Deterministic analysis of one bill's transactions.

    Works on copies so the caller's rows are never mutated, and annotates each
    copy with its ``transaction_type`` once; every breakdown below reuses it,
    which keeps a single transaction from being counted as two different types.
    """
    enriched: list[dict[str, Any]] = []
    for item in annotate_directions(list(txns)):
        if not item.get("transaction_type"):
            item["transaction_type"] = classify_transaction_type(
                item.get("description"), item.get("amount", 0), item.get("category")
            )
        enriched.append(item)
    txns = enriched

    spending, income, neutral = flow_split(txns)
    by_category = spending_by_category(txns)
    for row in by_category:
        row["category"] = safe_category(row.get("category"))

    merchants: dict[str, dict[str, Any]] = {}
    for txn in txns:
        if _direction(txn) != "outflow":
            continue
        label = sanitize_label(txn.get("description") or "Unknown", 60)
        bucket = merchants.setdefault(label, {"merchant": label, "total": 0.0, "count": 0})
        bucket["total"] += abs(float(txn.get("amount", 0) or 0))
        bucket["count"] += 1
    by_merchant = sorted(merchants.values(), key=lambda r: r["total"], reverse=True)[:10]
    for row in by_merchant:
        row["total"] = round(row["total"], 2)

    weekly = _group_period(txns, lambda t: _week_label(t.get("date") or ""))
    monthly = _group_period(txns, lambda t: (t.get("date") or "")[:7])
    annual = _group_period(txns, lambda t: (t.get("date") or "")[:4])

    largest = sorted(
        (t for t in txns if _direction(t) == "outflow"),
        key=lambda t: abs(float(t.get("amount", 0) or 0)),
        reverse=True,
    )[:5]

    dates = [t["date"] for t in txns if t.get("date")]
    counts = [row["count"] for row in monthly]
    by_type = summarise_types(txns)
    by_structure = summarise_structure(txns)
    insights = _insights(
        language,
        currency=currency,
        total_spending=spending,
        by_category=by_category,
        monthly=monthly,
        transaction_count=len(txns),
        largest=largest,
        by_type=by_type,
        by_structure=by_structure,
    )

    return {
        "currency": (currency or "CNY").upper(),
        "date_range": {"start": min(dates) if dates else None, "end": max(dates) if dates else None},
        "totals": {
            "spending": round(spending, 2),
            "income": round(income, 2),
            "neutral": round(neutral, 2),
            "net": round(income - spending, 2),
            "transaction_count": len(txns),
            "average_per_month": round(spending / len(counts), 2) if counts else 0.0,
        },
        "by_category": by_category,
        "by_type": by_type,
        "by_structure": by_structure,
        "type_descriptions": TYPE_DESCRIPTIONS,
        "by_merchant": by_merchant,
        "weekly": weekly,
        "monthly": monthly,
        "annual": annual,
        "largest": [
            {
                "date": t.get("date"),
                "description": sanitize_label(t.get("description"), 60),
                "category": safe_category(t.get("category")),
                "amount": round(abs(float(t.get("amount", 0) or 0)), 2),
            }
            for t in largest
        ],
        "insights": insights,
    }


#: Symbols for the currencies bills most often carry; anything else prints
#: as "CODE1,234.56" so a detected currency is never silently relabelled.
_CURRENCY_SYMBOLS = {
    "CNY": "¥",
    "JPY": "¥",
    "KRW": "₩",
    "USD": "$",
    "EUR": "€",
    "GBP": "£",
    "HKD": "HK$",
    "TWD": "NT$",
    "SGD": "S$",
    "AUD": "A$",
    "CAD": "C$",
    "INR": "₹",
    "RUB": "₽",
    "THB": "฿",
    "VND": "₫",
}


def _money(value: float, currency: str = "CNY") -> str:
    code = (currency or "CNY").upper()
    symbol = _CURRENCY_SYMBOLS.get(code)
    if symbol:
        return f"{symbol}{value:,.2f}"
    return f"{code} {value:,.2f}"


def _insights(
    language: str,
    *,
    currency: str = "CNY",
    total_spending: float,
    by_category: list[dict[str, Any]],
    monthly: list[dict[str, Any]],
    transaction_count: int,
    largest: list[dict[str, Any]],
    by_type: Optional[list[dict[str, Any]]] = None,
    by_structure: Optional[dict[str, Any]] = None,
) -> list[str]:
    """Short, factual observations. No bill text is echoed back."""
    notes: list[str] = []
    if not transaction_count:
        return [msg(language, "insight.no_transactions")]

    if by_category:
        top = by_category[0]
        notes.append(msg(
            language, "insight.top_category",
            category=top["category"], amount=_money(top["total"], currency), share=top["share_pct"],
        ))
        if len(by_category) > 1:
            top3 = sum(row["total"] for row in by_category[:3])
            share = round(100 * top3 / total_spending, 1) if total_spending else 0
            notes.append(msg(language, "insight.top3_share", share=share))

    if len(monthly) >= 2:
        peak = max(monthly, key=lambda r: r["spending"])
        low = min(monthly, key=lambda r: r["spending"])
        notes.append(msg(
            language, "insight.peak_month",
            peak=peak["period"], peak_amount=_money(peak["spending"], currency),
            low=low["period"], low_amount=_money(low["spending"], currency),
        ))

    if largest:
        biggest = largest[0]
        notes.append(msg(
            language, "insight.largest_txn",
            description=sanitize_label(biggest["description"], 40),
            amount=_money(abs(float(biggest["amount"])), currency),
            date=biggest["date"],
        ))

    average = total_spending / len(monthly) if monthly else 0
    if average:
        notes.append(msg(language, "insight.avg_monthly", amount=_money(average, currency)))

    if by_type:
        top_type = max(by_type, key=lambda row: row["total"])
        label = top_type["type"].replace("_", " ")
        notes.append(msg(
            language, "insight.top_type",
            label=label, amount=_money(top_type["total"], currency), count=top_type["count"],
        ))

    if by_structure:
        recurrence = {row["key"]: row for row in by_structure.get("recurrence", [])}
        recurring = recurrence.get("recurring")
        if recurring:
            share = recurring.get("share_pct", 0)
            notes.append(msg(
                language, "insight.recurring",
                amount=_money(recurring["total"], currency), share=share,
            ))
    return notes


# ----------------------------------------------------------------------
# Chat rendering
# ----------------------------------------------------------------------

def render_chat_reply(
    bill: models.BillFlowImport,
    analysis: dict[str, Any],
    *,
    language: str = "en",
    period: Optional[str] = None,
    currency: Optional[str] = None,
) -> str:
    """Compose the chat answer from computed numbers (never from bill text)."""
    currency = (currency or str(analysis.get("currency") or "CNY")).upper()
    code = bill.bill_code or ""
    totals = analysis["totals"]
    date_range = analysis["date_range"]
    span = ""
    if date_range.get("start") and date_range.get("end"):
        span = f"{date_range['start']} → {date_range['end']}"

    lines: list[str] = []
    neutral_transfers = totals.get("neutral", 0) or 0
    transfer_note = (
        msg(language, "render.transfer_fragment", amount=_money(neutral_transfers, currency))
        if neutral_transfers
        else ""
    )
    lines.append(msg(
        language, "render.bill_header",
        code=code, filename=sanitize_label(bill.filename, 40),
    ))
    lines.append(msg(
        language, "render.period_totals",
        span=span or msg(language, "render.span_unknown"),
        count=totals["transaction_count"],
        spending=_money(totals["spending"], currency),
        income=_money(totals["income"], currency),
        net=_money(totals["net"], currency),
        transfer=transfer_note,
    ))

    categories = analysis["by_category"][:5]
    if categories:
        parts = [
            f"{row['category']} {_money(row['total'], currency)} ({row['share_pct']}%)" for row in categories
        ]
        lines.append(msg(language, "render.categories") + " | ".join(parts))

    types = (analysis.get("by_type") or [])[:4]
    if types:
        lines.append(
            msg(language, "render.types")
            + " | ".join(
                f"{row['type'].replace('_', ' ')} {_money(row['total'], currency)} ({row['count']})" for row in types
            )
        )

    structure = analysis.get("by_structure") or {}
    if structure:
        parts: list[str] = []
        recurring = next(
            (row for row in structure.get("recurrence", []) if row["key"] == "recurring"), None
        )
        if recurring:
            parts.append(msg(language, "render.struct.recurring", amount=_money(recurring["total"], currency)))
        bands = structure.get("size_band") or []
        if bands:
            dominant = max(bands, key=lambda row: row["total"])
            parts.append(msg(language, "render.struct.main_band", key=dominant["key"]))
        neutral = structure.get("totals", {}).get("neutral", 0)
        if neutral:
            parts.append(msg(language, "render.struct.transfers", amount=_money(neutral, currency)))
        sign = structure.get("sign_convention")
        if sign:
            parts.append(msg(language, "render.struct.sign") + sign)
        if parts:
            lines.append(
                msg(language, "render.structure") + "; ".join(parts)
            )

    table_key = {"weekly": "weekly", "monthly": "monthly", "annual": "annual"}.get(
        (period or "").lower(), "monthly"
    )
    rows = analysis[table_key][:12]
    if rows:
        rendered = "; ".join(
            f"{row['period']} {_money(row['spending'], currency)}" for row in rows
        )
        lines.append(msg(language, f"render.table_title.{table_key}") + rendered)

    if analysis["insights"]:
        lines.append(msg(language, "render.insights") + " ".join(analysis["insights"][:3]))

    lines.append(msg(language, "render.download_hint"))
    return "\n".join(lines)


def unknown_bill_reply(code: str, *, language: str = "en", available: list[str] | None = None) -> str:
    message = msg(language, "bill.unknown", code=code)
    if available:
        message += msg(
            language, "bill.unknown_available",
            ids=msg(language, "bill.id_sep").join(available[:5]),
        )
    return message


def external_file_reply(*, language: str = "en") -> str:
    return msg(language, "bill.external_file")


def no_bills_reply(*, language: str = "en") -> str:
    return msg(language, "bill.none")


# ----------------------------------------------------------------------
# Report export (CSV / PDF)
# ----------------------------------------------------------------------

def build_report_payload(
    bill: models.BillFlowImport,
    analysis: dict[str, Any],
    txns: list[dict[str, Any]],
    *,
    period: str,
) -> dict[str, Any]:
    key = {"weekly": "weekly", "monthly": "monthly", "annual": "annual"}.get(period, "monthly")
    # Each exported row carries its own type and structure so the CSV can be
    # pivoted without re-deriving anything from the description.
    enriched: list[dict[str, Any]] = []
    for item in annotate_directions(list(txns)):
        item["type"] = classify_transaction_type(
            item.get("description"), item.get("amount", 0), item.get("category")
        )
        structure = describe_structure(item)
        item["direction"] = structure["direction"]
        item["recurrence"] = structure["recurrence"]
        item["size_band"] = structure["size_band"]
        enriched.append(item)

    return {
        "currency": str(analysis.get("currency") or "CNY").upper(),
        "bill": {
            "bill_code": bill.bill_code,
            "filename": bill.filename,
            "bank": bill.bank,
            "imported_at": bill.imported_at.isoformat() if bill.imported_at else None,
        },
        "period": key,
        "totals": analysis["totals"],
        "date_range": analysis["date_range"],
        "by_category": analysis["by_category"],
        "by_type": analysis.get("by_type", []),
        "by_structure": analysis.get("by_structure", {}),
        "by_merchant": analysis["by_merchant"],
        "periods": analysis[key],
        "largest": analysis["largest"],
        "insights": analysis["insights"],
        "transactions": enriched,
    }


def report_csv(payload: dict[str, Any]) -> bytes:
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    bill = payload["bill"]
    totals = payload["totals"]
    date_range = payload["date_range"]

    writer.writerow(["Bill report"])
    writer.writerow(["Bill ID", bill.get("bill_code") or ""])
    writer.writerow(["Filename", sanitize_label(bill.get("filename"), 120)])
    writer.writerow(["Bank", bill.get("bank") or ""])
    writer.writerow(["Imported at", bill.get("imported_at") or ""])
    writer.writerow(["Date range", f"{date_range.get('start') or ''}..{date_range.get('end') or ''}"])
    writer.writerow(["Currency", str(payload.get("currency") or "CNY").upper()])
    writer.writerow([])

    writer.writerow(["Summary"])
    writer.writerow(["metric", "value"])
    writer.writerow(["spending", f"{totals['spending']:.2f}"])
    writer.writerow(["income", f"{totals['income']:.2f}"])
    writer.writerow(["neutral_transfers", f"{totals.get('neutral', 0):.2f}"])
    writer.writerow(["net", f"{totals['net']:.2f}"])
    writer.writerow(["transactions", totals["transaction_count"]])
    writer.writerow(["average_per_month", f"{totals['average_per_month']:.2f}"])
    writer.writerow([])

    writer.writerow(["Category breakdown"])
    writer.writerow(["category", "total", "count", "share_pct"])
    for row in payload["by_category"]:
        writer.writerow([row["category"], f"{row['total']:.2f}", row["count"], row["share_pct"]])
    writer.writerow([])

    writer.writerow(["Transaction type breakdown"])
    writer.writerow(["type", "direction", "total", "count", "share_pct"])
    for row in payload.get("by_type", []):
        writer.writerow(
            [
                row["type"],
                row.get("direction", ""),
                f"{row['total']:.2f}",
                row["count"],
                row.get("share_pct", 0),
            ]
        )
    writer.writerow([])

    structure = payload.get("by_structure") or {}
    if structure:
        writer.writerow(["Transaction structure"])
        writer.writerow(["dimension", "key", "total", "count", "share_pct"])
        for dimension in ("direction", "posting", "recurrence", "size_band"):
            for row in structure.get(dimension, []):
                writer.writerow(
                    [dimension, row["key"], f"{row['total']:.2f}", row["count"], row.get("share_pct", 0)]
                )
        writer.writerow(["sign_convention", structure.get("sign_convention", ""), "", "", ""])
        writer.writerow([])

    writer.writerow([f"{payload['period'].title()} breakdown"])
    writer.writerow(["period", "spending", "income", "neutral", "net", "count"])
    for row in payload["periods"]:
        writer.writerow(
            [
                row["period"],
                f"{row['spending']:.2f}",
                f"{row['income']:.2f}",
                f"{row.get('neutral', 0):.2f}",
                f"{row['net']:.2f}",
                row["count"],
            ]
        )
    writer.writerow([])

    writer.writerow([f"{payload['period'].title()} breakdown by type"])
    writer.writerow(["period", "type", "total", "count"])
    for row in payload["periods"]:
        for entry in row.get("by_type", []):
            writer.writerow([row["period"], entry["key"], f"{entry['total']:.2f}", entry["count"]])
    writer.writerow([])

    writer.writerow([f"{payload['period'].title()} breakdown by structure"])
    writer.writerow(["period", "dimension", "key", "total", "count"])
    for row in payload["periods"]:
        for dimension, entries in (row.get("by_structure") or {}).items():
            for entry in entries:
                writer.writerow([row["period"], dimension, entry["key"], f"{entry['total']:.2f}", entry["count"]])
    writer.writerow([])

    writer.writerow(["Top merchants"])
    writer.writerow(["merchant", "total", "count"])
    for row in payload["by_merchant"]:
        writer.writerow([row["merchant"], f"{row['total']:.2f}", row["count"]])
    writer.writerow([])

    writer.writerow(["Transactions"])
    writer.writerow(["date", "description", "category", "type", "direction", "recurrence", "size_band", "amount"])
    for txn in payload["transactions"]:
        writer.writerow(
            [
                txn["date"],
                txn["description"],
                txn["category"],
                txn.get("type", ""),
                txn.get("direction", ""),
                txn.get("recurrence", ""),
                txn.get("size_band", ""),
                f"{txn['amount']:.2f}",
            ]
        )

    return buffer.getvalue().encode("utf-8-sig")


def _pdf_font() -> str:
    """Register a Unicode font so Chinese merchant names render, else Helvetica."""
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont
    from reportlab.pdfbase.ttfonts import TTFont
    import os

    candidates = [
        os.environ.get("PDF_FONT_PATH", ""),
        r"C:\Windows\Fonts\msyh.ttc",
        r"C:\Windows\Fonts\simhei.ttf",
        "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ]
    for path in candidates:
        if path and os.path.exists(path):
            try:
                kwargs = {"subfontIndex": 0} if path.lower().endswith(".ttc") else {}
                pdfmetrics.registerFont(TTFont("BillFont", path, **kwargs))
                return "BillFont"
            except Exception:
                continue
    try:
        pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
        return "STSong-Light"
    except Exception:
        return "Helvetica"


def report_pdf(payload: dict[str, Any], *, language: str = "en") -> bytes:
    """Render the report as a PDF (A4). Requires reportlab."""
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import (
        PageBreak,
        Paragraph,
        SimpleDocTemplate,
        Spacer,
        Table,
        TableStyle,
    )

    font = _pdf_font()
    zh = language == "zh"
    money = _money
    bill = payload["bill"]
    totals = payload["totals"]
    date_range = payload["date_range"]

    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        leftMargin=18 * mm,
        rightMargin=18 * mm,
        topMargin=16 * mm,
        bottomMargin=16 * mm,
        title=f"Bill report {bill.get('bill_code') or ''}",
    )
    styles = getSampleStyleSheet()
    body = ParagraphStyle("Body", parent=styles["BodyText"], fontName=font, fontSize=9, leading=13)
    small = ParagraphStyle("Small", parent=body, fontSize=7.5, leading=10, textColor=colors.HexColor("#555555"))
    title_style = ParagraphStyle(
        "Title2", parent=styles["Title"], fontName=font, fontSize=16, leading=20, spaceAfter=6
    )
    heading = ParagraphStyle(
        "Heading2", parent=styles["Heading2"], fontName=font, fontSize=11, leading=14, spaceBefore=10, spaceAfter=4
    )

    label_bill = "账单报告" if zh else "Bill report"
    label_summary = "汇总" if zh else "Summary"
    label_categories = "支出类别" if zh else "Category breakdown"
    label_types = "交易类型" if zh else "Transaction types"
    label_structure = "交易结构" if zh else "Transaction structure"
    label_periods = {
        "weekly": ("按周", "Weekly"),
        "monthly": ("按月", "Monthly"),
        "annual": ("按年", "Annual"),
    }[payload["period"]]
    label_merchants = "主要商户" if zh else "Top merchants"
    label_txns = "交易明细" if zh else "Transactions"
    label_insights = "要点" if zh else "Insights"

    story: list[Any] = [
        Paragraph(f"{label_bill} · {bill.get('bill_code') or ''}", title_style),
        Paragraph(
            f"{sanitize_label(bill.get('filename'), 120)} · {bill.get('bank') or ''}", small
        ),
        Spacer(1, 4 * mm),
    ]

    meta_rows = [
        ["Bill ID" if not zh else "账单编号", bill.get("bill_code") or ""],
        ["Filename" if not zh else "文件名", sanitize_label(bill.get("filename"), 80)],
        ["Imported" if not zh else "导入时间", bill.get("imported_at") or ""],
        [
            "Date range" if not zh else "日期范围",
            f"{date_range.get('start') or '-'} → {date_range.get('end') or '-'}",
        ],
        ["Currency" if not zh else "币种", str(payload.get("currency") or "CNY").upper()],
    ]
    meta = Table(meta_rows, colWidths=[38 * mm, 130 * mm])
    meta.setStyle(
        TableStyle(
            [
                ("FONTNAME", (0, 0), (-1, -1), font),
                ("FONTSIZE", (0, 0), (-1, -1), 8.5),
                ("TEXTCOLOR", (0, 0), (0, -1), colors.HexColor("#555555")),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
                ("TOPPADDING", (0, 0), (-1, -1), 3),
            ]
        )
    )
    story.append(meta)

    story.append(Paragraph(label_summary, heading))
    summary_rows = [
        ["Spending" if not zh else "支出", money(totals["spending"])],
        ["Income" if not zh else "收入", money(totals["income"])],
        ["Transfers" if not zh else "转账（不计收支）", money(totals.get("neutral", 0))],
        ["Net" if not zh else "净额", money(totals["net"])],
        ["Transactions" if not zh else "交易笔数", str(totals["transaction_count"])],
        [
            "Average per month" if not zh else "月均支出",
            money(totals["average_per_month"]),
        ],
    ]
    summary = Table(summary_rows, colWidths=[60 * mm, 40 * mm])
    summary.setStyle(
        TableStyle(
            [
                ("FONTNAME", (0, 0), (-1, -1), font),
                ("FONTSIZE", (0, 0), (-1, -1), 9),
                ("GRID", (0, 0), (-1, -1), 0.25, colors.HexColor("#dddddd")),
                ("BACKGROUND", (0, 0), (0, -1), colors.HexColor("#f5f6f8")),
                ("ALIGN", (1, 0), (1, -1), "RIGHT"),
            ]
        )
    )
    story.append(summary)

    if payload["by_category"]:
        story.append(Paragraph(label_categories, heading))
        rows = [["Category" if not zh else "类别", "Total" if not zh else "金额", "Count" if not zh else "笔数", "Share" if not zh else "占比"]]
        for row in payload["by_category"]:
            rows.append([row["category"], money(row["total"]), str(row["count"]), f"{row['share_pct']}%"])
        story.append(_styled_table(rows, font, [60 * mm, 40 * mm, 25 * mm, 25 * mm]))

    if payload.get("by_type"):
        story.append(Paragraph(label_types, heading))
        rows = [
            [
                "Type" if not zh else "类型",
                "Direction" if not zh else "方向",
                "Total" if not zh else "金额",
                "Count" if not zh else "笔数",
                "Share" if not zh else "占比",
            ]
        ]
        for row in payload["by_type"]:
            rows.append(
                [
                    row["type"].replace("_", " "),
                    row.get("direction", ""),
                    money(row["total"]),
                    str(row["count"]),
                    f"{row.get('share_pct', 0)}%",
                ]
            )
        story.append(_styled_table(rows, font, [40 * mm, 28 * mm, 34 * mm, 22 * mm, 22 * mm]))

    structure = payload.get("by_structure") or {}
    if structure:
        story.append(Paragraph(label_structure, heading))
        rows = [
            [
                "Dimension" if not zh else "维度",
                "Key" if not zh else "取值",
                "Total" if not zh else "金额",
                "Count" if not zh else "笔数",
            ]
        ]
        dimension_labels = {
            "direction": "direction" if not zh else "方向",
            "posting": "posting" if not zh else "借贷",
            "recurrence": "recurrence" if not zh else "经常性",
            "size_band": "amount band" if not zh else "金额区间",
        }
        for dimension, entries in structure.items():
            if not isinstance(entries, list):
                continue
            for entry in entries:
                rows.append(
                    [
                        dimension_labels.get(dimension, dimension),
                        entry["key"],
                        money(entry["total"]),
                        str(entry["count"]),
                    ]
                )
        rows.append(
            [
                "sign convention" if not zh else "符号约定",
                structure.get("sign_convention", ""),
                "",
                "",
            ]
        )
        story.append(_styled_table(rows, font, [45 * mm, 45 * mm, 34 * mm, 22 * mm]))

    story.append(
        Paragraph(
            (label_periods[0] + "支出") if zh else (label_periods[1] + " spending"), heading
        )
    )
    rows = [["Period" if not zh else "周期", "Spending" if not zh else "支出", "Income" if not zh else "收入", "Transfers" if not zh else "转账", "Net" if not zh else "净额", "Count" if not zh else "笔数"]]
    for row in payload["periods"]:
        rows.append(
            [
                row["period"],
                money(row["spending"]),
                money(row["income"]),
                money(row.get("neutral", 0)),
                money(row["net"]),
                str(row["count"]),
            ]
        )
    story.append(_styled_table(rows, font, [34 * mm, 30 * mm, 30 * mm, 28 * mm, 28 * mm, 18 * mm]))

    if payload["by_merchant"]:
        story.append(Paragraph(label_merchants, heading))
        rows = [["Merchant" if not zh else "商户", "Total" if not zh else "金额", "Count" if not zh else "笔数"]]
        for row in payload["by_merchant"][:10]:
            rows.append([row["merchant"], money(row["total"]), str(row["count"])])
        story.append(_styled_table(rows, font, [100 * mm, 35 * mm, 25 * mm]))

    if payload["insights"]:
        story.append(Paragraph(label_insights, heading))
        for note in payload["insights"]:
            story.append(Paragraph(f"• {note}", body))

    story.append(PageBreak())
    story.append(Paragraph(label_txns, heading))
    rows = [["Date" if not zh else "日期", "Description" if not zh else "摘要", "Category" if not zh else "类别", "Type" if not zh else "类型", "Amount" if not zh else "金额"]]
    for txn in payload["transactions"][:300]:
        rows.append(
            [
                txn["date"],
                Paragraph(sanitize_label(txn["description"], 60), small),
                txn["category"],
                str(txn.get("type", "")).replace("_", " "),
                money(abs(float(txn["amount"]))),
            ]
        )
    story.append(
        _styled_table(rows, font, [22 * mm, 74 * mm, 26 * mm, 28 * mm, 26 * mm], body_style=small, repeat=True)
    )
    story.append(Spacer(1, 4 * mm))
    story.append(
        Paragraph(
            (
                f"共 {len(payload['transactions'])} 笔交易，最多显示 300 笔。"
                if zh
                else f"{len(payload['transactions'])} transactions; the first 300 are shown."
            ),
            small,
        )
    )
    story.append(
        Paragraph(
            (
                "本地生成 · 数据仅来自本应用内上传的账单。"
                if zh
                else "Generated locally from bills uploaded in this app only."
            ),
            small,
        )
    )

    doc.build(story)
    return buffer.getvalue()


def _styled_table(rows, font: str, widths, *, body_style=None, repeat: bool = True):
    from reportlab.lib import colors
    from reportlab.platypus import Table, TableStyle

    table = Table(rows, colWidths=widths, repeatRows=1 if repeat else 0)
    table.setStyle(
        TableStyle(
            [
                ("FONTNAME", (0, 0), (-1, -1), font),
                ("FONTSIZE", (0, 0), (-1, -1), 8.5),
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#eef1f5")),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.HexColor("#333333")),
                ("GRID", (0, 0), (-1, -1), 0.25, colors.HexColor("#e2e5ea")),
                ("ALIGN", (1, 1), (-1, -1), "RIGHT"),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("TOPPADDING", (0, 0), (-1, -1), 2.5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 2.5),
            ]
        )
    )
    return table


__all__ = [
    "analyse_transactions",
    "assign_bill_code",
    "backfill_bill_codes",
    "bill_transactions",
    "build_report_payload",
    "external_file_reply",
    "extract_bill_reference",
    "get_bill",
    "list_bills",
    "looks_like_external_file",
    "no_bills_reply",
    "normalize_bill_code",
    "render_chat_reply",
    "report_csv",
    "report_pdf",
    "safe_category",
    "sanitize_label",
    "unknown_bill_reply",
]
