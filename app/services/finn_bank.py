"""FINN SQLite banking backend, scoped to the authenticated application user.

This service is deliberately server-only.  A browser never supplies a FINN
customer id: the durable app-user-to-customer link is resolved here.
"""

from __future__ import annotations

import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from fastapi import HTTPException, status
from sqlalchemy.exc import IntegrityError

from app.database import SessionLocal
from app.models import BankCustomerLink, User

DB_PATH = Path(__file__).resolve().parents[2] / "data" / "finndb.sqlite"
INTENT_TTL = timedelta(minutes=5)


def _connect() -> sqlite3.Connection:
    if not DB_PATH.exists():
        raise HTTPException(status_code=503, detail="FINN banking database is unavailable")
    con = sqlite3.connect(DB_PATH, timeout=10, isolation_level=None)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    con.execute("""CREATE TABLE IF NOT EXISTS finn_transfer_intents (
        intent_id TEXT PRIMARY KEY, customer_id TEXT NOT NULL, debtor_account_id TEXT NOT NULL,
        creditor_name TEXT NOT NULL, creditor_account_number TEXT NOT NULL,
        amount NUMERIC NOT NULL, currency_code TEXT NOT NULL, description TEXT,
        created_at TEXT NOT NULL, expires_at TEXT NOT NULL, executed_at TEXT
    )""")
    intent_columns = {row[1] for row in con.execute("PRAGMA table_info(finn_transfer_intents)")}
    if "creditor_customer_id" not in intent_columns:
        con.execute("ALTER TABLE finn_transfer_intents ADD COLUMN creditor_customer_id TEXT")
    if "require_internal" not in intent_columns:
        con.execute("ALTER TABLE finn_transfer_intents ADD COLUMN require_internal INTEGER NOT NULL DEFAULT 0")
    return con


def customer_id_for(user: User) -> str:
    """Return one exclusive FINN customer for this app user, allocating once."""
    session = SessionLocal()
    try:
        with _connect() as con:
            all_ids = [r[0] for r in con.execute("SELECT customer_id FROM customers ORDER BY customer_id")]
            matching_ids = [r[0] for r in con.execute(
                "SELECT customer_id FROM customers WHERE legal_name = ? COLLATE NOCASE ORDER BY customer_id",
                (user.company_name.strip(),),
            )]
        candidates = matching_ids + [customer_id for customer_id in all_ids if customer_id not in matching_ids]
        for _ in range(len(candidates) + 1):
            link = session.query(BankCustomerLink).filter_by(user_id=user.user_id).first()
            if link:
                return link.customer_id
            assigned = {row[0] for row in session.query(BankCustomerLink.customer_id).all()}
            customer_id = next((candidate for candidate in candidates if candidate not in assigned), None)
            if customer_id is None:
                raise HTTPException(status_code=409, detail="No unassigned FINN customer is available")
            session.add(BankCustomerLink(user_id=user.user_id, customer_id=customer_id))
            try:
                session.commit()
                return customer_id
            except IntegrityError:
                session.rollback()
        raise HTTPException(status_code=409, detail="Could not allocate a unique FINN customer for this user")
    except HTTPException:
        session.rollback()
        raise
    finally:
        session.close()


def transfer_account_for_customer(customer_id: str) -> dict:
    """Resolve an eligible CNY account for a FINNDB customer."""
    with _connect() as con:
        customer = con.execute(
            "SELECT legal_name, customer_status, kyc_status FROM customers WHERE customer_id = ?",
            (customer_id,),
        ).fetchone()
        if customer is None or customer["customer_status"] != "ACTIVE" or customer["kyc_status"] != "VERIFIED":
            raise HTTPException(status_code=409, detail="This FINNDB customer is not eligible for transfers.")
        row = con.execute(
            """SELECT a.account_id, a.account_number, a.product_name, a.account_type,
                      a.currency_code, a.available_balance
               FROM accounts a
               JOIN account_holders h ON h.account_id = a.account_id
               WHERE h.customer_id = ?
                 AND h.holder_role IN ('PRIMARY', 'JOINT')
                 AND a.account_status = 'ACTIVE'
                 AND a.currency_code = 'CNY'
                 AND a.account_type IN ('CURRENT', 'SAVINGS')
               ORDER BY CASE h.holder_role WHEN 'PRIMARY' THEN 0 ELSE 1 END,
                        CASE a.account_type WHEN 'CURRENT' THEN 0 ELSE 1 END,
                        a.opened_at, a.account_id
               LIMIT 1""",
            (customer_id,),
        ).fetchone()
    if row is None:
        raise HTTPException(status_code=409, detail="No eligible FINNDB transfer account is available for this user.")
    return {
        "id": row["account_id"],
        "account_number": row["account_number"],
        "name": row["product_name"],
        "currency": row["currency_code"],
        "available_balance": float(row["available_balance"]),
        "customer_id": customer_id,
    }


