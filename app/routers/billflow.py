"""BillFlow local ledger & billing API — privacy-first bank CSV analysis."""

from __future__ import annotations

import logging
from typing import List, Optional

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile, status
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.database import get_db
from app.dependencies import get_current_user
from app import models
from app.services import bill_analysis
from app.services.business_metrics import build_business_dashboard, dominant_currency
from app.services.billflow import BillFlowEngine
from app.services.billflow.audit import audit_document
from app.services.billflow.categories import BILLFLOW_CATEGORIES, CATEGORY_DESCRIPTIONS
from app.services.cfo_conversation import detect_language

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/billflow", tags=["billflow"])

ALLOWED_EXT = {".csv", ".txt", ".xlsx", ".xls", ".pdf", ".docx", ".png", ".jpg", ".jpeg"}


class TransactionUpdate(BaseModel):
    category: Optional[str] = None
    user_verified: Optional[bool] = None
    is_recurring: Optional[bool] = None


class AnomalyRequest(BaseModel):
    types: Optional[List[str]] = Field(
        default=None,
        description="duplicates | spikes | forgotten_subscriptions | all",
    )


class MoneyGoneRequest(BaseModel):
    start_date: Optional[str] = None
    end_date: Optional[str] = None


def _engine(db: Session, user: models.User) -> BillFlowEngine:
    return BillFlowEngine(db, user.user_id)


def _bill_currency(bill: models.BillFlowImport) -> str:
    """Currency detected at import time, falling back to CNY."""
    meta = bill.import_metadata or {}
    code = ((meta.get("audit") or {}).get("currency") or {}).get("code")
    return str(code or "CNY").upper()


def _audit_for_bill(
    db: Session, user_id: str, bill: models.BillFlowImport
) -> tuple[dict | None, bool]:
    """Return the audit stored with the import, or rebuild what can be rebuilt.

    Bills imported before the audit existed still deserve an answer, so the
    checks that only need the persisted rows (fields, balance chain, duplicates,
    dates) are recomputed. ``recomputed`` tells the caller that the document
    text and container checks were not available for this bill.
    """
    stored = (bill.import_metadata or {}).get("audit")
    if isinstance(stored, dict) and stored.get("integrity"):
        return stored, False
    transactions = bill_analysis.bill_transactions(db, user_id, bill)
    if not transactions:
        return None, True
    audit = audit_document(
        filename=bill.filename or "",
        transactions=transactions,
        headers=(bill.import_metadata or {}).get("headers") or [],
        bank=bill.bank,
    )
    return audit, True


@router.get("/categories")
async def list_categories(current_user: models.User = Depends(get_current_user)):
    return {
        "categories": BILLFLOW_CATEGORIES,
        "descriptions": CATEGORY_DESCRIPTIONS,
    }


