"""Seed the FINN sandbox subscription table and its money movements.

The sandbox ships an almost empty ``subscriptions`` table (two rows), so the
Subscriptions page and the CFO chat have nothing to report.  This script:

1. adds realistic subscriptions (Netflix, a gym, music, telecom, software,
   news, education, insurance …) spread across the existing customers and
   their accounts, with ``ACTIVE`` / ``EXPIRED`` / ``CANCELLED`` statuses;
2. writes the corresponding **money movement** for every billing period into
   ``account_transactions`` (a ``SUBSCRIPTION`` / ``DIRECT_DEBIT`` debit), so
   each subscription is backed by real, visible transactions;
3. adjusts the account balances by the total charged, keeping the ledger
   consistent; and
4. is idempotent: deterministic ids + ``INSERT OR IGNORE`` mean re-running adds
   nothing.

Usage (from the repository root):
    python scripts/seed_subscriptions.py            # seed + money movements
    python scripts/seed_subscriptions.py --dry-run  # preview only
    python scripts/seed_subscriptions.py --reset    # remove seeded rows first

A one-time backup is written to data/finndb.sqlite.bak before the first write.
"""

from __future__ import annotations

import argparse
import calendar
import shutil
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
DB_PATH = REPO / "data" / "finndb.sqlite"
BACKUP_PATH = REPO / "data" / "finndb.sqlite.bak"

TODAY = date.today()

# (subscription_id, customer_id, account_id, card_id, merchant, category,
#  amount, frequency, status, first_charge, cancel_date)
#
# first_charge is the first billing date; charges run from there to today (or
# to the cancellation date for cancelled subscriptions).
SUBSCRIPTIONS = [
    ("SUB003", "CUS002", "ACC002", "CARD003", "Netflix", "Entertainment",
     68.00, "MONTHLY", "ACTIVE", date(2026, 2, 12), None),
    ("SUB004", "CUS003", "ACC003", "CARD004", "Pure Fitness Gym", "Health & Fitness",
     299.00, "MONTHLY", "ACTIVE", date(2026, 1, 20), None),
    ("SUB005", "CUS004", "ACC004", "CARD005", "Spotify Premium", "Music",
     15.00, "MONTHLY", "ACTIVE", date(2026, 3, 8), None),
    ("SUB006", "CUS006", "ACC006", "CARD007", "China Mobile 5G Plan", "Telecom",
     128.00, "MONTHLY", "ACTIVE", date(2025, 11, 5), None),
    ("SUB007", "CUS007", "ACC007", "CARD008", "iQIYI VIP", "Entertainment",
     25.00, "MONTHLY", "CANCELLED", date(2026, 1, 15), date(2026, 9, 15)),
    ("SUB008", "CUS008", "ACC008", "CARD009", "Notion Plus", "Software",
     72.00, "MONTHLY", "ACTIVE", date(2026, 4, 3), None),
    ("SUB009", "CUS009", "ACC009", "CARD010", "Le Monde Digital", "News",
     39.00, "MONTHLY", "EXPIRED", date(2025, 9, 1), date(2026, 6, 1)),
    ("SUB010", "CUS010", "ACC010", "CARD011", "Coursera Plus", "Education",
     399.00, "YEARLY", "ACTIVE", date(2025, 10, 18), None),
    ("SUB011", "CUS004", "ACC004", "CARD005", "Yoga Studio Pass", "Health & Fitness",
     199.00, "MONTHLY", "CANCELLED", date(2025, 12, 1), date(2026, 7, 1)),
    ("SUB012", "CUS006", "ACC006", None, "China Life Insurance", "Insurance",
     520.00, "MONTHLY", "ACTIVE", date(2025, 8, 25), None),
    ("SUB013", "CUS001", "ACC001", "CARD001", "Bilibili Premium", "Entertainment",
     25.00, "MONTHLY", "ACTIVE", date(2026, 5, 6), None),
    ("SUB014", "CUS002", "ACC002", None, "Home Broadband 1000M", "Utilities",
     199.00, "MONTHLY", "ACTIVE", date(2025, 10, 10), None),
    # Customers 7-10 are the ones a brand-new app user is linked to first, so
    # each of them carries at least one active subscription.
    ("SUB015", "CUS007", "ACC007", "CARD008", "Keep Fitness Club", "Health & Fitness",
     259.00, "MONTHLY", "ACTIVE", date(2026, 3, 1), None),
    ("SUB016", "CUS008", "ACC008", "CARD009", "Tencent Video VIP", "Entertainment",
     30.00, "MONTHLY", "ACTIVE", date(2026, 2, 20), None),
    ("SUB017", "CUS009", "ACC009", "CARD010", "China Telecom Fibre", "Telecom",
     159.00, "MONTHLY", "ACTIVE", date(2025, 12, 5), None),
    ("SUB018", "CUS010", "ACC010", "CARD011", "Adobe Creative Cloud", "Software",
     388.00, "MONTHLY", "ACTIVE", date(2026, 1, 9), None),
]