def transfer_account_for(user: User) -> dict:
    """Resolve an eligible CNY account without exposing it to clients."""
    return transfer_account_for_customer(customer_id_for(user))


def search_transfer_customers(name: str, *, exclude_customer_id: str | None = None, limit: int = 20) -> list[dict]:
    """Search active, verified FINNDB customers with an eligible destination account."""
    search_term = name.strip()
    if len(search_term) < 2:
        return []
    escaped = search_term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    pattern = f"%{escaped}%"
    with _connect() as con:
        rows = con.execute(
            """SELECT c.customer_id, c.legal_name
               FROM customers c
               WHERE c.customer_status = 'ACTIVE'
                 AND c.kyc_status = 'VERIFIED'
                 AND c.customer_id != COALESCE(?, '')
                 AND c.legal_name LIKE ? ESCAPE '\\' COLLATE NOCASE
                 AND EXISTS (
                     SELECT 1
                     FROM account_holders h
                     JOIN accounts a ON a.account_id = h.account_id
                     WHERE h.customer_id = c.customer_id
                       AND h.holder_role IN ('PRIMARY', 'JOINT')
                       AND a.account_status = 'ACTIVE'
                       AND a.currency_code = 'CNY'
                       AND a.account_type IN ('CURRENT', 'SAVINGS')
                 )
               ORDER BY c.legal_name COLLATE NOCASE, c.customer_id
               LIMIT ?""",
            (exclude_customer_id, pattern, max(1, min(int(limit), 50))),
        ).fetchall()
    return [{"customer_id": row["customer_id"], "name": row["legal_name"]} for row in rows]


def transfer_customer(customer_id: str) -> dict:
    """Return a verified customer display name after validating transfer eligibility."""
    with _connect() as con:
        row = con.execute(
            "SELECT customer_id, legal_name FROM customers WHERE customer_id = ?",
            (customer_id,),
        ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="FINNDB customer was not found.")
    transfer_account_for_customer(customer_id)
    return {"customer_id": row["customer_id"], "name": row["legal_name"]}


def _owned_account(con: sqlite3.Connection, customer_id: str, account_id: str) -> sqlite3.Row:
    row = con.execute("""SELECT a.* FROM accounts a JOIN account_holders h ON h.account_id=a.account_id
        WHERE h.customer_id=? AND a.account_id=? AND h.holder_role IN ('PRIMARY','JOINT')""", (customer_id, account_id)).fetchone()
    if row is None:
        raise HTTPException(status_code=403, detail="This account is not available to the signed-in customer")
    return row


def accounts_for(user: User) -> dict:
    customer_id = customer_id_for(user)
    with _connect() as con:
        rows = con.execute("""SELECT DISTINCT a.* FROM accounts a JOIN account_holders h ON h.account_id=a.account_id
            WHERE h.customer_id=? ORDER BY a.opened_at, a.account_id""", (customer_id,)).fetchall()
    return {"items": [{"id": r["account_id"], "accountNumber": r["account_number"], "name": r["product_name"],
                       "accountType": r["account_type"], "currency": r["currency_code"], "balance": float(r["ledger_balance"]),
                       "availableBalance": float(r["available_balance"]), "status": "Enabled" if r["account_status"] == "ACTIVE" else "Blocked"}
                      for r in rows]}


