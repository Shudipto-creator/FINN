"""Multi-factor verification for Red-tier operations.

okgate deliberately has no MFA, so this is where Track 2's "strong
verification — facial recognition, an SMS code, or a USB security token" is
implemented. It runs *before* the tool call reaches the proxy, so a refused
verification means the call never exists.

``SmsCodeMfa`` is a working one-time-code verifier: a 6-digit code, a short
TTL, a bounded number of attempts, and single use. It is transport-agnostic —
the code is handed to a ``deliver`` callback, which in production is your SMS
gateway or push channel and in a demo is a print. It is **not** a real SMS
integration; see the known-risks section of the report.

Challenge storage is pluggable (``ChallengeStore``): the default keeps
challenges in process memory, while the application layer can persist them in
the database so a pending verification survives a restart and is visible to
every worker. Either way only a *hash* of the code is ever stored — the
plaintext exists solely in the out-of-band ``deliver`` call.
"""

from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional, Protocol
from uuid import uuid4


class MfaVerifier(Protocol):
    """Anything that can pose a challenge and check the answer."""

    async def challenge(
        self,
        *,
        subject: str,
        purpose: str,
        context: Optional[dict] = None,
    ) -> str:
        """Start a verification and return its id. Delivers the code out of band.

        ``context`` is opaque caller state (e.g. which confirmation flow the
        challenge belongs to); it is stored with the challenge and returned
        unchanged by :meth:`peek`.
        """
        ...

    async def verify(self, *, challenge_id: str, code: str) -> bool:
        """Consume `code` against `challenge_id`. True only once, only if valid."""
        ...


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _code_hash(challenge_id: str, code: str) -> str:
    """Hash the code with its challenge id (no plaintext at rest)."""
    return hashlib.sha256(f"{challenge_id}:{code}".encode("utf-8")).hexdigest()


@dataclass
class _Challenge:
    subject: str
    purpose: str
    code_hash: str
    expires_at: datetime
    attempts_left: int
    context: dict = field(default_factory=dict)


class ChallengeStore(Protocol):
    """Persistence seam for challenges.

    ``get`` must return ``None`` for unknown *or* already-consumed challenges;
    ``delete`` must be idempotent (it is called for expiry, burn-after-max-
    attempts and single-use consumption).
    """

    def get(self, challenge_id: str) -> Optional[_Challenge]: ...

    def put(self, challenge_id: str, challenge: _Challenge) -> None: ...

    def delete(self, challenge_id: str) -> None: ...


class InMemoryChallengeStore:
    """Process-local store; fine for demos and tests, lost on restart."""

    def __init__(self) -> None:
        self._items: dict[str, _Challenge] = {}

    def get(self, challenge_id: str) -> Optional[_Challenge]:
        return self._items.get(challenge_id)

    def put(self, challenge_id: str, challenge: _Challenge) -> None:
        self._items[challenge_id] = challenge

    def delete(self, challenge_id: str) -> None:
        self._items.pop(challenge_id, None)


class SmsCodeMfa:
    """One-time codes with a TTL, an attempt limit, and single use.

    ``deliver`` is the only seam to the outside world: it receives
    ``(subject, challenge_id, code)`` and is responsible for getting the code
    to the human. The default prints it, which is what a demo needs and a
    production deployment must replace.

    ``store`` decides where challenge state lives (see :class:`ChallengeStore`).
    """

    def __init__(
        self,
        *,
        deliver: Optional[Callable[[str, str, str], None]] = None,
        ttl: timedelta = timedelta(minutes=2),
        max_attempts: int = 3,
        code_length: int = 6,
        clock: Callable[[], datetime] = _utcnow,
        store: Optional[ChallengeStore] = None,
    ) -> None:
        self._deliver = deliver or (
            lambda subject, challenge_id, code: print(
                f"[MFA] code for {subject} ({challenge_id}): {code}"
            )
        )
        self._ttl = ttl
        self._max_attempts = max_attempts
        self._code_length = code_length
        self._now = clock
        self._store = store or InMemoryChallengeStore()

    async def challenge(
        self,
        *,
        subject: str,
        purpose: str,
        context: Optional[dict] = None,
    ) -> str:
        challenge_id = f"mfa_{uuid4().hex[:12]}"
        code = "".join(secrets.choice("0123456789") for _ in range(self._code_length))
        self._store.put(
            challenge_id,
            _Challenge(
                subject=subject,
                purpose=purpose,
                code_hash=_code_hash(challenge_id, code),
                expires_at=self._now() + self._ttl,
                attempts_left=self._max_attempts,
                context=dict(context or {}),
            ),
        )
        self._deliver(subject, challenge_id, code)
        return challenge_id

    def peek(self, challenge_id: str) -> Optional[_Challenge]:
        """Read a challenge without consuming it (ownership / binding checks)."""
        return self._store.get(challenge_id)

    async def verify(self, *, challenge_id: str, code: str) -> bool:
        challenge = self._store.get(challenge_id)
        if challenge is None:
            return False
        if self._now() >= challenge.expires_at:
            # Expired: burn it so a stale code can never be replayed.
            self._store.delete(challenge_id)
            return False

        challenge.attempts_left -= 1
        if challenge.attempts_left <= 0:
            self._store.delete(challenge_id)
        else:
            self._store.put(challenge_id, challenge)

        digest = _code_hash(challenge_id, code or "")
        if not secrets.compare_digest(challenge.code_hash, digest):
            return False

        # Single use: a verified challenge is consumed.
        self._store.delete(challenge_id)
        return True