#: Direct-debit mandates created for mandate-based subscriptions.
MANDATES = {
    "SUB004": ("MAN002", "Pure Fitness Gym", 350.00, "ACTIVE"),
    "SUB012": ("MAN003", "China Life Insurance", 600.00, "ACTIVE"),
    "SUB014": ("MAN004", "Home Broadband 1000M", 220.00, "ACTIVE"),
}

STATUS_TO_MANDATE = {"ACTIVE": "ACTIVE", "CANCELLED": "CANCELLED", "EXPIRED": "EXPIRED"}

INSERT_SUB = """
INSERT OR IGNORE INTO subscriptions (
    subscription_id, customer_id, account_id, card_id, mandate_id, merchant_name,
    category, typical_amount, currency_code, billing_frequency, next_renewal_date,
    subscription_status, detected_at, cancelled_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'CNY', ?, ?, ?, ?, ?)
"""

INSERT_TXN = """
INSERT OR IGNORE INTO account_transactions (
    transaction_id, account_id, transfer_id, transaction_type, direction,
    amount, currency_code, balance_after, transaction_status,
    counterparty_name, merchant_category, description, booked_at, value_date
) VALUES (?, ?, NULL, ?, 'DEBIT', ?, 'CNY', ?, 'POSTED', ?, ?, ?, ?, ?)
"""

INSERT_MANDATE = """
INSERT OR IGNORE INTO direct_debit_mandates (
    mandate_id, account_id, merchant_name, mandate_reference, maximum_amount,
    currency_code, mandate_status, valid_from, valid_to, cancelled_at
) VALUES (?, ?, ?, ?, ?, 'CNY', ?, ?, ?, ?)
"""