def cards_for(user: User) -> dict:
    """Return the cards issued to the authenticated user's FINN customer.

    Scoped through the durable app-user-to-customer link only.  The sandbox
    stores no full card numbers — just ``last_four`` and the expiry — so the
    client can render a masked card face without inventing digits.

    The holder name is the name of the person who created the app account
    (``user.company_name``).  The sandbox customer's seeded ``legal_name`` is
    only a fallback when the profile carries no name at all — a card must
    never show a demo persona's name instead of the account owner's.
    """
    customer_id = customer_id_for(user)
    holder = (getattr(user, "company_name", "") or "").strip()
    with _connect() as con:
        rows = con.execute(
            """SELECT c.card_id, c.account_id, c.last_four, c.card_type, c.form_factor,
                      c.card_status, c.issued_at, c.expires_on, c.activated_at,
                      c.daily_purchase_limit, c.daily_cash_limit,
                      cu.legal_name AS bank_legal_name,
                      a.account_number, a.product_name, a.currency_code
               FROM cards c
               JOIN customers cu ON cu.customer_id = c.cardholder_customer_id
               LEFT JOIN accounts a ON a.account_id = c.account_id
               WHERE c.cardholder_customer_id = ?
               ORDER BY CASE c.card_status WHEN 'ACTIVE' THEN 0 ELSE 1 END, c.card_id""",
            (customer_id,),
        ).fetchall()
    return {
        "items": [
            {
                "card_id": r["card_id"],
                "account_id": r["account_id"],
                "last_four": r["last_four"],
                "card_type": r["card_type"],
                "form_factor": r["form_factor"],
                "card_status": r["card_status"],
                "issued_at": r["issued_at"],
                "expires_on": r["expires_on"],
                "daily_purchase_limit": float(r["daily_purchase_limit"] or 0),
                "daily_cash_limit": float(r["daily_cash_limit"] or 0),
                "holder_name": holder or r["bank_legal_name"],
                "account_number": r["account_number"],
                "product_name": r["product_name"],
                "currency": r["currency_code"] or "CNY",
            }
            for r in rows
        ],
        "customer_id": customer_id,
    }


def transactions_for(user: User, count: int | None = 10) -> dict:
    customer_id = customer_id_for(user)
    with _connect() as con:
        rows = con.execute("""SELECT t.* FROM account_transactions t JOIN account_holders h ON h.account_id=t.account_id
            WHERE h.customer_id=? ORDER BY t.booked_at DESC LIMIT ?""", (customer_id, max(1, min(int(count or 10), 500)))).fetchall()
    return {"items": [{"id": r["transaction_id"], "accountId": r["account_id"],
                       "amount": float(r["amount"]) * (-1 if r["direction"] == "DEBIT" else 1),
                       "date": r["booked_at"][:10], "description": r["description"] or r["transaction_type"],
                       "categoryId": r["merchant_category"] or r["transaction_type"], "currency": r["currency_code"]}
                      for r in rows]}


def transaction_totals_for(
    user: User,
    direction: str,
    start_date: str | None = None,
    end_date: str | None = None,
) -> dict:
    if direction not in {"CREDIT", "DEBIT"}:
        raise ValueError("Transaction direction must be CREDIT or DEBIT")

    customer_id = customer_id_for(user)
    conditions = [
        "t.direction = ?",
        "t.transaction_status = 'POSTED'",
        "EXISTS (SELECT 1 FROM account_holders h WHERE h.account_id = t.account_id AND h.customer_id = ?)",
    ]
    params: list[str] = [direction, customer_id]
    if start_date:
        conditions.append("t.value_date >= ?")
        params.append(start_date)
    if end_date:
        conditions.append("t.value_date <= ?")
        params.append(end_date)

    with _connect() as con:
        rows = con.execute(
            f"""SELECT t.currency_code, COUNT(*) AS transaction_count, SUM(t.amount) AS total
                FROM account_transactions t
                WHERE {' AND '.join(conditions)}
                GROUP BY t.currency_code
                ORDER BY t.currency_code""",
            params,
        ).fetchall()

    return {
        "items": [
            {
                "currency": row["currency_code"],
                "transaction_count": int(row["transaction_count"]),
                "total": float(row["total"] or 0),
            }
            for row in rows
        ]
    }


