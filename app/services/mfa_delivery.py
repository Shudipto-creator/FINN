"""Pluggable delivery for MFA one-time codes.

``SmsCodeMfa`` only defines the seam (``deliver(subject, challenge_id, code)``);
this module chooses the concrete carrier from settings:

- ``log`` — writes the code to a dedicated logger. Local/demo use. The code
  must never reach the application log in production, so ``log`` is refused
  when ``app_env`` is production/staging.
- ``webhook`` — POSTs JSON ``{subject, challenge_id, code}`` to
  ``mfa_webhook_url``. That endpoint is the integration point for a real
  SMS / push gateway; the gateway owns templates, throttling and delivery
  receipts.

An unknown provider raises at startup rather than silently falling back to
printing secrets.
"""

from __future__ import annotations

import logging
from typing import Callable

import httpx

from app.config import Settings

logger = logging.getLogger("app.mfa_delivery")

DeliverFn = Callable[[str, str, str], None]


def _log_deliver(subject: str, challenge_id: str, code: str) -> None:
    logger.warning("MFA code for %s (challenge %s): %s", subject, challenge_id, code)


def _webhook_deliver(url: str, timeout: float) -> DeliverFn:
    def deliver(subject: str, challenge_id: str, code: str) -> None:
        # Fail loudly: a swallowed error here means the customer is stuck with
        # a code that never arrives and no operator can see why.
        resp = httpx.post(
            url,
            json={"subject": subject, "challenge_id": challenge_id, "code": code},
            timeout=timeout,
        )
        resp.raise_for_status()

    return deliver


def build_deliver(settings: Settings) -> DeliverFn:
    """Return the ``deliver`` callback for the configured provider."""
    provider = (settings.mfa_delivery_provider or "").strip().lower()
    if provider == "log":
        if settings.app_env.lower() in {"production", "staging"}:
            raise RuntimeError(
                "MFA_DELIVERY_PROVIDER=log is not allowed in production; "
                "configure a webhook to a real SMS/push gateway."
            )
        return _log_deliver
    if provider == "webhook":
        if not settings.mfa_webhook_url:
            raise RuntimeError("MFA_WEBHOOK_URL is required when MFA_DELIVERY_PROVIDER=webhook")
        return _webhook_deliver(
            settings.mfa_webhook_url,
            float(settings.mfa_webhook_timeout_seconds),
        )
    raise RuntimeError(f"Unknown MFA_DELIVERY_PROVIDER: {settings.mfa_delivery_provider!r}")
