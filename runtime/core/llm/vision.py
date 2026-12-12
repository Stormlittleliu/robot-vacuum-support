# -*- coding: utf-8 -*-
"""Narrow, real image-observation adapter.

This module answers one question only: what physical properties are *visible*
in one supplied image.  It must not infer or claim that a cleaning procedure,
an operation or a repair action has happened or completed.

The provider call is the official DeepSeek OpenAI-compatible
``POST https://api.deepseek.com/chat/completions`` made with the standard
library.  Only the exact official HTTPS host and canonical root/``/v1``/
completion paths are accepted; URL userinfo, explicit ports, query strings and
fragments are rejected.  Redirects are never followed, so the Authorization
header and the image payload cannot cross origins.  Credentials, the raw image,
request bodies and provider response bodies are never logged or copied into
exception text.  The only provider detail that may cross the boundary is the
numeric HTTP status.

The legacy public entry point is :func:`observe_image`, which keeps its fixed
image-observation schema for older routes.  :func:`observe_profile` is the
generic entry point: the business pack declares the focus, field names and
allowed enum values, and the adapter returns exactly those declared fields.
Callers receive either a schema-checked observation or
:class:`VisionUnavailable`.  Provider-controlled description text is never
returned: the legacy ``description`` field is a canonical plain-text rendering
of the validated enums, and the generic path drops every undeclared provider
field.
"""
from __future__ import annotations

import base64
import io
import json
import os
import re
import warnings
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

if TYPE_CHECKING:
    # The contract lives in the platform/business boundary module and is
    # created in parallel.  Runtime access is structural so this module never
    # depends on a concrete business pack.
    from modules.business.protocol import ObservationProfile

DEFAULT_MODEL = "deepseek-flash"
DEFAULT_BASE_URL = "https://api.deepseek.com"
OFFICIAL_ENDPOINT = "https://api.deepseek.com/chat/completions"

API_KEY_ENV = "DEEPSEEK_API_KEY"
MODEL_ENV = "AH_VISION_MODEL"
BASE_URL_ENV = "AH_VISION_BASE_URL"

REQUEST_TIMEOUT_SECONDS = 30.0
MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_RESPONSE_BYTES = 1024 * 1024
MAX_DESCRIPTION_CHARS = 500
MAX_FOCUS_CHARS = 200
MAX_PROFILE_FOCUS_CHARS = 200
MAX_TOKENS = 512
MAX_GENERIC_PROMPT_CHARS = 4000
MAX_GENERIC_ANSWER_CHARS = 4000

GENERIC_IMAGE_DEFAULT_PROMPT = "请描述这张图片中可见的内容。"

#: Bounded exposure sampling.  Reject only an overwhelmingly dark image with a
#: tight luminance range; a readable dim image or a dark image with bright local
#: foreground still goes to the model.
DARK_EXPOSURE_THUMBNAIL = 64
DARK_EXPOSURE_P99_MAX = 24
DARK_EXPOSURE_RANGE_MAX = 20

MIME_TYPES = frozenset({"image/jpeg", "image/png", "image/webp", "image/gif"})
_MIME_ALIASES = {"image/jpg": "image/jpeg"}

VISION_UNAVAILABLE_MESSAGE = "视觉服务暂时不可用，请稍后重试。"
VISION_NOT_CONFIGURED_MESSAGE = "视觉服务凭据未配置，请联系管理员。"
VISION_ENDPOINT_INVALID_MESSAGE = "视觉服务端点配置无效，请联系管理员。"
VISION_MODEL_INVALID_MESSAGE = "视觉服务模型配置无效，请联系管理员。"

_OFFICIAL_HOST = "api.deepseek.com"
_ALLOWED_ENDPOINT_PATHS = frozenset(
    {
        "",
        "/",
        "/v1",
        "/v1/",
        "/chat/completions",
        "/chat/completions/",
        "/v1/chat/completions",
        "/v1/chat/completions/",
    }
)