def subscriptions_for(user: User, *, status: str | None = None) -> dict:
    """Return the signed-in customer's detected subscriptions and their cost.

    Backed by the sandbox ``subscriptions`` table; every query is scoped to the
    FINN customer linked to the authenticated app user, so one user can never
    see another user's subscriptions.  Amounts are normalised to a monthly and
    an annual figure so the model never has to do the arithmetic itself.
    """
    customer_id = customer_id_for(user)
    sql = """
        SELECT s.subscription_id, s.merchant_name, s.category, s.typical_amount,
               s.currency_code, s.billing_frequency, s.next_renewal_date,
               s.subscription_status, s.detected_at, s.cancelled_at,
               s.account_id, a.account_number, s.card_id, s.mandate_id
        FROM subscriptions s
        LEFT JOIN accounts a ON a.account_id = s.account_id
        WHERE s.customer_id = ?
    """
    params: list[str] = [customer_id]
    if status:
        sql += " AND s.subscription_status = ?"
        params.append(status.upper())
    sql += """ ORDER BY CASE s.subscription_status WHEN 'ACTIVE' THEN 0 ELSE 1 END,
                        s.next_renewal_date, s.merchant_name"""
    with _connect() as con:
        rows = con.execute(sql, params).fetchall()

    monthly_factor = {
        "WEEKLY": 52 / 12,
        "MONTHLY": 1.0,
        "QUARTERLY": 1 / 3,
        "ANNUAL": 1 / 12,
        "YEARLY": 1 / 12,
    }
    items: list[dict] = []
    monthly_total = 0.0
    active = expired = cancelled = 0
    for row in rows:
        amount = float(row["typical_amount"] or 0)
        frequency = (row["billing_frequency"] or "MONTHLY").upper()
        monthly = amount * monthly_factor.get(frequency, 1.0)
        state = (row["subscription_status"] or "").upper()
        if state == "ACTIVE":
            active += 1
            monthly_total += monthly
        elif state == "EXPIRED":
            expired += 1
        elif state == "CANCELLED":
            cancelled += 1
        items.append(
            {
                "subscription_id": row["subscription_id"],
                "merchant": row["merchant_name"],
                "category": row["category"],
                "amount": round(amount, 2),
                "currency": row["currency_code"] or "CNY",
                "frequency": frequency,
                "monthly_equivalent": round(monthly, 2),
                "next_renewal_date": row["next_renewal_date"],
                "status": state,
                #: Whether a cancellation is still allowed. Computed here so the
                #: API and both clients never keep their own copy of the state
                #: machine, which is how "cancel" buttons appear on rows the
                #: service would reject.
                "cancellable": state in _CANCELLABLE_STATES,
                "account_id": row["account_id"],
                "account_last4": (row["account_number"] or "")[-4:],
                "card_id": row["card_id"],
                "mandate_id": row["mandate_id"],
                "detected_at": row["detected_at"],
                "cancelled_at": row["cancelled_at"],
            }
        )

    upcoming = sorted(
        (item for item in items if item["status"] == "ACTIVE" and item["next_renewal_date"]),
        key=lambda item: item["next_renewal_date"],
    )
    return {
        "items": items,
        "summary": {
            "total": len(items),
            "active": active,
            "expired": expired,
            "cancelled": cancelled,
            "monthly_recurring": round(monthly_total, 2),
            "annual_recurring": round(monthly_total * 12, 2),
            "currency": "CNY",
            "next_renewal": upcoming[0] if upcoming else None,
        },
        "customer_id": customer_id,
    }


#: Subscription states from which a cancellation is still allowed. A merchant
#: can be paid while a cancellation is settling (CANCELLATION_PENDING), so that
#: state is cancellable too; CANCELLED and EXPIRED are terminal.
_CANCELLABLE_STATES = {"ACTIVE", "DETECTED", "CANCELLATION_PENDING"}

