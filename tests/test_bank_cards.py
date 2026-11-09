"""Bank card data for the Home page card face.

The card face must show real issued-card facts (last four, holder, expiry,
status) — never invented digits. These tests pin down that cards are scoped to
the authenticated user's FINN customer and that the demo-data payload carries
them to the client.
"""

from __future__ import annotations

import asyncio
import sqlite3

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import models
from app.database import Base
from app.routers import banking_agent
from app.services import finn_bank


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


def _user(db, email="cards@example.com"):
    user = models.User(email=email, password_hash="x", company_name="Card Holder")
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


@pytest.fixture()
def finn_db(tmp_path, monkeypatch):
    """Two customers, each with one card on its own account."""
    path = tmp_path / "finndb.sqlite"
    con = sqlite3.connect(path)
    con.executescript(
        """
        CREATE TABLE customers (
            customer_id TEXT PRIMARY KEY, customer_number TEXT, legal_name TEXT,
            date_of_birth TEXT, national_id_masked TEXT, residency_country TEXT,
            tax_residency_country TEXT, kyc_status TEXT, customer_status TEXT,
            created_at TEXT, updated_at TEXT);
        CREATE TABLE accounts (
            account_id TEXT PRIMARY KEY, account_number TEXT, account_type TEXT,
            product_name TEXT, currency_code TEXT, account_status TEXT, opened_at TEXT,
            closed_at TEXT, overdraft_limit NUMERIC, available_balance NUMERIC,
            ledger_balance NUMERIC);
        CREATE TABLE account_holders (
            account_id TEXT, customer_id TEXT, holder_role TEXT);
        CREATE TABLE cards (
            card_id TEXT PRIMARY KEY, account_id TEXT, cardholder_customer_id TEXT,
            card_token TEXT, last_four TEXT, card_type TEXT, form_factor TEXT,
            card_status TEXT, issued_at TEXT, expires_on TEXT, activated_at TEXT,
            daily_purchase_limit NUMERIC, daily_cash_limit NUMERIC);
        CREATE TABLE account_transactions (
            transaction_id TEXT PRIMARY KEY, account_id TEXT, amount NUMERIC,
            currency_code TEXT, direction TEXT, booked_at TEXT, value_date TEXT,
            description TEXT, transaction_type TEXT, merchant_category TEXT,
            transaction_status TEXT);
        """
    )
    con.executescript(
        """
        INSERT INTO customers (customer_id, legal_name, kyc_status, customer_status)
            VALUES ('CUS900','Zhao Lin','VERIFIED','ACTIVE'),
                   ('CUS901','Someone Else','VERIFIED','ACTIVE');
        INSERT INTO accounts (account_id, account_number, account_type, product_name,
                              currency_code, account_status, opened_at, available_balance,
                              ledger_balance)
            VALUES ('ACC900','6222000000000900','CURRENT','Everyday Current','CNY','ACTIVE',
                    '2024-01-01', 8420.5, 8500.5),
                   ('ACC901','6222000000000901','CURRENT','Their Current','CNY','ACTIVE',
                    '2024-01-01', 100, 100);
        INSERT INTO account_holders VALUES
            ('ACC900','CUS900','PRIMARY'), ('ACC901','CUS901','PRIMARY');
        INSERT INTO cards VALUES
            ('CARD900','ACC900','CUS900','TOK-900','1006','DEBIT','PHYSICAL','ACTIVE',
             '2025-01-01','2029-12-31','2025-01-02',50000,5000),
            ('CARD901','ACC901','CUS901','TOK-901','7777','DEBIT','PHYSICAL','ACTIVE',
             '2025-01-01','2030-06-30','2025-01-02',50000,5000);
        """
    )
    con.commit()
    con.close()
    monkeypatch.setattr(finn_bank, "DB_PATH", path)
    monkeypatch.setattr(finn_bank, "customer_id_for", lambda _user: "CUS900")
    return path


def test_cards_for_returns_only_the_linked_customers_cards(finn_db, db):
    user = _user(db)
    result = finn_bank.cards_for(user)

    assert result["customer_id"] == "CUS900"
    assert [item["card_id"] for item in result["items"]] == ["CARD900"]
    card = result["items"][0]
    assert card["last_four"] == "1006"
    # Holder must be the account creator ("Card Holder"), NOT the sandbox
    # persona seeded on the customer record ("Zhao Lin").
    assert card["holder_name"] == "Card Holder"
    assert card["holder_name"] != "Zhao Lin"
    assert card["expires_on"] == "2029-12-31"
    assert card["card_type"] == "DEBIT"
    assert card["form_factor"] == "PHYSICAL"
    assert card["card_status"] == "ACTIVE"
    assert card["currency"] == "CNY"
    assert card["daily_purchase_limit"] == 50000.0
    # The sandbox stores no PAN — nothing beyond last_four may leak.
    assert "card_token" not in card


def test_cards_for_never_returns_another_customers_card(finn_db, db):
    user = _user(db, email="other-cards@example.com")
    result = finn_bank.cards_for(user)
    assert all(item["card_id"] != "CARD901" for item in result["items"])
    assert all(item["last_four"] != "7777" for item in result["items"])


def test_demo_data_endpoint_includes_cards(finn_db, db):
    user = _user(db, email="demo-cards@example.com")
    payload = asyncio.run(banking_agent.demo_bank_data(count=5, user=user))

    assert payload["source"] == "finn"
    assert payload["cards"]["items"][0]["last_four"] == "1006"
    assert payload["cards"]["items"][0]["holder_name"] == "Card Holder"
    assert payload["accounts"]["items"][0]["id"] == "ACC900"


def test_holder_name_falls_back_to_bank_record_only_when_profile_has_no_name(finn_db, db):
    user = models.User(email="nameless@example.com", password_hash="x", company_name="")
    db.add(user)
    db.commit()
    db.refresh(user)

    result = finn_bank.cards_for(user)
    assert result["items"][0]["holder_name"] == "Zhao Lin"