_UNCLEAR_DESCRIPTION = "图片不够清晰，无法确认可见状态。"
_SAFE_UNCLEAR = {
    "visibility": "unclear",
    "part": "unknown",
    "condition": "unknown",
    "description": _UNCLEAR_DESCRIPTION,
}
_VISIBILITY_VALUES = frozenset({"clear", "unclear"})
_PART_VALUES = frozenset({"side_brush", "other", "unknown"})
_CONDITION_VALUES = frozenset({"obstructed", "clear", "unknown"})
_PART_LABELS = {"side_brush": "边刷", "other": "其他部件", "unknown": "部件"}
_CONDITION_LABELS = {
    "clear": "未见阻塞",
    "obstructed": "存在阻塞",
    "unknown": "无法确认是否阻塞",
}

_SYSTEM_PROMPT = (
    "你是一个只做图像观察的视觉模块。只描述图片中直接可见的物理属性；"
    "不得推断或声称任何清洁流程、远程操作、维修动作已经执行或完成，"
    "也不得给出维修结论。看不清时必须如实标记为不清楚，不要猜测。"
    "只输出一个 JSON 对象，不要输出 Markdown 代码块或额外解释。"
    'JSON 字段固定为：{"visibility":"clear|unclear",'
    '"part":"side_brush|other|unknown",'
    '"condition":"obstructed|clear|unknown",'
    '"description":"简短中文描述"}。'
    "visibility 为 unclear 时，part 与 condition 必须是 unknown。"
)

_GENERIC_SYSTEM_PROMPT = (
    "你是一个中文通用助手。只根据用户提供的图片和当前问题回答；"
    "如果图片看不清或信息不足，要明确说明，不要猜测，不要编造图片中"
    "不存在的内容，也不要声称已经完成任何维修或操作。"
)

_PROFILE_SYSTEM_PROMPT = (
    "你是一个只做图像观察的视觉模块。只描述图片中直接可见的客观属性；"
    "不得推断或声称任何操作、流程或处理动作已经执行或完成，"
    "也不得给出结论或建议。看不清时按 schema 中声明的取值如实标记，"
    "不要猜测。只输出一个 JSON 对象，不要输出 Markdown 代码块或额外解释。"
    "严格使用给定字段名和枚举值，不得新增字段。"
)

_FENCED_JSON = re.compile(
    r"\A\s*```(?:json)?[ \t]*\r?\n?(.*?)\r?\n?\s*```\s*\Z",
    re.IGNORECASE | re.DOTALL,
)


class VisionUnavailable(RuntimeError):
    """A safe, typed failure for a provider/transport problem.

    ``status``/``status_code`` carry only the numeric HTTP status (or ``None``
    when no status was available).  The message never contains the API key,
    the image, request data or a provider response body.
    """

    def __init__(
        self,
        message: str = VISION_UNAVAILABLE_MESSAGE,
        *,
        status: int | None = None,
    ) -> None:
        self.status = status
        self.status_code = status
        self.http_status = status
        if status is not None:
            message = f"{message}（HTTP {status}）"
        super().__init__(message)


def _safe_unclear() -> dict:
    """Return a fresh safe fallback for malformed/unknown structured output."""
    return dict(_SAFE_UNCLEAR)


def _canonical_description(visibility: str, part: str, condition: str) -> str:
    """Render a deterministic description from validated enums only.

    The provider's own description is never copied into the result.  Business
    logic should branch on the enum fields; this text is display-only.
    """
    if visibility == "unclear":
        return _UNCLEAR_DESCRIPTION
    text = (
        f"{_PART_LABELS[part]}可见，{_CONDITION_LABELS[condition]}。"
    )
    return text[:MAX_DESCRIPTION_CHARS]