#: Words that carry no merchant identity in "cancel my <merchant> subscription".
_MATCH_NOISE = {
    "a", "an", "the", "my", "our", "me", "i", "please", "now", "for", "to", "of",
    "on", "in", "and", "with", "this", "that", "it", "can", "you", "could",
    "cancel", "cancelled", "canceling", "cancelling", "stop", "end", "remove",
    "unsubscribe", "kill", "drop", "close", "subscription", "subscriptions",
    "membership", "memberships", "plan", "plans", "recurring", "charge", "charges",
    "payment", "payments", "paid", "paying", "auto", "renew", "renewal",
}


def _match_tokens(text: str) -> list[str]:
    """Lower-case word tokens with punctuation and filler words removed."""
    cleaned = re.sub(r"[^0-9a-z\u4e00-\u9fff]+", " ", (text or "").lower())
    return [token for token in cleaned.split() if token and token not in _MATCH_NOISE]


def match_subscriptions(items: list[dict], query: str) -> list[dict]:
    """Return the subscriptions that a free-text merchant query refers to.

    Matching is deliberately conservative: a query resolves to a subscription
    only when every meaningful token of the query appears in the merchant name
    (or the merchant name appears in the query). Anything weaker is left as no
    match so the chat asks the customer instead of guessing which merchant to
    cancel. Results are ordered most-specific first.
    """
    query_tokens = _match_tokens(query)
    if not query_tokens:
        return []
    query_blob = " ".join(query_tokens)
    scored: list[tuple[int, dict]] = []
    for item in items:
        merchant_tokens = _match_tokens(str(item.get("merchant") or ""))
        if not merchant_tokens:
            continue
        merchant_blob = " ".join(merchant_tokens)
        if merchant_blob and merchant_blob in query_blob:
            scored.append((2, item))
        elif all(token in merchant_tokens for token in query_tokens):
            scored.append((1, item))
    scored.sort(key=lambda pair: pair[0], reverse=True)
    return [item for _score, item in scored]


def find_subscription(user: User, query: str, *, active_only: bool = True) -> dict:
    """Resolve one cancellation target from free text.

    Returns ``{"status": "unique" | "ambiguous" | "none", ...}`` so the caller
    can decide between cancelling, asking which merchant was meant, or listing
    what exists. ``active_only`` keeps already-cancelled rows out of the
    candidate set, which is what a cancellation request expects.
    """
    data = subscriptions_for(user)
    items = data.get("items", [])
    if active_only:
        items = [item for item in items if item["status"] in _CANCELLABLE_STATES]
    matches = match_subscriptions(items, query)
    if not matches:
        return {"status": "none", "matches": [], "active": items}
    if len(matches) > 1:
        return {"status": "ambiguous", "matches": matches, "active": items}
    return {"status": "unique", "matches": matches, "active": items, "match": matches[0]}


