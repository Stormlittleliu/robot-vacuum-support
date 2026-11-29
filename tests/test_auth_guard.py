# -*- coding: utf-8 -*-
"""Unit tests for :mod:`modules.instances.runtime.auth_guard` (M4.2 / 4.2).

The limiter is pure in-process state, so every test gets a fresh object and a
fake clock; nothing sleeps, binds a port or touches a real token.
"""
from __future__ import annotations

import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for path in (ROOT / "runtime", ROOT):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from modules.instances.runtime.auth_guard import (  # noqa: E402
    DEFAULT_BAN_SECONDS,
    DEFAULT_LIMIT,
    DEFAULT_WINDOW_SECONDS,
    ENV_FAIL_BAN,
    ENV_FAIL_LIMIT,
    ENV_FAIL_WINDOW,
    AuthFailureLimiter,
)


class FakeClock:
    """Deterministic monotonic clock; tests advance it explicitly."""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


CONTROL_ENVS = (ENV_FAIL_LIMIT, ENV_FAIL_WINDOW, ENV_FAIL_BAN)


@pytest.fixture(autouse=True)
def _clear_guard_env(monkeypatch):
    for name in CONTROL_ENVS:
        monkeypatch.delenv(name, raising=False)


# ---------------------------------------------------------------- basic ban
def test_limit_is_reached_on_the_nth_failure_and_blocks_the_next_check():
    """Acceptance: limit=3 -> 3rd failure bans, 4th check is False."""
    clock = FakeClock()
    limiter = AuthFailureLimiter(limit=3, clock=clock)

    assert limiter.note_failure("ip", "203.0.113.7") is False
    assert limiter.note_failure("ip", "203.0.113.7") is False
    assert limiter.check("ip", "203.0.113.7") is True
    assert limiter.snapshot()["failures"] == 2

    assert limiter.note_failure("ip", "203.0.113.7") is True
    assert limiter.check("ip", "203.0.113.7") is False
    assert limiter.snapshot()["banned"] == 1
    # The ban resets the window: after expiry the attacker starts from zero.
    assert limiter.snapshot()["failures"] == 0


def test_check_does_not_count_failures():
    """A correct token behind ``check`` can never re-trigger the counter."""
    clock = FakeClock()
    limiter = AuthFailureLimiter(limit=2, clock=clock)
    for _ in range(50):
        assert limiter.check("ip", "198.51.100.9") is True
    assert limiter.snapshot()["keys"] == 0
    assert limiter.snapshot()["failures"] == 0
    assert limiter.retry_after("ip", "198.51.100.9") == 0


def test_failure_during_ban_is_reported_but_does_not_extend_the_ban():
    clock = FakeClock()
    limiter = AuthFailureLimiter(limit=1, ban_seconds=60, clock=clock)
    assert limiter.note_failure("ip", "a") is True

    clock.advance(20)
    assert limiter.note_failure("ip", "a") is True
    assert limiter.retry_after("ip", "a") == 40  # still the original deadline


# ---------------------------------------------------------------- ban timing
def test_retry_after_counts_down_with_the_clock():
    clock = FakeClock()
    limiter = AuthFailureLimiter(limit=1, ban_seconds=90, clock=clock)
    limiter.note_failure("ip", "a")

    assert limiter.retry_after("ip", "a") == 90
    clock.advance(30)
    assert limiter.retry_after("ip", "a") == 60
    clock.advance(59)
    assert limiter.retry_after("ip", "a") == 1
    clock.advance(1)
    assert limiter.retry_after("ip", "a") == 0
    assert limiter.check("ip", "a") is True


def test_retry_after_rounds_partial_seconds_up():
    clock = FakeClock()
    limiter = AuthFailureLimiter(limit=1, ban_seconds=10, clock=clock)
    limiter.note_failure("ip", "a")
    clock.advance(3.25)
    assert limiter.retry_after("ip", "a") == 7  # ceil(6.75)


def test_ban_expires_and_the_key_is_forgotten():
    clock = FakeClock()
    limiter = AuthFailureLimiter(limit=2, ban_seconds=10, clock=clock)
    limiter.note_failure("ip", "a")
    assert limiter.note_failure("ip", "a") is True
    assert limiter.check("ip", "a") is False

    clock.advance(10)
    assert limiter.check("ip", "a") is True
    assert limiter.snapshot()["banned"] == 0
    assert limiter.snapshot()["keys"] == 0
    # One failure after expiry must not ban: the old window was cleared.
    assert limiter.note_failure("ip", "a") is False
    assert limiter.check("ip", "a") is True


# ---------------------------------------------------------- success handling
def test_note_success_resets_the_window():
    clock = FakeClock()
    limiter = AuthFailureLimiter(limit=2, clock=clock)
    assert limiter.note_failure("ip", "a") is False
    limiter.note_success("ip", "a")
    assert limiter.snapshot()["failures"] == 0

    assert limiter.note_failure("ip", "a") is False
    assert limiter.check("ip", "a") is True
    assert limiter.note_failure("ip", "a") is True
    assert limiter.check("ip", "a") is False


