"""Subscription cancellation: data safety, state machine, API and chat flow.

The cancellation path changes real rows (subscription status, the linked
direct-debit mandate, and the audit log), so these tests pin down four things:
who may cancel, which states may be cancelled, what the UI/API reports, and the
two-step confirmation the chat requires before anything is written.
"""

from __future__ import annotations

import asyncio
import sqlite3

import pytest
from fastapi import HTTPException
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


@pytest.fixture(autouse=True)
def _no_live_generative_reply(monkeypatch):
    """Chat tests must exercise deterministic routing, never a live model."""
    monkeypatch.setattr(banking_agent, "generate_cfo_reply", lambda *a, **k: None)


def _user(db, email="cancel@example.com"):
    user = models.User(email=email, password_hash="x", company_name=email)
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


@pytest.fixture()
def finn_db(tmp_path, monkeypatch):
    """Minimal FINN sandbox: one customer with five subscriptions."""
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
        CREATE TABLE direct_debit_mandates (
            mandate_id TEXT PRIMARY KEY, account_id TEXT, merchant_name TEXT,
            mandate_reference TEXT, maximum_amount NUMERIC, currency_code TEXT,
            mandate_status TEXT, valid_from TEXT, valid_to TEXT, cancelled_at TEXT);
        CREATE TABLE subscriptions (
            subscription_id TEXT PRIMARY KEY, customer_id TEXT, account_id TEXT,
            card_id TEXT, mandate_id TEXT, merchant_name TEXT, category TEXT,
            typical_amount NUMERIC, currency_code TEXT, billing_frequency TEXT,
            next_renewal_date TEXT, subscription_status TEXT, detected_at TEXT,
            cancelled_at TEXT);
        CREATE TABLE audit_logs (
            audit_id TEXT PRIMARY KEY, customer_id TEXT, operation_id TEXT,
            transfer_id TEXT, event_type TEXT, actor_type TEXT, outcome TEXT,
            event_at TEXT, details TEXT);
        """
    )
    con.executescript(
        """
        INSERT INTO customers (customer_id, legal_name, kyc_status, customer_status)
            VALUES ('CUS900','Gym Owner','VERIFIED','ACTIVE'),
                   ('CUS901','Other Owner','VERIFIED','ACTIVE');
        INSERT INTO accounts (account_id, account_number, account_type, product_name,
                              currency_code, account_status, opened_at, available_balance,
                              ledger_balance)
            VALUES ('ACC900','6222000000000900','CURRENT','Everyday Current','CNY','ACTIVE',
                    '2024-01-01', 5000, 5000);
        INSERT INTO direct_debit_mandates VALUES
            ('MAN900','ACC900','Netflix','MAND-900',500,'CNY','ACTIVE','2025-01-01',NULL,NULL);
        INSERT INTO subscriptions VALUES
            ('SUB900','CUS900','ACC900',NULL,'MAN900','Netflix','Entertainment',68,'CNY',
             'MONTHLY','2027-01-12','ACTIVE','2026-01-01',NULL),
            ('SUB901','CUS900','ACC900',NULL,NULL,'Pure Fitness Gym','Health & Fitness',299,'CNY',
             'MONTHLY','2027-01-20','ACTIVE','2026-01-01',NULL),
            ('SUB902','CUS900','ACC900',NULL,NULL,'City Gym','Health & Fitness',150,'CNY',
             'MONTHLY','2027-02-02','ACTIVE','2026-01-01',NULL),
            ('SUB903','CUS900','ACC900',NULL,NULL,'iQIYI VIP','Entertainment',25,'CNY',
             'MONTHLY',NULL,'CANCELLED','2026-01-01','2026-09-15'),
            ('SUB904','CUS901','ACC900',NULL,NULL,'Not Yours','Software',10,'CNY',
             'MONTHLY','2027-01-01','ACTIVE','2026-01-01',NULL),
            ('SUB905','CUS900','ACC900',NULL,NULL,'Old News','Media',12,'CNY',
             'MONTHLY',NULL,'EXPIRED','2026-01-01',NULL);
        """
    )
    con.commit()
    con.close()
    monkeypatch.setattr(finn_bank, "DB_PATH", path)
    monkeypatch.setattr(finn_bank, "customer_id_for", lambda _user: "CUS900")
    return path


def _row(path, sql, params=()):
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    try:
        return con.execute(sql, params).fetchall()
    finally:
        con.close()


def _chat(db, user, message, conversation_id="conv-cancel"):
    return asyncio.run(
        banking_agent.agent_chat(
            banking_agent.AgentChatRequest(message=message, conversation_id=conversation_id),
            user,
            db,
        )
    )


# ----------------------------------------------------------------------
# Merchant matching
# ----------------------------------------------------------------------

def test_matching_ignores_filler_words():
    items = [
        {"subscription_id": "SUB900", "merchant": "Netflix", "status": "ACTIVE"},
        {"subscription_id": "SUB901", "merchant": "Pure Fitness Gym", "status": "ACTIVE"},
    ]
    assert [i["subscription_id"] for i in finn_bank.match_subscriptions(
        items, "please cancel my Netflix subscription now"
    )] == ["SUB900"]


def test_matching_reports_ambiguity_instead_of_guessing():
    items = [
        {"subscription_id": "SUB901", "merchant": "Pure Fitness Gym", "status": "ACTIVE"},
        {"subscription_id": "SUB902", "merchant": "City Gym", "status": "ACTIVE"},
    ]
    matches = finn_bank.match_subscriptions(items, "cancel the gym subscription")
    assert {item["subscription_id"] for item in matches} == {"SUB901", "SUB902"}


def test_matching_requires_every_meaningful_token():
    items = [{"subscription_id": "SUB900", "merchant": "Netflix", "status": "ACTIVE"}]
    assert finn_bank.match_subscriptions(items, "cancel Spotify") == []


# ----------------------------------------------------------------------
# Service behaviour
# ----------------------------------------------------------------------

def test_cancel_updates_subscription_mandate_and_audit(db, finn_db):
    user = _user(db)

    result = finn_bank.cancel_subscription(user, "SUB900", reason="too expensive")

    assert result["status"] == "CANCELLED"
    assert result["already_cancelled"] is False
    assert result["mandate_cancelled"] is True
    assert result["cancelled_at"]

    sub = _row(finn_db, "SELECT subscription_status, cancelled_at FROM subscriptions WHERE subscription_id='SUB900'")[0]
    assert sub["subscription_status"] == "CANCELLED"
    assert sub["cancelled_at"]

    mandate = _row(finn_db, "SELECT mandate_status, cancelled_at FROM direct_debit_mandates WHERE mandate_id='MAN900'")[0]
    assert mandate["mandate_status"] == "CANCELLED"
    assert mandate["cancelled_at"]

    audit = _row(finn_db, "SELECT * FROM audit_logs WHERE event_type='SUBSCRIPTION_CANCELLED'")
    assert len(audit) == 1
    assert audit[0]["actor_type"] == "CUSTOMER"
    assert "Netflix" in audit[0]["details"]
    assert "too expensive" in audit[0]["details"]


def test_cancel_removes_cost_from_the_monthly_total(db, finn_db):
    user = _user(db)
    before = finn_bank.subscriptions_for(user)["summary"]["monthly_recurring"]

    result = finn_bank.cancel_subscription(user, "SUB900")

    # Netflix was 68/month; the remaining actives are 299 + 150.
    assert result["summary"]["monthly_recurring"] == pytest.approx(before - 68)
    assert result["summary"]["active"] == 2
    assert result["summary"]["cancelled"] == 2


def test_cancel_is_idempotent(db, finn_db):
    user = _user(db)
    first = finn_bank.cancel_subscription(user, "SUB900")
    second = finn_bank.cancel_subscription(user, "SUB900")

    assert first["already_cancelled"] is False
    assert second["already_cancelled"] is True
    assert second["status"] == "CANCELLED"
    # Only one audit row: the second call changed nothing.
    assert len(_row(finn_db, "SELECT audit_id FROM audit_logs")) == 1


def test_cancel_rejects_another_customers_subscription(db, finn_db):
    user = _user(db)
    with pytest.raises(HTTPException) as excinfo:
        finn_bank.cancel_subscription(user, "SUB904")

    assert excinfo.value.status_code == 404
    row = _row(finn_db, "SELECT subscription_status FROM subscriptions WHERE subscription_id='SUB904'")[0]
    assert row["subscription_status"] == "ACTIVE"  # untouched


def test_cancel_rejects_expired_subscription(db, finn_db):
    user = _user(db)
    with pytest.raises(HTTPException) as excinfo:
        finn_bank.cancel_subscription(user, "SUB905")

    assert excinfo.value.status_code == 409


def test_cancel_unknown_id_is_404(db, finn_db):
    user = _user(db)
    with pytest.raises(HTTPException) as excinfo:
        finn_bank.cancel_subscription(user, "SUB-DOES-NOT-EXIST")
    assert excinfo.value.status_code == 404


# ----------------------------------------------------------------------
# REST endpoint
# ----------------------------------------------------------------------

def test_cancel_endpoint_returns_updated_subscription_and_summary(db, finn_db):
    user = _user(db)
    payload = asyncio.run(
        banking_agent.cancel_subscription("SUB900", None, user)
    )

    assert payload["cancelled"] is True
    assert payload["source"] == "finn"
    assert payload["subscription"]["status"] == "CANCELLED"
    assert payload["summary"]["active"] == 2


def test_cancel_endpoint_rejects_a_blank_id(db, finn_db):
    user = _user(db)
    with pytest.raises(HTTPException) as excinfo:
        asyncio.run(banking_agent.cancel_subscription("   ", None, user))
    assert excinfo.value.status_code == 400


# ----------------------------------------------------------------------
# No duplicated rules: the payload carries the decisions clients render
# ----------------------------------------------------------------------

def test_subscriptions_expose_cancellable_from_the_state_machine(db, finn_db):
    user = _user(db)

    before = {item["subscription_id"]: item for item in finn_bank.subscriptions_for(user)["items"]}
    assert before["SUB900"]["cancellable"] is True

    finn_bank.cancel_subscription(user, "SUB900")

    after = {item["subscription_id"]: item for item in finn_bank.subscriptions_for(user)["items"]}
    # A cancelled row must tell the client it is no longer actionable, so the UI
    # never needs its own copy of the cancellable-state list.
    assert after["SUB900"]["cancellable"] is False
    assert after["SUB900"]["status"] == "CANCELLED"


def test_cancellable_flag_matches_what_the_service_accepts(db, finn_db):
    user = _user(db)
    flagged = [i for i in finn_bank.subscriptions_for(user)["items"] if i["cancellable"]]
    assert flagged, "the fixture must contain at least one cancellable subscription"

    for item in flagged:
        assert finn_bank.cancel_subscription(user, item["subscription_id"])["status"] == "CANCELLED"

    remaining = finn_bank.subscriptions_for(user)["items"]
    # Every row the UI would offer is now gone from the actionable set, and the
    # service agrees: it either reports the row as already cancelled or refuses
    # it as terminal. No row claims to be cancellable but is not.
    assert all(item["cancellable"] is False for item in remaining)
    for item in remaining:
        if item["status"] == "CANCELLED":
            assert finn_bank.cancel_subscription(user, item["subscription_id"])["already_cancelled"] is True
        else:
            with pytest.raises(HTTPException) as excinfo:
                finn_bank.cancel_subscription(user, item["subscription_id"])
            assert excinfo.value.status_code == 409


def test_confirmation_uses_the_currency_on_the_row():
    described = banking_agent._describe_subscription(
        {"merchant": "Figma", "amount": 15, "currency": "USD", "frequency": "MONTHLY"},
        "en",
    )
    assert described == "Figma ($15.00/mo)"
    assert "¥" not in described


def test_unknown_currency_falls_back_to_its_code():
    assert banking_agent._money(10, "CHF", "en") == "10.00 CHF"
    # No currency supplied still resolves to the sandbox default, not to an
    # empty string in front of the number.
    assert banking_agent._money(10, None, "en") == "¥10.00"


# ----------------------------------------------------------------------
# Chat flow
# ----------------------------------------------------------------------

def test_chat_requires_confirmation_before_cancelling(db, finn_db):
    user = _user(db)

    prepared = _chat(db, user, "Cancel my Netflix subscription", "conv-1")
    assert prepared.code == "CONFIRMATION_REQUIRED"
    assert prepared.operation_id == "cancel-subscription"
    assert "Netflix" in prepared.message
    assert prepared.execution["needs_confirmation"] is True
    # Nothing was written yet.
    assert _row(finn_db, "SELECT subscription_status FROM subscriptions WHERE subscription_id='SUB900'")[0][0] == "ACTIVE"

    done = _chat(db, user, "yes", "conv-1")
    assert done.code == "OK"
    assert done.operation_id == "cancel-subscription"
    assert done.execution["status"] == "CANCELLED"
    assert "Netflix" in done.message
    assert _row(finn_db, "SELECT subscription_status FROM subscriptions WHERE subscription_id='SUB900'")[0][0] == "CANCELLED"


def test_chat_can_abandon_a_pending_cancellation(db, finn_db):
    user = _user(db)
    _chat(db, user, "Cancel my Netflix subscription", "conv-2")
    aborted = _chat(db, user, "no", "conv-2")

    assert aborted.code == "SUBSCRIPTION_CANCEL_ABORTED"
    assert _row(finn_db, "SELECT subscription_status FROM subscriptions WHERE subscription_id='SUB900'")[0][0] == "ACTIVE"
    assert _row(finn_db, "SELECT audit_id FROM audit_logs") == []


def test_chat_asks_which_merchant_when_ambiguous(db, finn_db):
    user = _user(db)
    response = _chat(db, user, "Cancel my gym subscription", "conv-3")

    assert response.code == "SUBSCRIPTION_AMBIGUOUS"
    assert {c["subscription_id"] for c in response.execution["candidates"]} == {"SUB901", "SUB902"}
    assert _row(finn_db, "SELECT audit_id FROM audit_logs") == []


def test_chat_does_not_guess_when_nothing_matches(db, finn_db):
    user = _user(db)
    response = _chat(db, user, "Cancel my Spotify subscription", "conv-4")

    assert response.code == "SUBSCRIPTION_NOT_FOUND"
    assert "Netflix" in response.message  # lists what actually exists
    assert _row(finn_db, "SELECT audit_id FROM audit_logs") == []


def test_chat_cancellation_is_audited_as_an_agent_action(db, finn_db):
    user = _user(db)
    _chat(db, user, "Cancel Netflix", "conv-5")
    _chat(db, user, "confirm", "conv-5")

    audit = _row(finn_db, "SELECT actor_type, details FROM audit_logs")[0]
    assert audit["actor_type"] == "AGENT"
    assert "requested in FINN chat" in audit["details"]
    assert "netflix" in audit["details"].lower()


def test_chat_says_already_cancelled_instead_of_falling_through(db, finn_db):
    """A settled merchant must answer as cancelled, not be read as a recipient."""
    user = _user(db)
    finn_bank.cancel_subscription(user, "SUB900")
    audit_before = len(_row(finn_db, "SELECT audit_id FROM audit_logs"))

    response = _chat(db, user, "cancel Netflix", "conv-7")

    assert response.code == "SUBSCRIPTION_ALREADY_CANCELLED"
    assert "Netflix" in response.message
    assert len(_row(finn_db, "SELECT audit_id FROM audit_logs")) == audit_before


def test_chat_leaves_unrelated_cancel_requests_alone(db, finn_db):
    """'cancel my transfer' must not be treated as a subscription cancellation."""
    user = _user(db)
    response = _chat(db, user, "Cancel my transfer", "conv-6")

    assert response.operation_id != "cancel-subscription"
    assert _row(finn_db, "SELECT audit_id FROM audit_logs") == []