def cancel_subscription(
    user: User,
    subscription_id: str,
    *,
    reason: str | None = None,
    actor: str = "CUSTOMER",
) -> dict:
    """Cancel one subscription owned by the signed-in customer.

    A cancellation is a real state change, not a display flag: the subscription
    moves to CANCELLED with a timestamp, the linked direct-debit mandate is
    cancelled as well (otherwise the merchant keeps the right to debit), and an
    audit row records who cancelled what. Repeating the call on an already
    cancelled subscription is a no-op that reports ``already_cancelled: true``,
    so a double click or a retried chat turn cannot double-cancel or error.
    """
    actor = actor if actor in {"CUSTOMER", "AGENT", "SYSTEM", "STAFF"} else "CUSTOMER"
    customer_id = customer_id_for(user)
    now = datetime.now(timezone.utc)
    already_cancelled = False
    mandate_id: str | None = None
    merchant = ""
    with _connect() as con:
        con.execute("BEGIN IMMEDIATE")
        row = con.execute(
            """SELECT merchant_name, subscription_status, mandate_id
               FROM subscriptions
               WHERE subscription_id = ? AND customer_id = ?""",
            (subscription_id, customer_id),
        ).fetchone()
        if row is None:
            con.rollback()
            raise HTTPException(
                status_code=404,
                detail="Subscription was not found for this customer",
            )
        merchant = row["merchant_name"]
        mandate_id = row["mandate_id"]
        state = (row["subscription_status"] or "").upper()
        if state == "CANCELLED":
            # Idempotent: the customer asked for a state that already holds.
            con.rollback()
            already_cancelled = True
        elif state not in _CANCELLABLE_STATES:
            con.rollback()
            raise HTTPException(
                status_code=409,
                detail=f"Subscription is {state.lower()} and can no longer be cancelled",
            )
        else:
            stamp = now.isoformat()
            con.execute(
                """UPDATE subscriptions
                   SET subscription_status = 'CANCELLED', cancelled_at = ?
                   WHERE subscription_id = ? AND customer_id = ?""",
                (stamp, subscription_id, customer_id),
            )
            if mandate_id:
                con.execute(
                    """UPDATE direct_debit_mandates
                       SET mandate_status = 'CANCELLED', cancelled_at = ?
                       WHERE mandate_id = ? AND mandate_status = 'ACTIVE'""",
                    (stamp, mandate_id),
                )
            detail = f"{merchant} ({subscription_id}) cancelled via {actor.lower()}"
            if reason:
                detail += f": {reason}"
            con.execute(
                "INSERT INTO audit_logs VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    f"AUD-{uuid4().hex[:16]}",
                    customer_id,
                    None,
                    None,
                    "SUBSCRIPTION_CANCELLED",
                    actor,
                    "SUCCESS",
                    stamp,
                    detail,
                ),
            )
            con.commit()

    data = subscriptions_for(user)
    item = next(
        (entry for entry in data["items"] if entry["subscription_id"] == subscription_id),
        None,
    )
    return {
        "subscription_id": subscription_id,
        "merchant": merchant,
        "status": item["status"] if item else "CANCELLED",
        "cancelled_at": item.get("cancelled_at") if item else None,
        "mandate_id": mandate_id,
        "mandate_cancelled": bool(mandate_id) and not already_cancelled,
        "already_cancelled": already_cancelled,
        "subscription": item,
        "summary": data["summary"],
    }


def prepare_transfer(user: User, *, debtor_account_id: str, creditor_name: str,
                     creditor_account_number: str,
                     amount: float, currency: str, description: str | None,
                     creditor_customer_id: str | None = None, require_internal: bool = False) -> str:
    customer_id = customer_id_for(user)
    if currency != "CNY":
        raise HTTPException(status_code=422, detail="FINN transfers currently support CNY only")
    now = datetime.now(timezone.utc)
    with _connect() as con:
        con.execute("BEGIN IMMEDIATE")
        account = _owned_account(con, customer_id, debtor_account_id)
        if account["account_status"] != "ACTIVE" or account["currency_code"] != currency:
            raise HTTPException(status_code=409, detail="Source account cannot make this transfer")
        if float(account["available_balance"]) < amount:
            raise HTTPException(status_code=409, detail="Insufficient available balance")
        intent_id = f"finn_{uuid4().hex}"
        con.execute(
            """INSERT INTO finn_transfer_intents (
                   intent_id, customer_id, debtor_account_id, creditor_name,
                   creditor_account_number, amount, currency_code, description,
                   created_at, expires_at, executed_at, creditor_customer_id, require_internal
               ) VALUES (?,?,?,?,?,?,?,?,?,?,NULL,?,?)""",
            (
                intent_id, customer_id, debtor_account_id, creditor_name,
                creditor_account_number.replace(' ', ''), amount, currency, description,
                now.isoformat(), (now + INTENT_TTL).isoformat(), creditor_customer_id,
                int(require_internal),
            ),
        )
        con.commit()
    return intent_id