def test_note_success_clears_an_active_ban():
    clock = FakeClock()
    limiter = AuthFailureLimiter(limit=1, clock=clock)
    limiter.note_failure("ip", "a")
    assert limiter.check("ip", "a") is False

    limiter.note_success("ip", "a")
    assert limiter.check("ip", "a") is True
    assert limiter.retry_after("ip", "a") == 0


def test_reset_on_success_false_keeps_failures_and_ban():
    clock = FakeClock()
    limiter = AuthFailureLimiter(limit=3, reset_on_success=False, clock=clock)
    limiter.note_failure("ip", "a")
    limiter.note_failure("ip", "a")
    limiter.note_success("ip", "a")
    assert limiter.snapshot()["failures"] == 2

    assert limiter.note_failure("ip", "a") is True
    assert limiter.check("ip", "a") is False
    # A success during the ban must not lift it either.
    limiter.note_success("ip", "a")
    assert limiter.check("ip", "a") is False


# ---------------------------------------------------------------- disabled
def test_disabled_limiter_always_allows_and_never_counts():
    for limiter in (AuthFailureLimiter.disabled(), AuthFailureLimiter(limit=0)):
        assert limiter.enabled is False
        for _ in range(5):
            assert limiter.check("ip", "a") is True
            assert limiter.note_failure("ip", "a") is False
        limiter.note_success("ip", "a")
        assert limiter.retry_after("ip", "a") == 0
        snapshot = limiter.snapshot()
        assert snapshot["enabled"] is False
        assert snapshot["keys"] == 0
        assert snapshot["banned"] == 0


def test_constructor_rejects_non_positive_windows():
    with pytest.raises(ValueError):
        AuthFailureLimiter(window_seconds=0)
    with pytest.raises(ValueError):
        AuthFailureLimiter(ban_seconds=0)


# ---------------------------------------------------------------- key scope
def test_identifiers_and_kinds_are_isolated():
    limiter = AuthFailureLimiter(limit=2)
    assert limiter.note_failure("ip", "10.0.0.1") is False
    assert limiter.note_failure("ip", "10.0.0.1") is True

    assert limiter.check("ip", "10.0.0.1") is False
    assert limiter.check("ip", "10.0.0.2") is True
    assert limiter.check("user", "10.0.0.1") is True
    assert limiter.check("admin", "10.0.0.1") is True
    assert limiter.retry_after("ip", "10.0.0.2") == 0
    assert limiter.snapshot()["keys"] == 1
    assert limiter.snapshot()["banned"] == 1


def test_limiter_instances_do_not_share_state():
    first = AuthFailureLimiter(limit=1)
    second = AuthFailureLimiter(limit=1)
    assert first.note_failure("ip", "a") is True
    assert first.check("ip", "a") is False
    assert second.check("ip", "a") is True
    assert second.snapshot()["keys"] == 0


# ---------------------------------------------------------------- sliding window
def test_failures_outside_the_window_are_forgotten():
    clock = FakeClock()
    limiter = AuthFailureLimiter(limit=2, window_seconds=10, clock=clock)
    assert limiter.note_failure("ip", "a") is False
    clock.advance(11)
    assert limiter.check("ip", "a") is True  # the stale failure no longer counts
    assert limiter.snapshot()["keys"] == 0

    assert limiter.note_failure("ip", "a") is False  # first of a new window
    assert limiter.check("ip", "a") is True
    assert limiter.note_failure("ip", "a") is True  # second inside the window
    assert limiter.check("ip", "a") is False


