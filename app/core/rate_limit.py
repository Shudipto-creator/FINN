"""In-process sliding-window rate limiting.

Zero third-party dependencies: a per-key deque of request timestamps guarded
by a lock. This is deliberately process-local — for multi-worker deployments
put a shared limiter (Redis, the ingress) in front; this one exists so a
single-worker demo cannot be driven into unbounded MFA / transfer churn.

Usage as a FastAPI dependency::

    @router.post("/agent/chat")
    async def agent_chat(..., _rl: None = Depends(chat_rate_limit)):
        ...
"""

from __future__ import annotations

import time
from collections import defaultdict, deque
from threading import Lock

from fastapi import Depends, HTTPException, Request, status

from app.config import get_settings
from app.dependencies import get_current_user

_WINDOW_SECONDS = 60.0
_events: dict[str, deque[float]] = defaultdict(deque)
_lock = Lock()


def _client_key(request: Request, user) -> str:
    """Prefer the authenticated user; fall back to the client IP."""
    if user is not None and getattr(user, "user_id", None):
        return f"user:{user.user_id}"
    client = request.client.host if request.client else "unknown"
    return f"ip:{client}"


def _hit(key: str, limit: int) -> None:
    now = time.monotonic()
    with _lock:
        bucket = _events[key]
        while bucket and bucket[0] <= now - _WINDOW_SECONDS:
            bucket.popleft()
        if len(bucket) >= limit:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Too many requests. Please slow down and try again shortly.",
            )
        bucket.append(now)


def chat_rate_limit(
    request: Request,
    user=Depends(get_current_user),
) -> None:
    _hit(f"chat:{_client_key(request, user)}", get_settings().rate_limit_chat_per_minute)


def transfer_rate_limit(
    request: Request,
    user=Depends(get_current_user),
) -> None:
    _hit(f"transfer:{_client_key(request, user)}", get_settings().rate_limit_transfer_per_minute)
