# -*- coding: utf-8 -*-
"""Authentication-failure limiter for the instance runtime (M4.2 / 4.2).

The public product exposes one shared admin token and one shared visitor token.
Guessing either one is cheap and unlimited unless failures are counted, so this
module adds the *state* half of "lock out an attacker after N bad attempts"
without touching the auth functions themselves.  It is deliberately a plain
in-process object (stdlib only, no repository imports) so it can be unit-tested
with a fake clock and copied into an artifact runtime unchanged.

Contract
--------
``AuthFailureLimiter`` keeps a sliding-window failure count and a ban deadline
per ``(kind, ident)`` key:

- ``check(kind, ident) -> bool``
    ``True``: allowed (not banned).  ``False``: currently banned.  It never
    increments a count, so a banned key cannot be unbanned by retrying, and a
    correct token presented during a ban still gets ``429`` (the caller must
    consult this *before* comparing credentials).
- ``note_failure(kind, ident) -> bool``
    Record one failed authentication.  Returns ``True`` when this failure
    reaches ``limit`` and starts (or continues) a ban.  During an active ban the
    ban is *not* extended: an attacker cannot keep a victim locked out forever.
- ``note_success(kind, ident) -> None``
    With ``reset_on_success=True`` (default) clear both the window and the ban.
- ``retry_after(kind, ident) -> int``
    Remaining ban seconds, rounded up; ``0`` when not banned.  Meant for a
    ``Retry-After`` response header.

Keys
----
``kind`` is a short subject type, ``ident`` its value.  The intended kinds are
``"ip"`` for unauthenticated failures and ``"user"`` / ``"admin"`` once a
token identifies a real subject (C3: type + id, never a raw token).  Keys are
coerced with ``str()`` so a bad caller cannot inject unhashable values.

Bounds
------
State is per instance: there is **no module-level mutable state**, so several
apps in one process (tests!) cannot leak counters into each other.  Expired
window entries are pruned lazily on access, and when the table exceeds
``MAX_KEYS`` (10 000 by default) entries whose window and ban have expired are
dropped first, then the least-recently-seen keys are evicted.  The table is
therefore bounded even under a spoofed-source attack.

Environment (``from_env``)
--------------------------
``RVS_AUTH_FAIL_LIMIT``   failures allowed in a window (default 30; ``0`` disables)
``RVS_AUTH_FAIL_WINDOW``  sliding window seconds (default 300)
``RVS_AUTH_FAIL_BAN``     ban seconds (default 900)

Invalid or non-positive window/ban values fall back to the defaults.  A
negative limit is treated as invalid and falls back to 30; an explicit ``0``
disables the limiter.
"""
from __future__ import annotations

import math
import os
import threading
import time
from collections import deque
from collections.abc import Callable

DEFAULT_LIMIT = 30
DEFAULT_WINDOW_SECONDS = 300
DEFAULT_BAN_SECONDS = 900

ENV_FAIL_LIMIT = "RVS_AUTH_FAIL_LIMIT"
ENV_FAIL_WINDOW = "RVS_AUTH_FAIL_WINDOW"
ENV_FAIL_BAN = "RVS_AUTH_FAIL_BAN"

Key = tuple[str, str]


class _Entry:
    """Per-key failure window plus ban deadline."""

    __slots__ = ("banned_until", "failures", "last_seen")

    def __init__(self, now: float) -> None:
        self.failures: deque[float] = deque()
        self.banned_until = 0.0
        self.last_seen = now


def _env_int(name: str) -> int | None:
    """Parse an integer env var; ``None`` when unset or not an integer."""
    text = str(os.getenv(name, "") or "").strip()
    if not text:
        return None
    try:
        return int(text, 10)
    except ValueError:
        return None