class _NoRedirectHandler(HTTPRedirectHandler):
    """Refuse every redirect so credentials/image never reach another origin."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _open_url(request: Request, timeout: float):
    """Single network seam; tests replace this with a deterministic double."""
    opener = build_opener(_NoRedirectHandler())
    return opener.open(request, timeout=timeout)


def _validated_image(data: bytes) -> bytes:
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise TypeError("data must be bytes")
    raw = bytes(data)
    if not raw:
        raise ValueError("image data must not be empty")
    if len(raw) > MAX_IMAGE_BYTES:
        raise ValueError("image data is too large")
    return raw


def _normalised_mime_type(mime_type: str) -> str:
    if not isinstance(mime_type, str):
        raise TypeError("mime_type must be a string")
    value = mime_type.strip().lower()
    value = _MIME_ALIASES.get(value, value)
    if value not in MIME_TYPES:
        raise ValueError("unsupported image mime type")
    return value


def _normalised_focus(focus: str) -> str:
    if not isinstance(focus, str):
        raise TypeError("focus must be a string")
    # Focus is a short observation hint, not an instruction channel.  Collapse
    # whitespace/newlines and bound its size before putting it in the prompt.
    value = " ".join(focus.split())
    if not value:
        value = "图片中可见的机器人部件与状态"
    return value[:MAX_FOCUS_CHARS]


def _normalised_profile_focus(focus: str) -> str:
    """Normalise the pack-declared focus without adding platform vocabulary.

    The focus comes from a trusted pack, but it is still a single bounded text
    hint rather than a place to smuggle instructions or newlines.
    """
    value = " ".join(focus.split())
    if not value:
        value = "图片中直接可见的客观属性"
    return value[:MAX_PROFILE_FOCUS_CHARS]


def _model_name() -> str:
    value = (os.getenv(MODEL_ENV) or "").strip()
    if not value:
        return DEFAULT_MODEL
    if value.lower() != DEFAULT_MODEL:
        # An old/custom model must fail closed rather than silently sending
        # the image to a non-DeepSeek deployment.
        raise VisionUnavailable(VISION_MODEL_INVALID_MESSAGE)
    return DEFAULT_MODEL


def _endpoint() -> str:
    value = (os.getenv(BASE_URL_ENV) or "").strip()
    if not value:
        return OFFICIAL_ENDPOINT
    # Keep the endpoint policy deliberately strict: only the official HTTPS
    # host, no userinfo, no explicit port, no query string, no fragment, and
    # only root, /v1, or canonical chat-completions paths.
    if (
        any(ord(char) < 0x20 or char.isspace() for char in value)
        or "\\" in value
        or "#" in value
        or "?" in value
        # Reject userinfo before urlsplit so a malformed/Unicode/bracket URL
        # cannot echo a raw ValueError through the safe boundary.
        or "@" in value
    ):
        raise VisionUnavailable(VISION_ENDPOINT_INVALID_MESSAGE)
    try:
        parsed = urlsplit(value)
        hostname = parsed.hostname
        port = parsed.port  # trigger malformed-port validation
    except ValueError:
        # Covers malformed bracket IPv6 and Unicode NFKC netloc ValueError.
        raise VisionUnavailable(VISION_ENDPOINT_INVALID_MESSAGE) from None
    if (
        parsed.scheme.lower() != "https"
        or not parsed.netloc
        or not hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or port is not None
        # Exact netloc also rejects an explicit empty port
        # (``api.deepseek.com:``) and every arbitrary host.
        or parsed.netloc.lower() != _OFFICIAL_HOST
        or hostname.lower() != _OFFICIAL_HOST
        or parsed.path not in _ALLOWED_ENDPOINT_PATHS
    ):
        raise VisionUnavailable(VISION_ENDPOINT_INVALID_MESSAGE)
    return OFFICIAL_ENDPOINT


def _api_key() -> str:
    value = os.getenv(API_KEY_ENV) or ""
    key = value.strip()
    # Refuse header-injection attempts without echoing the value.
    if not key or "\r" in key or "\n" in key:
        raise VisionUnavailable(VISION_NOT_CONFIGURED_MESSAGE)
    return key


def _data_uri(raw: bytes, mime_type: str) -> str:
    encoded = base64.b64encode(raw).decode("ascii")
    return f"data:{mime_type};base64,{encoded}"


def _build_payload(raw: bytes, mime_type: str, focus: str, model: str) -> dict:
    user_text = (
        f"观察重点：{focus}\n"
        "请判断该部件在图片中是否清晰可见（visibility），它属于边刷还是其他"
        "部件（part），以及可见状态下是否存在遮挡、缠绕等物理阻塞"
        "（condition）。看不清时必须使用 unclear/unknown，不要猜测。"
        "只返回 JSON。"
    )
    return {
        "model": model,
        "messages": [
            {"role": "system", "content": _SYSTEM_PROMPT},
            {
                "role": "user",
                "content": [
                    {
                        "type": "image_url",
                        "image_url": {"url": _data_uri(raw, mime_type)},
                    },
                    {"type": "text", "text": user_text},
                ],
            },
        ],
        "temperature": 0,
        "max_tokens": MAX_TOKENS,
        "thinking": {"type": "disabled"},
        "response_format": {"type": "json_object"},
    }


def _profile_expectations(
    profile: "ObservationProfile",
) -> tuple[
    str,
    tuple[tuple[str, tuple[str, ...], dict[str, str]], ...],
    dict[str, str],
    dict[str, Any],
]:
    """Validate one structural profile and derive its defaults and schema.

    Returns ``(focus, declarations, defaults, schema)``.  ``declarations``
    holds ``(field_name, declared_values, canonical_lookup)`` in profile order.
    A malformed profile is a programming error in the pack, so it fails before
    any credential or network access.
    """
    focus = getattr(profile, "focus", None)
    fields = getattr(profile, "fields", None)
    fallback = getattr(profile, "fallback", None)
    if not isinstance(focus, str):
        raise TypeError("profile.focus must be a string")
    if not isinstance(fields, Mapping):
        raise TypeError("profile.fields must be a mapping")
    if not isinstance(fallback, Mapping):
        raise TypeError("profile.fallback must be a mapping")
    if not fields:
        raise ValueError("profile.fields must not be empty")

    declarations: list[tuple[str, tuple[str, ...], dict[str, str]]] = []
    for name, values in fields.items():
        if not isinstance(name, str) or not name or name != name.strip():
            raise ValueError("profile.fields keys must be non-empty strings")
        if isinstance(values, (str, bytes, bytearray)) or not isinstance(
            values, Sequence
        ):
            raise TypeError("profile.fields values must be sequences of strings")
        enum_values = tuple(values)
        if not enum_values:
            raise ValueError("profile.fields values must not be empty")
        canonical: dict[str, str] = {}
        for value in enum_values:
            if (
                not isinstance(value, str)
                or not value
                or value != value.strip()
            ):
                raise ValueError(
                    "profile.fields enum values must be non-empty strings"
                )
            key = value.lower()
            existing = canonical.get(key)
            if existing is not None and existing != value:
                raise ValueError(
                    "profile.fields enum values must be unique ignoring case"
                )
            canonical[key] = value
        declarations.append((name, enum_values, canonical))

    if set(fallback.keys()) != set(fields.keys()):
        raise ValueError(
            "profile.fallback must define exactly the declared fields"
        )
    defaults: dict[str, str] = {}
    for name, _enum_values, canonical in declarations:
        value = fallback[name]
        if not isinstance(value, str):
            raise TypeError("profile.fallback values must be strings")
        selected = canonical.get(value.strip().lower())
        if selected is None:
            raise ValueError(
                "profile.fallback values must be declared enum values"
            )
        defaults[name] = selected

    schema = {
        "type": "object",
        "properties": {
            name: {"type": "string", "enum": list(enum_values)}
            for name, enum_values, _canonical in declarations
        },
        "required": [name for name, _values, _canonical in declarations],
        "additionalProperties": False,
    }
    return _normalised_profile_focus(focus), tuple(declarations), defaults, schema


def _build_profile_payload(
    raw: bytes,
    mime_type: str,
    focus: str,
    schema: dict[str, Any],
    model: str,
) -> dict:
    schema_text = json.dumps(
        schema, ensure_ascii=False, separators=(",", ":")
    )
    user_text = (
        f"观察重点：{focus}\n"
        "只根据图片中直接可见的内容填写字段。必须严格使用下面的 JSON Schema："
        "字段名、枚举值和结构都不能改动，不得输出 schema 之外的字段。\n"
        f"JSON Schema：{schema_text}"
    )
    return {
        "model": model,
        "messages": [
            {"role": "system", "content": _PROFILE_SYSTEM_PROMPT},
            {
                "role": "user",
                "content": [
                    {
                        "type": "image_url",
                        "image_url": {"url": _data_uri(raw, mime_type)},
                    },
                    {"type": "text", "text": user_text},
                ],
            },
        ],
        "temperature": 0,
        "max_tokens": MAX_TOKENS,
        "thinking": {"type": "disabled"},
        "response_format": {"type": "json_object"},
    }


def _normalised_generic_prompt(prompt: str) -> str:
    if not isinstance(prompt, str):
        raise TypeError("prompt must be a string")
    value = prompt.strip()
    if not value:
        value = GENERIC_IMAGE_DEFAULT_PROMPT
    return value[:MAX_GENERIC_PROMPT_CHARS]


def _clean_generic_answer(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.replace("\r\n", "\n").replace("\r", "\n")
    text = "".join(
        character
        for character in text
        if character in "\n\t" or ord(character) >= 32
    ).strip()
    if not text:
        return None
    return text[:MAX_GENERIC_ANSWER_CHARS]


def _build_generic_payload(
    raw: bytes, mime_type: str, prompt: str, model: str
) -> dict:
    return {
        "model": model,
        "messages": [
            {"role": "system", "content": _GENERIC_SYSTEM_PROMPT},
            {
                "role": "user",
                "content": [
                    {
                        "type": "image_url",
                        "image_url": {"url": _data_uri(raw, mime_type)},
                    },
                    {"type": "text", "text": prompt},
                ],
            },
        ],
        "temperature": 0,
        "max_tokens": MAX_TOKENS,
        "thinking": {"type": "disabled"},
    }


def _exception_status(exc: BaseException) -> int | None:
    for attr in ("code", "status", "status_code", "http_status"):
        value = getattr(exc, attr, None)
        try:
            if value is not None:
                return int(value)
        except (TypeError, ValueError):
            pass
    response = getattr(exc, "response", None)
    for attr in ("status", "status_code", "code"):
        value = getattr(response, attr, None)
        try:
            if value is not None:
                return int(value)
        except (TypeError, ValueError):
            pass
    return None


def _response_status(response) -> int | None:
    for attr in ("status", "code", "status_code"):
        value = getattr(response, attr, None)
        try:
            if value is not None:
                return int(value)
        except (TypeError, ValueError):
            pass
    return None


def _read_response(response) -> bytes:
    try:
        raw = response.read(MAX_RESPONSE_BYTES + 1)
    except TypeError:
        # Some small test/transport doubles expose read() without a size arg.
        raw = response.read()
    if not isinstance(raw, (bytes, bytearray, memoryview)):
        raise VisionUnavailable()
    raw = bytes(raw)
    if len(raw) > MAX_RESPONSE_BYTES:
        raise VisionUnavailable()
    return raw


def _close(response) -> None:
    close = getattr(response, "close", None)
    if not callable(close):
        return
    try:
        close()
    except Exception:
        # Closing a response is best effort and must never mask the outcome.
        pass


def _post_json(endpoint: str, payload: dict, api_key: str) -> object:
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode(
        "utf-8"
    )
    try:
        request = Request(
            endpoint,
            data=body,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            method="POST",
        )
    except Exception:
        raise VisionUnavailable(VISION_ENDPOINT_INVALID_MESSAGE) from None
    try:
        response = _open_url(request, timeout=REQUEST_TIMEOUT_SECONDS)
    except Exception as exc:
        status = _exception_status(exc)
        close = getattr(exc, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                pass
        raise VisionUnavailable(status=status) from None

    try:
        status = _response_status(response)
        if status is not None and not 200 <= status < 300:
            # Do not read or keep the error body.
            raise VisionUnavailable(status=status)
        raw = _read_response(response)
    except VisionUnavailable:
        raise
    except Exception:
        raise VisionUnavailable() from None
    finally:
        _close(response)

    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        # Bad structured output is handled as a safe "unclear" observation.
        return None


def _content_text(payload: object) -> str | None:
    if not isinstance(payload, dict):
        return None
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        return None
    choice = choices[0] if isinstance(choices[0], dict) else None
    if choice is None:
        return None
    message = choice.get("message")
    if not isinstance(message, dict):
        return None
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        chunks = []
        for part in content:
            if isinstance(part, str):
                chunks.append(part)
            elif isinstance(part, dict):
                text = part.get("text")
                if isinstance(text, str) and part.get("type") in {
                    "text",
                    "output_text",
                }:
                    chunks.append(text)
        return "".join(chunks) if chunks else None
    return None


def _strip_code_fence(text: str) -> str:
    match = _FENCED_JSON.match(text)
    if match is not None:
        return match.group(1).strip()
    return text.strip()


def _enum_value(value: object, allowed: frozenset[str]) -> str | None:
    if not isinstance(value, str):
        return None
    normalised = value.strip().lower()
    return normalised if normalised in allowed else None


def _parse_observation(payload: object) -> dict | None:
    text = _content_text(payload)
    if text is None:
        return None
    text = _strip_code_fence(text)
    if not text:
        return None
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None

    visibility = _enum_value(data.get("visibility"), _VISIBILITY_VALUES)
    part = _enum_value(data.get("part"), _PART_VALUES)
    condition = _enum_value(data.get("condition"), _CONDITION_VALUES)
    description = data.get("description")
    if visibility is None or part is None or condition is None:
        return None
    # Validate the provider field without ever returning its arbitrary text.
    if not isinstance(description, str) or not description.strip():
        return None
    if len(description) > MAX_DESCRIPTION_CHARS:
        return None

    # Safety oracle: an unclear image must not carry a claimed part/condition.
    if visibility == "unclear" and (part != "unknown" or condition != "unknown"):
        return None

    return {
        "visibility": visibility,
        "part": part,
        "condition": condition,
        "description": _canonical_description(visibility, part, condition),
    }


def _parse_profile_observation(
    payload: object,
    declarations: tuple[tuple[str, tuple[str, ...], dict[str, str]], ...],
    defaults: dict[str, str],
) -> dict[str, str]:
    """Project provider content onto exactly the profile's declared fields.

    Missing, non-string or undeclared enum values make the whole response a
    schema non-match, so the precise profile defaults are returned.  Extra
    provider keys and prose are never copied across the boundary.
    """
    text = _content_text(payload)
    if text is None:
        return dict(defaults)
    text = _strip_code_fence(text)
    if not text:
        return dict(defaults)
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, ValueError):
        return dict(defaults)
    if not isinstance(data, dict):
        return dict(defaults)

    result: dict[str, str] = {}
    for name, _enum_values, canonical in declarations:
        value = data.get(name)
        if not isinstance(value, str):
            return dict(defaults)
        selected = canonical.get(value.strip().lower())
        if selected is None:
            return dict(defaults)
        result[name] = selected
    return result


def _histogram_percentile(
    histogram: list[int], total: int, percentile: int
) -> int:
    # Nearest-rank percentile over the bounded thumbnail histogram.
    target = max(1, (total * percentile + 99) // 100)
    cumulative = 0
    for value, count in enumerate(histogram):
        cumulative += count
        if cumulative >= target:
            return value
    return 255


def _luminance_percentiles(raw: bytes) -> tuple[int, int] | None:
    """Return ``(p01, p99)`` from a small thumbnail, or ``None`` if unreadable.

    Pillow is already a product dependency.  Decode/exposure problems are
    intentionally not user-visible: malformed bytes keep the existing path
    (caller's missing-key/model policy), while a measurable crushed image is
    rejected before any credential or network request.
    """
    try:
        from PIL import Image
    except ImportError:  # pragma: no cover - declared product dependency
        return None
    try:
        with warnings.catch_warnings():
            bomb_warning = getattr(Image, "DecompressionBombWarning", None)
            if bomb_warning is not None:
                warnings.simplefilter("error", bomb_warning)
            with Image.open(io.BytesIO(raw)) as image:
                image.seek(0)
                image.thumbnail(
                    (DARK_EXPOSURE_THUMBNAIL, DARK_EXPOSURE_THUMBNAIL)
                )
                with image.convert("L") as gray:
                    histogram = gray.histogram()
    except Exception:  # noqa: BLE001 - unreadable/oversized image: no guard
        return None
    total = sum(histogram)
    if total <= 0:
        return None
    return (
        _histogram_percentile(histogram, total, 1),
        _histogram_percentile(histogram, total, 99),
    )


def _exposure_is_unreadable(raw: bytes) -> bool:
    percentiles = _luminance_percentiles(raw)
    if percentiles is None:
        return False
    p01, p99 = percentiles
    return (
        p99 <= DARK_EXPOSURE_P99_MAX
        and (p99 - p01) <= DARK_EXPOSURE_RANGE_MAX
    )


def answer_image_question(
    data: bytes,
    mime_type: str,
    *,
    prompt: str,
) -> str:
    """Answer one ordinary image question through the same safe transport.

    This is the generic multimodal path: no side-brush schema, fixture, or T4
    rule is involved.  Provider text is bounded and stripped of control
    characters; transport/configuration failures remain the typed safe
    :class:`VisionUnavailable`.
    """
    raw = _validated_image(data)
    normalised_mime = _normalised_mime_type(mime_type)
    generic_prompt = _normalised_generic_prompt(prompt)
    key = _api_key()
    payload = _build_generic_payload(
        raw, normalised_mime, generic_prompt, _model_name()
    )
    response_payload = _post_json(_endpoint(), payload, key)
    answer = _clean_generic_answer(_content_text(response_payload))
    if answer is None:
        raise VisionUnavailable()
    return answer


def observe_profile(
    data: bytes, mime_type: str, *, profile: "ObservationProfile"
) -> dict[str, str]:
    """Observe one image against a generic, pack-declared profile.

    ``profile.focus`` is sent as the trusted observation hint.  The prompt
    includes an exact generated JSON Schema for ``profile.fields`` and their
    ordered enum values.  The returned mapping contains exactly the declared
    field names and canonical declared enum values; undeclared provider keys
    and prose never cross the boundary.

    Any malformed, missing or undeclared value returns fresh copies of
    ``profile.fallback``.  A crushed-dark image returns those defaults before
    the credential check and before any provider call.  Transport and
    configuration failures remain the typed :class:`VisionUnavailable`.
    """
    raw = _validated_image(data)
    normalised_mime = _normalised_mime_type(mime_type)
    focus_text, declarations, defaults, schema = _profile_expectations(profile)
    if _exposure_is_unreadable(raw):
        # The deterministic dark-image gate wins before credentials/network.
        return dict(defaults)
    key = _api_key()
    payload = _build_profile_payload(
        raw, normalised_mime, focus_text, schema, _model_name()
    )
    response_payload = _post_json(_endpoint(), payload, key)
    return _parse_profile_observation(response_payload, declarations, defaults)


def observe_image(data: bytes, mime_type: str, *, focus: str) -> dict:
    """Observe visible properties in one image.

    Returns ``{"visibility", "part", "condition", "description"}`` with the
    schema checked above.  Malformed/unknown model output yields a safe
    ``unclear/unknown/unknown`` observation.  Provider or transport failures
    raise :class:`VisionUnavailable` with a generic message and numeric status.

    No response is cached and no staged/fake inference is performed.
    """
    raw = _validated_image(data)
    normalised_mime = _normalised_mime_type(mime_type)
    focus_text = _normalised_focus(focus)
    if _exposure_is_unreadable(raw):
        # Measured crushing is a deterministic observation, not a provider
        # question: no credential check and no network call are needed.
        return _safe_unclear()
    key = _api_key()
    payload = _build_payload(raw, normalised_mime, focus_text, _model_name())
    response_payload = _post_json(_endpoint(), payload, key)
    parsed = _parse_observation(response_payload)
    return parsed if parsed is not None else _safe_unclear()


__all__ = [
    "VisionUnavailable",
    "answer_image_question",
    "observe_image",
    "observe_profile",
]
