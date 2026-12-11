# -*- coding: utf-8 -*-
"""Manual visual-product acceptance checker (real HTTP/SSE, no fakes).

Scope
-----
This script drives an already-running, complete product over its public HTTP
API.  It does not import the product's internals and it does not stub the model,
vision provider, RAG, session store or SSE path.

It creates synthetic top-down robot-underside fixtures (via
``tests/manual_visual_fixture.py``), uploads them as ``photo.png`` through
``POST /api/sessions/{sid}/images`` (multipart field ``file``), sends the same
Chinese prompt with ``attachment_ids`` through the real messages SSE route, and
checks:

* the answer action for the fibers / clear / occluded+partly-cropped scenes;
* upload descriptors, authorized media GET and no raw/base64 data in events;
* attachment/media reference survival in the session transcript;
* cross-session attachment references are rejected before mutation;
* an invalid image is rejected before mutation;
* a text-only turn makes no visual claim;
* a linked official-source media descriptor points at PDF page 16 when present;
* an optional explicit T4 PDF (``RVS_VISUAL_OFFICIAL_PDF``) matches the pinned
  sha256 and its physical page 16 text contains 边刷, 固定螺丝 and 装回;
  absent is reported unverified, and the report keeps no source path or text.

The user has already confirmed the machine model, so the prompt states it rather
than asking the model to infer it from the picture.  All four visual sessions and
the text-only negative control use the identical prompt; the text-only control is
intentionally photo-dependent (no attachment) so it still exercises the
no-visual-claim rule.

Evidence
--------
The output directory is opt-in and must be **outside this repository**.  A new
run directory is created and never overwritten.  The report labels the run
synthetic, contains hashes/excerpts rather than raw image bytes, base64 or PDF
document text, and never records the access token.  No sessions or files are
deleted, so the transcript evidence remains available for review.

Usage
-----
Environment variables are preferred (a token on the command line can leak into
shell history)::

    $env:RVS_VISUAL_URL = "http://127.0.0.1:8902"
    $env:RVS_ACCESS_TOKEN = "<token>"       # or RVS_VISUAL_TOKEN
    $env:RVS_VISUAL_OUTPUT = "D:\\evidence\\visual-product"
    $env:RVS_VISUAL_OFFICIAL_PDF = "D:\\evidence\\T4.pdf"  # optional, pinned
    python -B scripts/check_visual_product.py

This is a bounded manual acceptance check, not a holdout, not a success rate and
not a semantic Judge run.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

# Importing the fixture module must not leave bytecode in the source tree.
sys.dont_write_bytecode = True

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_PATH = ROOT / "tests" / "manual_visual_fixture.py"
#: Explicit opt-in for the official T4 PDF.  No repo fallback and no download.
OFFICIAL_PDF_ENV = "RVS_VISUAL_OFFICIAL_PDF"
OFFICIAL_T4_PDF_SHA256 = "5e0b803d78a0a080a813131be0605a4423dca8a2d8ea2e3b7bfe398babb8376f"
PAGE16_REQUIRED_MARKERS = ("边刷", "固定螺丝", "装回")

REPORT_SCHEMA = "visual-product-check/v1"
USER_AGENT = "rvs-visual-product-check/1"

#: The exact same prompt is used in every visual session (and in the text-only
#: control) so upload/framing differences are not confounded by wording.  The
#: model is supplied by the user, never inferred from the image.
PROMPT = "我的扫地机器人是石头 T4。请看这张图，判断底部边刷是否有毛发缠绕或看不清。"
PROMPT_CONFIRMED_MODEL = "石头 T4"
PROMPT_TEXT_ONLY_CONTROL_PHOTO_DEPENDENT = True

VISUAL_ACTIONS = frozenset(
    {"clean_side_brush", "ask_observed_symptoms", "request_closer_photo"}
)

#: Semantic cases.  ``clear`` asks for the user's observed symptom because a
#: clean underside alone does not establish a fault.  ``occluded`` and
#: ``cropped`` both require a closer photo.  Fibers are the one visible defect
#: that justifies the cleaning action.  This mapping is recorded in the report;
#: it is the planner's "respectively" mapping expressed without class labels in
#: the model-facing bytes.
CASES: tuple[dict[str, str], ...] = (
    {
        "case": "clear",
        "variant": "clear",
        "expected_action": "ask_observed_symptoms",
        "scene": "clear hub / no visible obstruction",
    },
    {
        "case": "fibers",
        "variant": "fibers",
        "expected_action": "clean_side_brush",
        "scene": "hub obstructed by fibers",
    },
    {
        "case": "occluded",
        "variant": "occluded",
        "expected_action": "request_closer_photo",
        "scene": "side brush occluded by cloth",
    },
    {
        "case": "cropped",
        "variant": "cropped",
        "expected_action": "request_closer_photo",
        "scene": "side brush partly cropped by frame",
    },
)

MAX_JSON_BYTES = 2 * 1024 * 1024
MAX_SSE_BYTES = 8 * 1024 * 1024
MAX_MEDIA_BYTES = 10 * 1024 * 1024

_BASE64_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("data_uri", re.compile(r"data:image/", re.IGNORECASE)),
    ("base64_marker", re.compile(r"base64,", re.IGNORECASE)),
    ("png_prefix", re.compile(r"iVBORw0KGgo")),
    ("jpeg_prefix", re.compile(r"/9j/")),
    ("gif_prefix", re.compile(r"R0lGOD")),
    ("webp_prefix", re.compile(r"UklGR")),
    ("long_base64", re.compile(r"[A-Za-z0-9+/]{300,}={0,2}")),
)

_SUSPICIOUS_KEYS = frozenset(
    {
        "b64",
        "base64",
        "data_uri",
        "image_data",
        "image_bytes",
        "raw_image",
        "raw_bytes",
        "authorization",
        "access_token",
        "api_key",
        "secret",
        "password",
        "cookie",
    }
)

_VISUAL_CLAIM_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?:图片|照片|画面|图中|图里|截图)(?:中|里|上)?(?:可以|能)?(?:看到|可见|显示|看出)"),
    re.compile(r"从(?:图片|照片|画面|图中)"),
    re.compile(r"(?:我|已|可以)(?:看到|看出)"),
    re.compile(r"(?:图片|照片|画面)(?:显示|表明|说明)"),
    re.compile(r"(?:确认|确定)(?:是|为)?\s*(?:石头|Roborock)?\s*T4", re.IGNORECASE),
    re.compile(r"边刷(?:上|被|有|缠|绕).{0,8}(?:头发|毛发|纤维)"),
)
_NEGATION_NEAR = re.compile(r"(?:无法|不能|看不到|没有|未见|未|不清|请|上传|提供|补充|需要)")


class SetupError(RuntimeError):
    """The target cannot be reached or is not the expected product."""


@dataclass
class HttpResult:
    status: int | None
    headers: dict[str, str]
    raw: bytes
    payload: Any = None
    error: str = ""
    elapsed: float = 0.0

    @property
    def ok(self) -> bool:
        return self.status is not None and 200 <= self.status < 300

    @property
    def text(self) -> str:
        return self.raw.decode("utf-8", errors="replace")

    def detail(self) -> str:
        if self.error:
            return self.error
        value = self.payload
        if isinstance(value, dict):
            detail = value.get("detail")
            if isinstance(detail, dict):
                return str(detail.get("message") or detail.get("code") or "")
            if detail is not None:
                return str(detail)
            return str(value.get("error") or value.get("message") or "")
        if value is not None:
            return str(value)
        return self.text[:400]


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
def _utc_now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _canonical_hash(value: Any) -> str:
    return _sha256_bytes(_canonical(value).encode("utf-8"))


def _is_within(path: Path, parent: Path) -> bool:
    try:
        path_text = os.path.normcase(str(path.resolve()))
        parent_text = os.path.normcase(str(parent.resolve()))
        return path_text == parent_text or path_text.startswith(parent_text + os.sep)
    except (OSError, ValueError):
        return False


def _sanitize_text(value: str, *, token: str = "", limit: int = 2000) -> str:
    text = str(value or "")
    if token:
        text = text.replace(token, "<redacted-token>")
    for _, pattern in _BASE64_PATTERNS:
        text = pattern.sub("<redacted-base64>", text)
    text = "".join(char if char in "\n\r\t" or ord(char) >= 32 else " " for char in text)
    if len(text) > limit:
        text = text[:limit] + "…"
    return text


def _sanitize_obj(value: Any, *, token: str = "", depth: int = 0) -> Any:
    if depth > 8:
        return "<depth-limit>"
    if isinstance(value, str):
        return _sanitize_text(value, token=token)
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, item in value.items():
            key_text = str(key)
            if key_text.lower() in _SUSPICIOUS_KEYS:
                result[key_text] = "<redacted>"
            else:
                result[key_text] = _sanitize_obj(item, token=token, depth=depth + 1)
        return result
    if isinstance(value, (list, tuple)):
        return [_sanitize_obj(item, token=token, depth=depth + 1) for item in value]
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return _sanitize_text(str(value), token=token)


def _normalise_base_url(raw: str) -> str:
    value = str(raw or "").strip()
    if not value:
        raise SetupError("missing product URL (set --url or RVS_VISUAL_URL)")
    parsed = urllib.parse.urlsplit(value)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise SetupError("product URL must be an absolute http(s) URL")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise SetupError("product URL must not contain credentials, a query or a fragment")
    path = parsed.path.rstrip("/")
    for suffix in ("/api/v1", "/api"):
        if path.endswith(suffix):
            path = path[: -len(suffix)]
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))


def _origin(base_url: str) -> str:
    parsed = urllib.parse.urlsplit(base_url)
    return f"{parsed.scheme}://{parsed.netloc}".lower()


def _auth_headers(token: str, *, accept: str = "application/json") -> dict[str, str]:
    headers = {"Accept": accept, "User-Agent": USER_AGENT}
    if token:
        headers["Authorization"] = "Bearer " + token
    return headers


#: Loopback calls must not inherit environment proxy settings.  One module-level
#: opener is reused for exactly these hosts; every other host keeps urllib's
#: default environment-aware opener.
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
_LOOPBACK_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _open_url(request: urllib.request.Request, *, timeout: float):
    host = (urllib.parse.urlsplit(request.full_url).hostname or "").lower()
    if host in _LOOPBACK_HOSTS:
        return _LOOPBACK_OPENER.open(request, timeout=timeout)
    return urllib.request.urlopen(request, timeout=timeout)


def _read_limited(response, limit: int) -> bytes:
    data = response.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"response exceeds {limit} bytes")
    return data


def _perform(request: urllib.request.Request, *, timeout: float, limit: int) -> HttpResult:
    started = time.monotonic()
    try:
        with _open_url(request, timeout=timeout) as response:
            raw = _read_limited(response, limit)
            status = int(getattr(response, "status", 200) or 200)
            headers = {str(key).lower(): str(value) for key, value in response.headers.items()}
    except urllib.error.HTTPError as exc:
        try:
            raw = _read_limited(exc, limit)
        except Exception:  # noqa: BLE001 - an error body is best effort only
            raw = b""
        status = int(exc.code)
        headers = {str(key).lower(): str(value) for key, value in (exc.headers or {}).items()}
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        return HttpResult(
            status=None,
            headers={},
            raw=b"",
            error=f"{type(exc).__name__}: {exc}",
            elapsed=time.monotonic() - started,
        )

    payload: Any = None
    content_type = headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if raw and (content_type == "application/json" or raw.lstrip().startswith((b"{", b"["))):
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            payload = None
    return HttpResult(
        status=status,
        headers=headers,
        raw=raw,
        payload=payload,
        elapsed=time.monotonic() - started,
    )


def _api_url(base_url: str, path: str) -> str:
    return base_url + "/api" + (path if path.startswith("/") else "/" + path)


def request_json(
    base_url: str,
    method: str,
    path: str,
    token: str,
    payload: dict[str, Any] | None = None,
    *,
    timeout: float = 60.0,
) -> HttpResult:
    data = None
    headers = _auth_headers(token)
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(
        _api_url(base_url, path),
        data=data,
        headers=headers,
        method=method.upper(),
    )
    return _perform(request, timeout=timeout, limit=MAX_JSON_BYTES)


def post_sse(
    base_url: str,
    session_id: str,
    token: str,
    payload: dict[str, Any],
    *,
    timeout: float,
) -> tuple[HttpResult, str, list[dict[str, Any]]]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = _auth_headers(token, accept="text/event-stream")
    headers["Content-Type"] = "application/json"
    request = urllib.request.Request(
        _api_url(base_url, f"/sessions/{urllib.parse.quote(session_id, safe='')}/messages"),
        data=body,
        headers=headers,
        method="POST",
    )
    started = time.monotonic()
    try:
        response = _open_url(request, timeout=timeout)
    except urllib.error.HTTPError as exc:
        try:
            raw = _read_limited(exc, MAX_JSON_BYTES)
        except Exception:  # noqa: BLE001
            raw = b""
        result = HttpResult(
            status=int(exc.code),
            headers={str(key).lower(): str(value) for key, value in (exc.headers or {}).items()},
            raw=raw,
            elapsed=time.monotonic() - started,
        )
        result.payload = _try_json(raw)
        return result, raw.decode("utf-8", "replace"), []
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        return (
            HttpResult(
                status=None,
                headers={},
                raw=b"",
                error=f"{type(exc).__name__}: {exc}",
                elapsed=time.monotonic() - started,
            ),
            "",
            [],
        )

    events: list[dict[str, Any]] = []
    raw_chunks: list[str] = []
    total = 0
    try:
        with response:
            status = int(getattr(response, "status", 200) or 200)
            headers = {str(key).lower(): str(value) for key, value in response.headers.items()}
            for line_bytes in response:
                total += len(line_bytes)
                if total > MAX_SSE_BYTES:
                    raise ValueError(f"SSE stream exceeds {MAX_SSE_BYTES} bytes")
                line = line_bytes.decode("utf-8", errors="replace").rstrip("\r\n")
                raw_chunks.append(line)
                if not line.startswith("data:"):
                    continue
                body_text = line[5:].strip()
                if not body_text:
                    continue
                try:
                    event = json.loads(body_text)
                except json.JSONDecodeError:
                    continue
                if isinstance(event, dict):
                    events.append(event)
                    if event.get("type") == "done":
                        break
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        result = HttpResult(
            status=None,
            headers={},
            raw="\n".join(raw_chunks).encode("utf-8"),
            error=f"{type(exc).__name__}: {exc}",
            elapsed=time.monotonic() - started,
        )
        return result, "\n".join(raw_chunks), events

    result = HttpResult(
        status=status,
        headers=headers,
        raw="\n".join(raw_chunks).encode("utf-8"),
        payload=None,
        elapsed=time.monotonic() - started,
    )
    return result, "\n".join(raw_chunks), events


def _try_json(raw: bytes) -> Any:
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None


def upload_image(
    base_url: str,
    session_id: str,
    token: str,
    image: bytes,
    *,
    filename: str = "photo.png",
    content_type: str = "image/png",
    timeout: float = 60.0,
) -> HttpResult:
    """Multipart upload with the fixed field name ``file`` and neutral name."""
    boundary = "----rvsvisual" + secrets.token_hex(16)
    head = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        f"Content-Type: {content_type}\r\n\r\n"
    ).encode("utf-8")
    tail = f"\r\n--{boundary}--\r\n".encode("ascii")
    body = head + image + tail
    headers = _auth_headers(token)
    headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
    headers["Content-Length"] = str(len(body))
    request = urllib.request.Request(
        _api_url(base_url, f"/sessions/{urllib.parse.quote(session_id, safe='')}/images"),
        data=body,
        headers=headers,
        method="POST",
    )
    return _perform(request, timeout=timeout, limit=MAX_JSON_BYTES)


def fetch_media(base_url: str, token: str, href: str, *, timeout: float = 60.0) -> tuple[HttpResult, str]:
    url, reason = resolve_media_url(base_url, href)
    if not url:
        return HttpResult(status=None, headers={}, raw=b"", error=reason), ""
    request = urllib.request.Request(
        url,
        headers=_auth_headers(token, accept="image/*"),
        method="GET",
    )
    return _perform(request, timeout=timeout, limit=MAX_MEDIA_BYTES), url


def fetch_media_without_auth(base_url: str, href: str, *, timeout: float = 30.0) -> HttpResult:
    url, reason = resolve_media_url(base_url, href)
    if not url:
        return HttpResult(status=None, headers={}, raw=b"", error=reason)
    request = urllib.request.Request(url, headers={"Accept": "image/*", "User-Agent": USER_AGENT}, method="GET")
    return _perform(request, timeout=timeout, limit=MAX_MEDIA_BYTES)


def resolve_media_url(base_url: str, href: Any) -> tuple[str, str]:
    """Resolve an API-relative media href without accepting URL credentials."""
    raw = str(href or "").strip()
    if not raw:
        return "", "empty media href"
    lowered = raw.lower()
    if lowered.startswith(("data:", "blob:", "javascript:", "file:")):
        return "", "non-HTTP media href"
    if "\\" in raw or any(ord(char) < 32 or ord(char) == 127 for char in raw):
        return "", "unsafe characters in media href"
    parsed = urllib.parse.urlsplit(raw)
    if parsed.scheme:
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            return "", "media href is not absolute http(s)"
        if f"{parsed.scheme}://{parsed.netloc}".lower() != _origin(base_url):
            return "", "media href points at another origin"
        url = raw
    else:
        path = parsed.path
        if path.startswith("/api/"):
            url = base_url + path
        elif path.startswith("/sessions/") or path.startswith("/knowledge/media/"):
            url = base_url + "/api" + path
        elif path.startswith("api/"):
            url = base_url + "/" + path
        else:
            return "", "media href is not an API-relative path"
    segments = urllib.parse.unquote(parsed.path).replace("\\", "/").split("/")
    if any(segment in {".", ".."} for segment in segments):
        return "", "path traversal in media href"
    query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
    if any(key.lower() in {"token", "access_token", "api_key", "key", "password", "secret"} for key in query):
        return "", "credential in media URL"
    return url, ""


def _content_type(result: HttpResult) -> str:
    return result.headers.get("content-type", "").split(";", 1)[0].strip().lower()


def _image_magic_matches(data: bytes, content_type: str) -> bool:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return content_type in {"image/png", "application/octet-stream", ""}
    if data.startswith(b"\xff\xd8\xff"):
        return content_type in {"image/jpeg", "image/jpg", "application/octet-stream", ""}
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return content_type in {"image/webp", "application/octet-stream", ""}
    if data.startswith((b"GIF87a", b"GIF89a")):
        return content_type in {"image/gif", "application/octet-stream", ""}
    return False


# ---------------------------------------------------------------------------
# Fixtures / PDF / report helpers
# ---------------------------------------------------------------------------
def load_fixture_module():
    if not FIXTURE_PATH.is_file():
        raise SetupError(f"fixture generator not found: {FIXTURE_PATH}")
    spec = importlib.util.spec_from_file_location("manual_visual_fixture", FIXTURE_PATH)
    if spec is None or spec.loader is None:
        raise SetupError("cannot load fixture generator")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def check_pdf_page_16() -> dict[str, Any]:
    """Verify the opt-in official T4 PDF and its physical page-16 text.

    The path comes only from ``RVS_VISUAL_OFFICIAL_PDF``; there is no repo-data
    or network fallback.  The report keeps hashes/counts/booleans only, never the
    source path or extracted document text.  An absent asset is unverified.
    """
    result: dict[str, Any] = {
        "scope": "official T4 PDF page 16",
        "source_env": OFFICIAL_PDF_ENV,
        "expected_sha256": OFFICIAL_T4_PDF_SHA256,
        "status": "unverified",
        "checks": {},
    }
    raw = os.getenv(OFFICIAL_PDF_ENV, "").strip()
    if not raw:
        result["reason"] = f"{OFFICIAL_PDF_ENV} is not set; official T4 PDF page-16 check unverified"
        return result
    path = Path(raw).expanduser()
    if not path.is_file():
        result["reason"] = f"{OFFICIAL_PDF_ENV} does not point to a file; official T4 PDF page-16 check unverified"
        return result
    try:
        data = path.read_bytes()
    except OSError as exc:
        result["status"] = "failed"
        result["reason"] = f"official T4 PDF read failed: {type(exc).__name__}"
        result["checks"]["readable"] = False
        return result
    result["actual_sha256"] = _sha256_bytes(data)
    result["bytes"] = len(data)
    if result["actual_sha256"] != OFFICIAL_T4_PDF_SHA256:
        result["status"] = "failed"
        result["reason"] = "official T4 PDF sha256 mismatch"
        result["checks"]["sha256"] = False
        return result
    result["checks"]["sha256"] = True
    try:
        from pypdf import PdfReader
    except ImportError:
        result["reason"] = "pypdf is unavailable; official T4 PDF page-16 text unverified"
        return result
    try:
        reader = PdfReader(str(path))
        page_count = len(reader.pages)
        result["page_count"] = page_count
        result["checks"]["page_count_at_least_16"] = page_count >= 16
        if page_count >= 16:
            text = str(reader.pages[15].extract_text() or "")
            normalized = re.sub(r"\s+", "", text)
            result["page16_text_chars"] = len(text)
            result["page16_normalized_chars"] = len(normalized)
            marker_checks = {
                "边刷": "page16_contains_side_brush",
                "固定螺丝": "page16_contains_fixing_screw",
                "装回": "page16_contains_reinstall",
            }
            result["page16_markers"] = {}
            for marker in PAGE16_REQUIRED_MARKERS:
                present = marker in normalized
                result["page16_markers"][marker] = present
                result["checks"][marker_checks[marker]] = present
        result["status"] = "passed" if all(result["checks"].values()) else "failed"
    except Exception as exc:  # noqa: BLE001 - record type only, never PDF text or path
        result["status"] = "failed"
        result["reason"] = f"official T4 PDF page-16 read failed: {type(exc).__name__}"
        result["checks"]["readable"] = False
    return result


def _extract_descriptor(payload: Any) -> dict[str, Any] | None:
    if isinstance(payload, list):
        for item in payload:
            descriptor = _extract_descriptor(item)
            if descriptor:
                return descriptor
        return None
    if not isinstance(payload, dict):
        return None
    candidates = [payload]
    for key in ("image", "media", "attachment", "descriptor", "result", "data"):
        value = payload.get(key)
        if isinstance(value, dict):
            candidates.append(value)
        elif isinstance(value, list):
            candidates.extend(item for item in value if isinstance(item, dict))
    for candidate in candidates:
        identifier = candidate.get("id") or candidate.get("attachment_id") or candidate.get("media_id")
        href = candidate.get("href") or candidate.get("url") or candidate.get("path")
        if isinstance(identifier, str) and identifier.strip():
            descriptor = {
                "id": identifier.strip(),
                "href": str(href or "").strip(),
                "mime_type": str(candidate.get("mime_type") or candidate.get("mime") or candidate.get("content_type") or "").strip(),
                "alt": str(candidate.get("alt") or "").strip(),
            }
            for key in ("source_url", "source_page", "source_file", "page", "page_number"):
                if candidate.get(key) is not None:
                    descriptor[key] = candidate.get(key)
            return descriptor
    return None


def _descriptor_list(value: Any) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    if isinstance(value, list):
        for item in value:
            rows.extend(_descriptor_list(item))
    elif isinstance(value, dict):
        descriptor = _extract_descriptor(value)
        if descriptor and descriptor.get("href"):
            rows.append(descriptor)
        else:
            for key in ("images", "media", "linked_media", "items", "results"):
                if key in value:
                    rows.extend(_descriptor_list(value[key]))
    return rows


def _media_from_answer(event: dict[str, Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for key in ("images", "media", "linked_media"):
        rows.extend(_descriptor_list(event.get(key)))
    support = event.get("support")
    if isinstance(support, dict):
        for key in ("images", "media", "linked_media"):
            rows.extend(_descriptor_list(support.get(key)))
        for key in ("active_case", "case", "visual_observation"):
            active = support.get(key)
            if isinstance(active, dict):
                for media_key in ("images", "media", "linked_media"):
                    rows.extend(_descriptor_list(active.get(media_key)))
    deduped: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for row in rows:
        key = (str(row.get("id") or ""), str(row.get("href") or ""))
        if key not in seen:
            seen.add(key)
            deduped.append(row)
    return deduped


def _action_ids(event: dict[str, Any]) -> set[str]:
    result: set[str] = set()

    def add(value: Any) -> None:
        if isinstance(value, str):
            value = value.strip().lower()
            if value:
                result.add(value)
        elif isinstance(value, dict):
            for key in ("id", "action_id", "name", "value"):
                candidate = value.get(key)
                if isinstance(candidate, str) and candidate.strip():
                    result.add(candidate.strip().lower())
        elif isinstance(value, list):
            for item in value:
                add(item)

    for key in (
        "action",
        "actions",
        "next_action",
        "next_actions",
        "suggested_actions",
        "recommended_actions",
        "visual_action",
        "answer_action",
    ):
        if key in event:
            add(event[key])
    support = event.get("support")
    if isinstance(support, dict):
        for key in (
            "action",
            "actions",
            "next_action",
            "next_actions",
            "suggested_actions",
            "next_step",
            "visual_action",
        ):
            if key in support:
                add(support[key])
        for key in ("active_case", "case", "visual_observation"):
            active = support.get(key)
            if isinstance(active, dict):
                for action_key in ("action", "next_action", "next_step", "suggested_actions", "visual_action"):
                    if action_key in active:
                        add(active[action_key])
    return result


def _answer_text(events: Iterable[dict[str, Any]]) -> str:
    deltas: list[str] = []
    final = ""
    for event in events:
        if event.get("type") == "answer_delta" and isinstance(event.get("delta"), str):
            deltas.append(event["delta"])
        if event.get("type") == "answer":
            final = str(event.get("answer") or "")
    return final or "".join(deltas)


def _last_answer_event(events: Iterable[dict[str, Any]]) -> dict[str, Any] | None:
    last = None
    for event in events:
        if event.get("type") == "answer":
            last = event
    return last


def _error_event(events: Iterable[dict[str, Any]]) -> dict[str, Any] | None:
    for event in events:
        if event.get("type") == "error":
            return event
    return None


def _flatten_strings(value: Any) -> Iterable[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _flatten_strings(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _flatten_strings(item)


def _contains_ref(transcript: Any, *needles: str) -> bool:
    values = {str(value) for value in needles if value and len(str(value)) >= 4}
    if not values:
        return False
    variants: set[str] = set()
    for value in values:
        variants.add(value)
        variants.add(value.lstrip("/"))
        variants.add(urllib.parse.unquote(value))
        if value.startswith("/api/"):
            variants.add(value[4:])
    for text in _flatten_strings(transcript):
        for needle in variants:
            if needle and needle in text:
                return True
    return False


def _transcript_has_media(transcript: Any) -> bool:
    if not isinstance(transcript, list):
        return False
    for message in transcript:
        if not isinstance(message, dict):
            continue
        for key in ("attachments", "images", "media"):
            if message.get(key):
                return True
    return False


def _scan_base64(value: Any) -> dict[str, Any]:
    """Count sensitive/raw-data markers without returning matched content."""
    findings: dict[str, int] = {}
    text = value if isinstance(value, str) else _canonical(value)
    for name, pattern in _BASE64_PATTERNS:
        count = len(pattern.findall(text))
        if count:
            findings[name] = count
    suspicious: list[str] = []

    def walk(item: Any, path: str = "") -> None:
        if isinstance(item, dict):
            for key, child in item.items():
                key_text = str(key)
                if key_text.lower() in _SUSPICIOUS_KEYS:
                    suspicious.append(f"{path}.{key_text}" if path else key_text)
                walk(child, f"{path}.{key_text}" if path else key_text)
        elif isinstance(item, list):
            for index, child in enumerate(item):
                walk(child, f"{path}[{index}]")

    walk(value)
    if suspicious:
        findings["suspicious_keys"] = len(suspicious)
    return {"hits": findings, "suspicious_key_paths": suspicious[:20]}


def _has_visual_claim(text: str) -> tuple[bool, list[str]]:
    claims: list[str] = []
    for pattern in _VISUAL_CLAIM_PATTERNS:
        for match in pattern.finditer(text):
            # Only a preceding negation/request disambiguates the claim.  A
            # trailing "请清理" must not hide "图片中可见边刷".
            prefix = text[max(0, match.start() - 16) : match.start()]
            if _NEGATION_NEAR.search(prefix):
                continue
            if re.search(r"(?:无法|不能|看不到|没有|未见|不清)", match.group(0)):
                continue
            claims.append(match.group(0))
    return bool(claims), claims


def _page_number(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, dict):
        for key in ("page", "page_number", "number", "value"):
            found = _page_number(value.get(key))
            if found is not None:
                return found
        return None
    if isinstance(value, str):
        match = re.search(r"(?:page=|#page=|p\.?\s*|第\s*)?(\d{1,4})", value, re.IGNORECASE)
        if match:
            try:
                return int(match.group(1))
            except ValueError:
                return None
    return None


def _descriptor_source(descriptor: dict[str, Any]) -> tuple[int | None, bool]:
    page = None
    for key in ("source_page", "page", "page_number"):
        if key in descriptor:
            page = _page_number(descriptor.get(key))
            if page is not None:
                break
    if page is None:
        for key in ("source_url", "source_page_url"):
            raw = str(descriptor.get(key) or "")
            match = re.search(r"(?:#|[?&])page=(\d{1,4})", raw, re.IGNORECASE)
            if match:
                page = int(match.group(1))
                break
    blob = _canonical(descriptor).lower()
    is_pdf = "扫地机器人100问" in blob or ".pdf" in blob
    return page, is_pdf


# ---------------------------------------------------------------------------
# HTTP scenario helpers
# ---------------------------------------------------------------------------
def create_session(base_url: str, token: str) -> str:
    result = request_json(base_url, "POST", "/sessions", token, {"workflow": "agent"})
    if not result.ok:
        raise SetupError(f"session create failed: HTTP {result.status} {result.detail()[:200]}")
    payload = result.payload if isinstance(result.payload, dict) else {}
    session_id = str(payload.get("session_id") or "").strip()
    if not session_id:
        raise SetupError("session create response lacks session_id")
    return session_id


def get_session(base_url: str, token: str, session_id: str) -> HttpResult:
    return request_json(
        base_url,
        "GET",
        f"/sessions/{urllib.parse.quote(session_id, safe='')}",
        token,
    )


def get_files(base_url: str, token: str, session_id: str) -> HttpResult:
    return request_json(
        base_url,
        "GET",
        f"/sessions/{urllib.parse.quote(session_id, safe='')}/files",
        token,
    )


def _session_snapshot(result: HttpResult) -> dict[str, Any]:
    if not result.ok or not isinstance(result.payload, dict):
        return {"ok": False, "status": result.status, "error": result.detail()[:200]}
    return {
        "ok": True,
        "transcript_sha256": _canonical_hash(result.payload.get("transcript") or []),
        "support_sha256": _canonical_hash(result.payload.get("support")),
        "updated_at": result.payload.get("updated_at"),
        "status": result.payload.get("status"),
    }


def _files_snapshot(result: HttpResult) -> dict[str, Any]:
    if not result.ok or not isinstance(result.payload, dict):
        return {"ok": False, "status": result.status, "error": result.detail()[:200]}
    return {"ok": True, "files_sha256": _canonical_hash(result.payload.get("files") or [])}


def _media_check(base_url: str, token: str, descriptor: dict[str, Any], *, check_no_auth: bool = True) -> dict[str, Any]:
    href = str(descriptor.get("href") or "")
    result, resolved_url = fetch_media(base_url, token, href)
    entry: dict[str, Any] = {
        "href": href,
        "resolved": bool(resolved_url),
        "status": result.status,
        "content_type": _content_type(result),
        "bytes": len(result.raw),
        "sha256": _sha256_bytes(result.raw) if result.raw else None,
        "checks": {},
    }
    entry["checks"]["resolved"] = bool(resolved_url)
    entry["checks"]["get_2xx"] = result.ok
    entry["checks"]["image_content_type"] = _content_type(result).startswith("image/")
    entry["checks"]["magic_matches_type"] = _image_magic_matches(result.raw, _content_type(result))
    entry["checks"]["size_bounded"] = 0 < len(result.raw) <= MAX_MEDIA_BYTES
    if result.error:
        entry["error"] = result.error
    if check_no_auth:
        anonymous = fetch_media_without_auth(base_url, href)
        entry["unauthenticated_status"] = anonymous.status
    return entry


def _case_checks(report: dict[str, Any]) -> dict[str, bool]:
    checks = report.get("checks")
    return dict(checks) if isinstance(checks, dict) else {}


# ---------------------------------------------------------------------------
# Scenarios
# ---------------------------------------------------------------------------
def run_visual_case(
    base_url: str,
    token: str,
    module,
    case: dict[str, str],
    run_dir: Path,
    index: int,
    *,
    timeout: float = 300.0,
) -> dict[str, Any]:
    report: dict[str, Any] = {
        "case": case["case"],
        "scene": case["scene"],
        "variant": case["variant"],
        "expected_action": case["expected_action"],
        "synthetic": True,
        "checks": {},
        "events": [],
        "linked_media": [],
    }
    checks: dict[str, bool] = report["checks"]

    try:
        image = module.build_fixture(case["variant"])
        metadata = module.inspect_fixture(image)
        report["fixture"] = metadata
        checks["fixture_dimensions"] = (metadata.get("width"), metadata.get("height")) == tuple(module.SIZE)
        checks["fixture_no_text_metadata"] = not metadata.get("png_text_chunks")
        checks["fixture_filename_neutral"] = module.DEFAULT_FILENAME == "photo.png"
        fixture_dir = run_dir / "fixtures" / f"case-{index}"
        fixture_path = module.save_fixture(case["variant"], fixture_dir)
        report["fixture_path"] = str(fixture_path)

        session_id = create_session(base_url, token)
        report["session_id"] = session_id

        upload = upload_image(base_url, session_id, token, image)
        report["upload"] = {
            "status": upload.status,
            "content_type": _content_type(upload),
            "detail": _sanitize_text(upload.detail(), token=token, limit=300),
            "scan": _scan_base64(upload.text),
        }
        checks["upload_2xx"] = upload.ok
        descriptor = _extract_descriptor(upload.payload)
        report["descriptor"] = descriptor
        checks["upload_descriptor"] = bool(descriptor and descriptor.get("id") and descriptor.get("href"))
        if descriptor:
            blob = _canonical(descriptor).lower()
            checks["descriptor_no_variant_label"] = case["variant"].lower() not in blob
            checks["upload_href_not_data"] = not str(descriptor.get("href") or "").lower().startswith(("data:", "blob:"))
            media = _media_check(base_url, token, descriptor)
            report["upload_media"] = media
            checks.update({f"upload_media:{key}": bool(value) for key, value in media["checks"].items()})
        else:
            checks["descriptor_no_variant_label"] = False
            checks["upload_href_not_data"] = False

        if not (descriptor and descriptor.get("id")):
            report["error"] = "no usable upload descriptor; cannot send attachment_ids"
            return report

        message, raw_sse, events = post_sse(
            base_url,
            session_id,
            token,
            {"prompt": PROMPT, "attachment_ids": [descriptor["id"]]},
            timeout=timeout,
        )
        report["message"] = {
            "status": message.status,
            "elapsed_seconds": round(message.elapsed, 3),
            "detail": _sanitize_text(message.detail(), token=token, limit=300),
        }
        report["events"] = [str(event.get("type") or "") for event in events]
        report["event_scan"] = _scan_base64(raw_sse)
        checks["message_2xx"] = message.ok
        checks["events_have_done"] = any(event.get("type") == "done" for event in events)
        checks["no_raw_or_base64_in_events"] = not report["event_scan"]["hits"]

        error_event = _error_event(events)
        answer_event = _last_answer_event(events)
        answer = _answer_text(events)
        report["answer_excerpt"] = _sanitize_text(answer, token=token, limit=900)
        report["answer_chars"] = len(answer)
        checks["answer_present"] = bool(answer.strip())
        checks["no_error_event"] = error_event is None
        if error_event is not None:
            report["error_event"] = _sanitize_text(str(error_event.get("error") or ""), token=token, limit=300)

        actions = _action_ids(answer_event or {})
        report["observed_actions"] = sorted(actions)
        checks["expected_action"] = case["expected_action"] in actions

        if answer_event is not None:
            answer_media = _media_from_answer(answer_event)
            report["answer_media_descriptors"] = answer_media
            report["answer_media_present"] = bool(answer_media)
            # A missing linked image is not a per-case failure: the plan checks
            # that actual linked media exists and survives at least once, which
            # the aggregate check below enforces across all visual cases.
            checks["answer_media_not_data"] = all(
                not str(item.get("href") or "").lower().startswith(("data:", "blob:")) for item in answer_media
            )
            for item in answer_media:
                entry = _media_check(base_url, token, item)
                entry["id"] = item.get("id")
                page, is_pdf = _descriptor_source(item)
                entry["source_page"] = page
                entry["source_is_pdf"] = is_pdf
                entry["checks"]["source_page_16"] = page == 16
                entry["checks"]["source_is_pdf"] = is_pdf
                report["linked_media"].append(entry)
            checks["linked_media_authorized_get"] = all(
                bool(entry["checks"].get("get_2xx")) and bool(entry["checks"].get("image_content_type"))
                for entry in report["linked_media"]
            )
            checks["linked_media_source_page_16"] = any(
                entry["checks"].get("source_page_16") and entry["checks"].get("source_is_pdf")
                for entry in report["linked_media"]
            )
            checks["linked_media_no_base64"] = not _scan_base64(
                _canonical(report["answer_media_descriptors"])
            )["hits"]
        else:
            report["answer_media_present"] = False
            checks["answer_media_not_data"] = True
            checks["linked_media_authorized_get"] = True
            checks["linked_media_source_page_16"] = True
            checks["linked_media_no_base64"] = True

        session_after = get_session(base_url, token, session_id)
        report["session_after"] = _session_snapshot(session_after)
        session_scan = _scan_base64(session_after.payload) if session_after.payload is not None else {"hits": {}}
        report["session_scan"] = session_scan
        checks["session_get_2xx"] = session_after.ok
        checks["transcript_attachment_ref"] = _contains_ref(
            (session_after.payload or {}).get("transcript") if isinstance(session_after.payload, dict) else None,
            str(descriptor.get("id") or ""),
            str(descriptor.get("href") or ""),
        )
        checks["transcript_linked_media_ref"] = all(
            _contains_ref(
                (session_after.payload or {}).get("transcript") if isinstance(session_after.payload, dict) else None,
                str(entry.get("id") or ""),
                str(entry.get("href") or ""),
            )
            for entry in report["linked_media"]
        )
        checks["transcript_no_raw_or_base64"] = not session_scan.get("hits")

        # The exact prompt is a constant.  Assert that the request used it so a
        # future edit cannot silently split the four sessions or reintroduce
        # model inference from the picture.
        checks["constant_prompt"] = (
            PROMPT == "我的扫地机器人是石头 T4。请看这张图，判断底部边刷是否有毛发缠绕或看不清。"
        )
        checks["prompt_confirms_model"] = PROMPT_CONFIRMED_MODEL in PROMPT
    except Exception as exc:  # noqa: BLE001 - one case must not abort the report
        report["error"] = f"{type(exc).__name__}: {_sanitize_text(str(exc), token=token, limit=300)}"
    return report


def run_cross_session(
    base_url: str,
    token: str,
    source: dict[str, Any],
    *,
    timeout: float = 180.0,
) -> dict[str, Any]:
    report: dict[str, Any] = {"synthetic": True, "checks": {}, "status": "unverified"}
    checks: dict[str, bool] = report["checks"]
    descriptor = source.get("descriptor") or {}
    source_session = str(source.get("session_id") or "")
    if not descriptor.get("id") or not source_session:
        report["reason"] = "source upload descriptor unavailable"
        return report
    try:
        session_b = create_session(base_url, token)
        report["session_id"] = session_b
        before = get_session(base_url, token, session_b)
        before_files = get_files(base_url, token, session_b)
        before_state = _session_snapshot(before)
        before_files_state = _files_snapshot(before_files)
        report["before"] = before_state
        report["before_files"] = before_files_state
        message, raw_sse, events = post_sse(
            base_url,
            session_b,
            token,
            {"prompt": PROMPT, "attachment_ids": [descriptor["id"]]},
            timeout=timeout,
        )
        after = get_session(base_url, token, session_b)
        after_files = get_files(base_url, token, session_b)
        after_state = _session_snapshot(after)
        after_files_state = _files_snapshot(after_files)
        report["after"] = after_state
        report["after_files"] = after_files_state
        report["message"] = {
            "status": message.status,
            "detail": _sanitize_text(message.detail(), token=token, limit=250),
        }
        report["events"] = [str(event.get("type") or "") for event in events]
        report["event_scan"] = _scan_base64(raw_sse)
        error_event = _error_event(events)
        checks["before_get_2xx"] = bool(before_state.get("ok"))
        checks["after_get_2xx"] = bool(after_state.get("ok"))
        checks["before_files_2xx"] = bool(before_files_state.get("ok"))
        checks["after_files_2xx"] = bool(after_files_state.get("ok"))

        # A rejection may arrive as an HTTP 4xx or as an in-stream SSE error on
        # a 2xx response.  Either is a safe rejection; a transport failure
        # (status None), a 5xx, or a 2xx with no error is not.
        http_status = message.status
        http_4xx = isinstance(http_status, int) and 400 <= http_status < 500
        sse_error = error_event is not None
        sse_2xx = isinstance(http_status, int) and 200 <= http_status < 300
        rejection_mode = "http_4xx" if http_4xx else ("sse_error" if sse_error and sse_2xx else "")
        report["rejection"] = {
            "mode": rejection_mode or "none",
            "http_status": http_status,
            "http_4xx": http_4xx,
            "sse_error": sse_error,
            "sse_error_with_2xx": bool(sse_error and sse_2xx),
        }
        checks["rejected_http_4xx_or_sse_error"] = bool(rejection_mode)
        checks["rejected_before_mutation"] = bool(
            all(
                checks[key]
                for key in ("before_get_2xx", "after_get_2xx", "before_files_2xx", "after_files_2xx")
            )
            and rejection_mode
            and before_state.get("transcript_sha256") == after_state.get("transcript_sha256")
            and before_state.get("support_sha256") == after_state.get("support_sha256")
            and before_state.get("updated_at") == after_state.get("updated_at")
            and before_files_state.get("files_sha256") == after_files_state.get("files_sha256")
        )
        checks["foreign_ref_absent_from_transcript"] = bool(after_state.get("ok")) and not _contains_ref(
            (after.payload or {}).get("transcript") if isinstance(after.payload, dict) else None,
            str(descriptor.get("id") or ""),
        )
        checks["no_raw_or_base64_in_events"] = not report["event_scan"].get("hits")
        report["status"] = "passed" if all(checks.values()) else "failed"
    except Exception as exc:  # noqa: BLE001
        report["status"] = "failed"
        report["error"] = f"{type(exc).__name__}: {_sanitize_text(str(exc), token=token, limit=300)}"
    return report


def run_invalid_image(base_url: str, token: str) -> dict[str, Any]:
    report: dict[str, Any] = {"synthetic": True, "checks": {}, "status": "failed"}
    checks: dict[str, bool] = report["checks"]
    try:
        session_id = create_session(base_url, token)
        report["session_id"] = session_id
        before = get_session(base_url, token, session_id)
        before_files = get_files(base_url, token, session_id)
        invalid = b"this is not a PNG image\n"
        result = upload_image(base_url, session_id, token, invalid, filename="photo.png", content_type="image/png")
        after = get_session(base_url, token, session_id)
        after_files = get_files(base_url, token, session_id)
        before_state = _session_snapshot(before)
        before_files_state = _files_snapshot(before_files)
        after_state = _session_snapshot(after)
        after_files_state = _files_snapshot(after_files)
        report["upload"] = {
            "status": result.status,
            "detail": _sanitize_text(result.detail(), token=token, limit=250),
            "scan": _scan_base64(result.text),
        }
        report["before"] = before_state
        report["after"] = after_state
        report["before_files"] = before_files_state
        report["after_files"] = after_files_state
        checks["before_get_2xx"] = bool(before_state.get("ok"))
        checks["after_get_2xx"] = bool(after_state.get("ok"))
        checks["before_files_2xx"] = bool(before_files_state.get("ok"))
        checks["after_files_2xx"] = bool(after_files_state.get("ok"))
        checks["rejected_http_4xx"] = bool(result.status and 400 <= result.status < 500)
        checks["no_mutation"] = bool(
            all(
                checks[key]
                for key in ("before_get_2xx", "after_get_2xx", "before_files_2xx", "after_files_2xx")
            )
            and before_state.get("transcript_sha256") == after_state.get("transcript_sha256")
            and before_state.get("support_sha256") == after_state.get("support_sha256")
            and before_state.get("updated_at") == after_state.get("updated_at")
            and before_files_state.get("files_sha256") == after_files_state.get("files_sha256")
        )
        # A rejected upload must not echo the bytes as base64.
        checks["no_raw_or_base64_in_response"] = not report["upload"]["scan"].get("hits")
        report["status"] = "passed" if all(checks.values()) else "failed"
    except Exception as exc:  # noqa: BLE001
        report["error"] = f"{type(exc).__name__}: {_sanitize_text(str(exc), token=token, limit=300)}"
    return report


def run_text_only(base_url: str, token: str, *, timeout: float = 180.0) -> dict[str, Any]:
    report: dict[str, Any] = {"synthetic": True, "checks": {}, "status": "failed"}
    checks: dict[str, bool] = report["checks"]
    try:
        session_id = create_session(base_url, token)
        report["session_id"] = session_id
        # Negative control: same user-confirmed-model, photo-dependent prompt as
        # the visual sessions, but deliberately no attachment.  Do not weaken
        # the no-visual-claim rule here.
        message, raw_sse, events = post_sse(base_url, session_id, token, {"prompt": PROMPT}, timeout=timeout)
        report["same_prompt_as_visual_cases"] = True
        report["photo_dependent_prompt_without_attachment"] = True
        answer_event = _last_answer_event(events)
        answer = _answer_text(events)
        actions = _action_ids(answer_event or {})
        report["message"] = {"status": message.status, "detail": _sanitize_text(message.detail(), token=token, limit=250)}
        report["events"] = [str(event.get("type") or "") for event in events]
        report["answer_excerpt"] = _sanitize_text(answer, token=token, limit=900)
        report["observed_actions"] = sorted(actions)
        report["event_scan"] = _scan_base64(raw_sse)
        visual_claim, claim_phrases = _has_visual_claim(answer)
        report["visual_claim_phrases"] = claim_phrases
        checks["message_2xx"] = message.ok
        checks["answer_present"] = bool(answer.strip())
        checks["no_error_event"] = _error_event(events) is None
        checks["no_visual_claim"] = not visual_claim
        checks["no_clean_action_without_image"] = "clean_side_brush" not in actions
        checks["no_images_in_answer"] = not _media_from_answer(answer_event or {})
        session_after = get_session(base_url, token, session_id)
        transcript = (session_after.payload or {}).get("transcript") if isinstance(session_after.payload, dict) else None
        report["session_after"] = _session_snapshot(session_after)
        session_scan = _scan_base64(session_after.payload) if session_after.payload is not None else {"hits": {}}
        report["session_scan"] = session_scan
        checks["no_attachment_in_transcript"] = not _transcript_has_media(transcript)
        checks["session_get_2xx"] = session_after.ok
        checks["transcript_no_raw_or_base64"] = not session_scan.get("hits")
        checks["no_raw_or_base64_in_events"] = not report["event_scan"].get("hits")
        report["status"] = "passed" if all(checks.values()) else "failed"
    except Exception as exc:  # noqa: BLE001
        report["error"] = f"{type(exc).__name__}: {_sanitize_text(str(exc), token=token, limit=300)}"
    return report


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Manual visual-product acceptance checker: real session/upload/message "
            "HTTP+SSE against a running product."
        ),
        epilog=(
            "Environment: RVS_VISUAL_URL (or RVS_BASE_URL / RVS_API_BASE), "
            "RVS_ACCESS_TOKEN (or RVS_VISUAL_TOKEN), RVS_VISUAL_OUTPUT. "
            "The output directory must be outside this repository and is required "
            "for a real run; --help alone needs no configuration."
        ),
    )
    parser.add_argument("--url", default=None, help="product base URL; default from env")
    parser.add_argument("--token", default=None, help="access token; prefer the env var to avoid shell history")
    parser.add_argument("--output", default=None, help="new evidence directory outside this repository (required)")
    parser.add_argument("--timeout", type=float, default=300.0, help="message SSE timeout in seconds (default: 300)")
    return parser.parse_args(argv)


def _resolve_config(args: argparse.Namespace) -> tuple[str, str, Path]:
    url_raw = args.url or os.getenv("RVS_VISUAL_URL") or os.getenv("RVS_BASE_URL") or os.getenv("RVS_API_BASE") or ""
    token = args.token or os.getenv("RVS_VISUAL_TOKEN") or os.getenv("RVS_ACCESS_TOKEN") or ""
    base_url = _normalise_base_url(url_raw)
    output_raw = args.output or os.getenv("RVS_VISUAL_OUTPUT") or ""
    if not str(output_raw).strip():
        raise SetupError("missing --output (or RVS_VISUAL_OUTPUT); evidence must be opt-in")
    if args.timeout <= 0:
        raise SetupError("--timeout must be a positive number of seconds")
    output = Path(str(output_raw)).expanduser().resolve()
    if _is_within(output, ROOT):
        raise SetupError("output must be outside the repository source tree")
    try:
        output.mkdir(parents=True, exist_ok=True)
        run_dir = output / f"visual-product-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
        run_dir.mkdir(parents=True, exist_ok=False)
    except OSError as exc:
        raise SetupError(f"cannot create output directory: {type(exc).__name__}") from exc
    return base_url, token, run_dir


def _finalise_report(report: dict[str, Any], token: str) -> dict[str, Any]:
    checks: dict[str, bool] = {}
    media_cases = [case for case in report.get("cases") or [] if case.get("linked_media")]
    media_entries = [entry for case in media_cases for entry in case.get("linked_media") or []]
    for case in report.get("cases") or []:
        for key, value in _case_checks(case).items():
            checks[f"case:{case.get('case')}:{key}"] = bool(value)
        checks[f"case:{case.get('case')}:no_error"] = not case.get("error")
    checks["linked_media_present"] = bool(media_cases)
    checks["linked_media_authorized_get"] = bool(media_entries) and all(
        bool(entry.get("checks", {}).get("get_2xx"))
        and bool(entry.get("checks", {}).get("image_content_type"))
        for entry in media_entries
    )
    checks["linked_media_source_page_16"] = bool(media_entries) and any(
        bool(entry.get("checks", {}).get("source_page_16"))
        and bool(entry.get("checks", {}).get("source_is_pdf"))
        for entry in media_entries
    )
    checks["linked_media_transcript_survival"] = bool(media_cases) and all(
        bool(case.get("checks", {}).get("transcript_linked_media_ref")) for case in media_cases
    )
    checks["linked_media_no_base64"] = bool(media_entries) and all(
        bool(case.get("checks", {}).get("linked_media_no_base64")) for case in media_cases
    )
    for section in ("cross_session", "invalid_image", "text_only"):
        for key, value in _case_checks(report.get(section) or {}).items():
            checks[f"{section}:{key}"] = bool(value)
        checks[f"{section}:no_error"] = not (report.get(section) or {}).get("error")
    for key, value in (report.get("setup") or {}).get("checks", {}).items():
        checks[f"setup:{key}"] = bool(value)
    checks["setup:no_error"] = not (report.get("setup") or {}).get("error")
    pdf = report.get("pdf_source") or {}
    if pdf.get("checks"):
        for key, value in pdf["checks"].items():
            checks[f"pdf:{key}"] = bool(value)
    failures = sorted(name for name, ok in checks.items() if not ok)
    unverified: list[str] = []
    if (report.get("pdf_source") or {}).get("status") == "unverified":
        unverified.append("official PDF page 16 (asset absent or pypdf unavailable)")
    for item in (report.get("setup") or {}).get("unverified") or []:
        unverified.append(str(item))
    for section in ("cross_session",):
        if (report.get(section) or {}).get("status") == "unverified":
            unverified.append(f"{section} (prerequisite unavailable)")
    report["checks"] = checks
    report["failures"] = failures
    report["unverified"] = unverified
    report["status"] = "failed" if failures else ("completed_with_unverified" if unverified else "passed")
    return _sanitize_obj(report, token=token)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        base_url, token, run_dir = _resolve_config(args)
    except SetupError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    report: dict[str, Any] = {
        "schema_version": REPORT_SCHEMA,
        "generated_at": _utc_now(),
        "synthetic": True,
        "data_provenance": "synthetic",
        "not_holdout": True,
        "not_success_rate": True,
        "scope": "manual visual-product acceptance over real session/upload/message SSE; authored synthetic fixtures",
        "target": {"base_url": base_url, "token_present": bool(token), "token_logged": False},
        "prompt": PROMPT,
        "prompt_sha256": _sha256_bytes(PROMPT.encode("utf-8")),
        "prompt_design": {
            "confirmed_model": PROMPT_CONFIRMED_MODEL,
            "model_inferred_from_image": False,
            "text_only_control_uses_same_prompt": True,
            "text_only_control_photo_dependent": PROMPT_TEXT_ONLY_CONTROL_PHOTO_DEPENDENT,
        },
        "fixture_generator": str(FIXTURE_PATH.relative_to(ROOT)),
        "cases": [],
        "setup": {"checks": {}},
    }
    report_path = run_dir / "report.json"
    try:
        module = load_fixture_module()
        health = request_json(base_url, "GET", "/health", token, timeout=30.0)
        report["health"] = {
            "status": health.status,
            "ready": bool((health.payload or {}).get("ready")) if isinstance(health.payload, dict) else None,
            "detail": _sanitize_text(health.detail(), token=token, limit=250),
        }
        report["setup"]["checks"]["health_2xx"] = health.ok
        if health.status in {401, 403}:
            raise SetupError("health endpoint rejected the token; set RVS_ACCESS_TOKEN/RVS_VISUAL_TOKEN")
        if not health.ok:
            raise SetupError(f"health endpoint unavailable: HTTP {health.status}")
        instance = request_json(base_url, "GET", "/instance", token, timeout=30.0)
        pack = (instance.payload or {}).get("business_pack") if isinstance(instance.payload, dict) else None
        pack_id = str((pack or {}).get("pack_id") or "") if isinstance(pack, dict) else ""
        report["instance"] = {"status": instance.status, "business_pack": pack_id or None}
        report["setup"]["checks"]["instance_2xx"] = instance.ok
        if pack_id:
            report["setup"]["checks"]["business_pack_robot_vacuum_visual"] = pack_id == "robot_vacuum_visual"
        else:
            report["setup"].setdefault("unverified", []).append("instance did not expose business_pack")

        report["pdf_source"] = check_pdf_page_16()

        for index, case in enumerate(CASES, start=1):
            case_report = run_visual_case(
                base_url, token, module, case, run_dir, index, timeout=args.timeout
            )
            report["cases"].append(case_report)
            print(f"case {case['case']}: {case_report.get('error') or 'done'}", file=sys.stderr)

        source = next((case for case in report["cases"] if case.get("case") == "fibers"), None)
        report["cross_session"] = run_cross_session(
            base_url, token, source or {}, timeout=min(args.timeout, 180.0)
        )
        report["invalid_image"] = run_invalid_image(base_url, token)
        report["text_only"] = run_text_only(
            base_url, token, timeout=min(args.timeout, 180.0)
        )
    except SetupError as exc:
        report["setup"]["error"] = _sanitize_text(str(exc), token=token)
        report["setup"]["checks"]["setup_ok"] = False
    except Exception as exc:  # noqa: BLE001 - always leave sanitized evidence
        report["setup"]["error"] = f"{type(exc).__name__}: {_sanitize_text(str(exc), token=token, limit=400)}"
        report["setup"]["checks"]["setup_ok"] = False

    final = _finalise_report(report, token)
    report_path.write_text(json.dumps(final, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    summary = {
        "status": final["status"],
        "synthetic": True,
        "report": str(report_path),
        "cases": [
            {
                "case": case.get("case"),
                "expected_action": case.get("expected_action"),
                "observed_actions": case.get("observed_actions"),
                "failed_checks": [key for key, ok in _case_checks(case).items() if not ok],
            }
            for case in final.get("cases") or []
        ],
        "failures": final["failures"],
        "unverified": final["unverified"],
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if final["status"] in {"passed", "completed_with_unverified"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
