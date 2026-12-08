"""Per-client bearer token auth and a basic per-token rate limit."""

from __future__ import annotations

import threading
import time
from collections import defaultdict, deque
from typing import Optional

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from hub.config import BRIDGE_CLIENT_ID, get_settings, is_bridge_model

_scheme = HTTPBearer(auto_error=False)

_token_lock = threading.Lock()
_token_windows: dict[str, deque[float]] = defaultdict(deque)


class Client:
    def __init__(self, client_id: str, admin: bool = False) -> None:
        self.client_id = client_id
        self.admin = admin or client_id == "admin"

    def can_act_as(self, model: str) -> bool:
        if self.admin or self.client_id == model:
            return True
        # The shared bridge token may claim and complete as subscription-only models.
        return self.client_id == BRIDGE_CLIENT_ID and is_bridge_model(model)


def resolve_token(token: str) -> Optional[Client]:
    clients = get_settings().clients
    client_id = clients.get(token)
    if not client_id:
        return None
    return Client(client_id)


def reset_token_rate_limit() -> None:
    with _token_lock:
        _token_windows.clear()


def check_token_rate_limit(token: str) -> None:
    """Refuse a valid token that has exceeded TOKEN_RATE_LIMIT_PER_MINUTE."""
    settings = get_settings()
    limit = settings.token_rate_limit_per_minute
    if limit <= 0:
        return
    now = time.time()
    with _token_lock:
        window = _token_windows[token]
        while window and now - window[0] >= 60:
            window.popleft()
        if len(window) >= limit:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"Token rate limit of {limit} requests per minute exceeded",
            )
        window.append(now)


async def require_client(
    creds: HTTPAuthorizationCredentials | None = Depends(_scheme),
) -> Client:
    if creds is None or creds.scheme.lower() != "bearer":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing bearer token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    client = resolve_token(creds.credentials)
    if client is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    check_token_rate_limit(creds.credentials)
    return client


async def require_admin(client: Client = Depends(require_client)) -> Client:
    if not client.admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin token required",
        )
    return client