def execute_transfer(user: User, intent_id: str) -> dict:
    customer_id = customer_id_for(user)
    now = datetime.now(timezone.utc)
    with _connect() as con:
        con.execute("BEGIN IMMEDIATE")
        intent = con.execute("SELECT * FROM finn_transfer_intents WHERE intent_id=?", (intent_id,)).fetchone()
        if intent is None or intent["customer_id"] != customer_id:
            raise HTTPException(status_code=404, detail="Transfer intent was not found for this user")
        if intent["executed_at"]:
            raise HTTPException(status_code=409, detail="Transfer intent has already been executed")
        if datetime.fromisoformat(intent["expires_at"]) <= now:
            raise HTTPException(status_code=409, detail="Transfer intent has expired")
        source = _owned_account(con, customer_id, intent["debtor_account_id"])
        amount = float(intent["amount"])
        if source["account_status"] != "ACTIVE" or float(source["available_balance"]) < amount:
            raise HTTPException(status_code=409, detail="Source account no longer has sufficient available balance")
        number = intent["creditor_account_number"]
        destination = con.execute("SELECT * FROM accounts WHERE account_number=? AND currency_code='CNY' AND account_status='ACTIVE'", (number,)).fetchone()
        if intent["require_internal"]:
            if destination is None or destination["account_id"] == source["account_id"]:
                raise HTTPException(status_code=409, detail="The linked recipient account is no longer available")
            recipient_holding = con.execute(
                """SELECT 1 FROM account_holders
                   WHERE account_id = ? AND customer_id = ?
                     AND holder_role IN ('PRIMARY', 'JOINT')""",
                (destination["account_id"], intent["creditor_customer_id"]),
            ).fetchone()
            if recipient_holding is None:
                raise HTTPException(status_code=409, detail="The linked recipient no longer owns this FINNDB account")
        transfer_id, debit_id = f"TRF-{uuid4().hex[:16]}", f"TXN-{uuid4().hex[:16]}"
        beneficiary_id = None
        if destination is None:
            beneficiary_id = f"BEN-{uuid4().hex[:16]}"
            con.execute("INSERT INTO beneficiaries VALUES (?,?,?,?,NULL,?,'EXTERNAL','CNY','EXTERNAL','VERIFIED',?)",
                        (beneficiary_id, customer_id, intent["creditor_name"], intent["creditor_name"], f"****{number[-4:]}", now.isoformat()))
        con.execute("INSERT INTO transfers VALUES (?,?,?,?,?,?, 'CNY',1,?,?,?,?,?)",
                    (transfer_id, f"FINN-{uuid4().hex}", source["account_id"], destination["account_id"] if destination else None,
                     beneficiary_id, amount, 'INTERNAL' if destination else 'EXTERNAL', 'COMPLETED', intent["description"], now.isoformat(), now.isoformat()))
        source_after = float(source["ledger_balance"]) - amount
        con.execute("UPDATE accounts SET available_balance=?, ledger_balance=? WHERE account_id=?", (source_after, source_after, source["account_id"]))
        con.execute("INSERT INTO account_transactions VALUES (?,?,?,?,?,?, 'CNY', ?, 'POSTED', ?, NULL, ?, ?, ?)",
                    (debit_id, source["account_id"], transfer_id, 'TRANSFER_OUT','DEBIT', amount, source_after,
                     intent["creditor_name"], intent["description"] or f"Transfer to {intent['creditor_name']}", now.isoformat(), now.date().isoformat()))
        if destination:
            dest_after = float(destination["ledger_balance"]) + amount
            con.execute("UPDATE accounts SET available_balance=?, ledger_balance=? WHERE account_id=?", (dest_after, dest_after, destination["account_id"]))
            con.execute("INSERT INTO account_transactions VALUES (?,?,?,?,?,?, 'CNY', ?, 'POSTED', ?, NULL, ?, ?, ?)",
                        (f"TXN-{uuid4().hex[:16]}", destination["account_id"], transfer_id, 'TRANSFER_IN','CREDIT', amount, dest_after,
                         source["product_name"], intent["description"] or f"Transfer from {source['account_id']}", now.isoformat(), now.date().isoformat()))
        con.execute("UPDATE finn_transfer_intents SET executed_at=? WHERE intent_id=?", (now.isoformat(), intent_id))
        con.execute("INSERT INTO audit_logs VALUES (?,?,?,?,?,?,?, ?, ?)",
                    (f"AUD-{uuid4().hex[:16]}", customer_id, None, transfer_id, 'TRANSFER_EXECUTED', 'CUSTOMER', 'SUCCESS', now.isoformat(), f"FINN transfer executed by app user {user.user_id}"))
        con.commit()
    return {"transfer_id": transfer_id, "transaction_id": debit_id, "amount": amount, "currency": "CNY"}
