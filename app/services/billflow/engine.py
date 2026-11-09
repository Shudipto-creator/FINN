"""BillFlowEngine — local ledger facade (import, categorize, anomalies, summaries)."""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional, Sequence

from sqlalchemy.orm import Session

from app import models
from app.services.billflow.anomalies import detect_anomalies, mark_recurring
from app.services.billflow.categorizer import categorize_description, categorize_transactions
from app.services.billflow.audit import audit_document
from app.services.billflow.parsing import extract_currency_token
from app.services.billflow.categories import BILLFLOW_CATEGORIES
from app.services.billflow.csv_importer import (
    deduplicate_transactions,
    parse_bank_csv,
)
from app.services.billflow.summaries import annotate_directions, build_summary, money_gone_answer

logger = logging.getLogger(__name__)


class BillFlowEngine:
    """
    Privacy-first local bookkeeper inspired by openaccountant/billflow.

    All bank CSV processing, categorization, and anomaly math stay on-device
    in the application's SQLite database.
    """

    def __init__(self, db: Session, user_id: str):
        self.db = db
        self.user_id = user_id

    # ------------------------------------------------------------------
    # Import
    # ------------------------------------------------------------------

    def import_csv(
        self,
        content: bytes,
        filename: str = "",
        auto_categorize: bool = True,
    ) -> Dict[str, Any]:
        return self.import_document(content=content, filename=filename, auto_categorize=auto_categorize, dry_run=False)

    def import_document(
        self,
        content,
        filename="",
        file_path=None,
        auto_categorize=True,
        dry_run=False,
    ):
        """Import a document and attach the zero-trust audit to the result.

        The audit is computed once per upload inside the import and reused for
        every outcome (imported, duplicate, rejected), so a caller never has to
        choose between "the import result" and "the document report".
        """
        context: Dict[str, Any] = {}
        result = self._import_document(
            content,
            filename=filename,
            file_path=file_path,
            auto_categorize=auto_categorize,
            dry_run=dry_run,
            context=context,
        )
        audit = context.get("audit")
        if audit:
            result["audit"] = audit
            result.setdefault("document_type", audit.get("document_type"))
            result.setdefault("confidence", audit.get("confidence"))
            result.setdefault("evidence", audit.get("classification_evidence"))
            result["verdict"] = (audit.get("integrity") or {}).get("verdict")
            result["issue_count"] = sum(
                (audit.get("integrity") or {}).get("counts", {}).get(severity, 0)
                for severity in ("critical", "high", "medium", "low")
            )
        return result

    def _import_document(
        self,
        content,
        filename="",
        file_path=None,
        auto_categorize=True,
        dry_run=False,
        context=None,
    ):
        import hashlib, os, tempfile
        from app.services.billflow.extractors import extract_transactions, supported_extensions
        from app.services.billflow.document_classifier import classify_document
        from app.services.bill_analysis import assign_bill_code

        ext = "." + filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
        tmp = False
        if not file_path:
            fd, file_path = tempfile.mkstemp(suffix=ext or ".bin")
            os.close(fd)
            with open(file_path, "wb") as f:
                f.write(content)
            tmp = True
        try:
            txns, errors, bank, meta = extract_transactions(ext, file_path, filename, content)
        except ValueError as exc:
            if tmp:
                try: os.remove(file_path)
                except OSError: pass
            raise
        # The audit answers classification, language, currency, layout and
        # integrity in one pass: it reads the rows we parsed, the header
        # columns, the extracted text and the container facts. Feeding a
        # classifier only the file name and a bag of descriptions is what made
        # a valid statement score 0.36 on "other" and get rejected.
        audit = None
        try:
            # A currency named in a header cell ("Amount (USD)", "金额(RMB)")
            # is structured evidence: hand it to the audit as declared so
            # detection does not have to infer from prose alone.
            declared_currency = None
            for header in meta.get("headers") or []:
                code, _symbol = extract_currency_token(header)
                if code:
                    declared_currency = code
                    break
            audit = audit_document(
                filename=filename,
                text=meta.get("text", ""),
                transactions=txns,
                headers=meta.get("headers") or [],
                bank=bank,
                meta=meta,
                file_info=meta.get("file_info"),
                declared_currency=declared_currency,
            )
        except Exception as exc:  # noqa: BLE001 - an audit must never block an import
            logger.warning("Document audit failed for %s: %s", filename, exc)
        if context is not None:
            context["audit"] = audit
        if audit:
            doc_type = str(audit.get("document_type") or "financial_document")
            confidence = float(audit.get("confidence") or 0.0)
            evidence = list(audit.get("classification_evidence") or [])
            transaction_bearing = bool(audit.get("transaction_bearing"))
        else:
            doc_type = "bank_statement" if txns else "financial_document"
            confidence = 0.5 if txns else 0.0
            evidence = ["audit unavailable; inferred from parsed rows"]
            transaction_bearing = bool(txns)
        file_hash = hashlib.sha256(content).hexdigest()
        existing_import = self.db.query(models.BillFlowImport).filter(models.BillFlowImport.user_id == self.user_id, models.BillFlowImport.file_hash == file_hash).first()
        if existing_import:
            if tmp:
                try: os.remove(file_path)
                except OSError: pass
            code = assign_bill_code(self.db, existing_import)
            self.db.commit()
            return {"status":"duplicate_file","message":"This file was already imported (SHA-256 match).","import_id":existing_import.import_id,"bill_code":code,"document_type":doc_type,"confidence":confidence,"evidence":evidence,"bank":existing_import.bank,"filename":existing_import.filename,"transaction_count":existing_import.transaction_count,"inserted":0,"skipped_duplicates":0,"preview":txns[:5],"errors":errors,"privacy":"local_only"}

        if not txns and not transaction_bearing:
            if tmp:
                try: os.remove(file_path)
                except OSError: pass
            supported = ", ".join(supported_extensions())
            return {
                "status": "rejected",
                "message": (
                    f"This file was read as '{doc_type}' and no transaction rows could be "
                    f"recognised, so it was not imported. A statement needs a date column and "
                    f"an amount column (or separate debit/credit columns). Supported types: {supported}."
                ),
                "document_type": doc_type,
                "confidence": confidence,
                "evidence": evidence,
                "errors": errors,
                "privacy": "local_only",
            }

        if not txns:
            if tmp:
                try: os.remove(file_path)
                except OSError: pass
            return {
                "status": "no_transactions",
                "message": (
                    f"This looks like a {doc_type.replace('_', ' ')} (confidence {confidence:.0%}) "
                    f"but no row had both a readable date and an amount. Check that the table has a "
                    f"date column and an amount or debit/credit column, then upload it again."
                ),
                "document_type": doc_type,
                "confidence": confidence,
                "evidence": evidence,
                "errors": errors,
                "privacy": "local_only",
            }
        existing_keys = {row.external_key for row in self.db.query(models.BillFlowTransaction.external_key).filter(models.BillFlowTransaction.user_id == self.user_id).all() if row.external_key}
        from app.services.billflow.categorizer import categorize_transactions
        from app.services.billflow.csv_importer import deduplicate_transactions
        fresh, skipped = deduplicate_transactions(txns, existing_keys)
        if auto_categorize and fresh:
            categorized, cat_stats = categorize_transactions(fresh)
            fresh = categorized
        else:
            cat_stats = {"total": len(fresh), "rule_matched": 0, "needing_review": 0}
        mark_recurring(fresh)
        preview = [{"date":t["date"],"description":t["description"],"amount":t["amount"],"category":t.get("category")} for t in fresh[:5]]
        if dry_run:
            if tmp:
                try: os.remove(file_path)
                except OSError: pass
            return {"status":"preview","document_type":doc_type,"confidence":confidence,"evidence":evidence,"bank":bank,"filename":filename,"transaction_count":len(fresh),"inserted":0,"skipped_duplicates":skipped,"categorization":cat_stats,"preview":preview,"errors":errors,"privacy":"local_only"}
        if not fresh:
            # Every row was already in the ledger. Recording an import with zero
            # transactions would show up in the Bills list as an empty bill and
            # read as a successful import, so say what actually happened.
            if tmp:
                try: os.remove(file_path)
                except OSError: pass
            return {"status":"duplicate_rows","message":(
                    f"All {skipped} transaction(s) in this file are already in your ledger, so nothing "
                    f"new was added. The file was still recognised as a '{doc_type}'."
                ),"document_type":doc_type,"confidence":confidence,"evidence":evidence,"bank":bank,"filename":filename,"transaction_count":len(txns),"inserted":0,"skipped_duplicates":skipped,"preview":preview,"errors":errors,"privacy":"local_only"}
        import_row = models.BillFlowImport(user_id=self.user_id, filename=filename, file_hash=file_hash, bank=bank, transaction_count=len(fresh), date_range_start=min((t["date"] for t in fresh), default=None), date_range_end=max((t["date"] for t in fresh), default=None), import_metadata={"errors":errors,"categorization":cat_stats,"document_type":doc_type,"confidence":confidence,"evidence":evidence,"headers":list(meta.get("headers") or []),"audit":audit})
        self.db.add(import_row)
        self.db.flush()
        bill_code = assign_bill_code(self.db, import_row)
        for txn in fresh:
            row = models.BillFlowTransaction(user_id=self.user_id, import_id=import_row.import_id, date=txn["date"], description=txn["description"], amount=float(txn["amount"]), category=txn.get("category"), category_confidence=txn.get("confidence"), categorization_method=txn.get("method"), bank=txn.get("bank") or bank, source_file=filename, external_key=txn.get("external_key"), is_recurring=bool(txn.get("is_recurring")), user_verified=False)
            self.db.add(row)
        self.db.commit()
        self.db.refresh(import_row)
        self._refresh_recurring_flags()
        if tmp:
            try: os.remove(file_path)
            except OSError: pass
        return {"status":"imported","import_id":import_row.import_id,"bill_code":bill_code,"document_type":doc_type,"confidence":confidence,"evidence":evidence,"bank":bank,"filename":filename,"file_hash":file_hash,"transaction_count":len(fresh),"inserted":len(fresh),"skipped_duplicates":skipped,"categorization":cat_stats,"preview":preview,"date_range_start":import_row.date_range_start,"date_range_end":import_row.date_range_end,"errors":errors,"privacy":"local_only"}
    # ------------------------------------------------------------------
    # Queries
    # ------------------------------------------------------------------

    def list_transactions(
        self,
        *,
        category: Optional[str] = None,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        search: Optional[str] = None,
        uncategorized_only: bool = False,
        limit: int = 100,
        offset: int = 0,
    ) -> Dict[str, Any]:
        q = self.db.query(models.BillFlowTransaction).filter(
            models.BillFlowTransaction.user_id == self.user_id
        )
        if category:
            q = q.filter(models.BillFlowTransaction.category == category)
        if start_date:
            q = q.filter(models.BillFlowTransaction.date >= start_date)
        if end_date:
            q = q.filter(models.BillFlowTransaction.date <= end_date)
        if uncategorized_only:
            q = q.filter(
                (models.BillFlowTransaction.category.is_(None))
                | (models.BillFlowTransaction.category == "Other")
            )
        if search:
            like = f"%{search}%"
            q = q.filter(models.BillFlowTransaction.description.ilike(like))

        total = q.count()
        rows = (
            q.order_by(models.BillFlowTransaction.date.desc(), models.BillFlowTransaction.id.desc())
            .offset(offset)
            .limit(min(limit, 500))
            .all()
        )
        return {
            "transactions": [self._txn_dict(r) for r in rows],
            "total": total,
            "limit": limit,
            "offset": offset,
        }

    def update_transaction(
        self,
        transaction_id: int,
        *,
        category: Optional[str] = None,
        user_verified: Optional[bool] = None,
        is_recurring: Optional[bool] = None,
    ) -> Dict[str, Any]:
        row = (
            self.db.query(models.BillFlowTransaction)
            .filter(
                models.BillFlowTransaction.id == transaction_id,
                models.BillFlowTransaction.user_id == self.user_id,
            )
            .first()
        )
        if not row:
            return {}

        if category is not None:
            if category not in BILLFLOW_CATEGORIES:
                raise ValueError(f"Invalid category. Must be one of: {BILLFLOW_CATEGORIES}")
            row.category = category
            row.categorization_method = "user"
            row.category_confidence = 1.0
            row.user_verified = True
        if user_verified is not None:
            row.user_verified = user_verified
        if is_recurring is not None:
            row.is_recurring = is_recurring

        self.db.commit()
        self.db.refresh(row)
        return self._txn_dict(row)

    def categorize_uncategorized(self) -> Dict[str, Any]:
        rows = (
            self.db.query(models.BillFlowTransaction)
            .filter(
                models.BillFlowTransaction.user_id == self.user_id,
                (models.BillFlowTransaction.category.is_(None))
                | (models.BillFlowTransaction.category == "Other")
                | (models.BillFlowTransaction.user_verified.is_(False)),
            )
            .all()
        )
        applied = 0
        needing_review = 0
        for row in rows:
            if row.user_verified:
                continue
            result = categorize_description(row.description, float(row.amount or 0))
            if result["category"] != (row.category or None) or row.category is None:
                row.category = result["category"]
                row.category_confidence = result["confidence"]
                row.categorization_method = result["method"]
                applied += 1
            if result["confidence"] < 0.7:
                needing_review += 1

        self.db.commit()
        self._refresh_recurring_flags()
        return {
            "scanned": len(rows),
            "updated": applied,
            "needing_review": needing_review,
            "categories": BILLFLOW_CATEGORIES,
            "privacy": "local_only",
        }

    def anomalies(self, types: Optional[List[str]] = None) -> Dict[str, Any]:
        txns = self._all_txn_dicts()
        return detect_anomalies(txns, types=types)

    def summary(
        self,
        *,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        group_by: str = "category",
    ) -> Dict[str, Any]:
        return build_summary(
            self._all_txn_dicts(),
            start_date=start_date,
            end_date=end_date,
            group_by=group_by,
        )

    def where_did_my_money_go(
        self,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
    ) -> Dict[str, Any]:
        return money_gone_answer(
            self._all_txn_dicts(),
            start_date=start_date,
            end_date=end_date,
        )

    def overview(self) -> Dict[str, Any]:
        txns = self._all_txn_dicts()
        summary = build_summary(txns)
        anomalies = detect_anomalies(txns)
        imports = (
            self.db.query(models.BillFlowImport)
            .filter(models.BillFlowImport.user_id == self.user_id)
            .order_by(models.BillFlowImport.imported_at.desc())
            .limit(10)
            .all()
        )
        return {
            "totals": summary["totals"],
            "by_category": summary["by_category"][:8],
            "anomaly_summary": anomalies["summary"],
            "top_anomalies": (
                anomalies["duplicates"][:3]
                + anomalies["spikes"][:2]
                + anomalies["forgotten_subscriptions"][:3]
            ),
            "imports": [
                {
                    "import_id": i.import_id,
                    "filename": i.filename,
                    "bank": i.bank,
                    "transaction_count": i.transaction_count,
                    "imported_at": i.imported_at.isoformat() if i.imported_at else None,
                }
                for i in imports
            ],
            "categories": BILLFLOW_CATEGORIES,
            "privacy": "local_only",
            "answer_text": summary.get("answer_text"),
        }

    def context_for_ask_cfo(self) -> Optional[str]:
        """Compact local ledger context for AgentCFO prompts."""
        count = (
            self.db.query(models.BillFlowTransaction)
            .filter(models.BillFlowTransaction.user_id == self.user_id)
            .count()
        )
        if count == 0:
            return None

        summary = self.summary()
        anomalies = self.anomalies()
        lines = [
            "BILLFLOW LOCAL LEDGER (privacy-first, computed on-device):",
            "=" * 70,
            summary.get("answer_text") or "",
            f"Transactions stored locally: {count}",
            f"Spending: ${summary['totals']['spending']:,.2f} | Income: ${summary['totals']['income']:,.2f}",
            "",
            "Top categories:",
        ]
        for row in summary.get("by_category", [])[:5]:
            lines.append(
                f"  • {row['category']}: ${row['total']:,.2f} ({row['share_pct']}%)"
            )
        flags = anomalies.get("summary", {})
        lines.extend(
            [
                "",
                "Anomaly scan:",
                f"  • Duplicates: {flags.get('duplicate_count', 0)}",
                f"  • Spikes: {flags.get('spike_count', 0)}",
                f"  • Forgotten subscriptions: {flags.get('forgotten_subscription_count', 0)}",
                f"  • Potential annual savings: ${flags.get('potential_annual_savings', 0):,.2f}",
            ]
        )
        for finding in (
            anomalies.get("forgotten_subscriptions", [])[:3]
            + anomalies.get("duplicates", [])[:2]
        ):
            lines.append(f"  • [{finding.get('type')}] {finding.get('reason')}")
        lines.append("")
        lines.append(
            "When the CEO asks where money went, billing, subscriptions, or duplicate charges, "
            "prefer these BillFlow figures over estimates."
        )
        return "\n".join(lines)

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _all_txn_dicts(self) -> List[Dict[str, Any]]:
        rows = (
            self.db.query(models.BillFlowTransaction)
            .filter(models.BillFlowTransaction.user_id == self.user_id)
            .order_by(models.BillFlowTransaction.date.asc())
            .all()
        )
        # Resolve inflow/outflow once for the whole ledger, so summaries,
        # anomalies and the chat context cannot disagree about direction.
        return annotate_directions([self._txn_dict(r) for r in rows])

    @staticmethod
    def _txn_dict(row: models.BillFlowTransaction) -> Dict[str, Any]:
        return {
            "id": row.id,
            "date": row.date,
            "description": row.description,
            "amount": float(row.amount),
            "category": row.category,
            "confidence": row.category_confidence,
            "method": row.categorization_method,
            "bank": row.bank,
            "source_file": row.source_file,
            "external_key": row.external_key,
            "is_recurring": bool(row.is_recurring),
            "user_verified": bool(row.user_verified),
            "import_id": row.import_id,
        }

    def _refresh_recurring_flags(self) -> None:
        txns = self._all_txn_dicts()
        marked = mark_recurring(txns)
        recurring_ids = {t["id"] for t in marked if t.get("is_recurring") and t.get("id")}
        if not recurring_ids:
            return
        (
            self.db.query(models.BillFlowTransaction)
            .filter(
                models.BillFlowTransaction.user_id == self.user_id,
                models.BillFlowTransaction.id.in_(recurring_ids),
            )
            .update({models.BillFlowTransaction.is_recurring: True}, synchronize_session=False)
        )
        self.db.commit()
