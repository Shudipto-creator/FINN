"""Enrich the FINN demo database with realistic posted transactions.

The repository ships `data/finndb.sqlite` with only 31 transactions spread
across 12 accounts; several customers have zero. That makes the banking
dashboard, spending charts and CFO insights look empty even when every
service is healthy. This script tops every active account up to a target
number of transactions using deterministic, idempotent rows.

Usage (from the repository root):
    python scripts/seed_demo_transactions.py              # top up to 14/account
    python scripts/seed_demo_transactions.py --target 25
    python scripts/seed_demo_transactions.py --dry-run   # preview, no writes

A one-time backup is written to data/finndb.sqlite.bak before the first run.
Re-running is safe: transaction IDs are deterministic and INSERT OR IGNORE
is used, so no duplicates are created.
"""

from __future__ import annotations

import argparse
import random
import shutil
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
DB_PATH = REPO / "data" / "finndb.sqlite"
BACKUP_PATH = REPO / "data" / "finndb.sqlite.bak"

# (transaction_type, direction, description, merchant_category, min, max)
DEBIT_TEMPLATES = [
    ("CARD_PURCHASE", "Grocery shopping", "GROCERIES", 80, 900),
    ("CARD_PURCHASE", "Restaurant and dining", "DINING", 45, 600),
    ("CARD_PURCHASE", "Metro and taxi", "TRANSPORT", 10, 220),
    ("CARD_PURCHASE", "Online shopping", "SHOPPING", 120, 1800),
    ("CARD_PURCHASE", "Electricity and water", "UTILITIES", 150, 900),
    ("CARD_PURCHASE", "Cinema and leisure", "ENTERTAINMENT", 40, 400),
    ("CASH_WITHDRAWAL", "ATM cash withdrawal", "CASH", 200, 2000),
    ("TRANSFER_OUT", "Payment to supplier", None, 500, 6000),
    ("FEE", "Account service fee", "FEES", 10, 60),
]
CREDIT_TEMPLATES = [
    ("TRANSFER_IN", "Customer payment received", None, 800, 12000),
    ("TRANSFER_IN", "Salary credit", None, 3000, 18000),
    ("INTEREST", "Monthly interest", "INTEREST", 5, 120),
]

INSERT_SQL = """
INSERT OR IGNORE INTO account_transactions (
    transaction_id, account_id, transfer_id, transaction_type, direction,
    amount, currency_code, balance_after, transaction_status,
    counterparty_name, merchant_category, description, booked_at, value_date
) VALUES (?, ?, NULL, ?, ?, ?, ?, ?, 'POSTED', ?, ?, ?, ?, ?)
"""


def build_rows(account_id: str, currency: str, balance: float, existing: int,
               target: int, today: datetime) -> list[tuple]:
    rng = random.Random(f"cashflow-demo-{account_id}")
    rows = []
    for index in range(max(0, target - existing)):
        # Spread across the last 180 days so "this month", "last month" and
        # "this year" all have data, with recent entries appearing first.
        days_ago = (index * 13 + rng.randint(0, 6)) % 180
        booked = today - timedelta(days=days_ago, hours=rng.randint(0, 12),
                                   minutes=rng.randint(0, 59))
        credit = index % 5 == 0
        template = rng.choice(CREDIT_TEMPLATES if credit else DEBIT_TEMPLATES)
        kind, description, category, low, high = template
        amount = round(rng.uniform(low, high), 2)
        counterparty = (
            rng.choice(["Liu Yang", "Wang Fang", "Chen Jie", "Zhao Lin",
                        "Sun Mei", "Nova Supplies Ltd", "Payroll Office"])
            if kind.startswith("TRANSFER") or kind == "INTEREST" else None
        )
        date_text = booked.strftime("%Y-%m-%d")
        rows.append((
            f"SEEDED-{account_id}-{index:03d}",
            account_id,
            kind,
            "CREDIT" if credit else "DEBIT",
            amount,
            currency,
            round(balance, 2),
            counterparty,
            category,
            description,
            booked.strftime("%Y-%m-%d %H:%M:%S"),
            date_text,
        ))
    return rows


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", type=int, default=14,
                        help="minimum transactions per active account (default 14)")
    parser.add_argument("--dry-run", action="store_true",
                        help="show what would be inserted without writing")
    args = parser.parse_args()

    if not DB_PATH.exists():
        print(f"ERROR: {DB_PATH} not found")
        return 1

    con = sqlite3.connect(DB_PATH)
    accounts = con.execute(
        """SELECT a.account_id, a.currency_code, a.ledger_balance,
                  COUNT(t.transaction_id)
           FROM accounts a
           LEFT JOIN account_transactions t ON t.account_id = a.account_id
           WHERE a.account_status = 'ACTIVE'
           GROUP BY a.account_id, a.currency_code, a.ledger_balance
           ORDER BY a.account_id"""
    ).fetchall()

    today = datetime.now()
    all_rows: list[tuple] = []
    print(f"{'account':<10}{'existing':>10}{'adding':>9}{'total':>8}")
    for account_id, currency, balance, existing in accounts:
        rows = build_rows(account_id, currency, float(balance or 0), existing,
                          args.target, today)
        all_rows.extend(rows)
        print(f"{account_id:<10}{existing:>10}{len(rows):>9}{existing + len(rows):>8}")
    print(f"Total new rows: {len(all_rows)}")

    if args.dry_run:
        con.close()
        print("Dry run - no changes written.")
        return 0
    if not all_rows:
        con.close()
        print("Nothing to do.")
        return 0

    if not BACKUP_PATH.exists():
        shutil.copy2(DB_PATH, BACKUP_PATH)
        print(f"Backup written to {BACKUP_PATH}")

    with con:
        con.executemany(INSERT_SQL, all_rows)
    con.close()
    print(f"Seeded {len(all_rows)} transactions into {DB_PATH.name}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
