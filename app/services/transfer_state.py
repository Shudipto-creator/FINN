"""Durable state for the chat transfer flow.

Replaces the module-level dicts that used to live in
``app/routers/banking_agent.py`` (``_PENDING_FINN_CONFIRMATIONS``,
``_PENDING_TRANSFER_APPROVALS``, ``_FINN_TRANSFER_MFA_OWNERS``).  Those were
process-lifetime only: a restart silently dropped a user's half-finished
transfer, and two workers each held their own copy.  The rows here live in the
application database, so pending state survives restarts and is shared by
every worker.

Every function takes an explicit :class:`sqlalchemy.orm.Session` so it works
unchanged against the app database and against a test's in-memory session.
Expiry and single-use semantics are enforced *inside* the lookups: a caller
never sees an expired or already-consumed row.

Timestamps are stored as naive UTC (SQLite drops tzinfo on round-trip) and
compared as such; :class:`datetime.datetime` values returned to callers carry
``tzinfo=utc`` again so router-level comparisons stay aware-safe.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from sqlalchemy.orm import Session

from app import models

#: The gate package's challenge record shape (mirrors banking_agent.gate.mfa).
#: Imported lazily inside DbChallengeStore so importing this module does not
#: require the banking-agent package on sys.path (the router arranges that).


def _utcnow() -> datetime:
    """Naive UTC now — the storage/comparison form for these tables."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _to_aware(value: Optional[datetime]) -> Optional[datetime]:
    return value.replace(tzinfo=timezone.utc) if value is not None else None


# ---------------------------------------------------------------------------
# Yellow-tier transfer confirmations
# ---------------------------------------------------------------------------


def create_transfer_confirmation(
    db: Session,
    *,
    user_id: str,
    recipient_customer_id: str,
    source_account_id: str,
    amount: float,
    destination_account_number: str,
    recipient_name: str,
    ttl_seconds: int,
    confirmation_id: str,
) -> models.TransferConfirmation:
    """Record a transfer awaiting the user's confirmation."""
    now = _utcnow()
    row = models.TransferConfirmation(
        confirmation_id=confirmation_id,
        user_id=user_id,
        recipient_customer_id=recipient_customer_id,
        source_account_id=source_account_id,
        amount=amount,
        destination_account_number=destination_account_number,
        recipient_name=recipient_name,
        created_at=now,
        expires_at=now + _seconds(ttl_seconds),
        consumed_at=None,
    )
    db.add(row)
    db.commit()
    return row


def get_pending_confirmation(
    db: Session, user_id: str, confirmation_id: str
) -> Optional[models.TransferConfirmation]:
    """The live confirmation, or None when missing / expired / consumed."""
    if not confirmation_id:
        return None
    row = (
        db.query(models.TransferConfirmation)
        .filter(
            models.TransferConfirmation.confirmation_id == confirmation_id,
            models.TransferConfirmation.user_id == user_id,
        )
        .first()
    )
    if row is None or row.consumed_at is not None:
        return None
    if row.expires_at <= _utcnow():
        return None
    return row


def consume_transfer_confirmation(db: Session, row: models.TransferConfirmation) -> None:
    """Mark a confirmation single-use; replays then see it as gone."""
    row.consumed_at = _utcnow()
    db.commit()


# ---------------------------------------------------------------------------
# Transfer approvals (the human release after prepare)
# ---------------------------------------------------------------------------


def create_transfer_approval(
    db: Session,
    *,
    user_id: str,
    intent_id: str,
    approval_id: str,
    mode: str,
    ttl_seconds: int,
) -> models.TransferApproval:
    now = _utcnow()
    row = models.TransferApproval(
        user_id=user_id,
        intent_id=intent_id,
        approval_id=approval_id,
        mode=mode,
        created_at=now,
        expires_at=now + _seconds(ttl_seconds),
        consumed_at=None,
    )
    db.add(row)
    db.commit()
    return row