@router.get("/overview")
async def billflow_overview(
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    return _engine(db, current_user).overview()


@router.post("/import")
async def import_document(
    file: UploadFile = File(...),
    auto_categorize: bool = Query(True),
    dry_run: bool = Query(False),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    filename = file.filename or "statement.csv"
    ext = "." + filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    if ext not in ALLOWED_EXT:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unsupported file type {ext}. Allowed: {', '.join(sorted(ALLOWED_EXT))}",
        )

    content = await file.read()
    if not content:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Empty file")

    import os
    import tempfile

    fd, tmp_path = tempfile.mkstemp(suffix=ext or ".bin")
    os.close(fd)
    with open(tmp_path, "wb") as f:
        f.write(content)

    try:
        result = _engine(db, current_user).import_document(
            content=content,
            filename=filename,
            file_path=tmp_path,
            auto_categorize=auto_categorize,
            dry_run=dry_run,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("BillFlow import failed")
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Could not parse document: {exc}",
        ) from exc
    finally:
        try:
            os.remove(tmp_path)
        except OSError:
            pass

    return result


@router.get("/transactions")
async def list_transactions(
    category: Optional[str] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    search: Optional[str] = None,
    uncategorized_only: bool = False,
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    return _engine(db, current_user).list_transactions(
        category=category,
        start_date=start_date,
        end_date=end_date,
        search=search,
        uncategorized_only=uncategorized_only,
        limit=limit,
        offset=offset,
    )


@router.patch("/transactions/{transaction_id}")
async def update_transaction(
    transaction_id: int,
    body: TransactionUpdate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    try:
        updated = _engine(db, current_user).update_transaction(
            transaction_id,
            category=body.category,
            user_verified=body.user_verified,
            is_recurring=body.is_recurring,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    if not updated:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Transaction not found")
    return updated


@router.post("/categorize")
async def categorize_ledger(
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    return _engine(db, current_user).categorize_uncategorized()


@router.post("/anomalies")
async def run_anomalies(
    body: AnomalyRequest = AnomalyRequest(),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    return _engine(db, current_user).anomalies(types=body.types)


@router.get("/summary")
async def spending_summary(
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    group_by: str = Query("category", pattern="^(category|merchant)$"),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    return _engine(db, current_user).summary(
        start_date=start_date, end_date=end_date, group_by=group_by
    )


@router.post("/ask")
async def where_did_my_money_go(
    body: MoneyGoneRequest = MoneyGoneRequest(),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Structured answer for billing / 'where did my money go?' demos."""
    return _engine(db, current_user).where_did_my_money_go(
        start_date=body.start_date, end_date=body.end_date
    )


# ----------------------------------------------------------------------
# Business operating dashboard (monthly revenue / margin / collection)
# ----------------------------------------------------------------------
#
# The dashboard answers management questions from whatever the user has
# uploaded.  Scoping to one bill keeps the numbers tied to a single document;
# with no scope the whole ledger is aggregated.  Every metric that the rows
# cannot support is returned with ``basis="sample"`` and the fields that
# would make it real — never a fabricated "actual".


def _dashboard_rows(
    db: Session, user_id: str, bill: Optional[models.BillFlowImport]
) -> list[dict]:
    if bill is not None:
        return bill_analysis.bill_transactions(db, user_id, bill)
    rows = (
        db.query(models.BillFlowTransaction)
        .filter(models.BillFlowTransaction.user_id == str(user_id))
        .order_by(
            models.BillFlowTransaction.date.asc(), models.BillFlowTransaction.id.asc()
        )
        .all()
    )
    return [
        {
            "id": row.id,
            "date": (row.date or "")[:10],
            "description": bill_analysis.sanitize_label(row.description, 120),
            "amount": float(row.amount or 0),
            "category": bill_analysis.safe_category(row.category),
            "bank": row.bank,
        }
        for row in rows
    ]


@router.get("/business-dashboard")
async def business_dashboard(
    bill_code: Optional[str] = Query(None, description="Scope to one bill; omit for the whole ledger"),
    as_of: Optional[str] = Query(None, pattern=r"^\d{4}-\d{2}-\d{2}$"),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Monthly operating dashboard: KPIs, trends, mix, customers, aging."""
    bill: Optional[models.BillFlowImport] = None
    if bill_code:
        bill = bill_analysis.get_bill(db, current_user.user_id, bill_code)
        if bill is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Bill not found. Only bills uploaded in this app can be analysed.",
            )
        scope = {
            "type": "bill",
            "bill_code": bill.bill_code,
            "filename": bill.filename,
            "document_type": (bill.import_metadata or {}).get("document_type"),
        }
    else:
        scope = {"type": "ledger"}

    rows = _dashboard_rows(db, current_user.user_id, bill)

    # Currency comes from the document audit when scoped to a bill; over the
    # whole ledger the dominant detected currency wins and mixed ledgers are
    # flagged so the UI can say so instead of silently adding ¥ to $.
    if bill is not None:
        currency = _bill_currency(bill)
        mixed = False
    else:
        codes = [
            ((row.import_metadata or {}).get("audit") or {}).get("currency", {}).get("code")
            for row in db.query(models.BillFlowImport)
            .filter(models.BillFlowImport.user_id == str(current_user.user_id))
            .all()
        ]
        currency, mixed = dominant_currency([code for code in codes if code])

    payload = build_business_dashboard(
        rows, currency=currency, scope=scope, as_of=as_of
    )
    payload["scope"]["mixed_currency"] = mixed
    payload["privacy"] = "local_only"
    return payload


# ----------------------------------------------------------------------
# Bills: unique IDs + analysis + downloadable reports
# ----------------------------------------------------------------------
#
# Only bills uploaded through POST /api/billflow/import exist here.  Every
# lookup below is scoped by the authenticated user, so an ID pasted from
# outside the app (or belonging to someone else) simply does not resolve.


@router.get("/bills")
async def list_bills(
    limit: int = Query(50, ge=1, le=200),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """List the signed-in user's uploaded bills with their chat-ready IDs."""
    items = bill_analysis.list_bills(db, current_user.user_id, limit=limit)
    return {"items": items, "total": len(items), "privacy": "local_only"}


@router.get("/bills/{bill_code}")
async def bill_detail(
    bill_code: str,
    language: Optional[str] = Query(None, pattern="^(en|zh)$"),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Analysis of one bill: totals, categories, weekly/monthly/annual trends."""
    bill = bill_analysis.get_bill(db, current_user.user_id, bill_code)
    if bill is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Bill not found. Only bills uploaded in this app can be analysed.",
        )
    txns = bill_analysis.bill_transactions(db, current_user.user_id, bill)
    lang = language or "en"
    audit, recomputed = _audit_for_bill(db, current_user.user_id, bill)
    # Prefer the currency the audit actually detected over any default.
    currency = _bill_currency(bill)
    if audit and (audit.get("currency") or {}).get("code"):
        currency = str(audit["currency"]["code"]).upper()
    analysis = bill_analysis.analyse_transactions(txns, language=lang, currency=currency)
    return {
        "bill": {
            "bill_code": bill.bill_code,
            "filename": bill.filename,
            "bank": bill.bank,
            "imported_at": bill.imported_at.isoformat() if bill.imported_at else None,
            "transaction_count": len(txns),
            "document_type": (bill.import_metadata or {}).get("document_type"),
            "confidence": (bill.import_metadata or {}).get("confidence"),
            "currency": currency,
        },
        "analysis": analysis,
        "audit": audit,
        "audit_recomputed": recomputed,
        "privacy": "local_only",
    }


@router.get("/bills/{bill_code}/audit")
async def bill_audit(
    bill_code: str,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Zero-trust report for one bill: language, currency, layout and findings.

    The report is the same structure returned by the import, so a client can
    render an upload result and a re-opened bill with one component.
    """
    bill = bill_analysis.get_bill(db, current_user.user_id, bill_code)
    if bill is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Bill not found. Only bills uploaded in this app can be analysed.",
        )
    audit, recomputed = _audit_for_bill(db, current_user.user_id, bill)
    if audit is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This bill has no stored audit and no transactions to rebuild one from.",
        )
    return {
        "bill_code": bill.bill_code,
        "filename": bill.filename,
        "audit": audit,
        "recomputed": recomputed,
        "privacy": "local_only",
    }


@router.get("/bills/{bill_code}/report")
async def bill_report(
    bill_code: str,
    period: str = Query("monthly", pattern="^(weekly|monthly|annual)$"),
    fmt: str = Query("json", alias="format", pattern="^(json|csv|pdf)$"),
    language: Optional[str] = Query(None, pattern="^(en|zh)$"),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Weekly / monthly / annual report as JSON, CSV or PDF."""
    bill = bill_analysis.get_bill(db, current_user.user_id, bill_code)
    if bill is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Bill not found. Only bills uploaded in this app can be analysed.",
        )
    txns = bill_analysis.bill_transactions(db, current_user.user_id, bill)
    lang = language or detect_language(bill.filename)
    analysis = bill_analysis.analyse_transactions(
        txns, language=lang, currency=_bill_currency(bill)
    )
    payload = bill_analysis.build_report_payload(bill, analysis, txns, period=period)

    if fmt == "json":
        return payload

    filename_base = f"{bill.bill_code or 'bill'}-{period}-report"
    if fmt == "csv":
        content = bill_analysis.report_csv(payload)
        return Response(
            content=content,
            media_type="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="{filename_base}.csv"',
                "Content-Length": str(len(content)),
            },
        )

    try:
        content = bill_analysis.report_pdf(payload, language=lang)
    except ImportError as exc:  # reportlab missing
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="PDF export is unavailable on this server (reportlab not installed).",
        ) from exc
    return Response(
        content=content,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="{filename_base}.pdf"',
            "Content-Length": str(len(content)),
        },
    )