# ---------------------------------------------------------------- concurrency
def test_concurrent_failures_are_not_lost():
    limiter = AuthFailureLimiter(limit=10_000)
    threads_count = 20
    keys = [f"10.0.0.{index}" for index in range(1, 6)]
    failures_per_thread = 25
    barrier = threading.Barrier(threads_count)
    errors: list[BaseException] = []

    def worker(key: str) -> None:
        try:
            barrier.wait(timeout=10)
            for _ in range(failures_per_thread):
                limiter.note_failure("ip", key)
                limiter.check("ip", key)
        except BaseException as exc:  # noqa: BLE001 - reported below
            errors.append(exc)

    threads = [
        threading.Thread(target=worker, args=(keys[index % len(keys)],))
        for index in range(threads_count)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert errors == []
    assert all(not thread.is_alive() for thread in threads)
    snapshot = limiter.snapshot()
    assert snapshot["keys"] == len(keys)
    assert snapshot["banned"] == 0
    assert snapshot["failures"] == threads_count * failures_per_thread


def test_concurrent_failures_ban_exactly_once_without_count_corruption():
    clock = FakeClock()
    limit = 40
    limiter = AuthFailureLimiter(limit=limit, clock=clock)
    threads_count = 80
    start = threading.Barrier(threads_count)
    banned = []
    lock = threading.Lock()
    errors: list[BaseException] = []

    def worker() -> None:
        try:
            start.wait(timeout=10)
            if limiter.note_failure("ip", "203.0.113.99"):
                with lock:
                    banned.append(1)
        except BaseException as exc:  # noqa: BLE001 - reported below
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(threads_count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert errors == []
    assert limiter.check("ip", "203.0.113.99") is False
    assert limiter.snapshot()["banned"] == 1
    assert len(banned) >= 1  # every post-ban failure reports "banned"
    assert limiter.retry_after("ip", "203.0.113.99") == DEFAULT_BAN_SECONDS


# ---------------------------------------------------------------- memory bound
def test_key_table_is_bounded_and_evicts_the_oldest():
    class SmallLimiter(AuthFailureLimiter):
        MAX_KEYS = 3

    clock = FakeClock()
    limiter = SmallLimiter(limit=2, clock=clock)
    for ident in ("a", "b", "c"):
        limiter.note_failure("ip", ident)  # one failure each, not banned
        clock.advance(1)
    assert limiter.snapshot()["keys"] == 3

    limiter.note_failure("ip", "d")  # over the bound -> "a" is evicted
    assert limiter.snapshot()["keys"] == 3
    # "a" lost its old failure, so one more is not enough to ban it.
    assert limiter.note_failure("ip", "a") is False
    assert limiter.check("ip", "a") is True


def test_expired_keys_are_cleaned_before_evicting_live_bans():
    class SmallLimiter(AuthFailureLimiter):
        MAX_KEYS = 2

    clock = FakeClock()
    limiter = SmallLimiter(limit=2, ban_seconds=1_000, window_seconds=10, clock=clock)
    assert limiter.note_failure("ip", "victim") is False
    assert limiter.note_failure("ip", "victim") is True  # live ban until t+1000

    limiter.note_failure("ip", "stale-1")  # one failure, window will expire
    clock.advance(11)
    limiter.note_failure("ip", "stale-2")  # over the bound -> sweep

    assert limiter.snapshot()["keys"] <= 2
    # The expired key was dropped, so the live ban survived the sweep.
    assert limiter.check("ip", "victim") is False
    assert limiter.check("ip", "stale-1") is True


# ---------------------------------------------------------------- from_env
def test_from_env_uses_documented_defaults(monkeypatch):
    limiter = AuthFailureLimiter.from_env()
    assert limiter.enabled is True
    assert limiter.limit == DEFAULT_LIMIT == 30
    assert limiter.window_seconds == DEFAULT_WINDOW_SECONDS == 300
    assert limiter.ban_seconds == DEFAULT_BAN_SECONDS == 900


def test_from_env_reads_overrides(monkeypatch):
    monkeypatch.setenv(ENV_FAIL_LIMIT, "5")
    monkeypatch.setenv(ENV_FAIL_WINDOW, "60")
    monkeypatch.setenv(ENV_FAIL_BAN, "120")
    limiter = AuthFailureLimiter.from_env()
    assert (limiter.limit, limiter.window_seconds, limiter.ban_seconds) == (5, 60, 120)


def test_from_env_zero_limit_disables(monkeypatch):
    monkeypatch.setenv(ENV_FAIL_LIMIT, "0")
    limiter = AuthFailureLimiter.from_env()
    assert limiter.enabled is False
    assert limiter.check("ip", "a") is True
    assert limiter.note_failure("ip", "a") is False


@pytest.mark.parametrize(
    "raw_limit, raw_window, raw_ban, expected",
    [
        ("abc", "abc", "abc", (30, 300, 900)),
        ("", "", "", (30, 300, 900)),
        ("-3", "-10", "-10", (30, 300, 900)),
        ("-1", "0", "0", (30, 300, 900)),
        ("10", "abc", "6", (10, 300, 6)),
        ("1", "1.5", "1.5", (1, 300, 900)),  # ints only; floats fall back
    ],
)
def test_from_env_invalid_values_fall_back(
    monkeypatch, raw_limit, raw_window, raw_ban, expected
):
    monkeypatch.setenv(ENV_FAIL_LIMIT, raw_limit)
    monkeypatch.setenv(ENV_FAIL_WINDOW, raw_window)
    monkeypatch.setenv(ENV_FAIL_BAN, raw_ban)
    limiter = AuthFailureLimiter.from_env()
    assert (limiter.limit, limiter.window_seconds, limiter.ban_seconds) == expected


# ---------------------------------------------------------------- snapshot
def test_snapshot_shape_and_no_identifiers():
    limiter = AuthFailureLimiter(limit=2)
    limiter.note_failure("ip", "secret-looking-value")
    snapshot = limiter.snapshot()
    assert set(snapshot) == {
        "enabled",
        "limit",
        "window_seconds",
        "ban_seconds",
        "keys",
        "banned",
        "failures",
    }
    assert "secret-looking-value" not in str(snapshot)
    assert snapshot["keys"] == 1
    assert snapshot["failures"] == 1
    assert snapshot["banned"] == 0