def get_pending_approval(
    db: Session, user_id: str, intent_id: str
) -> Optional[models.TransferApproval]:
    row = (
        db.query(models.TransferApproval)
        .filter(
            models.TransferApproval.user_id == user_id,
            models.TransferApproval.intent_id == intent_id,
        )
        .first()
    )
    if row is None or row.consumed_at is not None:
        return None
    if row.expires_at <= _utcnow():
        return None
    return row


def consume_transfer_approval(db: Session, row: models.TransferApproval) -> None:
    row.consumed_at = _utcnow()
    db.commit()


# ---------------------------------------------------------------------------
# Housekeeping
# ---------------------------------------------------------------------------


def purge_expired_state(db: Session) -> int:
    """Drop expired confirmations / approvals / challenges. Returns rows purged."""
    now = _utcnow()
    purged = 0
    for model in (
        models.TransferConfirmation,
        models.TransferApproval,
        models.MfaChallenge,
    ):
        result = (
            db.query(model)
            .filter(model.expires_at <= now)  # type: ignore[attr-defined]
            .delete(synchronize_session=False)
        )
        purged += int(result or 0)
    if purged:
        db.commit()
    return purged


def _seconds(ttl_seconds: int):
    from datetime import timedelta

    return timedelta(seconds=ttl_seconds)


# ---------------------------------------------------------------------------
# DB-backed challenge store for SmsCodeMfa (banking_agent.gate.mfa)
# ---------------------------------------------------------------------------


class DbChallengeStore:
    """A ``ChallengeStore`` backed by the ``mfa_challenges`` table.

    ``session_factory`` defaults to the app database; tests may pass their own.
    Only hashed codes are stored (the gate hashes before calling ``put``).
    """

    def __init__(self, session_factory=None) -> None:
        if session_factory is None:
            from app.database import SessionLocal

            session_factory = SessionLocal
        self._session_factory = session_factory

    def get(self, challenge_id: str):
        from banking_agent.gate.mfa import _Challenge

        db = self._session_factory()
        try:
            row = (
                db.query(models.MfaChallenge)
                .filter(models.MfaChallenge.challenge_id == challenge_id)
                .first()
            )
            if row is None or row.consumed_at is not None:
                return None
            return _Challenge(
                subject=row.subject,
                purpose=row.purpose or "",
                code_hash=row.code_hash,
                expires_at=_to_aware(row.expires_at),
                attempts_left=row.attempts_left,
                context=dict(row.context or {}),
            )
        finally:
            db.close()

    def put(self, challenge_id: str, challenge) -> None:
        db = self._session_factory()
        try:
            row = (
                db.query(models.MfaChallenge)
                .filter(models.MfaChallenge.challenge_id == challenge_id)
                .first()
            )
            if row is None:
                row = models.MfaChallenge(
                    challenge_id=challenge_id,
                    subject=challenge.subject,
                    purpose=challenge.purpose,
                    code_hash=challenge.code_hash,
                    attempts_left=challenge.attempts_left,
                    context=dict(challenge.context or {}),
                    created_at=_utcnow(),
                    expires_at=_aware_to_naive(challenge.expires_at),
                    consumed_at=None,
                )
                db.add(row)
            else:
                row.attempts_left = challenge.attempts_left
                row.context = dict(challenge.context or {})
            db.commit()
        finally:
            db.close()

    def delete(self, challenge_id: str) -> None:
        """Burn a challenge (single-use consumption, expiry, or max attempts).

        Idempotent: deleting an unknown or already-consumed row is a no-op.
        """
        db = self._session_factory()
        try:
            row = (
                db.query(models.MfaChallenge)
                .filter(models.MfaChallenge.challenge_id == challenge_id)
                .first()
            )
            if row is not None and row.consumed_at is None:
                row.consumed_at = _utcnow()
                db.commit()
        finally:
            db.close()


def _aware_to_naive(value: datetime) -> datetime:
    return value.astimezone(timezone.utc).replace(tzinfo=None)
