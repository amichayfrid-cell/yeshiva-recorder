import os
import secrets
import time
from pathlib import Path
from typing import Dict, List, Optional, Set

from fastapi import Request

import config

ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "Audio8")
COOKIE_NAME = "yeshiva_session"

SESSION_TTL_SECONDS: float = 12 * 3600.0
SESSION_EXPIRY: Dict[str, float] = {}


class _SessionSet(set):
    """Set of active session tokens synchronized with SESSION_EXPIRY."""

    def clear(self) -> None:
        super().clear()
        SESSION_EXPIRY.clear()

    def discard(self, elem: str) -> None:
        super().discard(elem)
        SESSION_EXPIRY.pop(elem, None)

    def remove(self, elem: str) -> None:
        super().remove(elem)
        SESSION_EXPIRY.pop(elem, None)


ACTIVE_SESSIONS: Set[str] = _SessionSet()

# Per-IP login rate limiting: max 10 failed attempts per 5-minute window
LOGIN_MAX_ATTEMPTS: int = 10
LOGIN_WINDOW_SECONDS: float = 300.0
_LOGIN_FAILURES: Dict[str, List[float]] = {}


def prune_expired_sessions(now: Optional[float] = None) -> None:
    """Removes expired session tokens from ACTIVE_SESSIONS and SESSION_EXPIRY."""
    ts = time.time() if now is None else now
    expired = [t for t, exp in list(SESSION_EXPIRY.items()) if exp < ts or t not in ACTIVE_SESSIONS]
    for token in expired:
        SESSION_EXPIRY.pop(token, None)
        set.discard(ACTIVE_SESSIONS, token)


def create_session() -> str:
    """Creates a new session token with a 12-hour sliding TTL."""
    now = time.time()
    prune_expired_sessions(now)
    token = secrets.token_urlsafe(32)
    ACTIVE_SESSIONS.add(token)
    SESSION_EXPIRY[token] = now + SESSION_TTL_SECONDS
    return token


def revoke_session(token: Optional[str]) -> None:
    """Revokes a session token."""
    if token:
        ACTIVE_SESSIONS.discard(token)
        SESSION_EXPIRY.pop(token, None)


def is_authenticated(request: Request) -> bool:
    """Validates the session cookie and slides its 12-hour TTL on valid requests."""
    token = request.cookies.get(COOKIE_NAME)
    if not token or token not in ACTIVE_SESSIONS:
        return False

    now = time.time()
    expiry = SESSION_EXPIRY.get(token)
    if expiry is not None and expiry < now:
        ACTIVE_SESSIONS.discard(token)
        SESSION_EXPIRY.pop(token, None)
        return False

    SESSION_EXPIRY[token] = now + SESSION_TTL_SECONDS
    return True


def get_client_ip(request: Request) -> str:
    """Extracts the client IP address for rate limiting."""
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


def is_login_rate_limited(ip: str, now: Optional[float] = None) -> bool:
    """Returns True if the IP has reached LOGIN_MAX_ATTEMPTS within LOGIN_WINDOW_SECONDS."""
    ts = time.time() if now is None else now
    cutoff = ts - LOGIN_WINDOW_SECONDS
    attempts = [t for t in _LOGIN_FAILURES.get(ip, []) if t > cutoff]
    if attempts:
        _LOGIN_FAILURES[ip] = attempts
    else:
        _LOGIN_FAILURES.pop(ip, None)
    return len(attempts) >= LOGIN_MAX_ATTEMPTS


def record_login_failure(ip: str, now: Optional[float] = None) -> int:
    """Records a failed login attempt for the IP and returns the current window count."""
    ts = time.time() if now is None else now
    cutoff = ts - LOGIN_WINDOW_SECONDS
    attempts = [t for t in _LOGIN_FAILURES.get(ip, []) if t > cutoff]
    attempts.append(ts)
    _LOGIN_FAILURES[ip] = attempts
    return len(attempts)


def clear_login_failures_for_ip(ip: str) -> None:
    """Clears recorded failed login attempts for a single IP."""
    _LOGIN_FAILURES.pop(ip, None)


def clear_login_rate_limits() -> None:
    """Clears all recorded login rate-limit state (useful for tests)."""
    _LOGIN_FAILURES.clear()


def _is_safe_lesson_path(file_path: Path) -> bool:
    """Validates that file_path is contained within config.DATA_DIR, config.NETWORK_MOUNT_POINT, or config.NETWORK_UPLOAD_MOUNT."""
    allowed_roots = [
        config.DATA_DIR,
        config.NETWORK_MOUNT_POINT,
        getattr(config, "NETWORK_UPLOAD_MOUNT", None),
    ]
    try:
        resolved_file = file_path.resolve()
    except OSError:
        return False
    for root in allowed_roots:
        if root is None:
            continue
        try:
            if resolved_file.is_relative_to(root.resolve()):
                return True
        except Exception:
            pass
    return False