class AuthFailureLimiter:
    """Thread-safe sliding-window failure counter with per-key bans."""

    #: Hard bound on tracked keys; overridable by subclasses in tests.
    MAX_KEYS = 10_000

    def __init__(
        self,
        limit: int = DEFAULT_LIMIT,
        window_seconds: float = DEFAULT_WINDOW_SECONDS,
        ban_seconds: float = DEFAULT_BAN_SECONDS,
        reset_on_success: bool = True,
        clock: Callable[[], float] | None = None,
    ) -> None:
        if window_seconds <= 0:
            raise ValueError("window_seconds must be > 0")
        if ban_seconds <= 0:
            raise ValueError("ban_seconds must be > 0")
        self.limit = int(limit)
        self.window_seconds = float(window_seconds)
        self.ban_seconds = float(ban_seconds)
        self.reset_on_success = bool(reset_on_success)
        self._clock = clock or time.monotonic
        self._lock = threading.Lock()
        self._entries: dict[Key, _Entry] = {}

    # ------------------------------------------------------------ construction
    @classmethod
    def disabled(cls) -> "AuthFailureLimiter":
        """A limiter that never bans (``limit <= 0``)."""
        return cls(limit=0)

    @classmethod
    def from_env(cls) -> "AuthFailureLimiter":
        """Build from ``RVS_AUTH_FAIL_*``; invalid values fall back."""
        limit = 0
        raw_limit = _env_int(ENV_FAIL_LIMIT)
        if raw_limit is None or raw_limit < 0:
            limit = DEFAULT_LIMIT
        else:
            limit = raw_limit
        raw_window = _env_int(ENV_FAIL_WINDOW)
        window = DEFAULT_WINDOW_SECONDS if raw_window is None or raw_window <= 0 else raw_window
        raw_ban = _env_int(ENV_FAIL_BAN)
        ban = DEFAULT_BAN_SECONDS if raw_ban is None or raw_ban <= 0 else raw_ban
        return cls(limit=limit, window_seconds=window, ban_seconds=ban)

    # ------------------------------------------------------------ properties
    @property
    def enabled(self) -> bool:
        return self.limit > 0

    # ------------------------------------------------------------ public API
    def check(self, kind: str, ident: str) -> bool:
        """Return ``True`` when allowed, ``False`` while banned (no counting)."""
        if not self.enabled:
            return True
        now = self._now()
        key = self._key(kind, ident)
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return True
            entry.last_seen = now
            self._prune_locked(entry, now)
            if entry.banned_until > now:
                return False
            if not entry.failures and entry.banned_until <= now:
                del self._entries[key]
            return True

    def note_failure(self, kind: str, ident: str) -> bool:
        """Record a failure; return ``True`` when the key is now banned."""
        if not self.enabled:
            return False
        now = self._now()
        key = self._key(kind, ident)
        with self._lock:
            entry = self._entry_locked(key, now)
            self._prune_locked(entry, now)
            if entry.banned_until > now:
                return True
            entry.failures.append(now)
            if len(entry.failures) >= self.limit:
                entry.banned_until = now + self.ban_seconds
                entry.failures.clear()
                self._sweep_locked(now)
                return True
            self._sweep_locked(now)
            return False

    def note_success(self, kind: str, ident: str) -> None:
        """Clear the window and any ban when ``reset_on_success`` is enabled."""
        if not self.enabled or not self.reset_on_success:
            return
        key = self._key(kind, ident)
        with self._lock:
            self._entries.pop(key, None)

    def retry_after(self, kind: str, ident: str) -> int:
        """Remaining ban seconds, rounded up; ``0`` when not banned."""
        if not self.enabled:
            return 0
        now = self._now()
        key = self._key(kind, ident)
        with self._lock:
            entry = self._entries.get(key)
            if entry is None or entry.banned_until <= now:
                return 0
            return int(math.ceil(entry.banned_until - now))

    def snapshot(self) -> dict[str, object]:
        """Introspection for tests and ops endpoints (no identifiers leak)."""
        now = self._now()
        with self._lock:
            banned = sum(1 for entry in self._entries.values() if entry.banned_until > now)
            failures = sum(len(entry.failures) for entry in self._entries.values())
            return {
                "enabled": self.enabled,
                "limit": self.limit,
                "window_seconds": self.window_seconds,
                "ban_seconds": self.ban_seconds,
                "keys": len(self._entries),
                "banned": banned,
                "failures": failures,
            }

    # ------------------------------------------------------------ internals
    def _now(self) -> float:
        return float(self._clock())

    @staticmethod
    def _key(kind: str, ident: str) -> Key:
        return (str(kind), str(ident))

    def _entry_locked(self, key: Key, now: float) -> _Entry:
        entry = self._entries.get(key)
        if entry is None:
            entry = _Entry(now)
            self._entries[key] = entry
        else:
            entry.last_seen = now
        return entry

    def _prune_locked(self, entry: _Entry, now: float) -> None:
        cutoff = now - self.window_seconds
        failures = entry.failures
        while failures and failures[0] <= cutoff:
            failures.popleft()
        if entry.banned_until <= now:
            entry.banned_until = 0.0

    def _sweep_locked(self, now: float) -> None:
        bound = max(1, int(self.MAX_KEYS))
        if len(self._entries) <= bound:
            return
        # Lazy expiry first: a burst of distinct keys must not evict live bans.
        for key in list(self._entries):
            entry = self._entries[key]
            self._prune_locked(entry, now)
            if not entry.failures and entry.banned_until <= now:
                del self._entries[key]
        # Still over the bound: evict the least recently seen keys.
        while len(self._entries) > bound:
            oldest = min(self._entries, key=lambda item: self._entries[item].last_seen)
            del self._entries[oldest]


__all__ = [
    "AuthFailureLimiter",
    "DEFAULT_BAN_SECONDS",
    "DEFAULT_LIMIT",
    "DEFAULT_WINDOW_SECONDS",
    "ENV_FAIL_BAN",
    "ENV_FAIL_LIMIT",
    "ENV_FAIL_WINDOW",
]