def add_months(value: date, months: int) -> date:
    month_index = value.month - 1 + months
    year = value.year + month_index // 12
    month = month_index % 12 + 1
    day = min(value.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


#: The sandbox schema restricts two enums that subscription data genuinely needs:
#: ``subscriptions.subscription_status`` has no ``EXPIRED`` and
#: ``account_transactions.transaction_type`` has no ``SUBSCRIPTION`` /
#: ``DIRECT_DEBIT``.  SQLite cannot ALTER a CHECK constraint, so both tables are
#: rebuilt once (new table -> copy -> drop -> rename).  Rebuilding with a *new*
#: table name means no other table's REFERENCES clause is rewritten.
_MIGRATIONS = [
    (
        "subscriptions",
        "EXPIRED",
        "subscription_status IN ('DETECTED','ACTIVE','CANCELLATION_PENDING','CANCELLED','EXPIRED')",
        """CREATE TABLE subscriptions__new (
            subscription_id TEXT PRIMARY KEY,
            customer_id TEXT NOT NULL REFERENCES customers(customer_id),
            account_id TEXT NOT NULL REFERENCES accounts(account_id),
            card_id TEXT REFERENCES cards(card_id),
            mandate_id TEXT REFERENCES direct_debit_mandates(mandate_id),
            merchant_name TEXT NOT NULL, category TEXT NOT NULL,
            typical_amount NUMERIC NOT NULL CHECK (typical_amount > 0),
            currency_code TEXT NOT NULL DEFAULT 'CNY',
            billing_frequency TEXT NOT NULL
                CHECK (billing_frequency IN ('WEEKLY','MONTHLY','QUARTERLY','YEARLY')),
            next_renewal_date TEXT,
            subscription_status TEXT NOT NULL DEFAULT 'ACTIVE'
                CHECK (subscription_status IN ('DETECTED','ACTIVE','CANCELLATION_PENDING','CANCELLED','EXPIRED')),
            detected_at TEXT NOT NULL, cancelled_at TEXT
        )""",
    ),
    (
        "account_transactions",
        "SUBSCRIPTION",
        "transaction_type IN ('TRANSFER_IN','TRANSFER_OUT','CARD_PURCHASE','CASH_WITHDRAWAL','FEE',"
        "'INTEREST','LOAN_DISBURSEMENT','LOAN_REPAYMENT','INVESTMENT_BUY','INVESTMENT_SELL',"
        "'ADJUSTMENT','SUBSCRIPTION','DIRECT_DEBIT')",
        """CREATE TABLE account_transactions__new (
            transaction_id TEXT PRIMARY KEY,
            account_id TEXT NOT NULL REFERENCES accounts(account_id),
            transfer_id TEXT REFERENCES transfers(transfer_id),
            transaction_type TEXT NOT NULL
                CHECK (transaction_type IN ('TRANSFER_IN','TRANSFER_OUT','CARD_PURCHASE','CASH_WITHDRAWAL',
                                            'FEE','INTEREST','LOAN_DISBURSEMENT','LOAN_REPAYMENT',
                                            'INVESTMENT_BUY','INVESTMENT_SELL','ADJUSTMENT',
                                            'SUBSCRIPTION','DIRECT_DEBIT')),
            direction TEXT NOT NULL CHECK (direction IN ('CREDIT','DEBIT')),
            amount NUMERIC NOT NULL CHECK (amount > 0),
            currency_code TEXT NOT NULL DEFAULT 'CNY',
            balance_after NUMERIC NOT NULL,
            transaction_status TEXT NOT NULL
                CHECK (transaction_status IN ('PENDING','POSTED','REVERSED','DECLINED')),
            counterparty_name TEXT, merchant_category TEXT, description TEXT,
            booked_at TEXT NOT NULL, value_date TEXT NOT NULL
        )""",
    ),
]


def migrate_schema(con: sqlite3.Connection) -> list[str]:
    """Widen the two enums subscription data needs. Idempotent."""
    applied: list[str] = []
    con.execute("PRAGMA foreign_keys = OFF")
    for table, marker, _check, create_sql in _MIGRATIONS:
        ddl = con.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone()
        if ddl is None or marker in (ddl[0] or ""):
            continue
        new_table = f"{table}__new"
        con.execute(f"DROP TABLE IF EXISTS {new_table}")
        con.execute(create_sql)
        columns = [row[1] for row in con.execute(f"PRAGMA table_info({table})")]
        column_list = ", ".join(columns)
        con.execute(f"INSERT INTO {new_table} ({column_list}) SELECT {column_list} FROM {table}")
        con.execute(f"DROP TABLE {table}")
        con.execute(f"ALTER TABLE {new_table} RENAME TO {table}")
        applied.append(table)
    con.commit()
    return applied


def billing_dates(first: date, frequency: str, until: date, cap: int = 14) -> list[date]:
    """Charge dates from ``first`` up to ``until`` (capped)."""
    step = {"MONTHLY": 1, "YEARLY": 12, "ANNUAL": 12, "WEEKLY": 0}.get(frequency, 1)
    out: list[date] = []
    current = first
    if frequency == "WEEKLY":
        while current <= until and len(out) < cap:
            out.append(current)
            current += timedelta(days=7)
        return out
    while current <= until and len(out) < cap:
        out.append(current)
        current = add_months(current, step)
    return out


def next_renewal(first: date, frequency: str, status: str, cancel: date | None) -> date | None:
    if status == "CANCELLED":
        return None
    dates = billing_dates(first, frequency, TODAY, cap=10_000)
    upcoming = [d for d in dates if d > TODAY]
    if upcoming:
        return upcoming[0]
    step = 12 if frequency in {"ANNUAL", "YEARLY"} else 1
    nxt = add_months(dates[-1] if dates else first, step)
    return nxt if status == "ACTIVE" else None


def build_subscription_rows() -> list[tuple]:
    rows = []
    for sub_id, customer_id, account_id, card_id, merchant, category, amount, \
            frequency, status, first, cancel in SUBSCRIPTIONS:
        mandate_id = MANDATES.get(sub_id, (None,))[0]
        detected = first.isoformat()
        cancelled_at = cancel.isoformat() if cancel and status == "CANCELLED" else None
        nxt = next_renewal(first, frequency, status, cancel)
        rows.append(
            (
                sub_id, customer_id, account_id, card_id, mandate_id, merchant,
                category, amount, frequency,
                nxt.isoformat() if nxt else None,
                status, detected, cancelled_at,
            )
        )
    return rows


def build_charge_rows(existing_ids: set[str]) -> tuple[list[tuple], dict[str, float]]:
    """One DEBIT per billing period, deterministic ids, balance_after filled later."""
    rows: list[tuple] = []
    totals: dict[str, float] = {}
    for sub_id, _customer, account_id, _card, merchant, category, amount, \
            frequency, status, first, cancel in SUBSCRIPTIONS:
        until = TODAY
        if status == "CANCELLED" and cancel:
            until = min(cancel, TODAY)
        elif status == "EXPIRED" and cancel:
            until = min(cancel, TODAY)
        for charge_date in billing_dates(first, frequency, until):
            txn_id = f"SUBCHG-{sub_id}-{charge_date.strftime('%Y%m%d')}"
            if txn_id in existing_ids:
                continue
            rows.append(
                (
                    txn_id,
                    account_id,
                    "DIRECT_DEBIT" if sub_id in MANDATES else "SUBSCRIPTION",
                    float(amount),
                    0.0,  # balance_after computed by caller
                    merchant,
                    "SUBSCRIPTIONS",
                    f"{merchant} {frequency.title()} subscription",
                    f"{charge_date.isoformat()} 09:00:00",
                    charge_date.isoformat(),
                )
            )
            totals[account_id] = totals.get(account_id, 0.0) + float(amount)
    return rows, totals


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="preview, no writes")
    parser.add_argument("--reset", action="store_true", help="delete seeded rows first")
    args = parser.parse_args()

    if not DB_PATH.exists():
        print(f"ERROR: {DB_PATH} not found")
        return 1

    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row

    if args.reset:
        seeded_ids = [row[0] for row in SUBSCRIPTIONS]
        placeholders = ",".join("?" for _ in seeded_ids)
        with con:
            # Give the charged money back before deleting the movements, so a
            # reset + reseed does not drift the balances.
            restored = con.execute(
                "SELECT account_id, SUM(amount) FROM account_transactions "
                "WHERE transaction_id LIKE 'SUBCHG-%' GROUP BY account_id"
            ).fetchall()
            for account_id, amount in restored:
                con.execute(
                    "UPDATE accounts SET available_balance = ROUND(available_balance + ?, 2), "
                    "ledger_balance = ROUND(ledger_balance + ?, 2) WHERE account_id = ?",
                    (float(amount or 0), float(amount or 0), account_id),
                )
            con.execute("DELETE FROM account_transactions WHERE transaction_id LIKE 'SUBCHG-%'")
            con.execute(f"DELETE FROM subscriptions WHERE subscription_id IN ({placeholders})", seeded_ids)
            con.execute(
                "DELETE FROM direct_debit_mandates WHERE mandate_id IN ('MAN002','MAN003','MAN004')"
            )
        print("Removed previously seeded subscription rows and charges (balances restored).")

    existing_txn = {r[0] for r in con.execute("SELECT transaction_id FROM account_transactions")}
    existing_subs = {r[0] for r in con.execute("SELECT subscription_id FROM subscriptions")}

    sub_rows = [row for row in build_subscription_rows() if row[0] not in existing_subs]
    charge_rows, totals = build_charge_rows(existing_txn)

    # Per-account running balance, newest last, so balance_after ends at the
    # post-charge balance and stays internally consistent.
    balances = {
        r["account_id"]: float(r["ledger_balance"])
        for r in con.execute("SELECT account_id, ledger_balance FROM accounts")
    }
    final_balance = {
        account_id: balances.get(account_id, 0.0) - total for account_id, total in totals.items()
    }
    per_account_rows: dict[str, list[tuple]] = {}
    for row in charge_rows:
        per_account_rows.setdefault(row[1], []).append(row)
    final_rows: list[tuple] = []
    for account_id, rows in per_account_rows.items():
        rows.sort(key=lambda r: r[9])
        remaining = totals.get(account_id, 0.0)
        for row in rows:
            remaining -= float(row[3])
            filled = list(row)
            filled[4] = round(final_balance[account_id] + remaining, 2)
            final_rows.append(tuple(filled))

    print(f"{'subscription':<10}{'merchant':<26}{'status':<11}{'charges':>8}")
    for row in sub_rows:
        count = sum(1 for txn in charge_rows if txn[0].startswith(f"SUBCHG-{row[0]}-"))
        print(f"{row[0]:<10}{row[5]:<26}{row[10]:<11}{count:>8}")
    print(f"New subscriptions: {len(sub_rows)} | new money movements: {len(final_rows)}")
    for account_id, total in sorted(totals.items()):
        print(f"  {account_id}: charged {total:,.2f} -> balance {balances.get(account_id, 0):,.2f} -> {final_balance[account_id]:,.2f}")

    if args.dry_run:
        con.close()
        print("Dry run - no changes written.")
        return 0

    if not sub_rows and not final_rows:
        con.close()
        print("Nothing to do (already seeded).")
        return 0

    if not BACKUP_PATH.exists():
        shutil.copy2(DB_PATH, BACKUP_PATH)
        print(f"Backup written to {BACKUP_PATH}")

    migrated = migrate_schema(con)
    if migrated:
        print(f"Schema widened for: {', '.join(migrated)}")

    with con:
        # Mandates first (subscriptions reference them).
        for sub_id, (mandate_id, merchant, maximum, status) in MANDATES.items():
            row = next((r for r in SUBSCRIPTIONS if r[0] == sub_id), None)
            if not row:
                continue
            account_id = row[2]
            first = row[9]
            cancel = row[10]
            con.execute(
                INSERT_MANDATE,
                (
                    mandate_id, account_id, merchant, f"REF-{mandate_id}", maximum,
                    status, first.isoformat(),
                    (cancel or add_months(first, 60)).isoformat(),
                    cancel.isoformat() if status == "CANCELLED" and cancel else None,
                ),
            )
        for row in sub_rows:
            con.execute(INSERT_SUB, row)
        for row in final_rows:
            con.execute(INSERT_TXN, row)
        # Reflect the charges in the account balances.
        for account_id, total in totals.items():
            con.execute(
                "UPDATE accounts SET available_balance = ROUND(available_balance - ?, 2), "
                "ledger_balance = ROUND(ledger_balance - ?, 2) WHERE account_id = ?",
                (total, total, account_id),
            )

    con.close()
    print(f"Seeded {len(sub_rows)} subscriptions and {len(final_rows)} money movements.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
