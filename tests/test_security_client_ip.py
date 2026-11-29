# -*- coding: utf-8 -*-
"""Contract tests for ``security.client_ip`` proxy-header handling (P3-B1).

Rate limiting and audit key on this value, so a client must not be able to pick
its own key by sending forwarding headers.  Headers are read only when the
deployment opts in with ``RVS_TRUST_PROXY_HEADERS=1`` (the nginx compose
deployment, where the backend socket is not published), and only a
syntactically valid IP is accepted; otherwise the socket peer wins.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
from starlette.requests import Request

ROOT = Path(__file__).resolve().parents[1]
for path in (ROOT / "runtime", ROOT):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from modules.instances.runtime.security import (  # noqa: E402
    TRUST_PROXY_HEADERS_ENV,
    client_ip,
)

PEER_IP = "203.0.113.9"
REAL_IP = "198.51.100.7"
FORWARDED_IP = "198.51.100.8"


# -- harness -------------------------------------------------------------


def make_request(headers: dict[str, str] | None = None, client=("203.0.113.9", 41000)):
    pairs = [(b"host", b"rvs.example:8080")]
    for key, value in (headers or {}).items():
        pairs.append((str(key).lower().encode("latin-1"), str(value).encode("latin-1")))
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/api/health",
        "raw_path": b"/api/health",
        "query_string": b"",
        "root_path": "",
        "headers": pairs,
        "client": client,
        "server": ("127.0.0.1", 8000),
        "state": {},
    }
    return Request(scope)


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch):
    monkeypatch.delenv(TRUST_PROXY_HEADERS_ENV, raising=False)


# -- untrusted (default) -------------------------------------------------


def test_default_ignores_forwarding_headers():
    request = make_request(
        {
            "x-real-ip": REAL_IP,
            "x-forwarded-for": f"{FORWARDED_IP}, 10.0.0.1",
        }
    )

    assert client_ip(request) == PEER_IP


def test_default_ignores_malformed_forwarding_headers():
    request = make_request({"x-real-ip": "not-an-ip", "x-forwarded-for": "also bad"})

    assert client_ip(request) == PEER_IP


# -- trusted proxy -------------------------------------------------------


def test_trusted_mode_uses_x_real_ip(monkeypatch):
    monkeypatch.setenv(TRUST_PROXY_HEADERS_ENV, "1")
    request = make_request(
        {"x-real-ip": REAL_IP, "x-forwarded-for": f"{FORWARDED_IP}, 10.0.0.1"}
    )

    assert client_ip(request) == REAL_IP


def test_trusted_mode_falls_back_to_first_valid_forwarded_for(monkeypatch):
    monkeypatch.setenv(TRUST_PROXY_HEADERS_ENV, "1")
    request = make_request(
        {
            "x-real-ip": "not-an-ip",
            "x-forwarded-for": f"unknown, {FORWARDED_IP}, 10.0.0.1",
        }
    )

    assert client_ip(request) == FORWARDED_IP


def test_trusted_mode_skips_invalid_forwarded_entries(monkeypatch):
    monkeypatch.setenv(TRUST_PROXY_HEADERS_ENV, "1")
    request = make_request({"x-forwarded-for": f"bad-entry, {FORWARDED_IP}"})

    assert client_ip(request) == FORWARDED_IP


def test_trusted_mode_falls_back_to_peer_when_headers_are_invalid(monkeypatch):
    monkeypatch.setenv(TRUST_PROXY_HEADERS_ENV, "1")
    request = make_request({"x-real-ip": "300.1.2.3", "x-forwarded-for": "nope"})

    assert client_ip(request) == PEER_IP


def test_trusted_mode_normalises_ipv6(monkeypatch):
    monkeypatch.setenv(TRUST_PROXY_HEADERS_ENV, "1")
    request = make_request({"x-real-ip": "2001:0db8::0001"})

    assert client_ip(request) == "2001:db8::1"


@pytest.mark.parametrize("value", ["true", "yes", "on"])
def test_other_truthy_values_enable_proxy_headers(monkeypatch, value):
    monkeypatch.setenv(TRUST_PROXY_HEADERS_ENV, value)

    assert client_ip(make_request({"x-real-ip": REAL_IP})) == REAL_IP


@pytest.mark.parametrize("value", ["0", "false", "no", "off", ""])
def test_falsey_values_keep_headers_untrusted(monkeypatch, value):
    monkeypatch.setenv(TRUST_PROXY_HEADERS_ENV, value)

    assert client_ip(make_request({"x-real-ip": REAL_IP})) == PEER_IP


# -- missing peer --------------------------------------------------------


def test_no_client_and_no_headers_returns_none():
    assert client_ip(make_request(client=None)) is None


def test_no_client_still_trusts_a_valid_header(monkeypatch):
    monkeypatch.setenv(TRUST_PROXY_HEADERS_ENV, "1")

    assert client_ip(make_request({"x-real-ip": REAL_IP}, client=None)) == REAL_IP


def test_no_client_and_invalid_header_returns_none(monkeypatch):
    monkeypatch.setenv(TRUST_PROXY_HEADERS_ENV, "1")

    assert client_ip(make_request({"x-real-ip": "bad"}, client=None)) is None
