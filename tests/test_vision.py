# -*- coding: utf-8 -*-
"""Deterministic component tests for the image-observation adapter.

These tests never contact a provider.  A strict opener double records the
actual ``urllib`` request so the tests can prove that the passed bytes are the
ones encoded in the data URI, that the configured endpoint/model/key are used,
that only HTTPS endpoints without userinfo/fragments are accepted, that
redirects are declined, and that failures expose only a generic message plus a
numeric status.  Returned descriptions are canonical enum renderings, never
provider-controlled text.
"""
from __future__ import annotations

import base64
import io
import json
import sys
from pathlib import Path
from urllib.error import HTTPError

import pytest
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "runtime"))

from core.llm import vision  # noqa: E402


class FakeResponse:
    def __init__(self, body: bytes = b"", *, status: int | None = 200):
        self.body = body
        self.status = status
        self.closed = False
        self.read_calls: list[int] = []

    def read(self, size: int = -1) -> bytes:
        self.read_calls.append(size)
        if size is None or size < 0:
            return self.body
        return self.body[:size]

    def close(self) -> None:
        self.closed = True


class Opener:
    def __init__(self, response=None, exc: BaseException | None = None):
        self.response = response
        self.exc = exc
        self.calls: list[tuple[object, float | None]] = []

    def __call__(self, request, timeout=None):
        self.calls.append((request, timeout))
        if self.exc is not None:
            raise self.exc
        return self.response


def _png_bytes(image: Image.Image) -> bytes:
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def _gradient_png(max_value: int) -> bytes:
    image = Image.new("L", (100, 100))
    image.putdata(
        [
            (x * 7 + y * 11) % (max_value + 1)
            for y in range(100)
            for x in range(100)
        ]
    )
    return _png_bytes(image)


def _dark_png() -> bytes:
    image = Image.new("L", (100, 100))
    image.putdata(
        [
            1 + ((x * 7 + y * 11) % 19)
            for y in range(100)
            for x in range(100)
        ]
    )
    return _png_bytes(image)


def _dark_with_bright_foreground_png() -> bytes:
    from PIL import ImageDraw

    image = Image.new("L", (100, 100), 5)
    ImageDraw.Draw(image).rectangle((10, 10, 29, 29), fill=220)
    return _png_bytes(image)


def _uniform_png(value: int) -> bytes:
    return _png_bytes(Image.new("L", (100, 100), value))


def _completion(content, *, status: int | None = 200) -> FakeResponse:
    body = json.dumps(
        {"choices": [{"message": {"role": "assistant", "content": content}}]}
    ).encode("utf-8")
    return FakeResponse(body, status=status)


def _install(monkeypatch, response=None, exc: BaseException | None = None) -> Opener:
    opener = Opener(response=response, exc=exc)
    monkeypatch.setattr(vision, "_open_url", opener)
    return opener


@pytest.fixture()
def configured(monkeypatch):
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test-secret-value")
    monkeypatch.setenv("AH_VISION_MODEL", "deepseek-flash")
    monkeypatch.setenv("AH_VISION_BASE_URL", "https://api.deepseek.com/v1/")
    return {
        "key": "sk-test-secret-value",
        "model": "deepseek-flash",
        "endpoint": "https://api.deepseek.com/chat/completions",
    }


def test_request_uses_configured_endpoint_model_and_exact_image_bytes(
    monkeypatch, configured
):
    image = b"\x89PNG\r\n\x1a\n" + bytes(range(16)) + b"\xff\x00"
    observation = {
        "visibility": "clear",
        "part": "side_brush",
        "condition": "obstructed",
        "description": "边刷被毛发缠绕。",
    }
    response = _completion("```json\n" + json.dumps(observation) + "\n```")
    opener = _install(monkeypatch, response=response)
    monkeypatch.setenv("DASHSCOPE_API_KEY", "sk-legacy-must-not-be-used")

    result = vision.observe_image(image, "image/png", focus="边刷是否被缠绕")

    assert result == {
        **observation,
        "description": "边刷可见，存在阻塞。",
    }
    assert observation["description"] not in result["description"]
    assert len(opener.calls) == 1
    request, timeout = opener.calls[0]
    assert timeout == vision.REQUEST_TIMEOUT_SECONDS
    assert request.get_method() == "POST"
    assert request.full_url == configured["endpoint"]

    body = json.loads(request.data.decode("utf-8"))
    assert body["model"] == configured["model"]
    assert body["temperature"] == 0
    assert body["max_tokens"] == vision.MAX_TOKENS
    assert body["thinking"] == {"type": "disabled"}
    assert body["response_format"] == {"type": "json_object"}
    assert body["messages"][0]["role"] == "system"
    assert "不得推断" in body["messages"][0]["content"]
    assert "JSON" in body["messages"][0]["content"]

    content = body["messages"][1]["content"]
    image_part = next(part for part in content if part["type"] == "image_url")
    text_part = next(part for part in content if part["type"] == "text")
    prefix = "data:image/png;base64,"
    assert image_part["image_url"]["url"].startswith(prefix)
    assert base64.b64decode(image_part["image_url"]["url"][len(prefix) :]) == image
    assert "边刷是否被缠绕" in text_part["text"]

    headers = {key.lower(): value for key, value in request.header_items()}
    assert headers["authorization"] == f"Bearer {configured['key']}"
    assert headers["content-type"] == "application/json"
    assert response.closed is True


def test_defaults_are_used_when_environment_is_absent(monkeypatch):
    monkeypatch.delenv("AH_VISION_MODEL", raising=False)
    monkeypatch.delenv("AH_VISION_BASE_URL", raising=False)
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "k")
    opener = _install(
        monkeypatch,
        response=_completion(
            json.dumps(
                {
                    "visibility": "unclear",
                    "part": "unknown",
                    "condition": "unknown",
                    "description": "图片模糊。",
                }
            )
        ),
    )

    vision.observe_image(b"image", "image/jpeg", focus="边刷")

    request = opener.calls[0][0]
    body = json.loads(request.data.decode("utf-8"))
    assert request.full_url == vision.OFFICIAL_ENDPOINT
    assert body["model"] == "deepseek-flash"


def test_base_url_already_containing_chat_completions_is_not_duplicated(
    monkeypatch, configured
):
    monkeypatch.setenv(
        "AH_VISION_BASE_URL",
        "https://api.deepseek.com/v1/chat/completions/",
    )
    opener = _install(
        monkeypatch,
        response=_completion(
            json.dumps(
                {
                    "visibility": "clear",
                    "part": "other",
                    "condition": "clear",
                    "description": "可见其他部件。",
                }
            )
        ),
    )

    vision.observe_image(b"image", "image/webp", focus="部件")

    assert opener.calls[0][0].full_url == vision.OFFICIAL_ENDPOINT


@pytest.mark.parametrize(
    "base_url",
    [
        "https://api.deepseek.com",
        "https://api.deepseek.com/",
        "https://api.deepseek.com/v1",
        "https://api.deepseek.com/v1/",
        "https://api.deepseek.com/chat/completions",
        "https://api.deepseek.com/chat/completions/",
        "https://api.deepseek.com/v1/chat/completions",
        "https://api.deepseek.com/v1/chat/completions/",
        "https://API.DEEPSEEK.COM/v1",
    ],
)
def test_official_endpoint_variants_are_canonicalized(
    monkeypatch, configured, base_url
):
    monkeypatch.setenv("AH_VISION_BASE_URL", base_url)
    opener = _install(
        monkeypatch,
        response=_completion(
            json.dumps(
                {
                    "visibility": "unclear",
                    "part": "unknown",
                    "condition": "unknown",
                    "description": "图片模糊。",
                }
            )
        ),
    )

    vision.observe_image(b"image", "image/png", focus="边刷")

    request = opener.calls[0][0]
    assert request.full_url == vision.OFFICIAL_ENDPOINT
    body = json.loads(request.data.decode("utf-8"))
    assert body["model"] == "deepseek-flash"


def test_legacy_dashscope_key_has_no_fallback(monkeypatch, configured):
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.setenv("DASHSCOPE_API_KEY", "sk-legacy-dashscope-only")
    opener = _install(monkeypatch, response=_completion("{}"))

    with pytest.raises(vision.VisionUnavailable) as caught:
        vision.observe_image(b"image", "image/png", focus="边刷")

    text = str(caught.value)
    assert "DASHSCOPE_API_KEY" not in text
    assert "DEEPSEEK_API_KEY" not in text
    assert "sk-legacy-dashscope-only" not in text
    assert opener.calls == []


def test_old_dashscope_endpoint_fails_closed(monkeypatch, configured):
    monkeypatch.setenv(
        "AH_VISION_BASE_URL",
        "https://dashscope.aliyuncs.com/compatible-mode/v1",
    )
    opener = _install(monkeypatch, response=_completion("{}"))

    with pytest.raises(vision.VisionUnavailable) as caught:
        vision.observe_image(b"image", "image/png", focus="边刷")

    text = str(caught.value)
    assert "dashscope" not in text
    assert "DASHSCOPE_API_KEY" not in text
    assert "sk-test-secret-value" not in text
    assert opener.calls == []


def test_unsupported_model_override_fails_closed(monkeypatch, configured):
    monkeypatch.setenv("AH_VISION_MODEL", "qwen3-vl-plus")
    opener = _install(monkeypatch, response=_completion("{}"))

    with pytest.raises(vision.VisionUnavailable) as caught:
        vision.observe_image(b"image", "image/png", focus="边刷")

    text = str(caught.value)
    assert "qwen" not in text
    assert "sk-test-secret-value" not in text
    assert opener.calls == []


@pytest.mark.parametrize(
    "url",
    [
        "https://api.deepseek.com.evil.test/v1",
        "https://evil.test/api.deepseek.com/v1",
        "https://api.deepseek.com:444/v1",
        "https://api.deepseek.com:443/v1",
        "https://api.deepseek.com/v2",
        "https://api.deepseek.com/v1/foo",
        "https://api.deepseek.com/chat/completions/extra",
        "https://api.deepseek.com/v1/chat/completions?x=1",
        "https://api.deepseek.com/v1/chat/completions#frag",
        "https://user:pass@api.deepseek.com/v1",
        "http://api.deepseek.com/v1",
        "https://api.deepseek.com./v1",
        "https://api.deepseek.com//chat/completions",
    ],
)
def test_strict_official_endpoint_rejects_other_hosts_paths_and_ports(
    monkeypatch, configured, url
):
    monkeypatch.setenv("AH_VISION_BASE_URL", url)
    opener = _install(monkeypatch, response=_completion("{}"))

    with pytest.raises(vision.VisionUnavailable) as caught:
        vision.observe_image(b"image", "image/png", focus="边刷")

    text = str(caught.value)
    assert "user:pass" not in text
    assert "password" not in text
    assert url not in text
    assert opener.calls == []


@pytest.mark.parametrize(
    "url",
    [
        # @ is rejected before parse, even when the URL is also malformed.
        "https://user@[::1/v1",
        # urlsplit raises a raw ValueError for malformed bracket IPv6.
        "https://[::1/v1",
        # urlsplit raises a raw ValueError for Unicode NFKC netloc.
        "https://api.deepseek.com：443/v1",
        # Explicit empty port; netloc exactness rejects it.
        "https://api.deepseek.com:/v1",
    ],
)
def test_endpoint_parse_errors_and_empty_port_fail_safe(
    monkeypatch, configured, url
):
    monkeypatch.setenv("AH_VISION_BASE_URL", url)
    opener = _install(monkeypatch, response=_completion("{}"))

    with pytest.raises(vision.VisionUnavailable) as caught:
        vision.observe_image(b"image", "image/png", focus="边刷")

    text = str(caught.value)
    assert text == vision.VISION_ENDPOINT_INVALID_MESSAGE
    assert "Invalid IPv6 URL" not in text
    assert "NFKC" not in text
    assert "ValueError" not in text
    assert "user@" not in text
    assert url not in text
    assert opener.calls == []


def test_case_and_whitespace_in_enum_values_are_normalised(monkeypatch, configured):
    _install(
        monkeypatch,
        response=_completion(
            json.dumps(
                {
                    "visibility": " CLEAR ",
                    "part": "Side_Brush",
                    "condition": "Clear",
                    "description": "  刷毛  可见。 ",
                }
            )
        ),
    )

    result = vision.observe_image(b"image", "image/png", focus="边刷")

    assert result == {
        "visibility": "clear",
        "part": "side_brush",
        "condition": "clear",
        "description": "边刷可见，未见阻塞。",
    }


def test_too_long_provider_description_is_rejected_as_unclear(
    monkeypatch, configured
):
    _install(
        monkeypatch,
        response=_completion(
            json.dumps(
                {
                    "visibility": "clear",
                    "part": "side_brush",
                    "condition": "clear",
                    "description": "x" * (vision.MAX_DESCRIPTION_CHARS + 100),
                }
            )
        ),
    )

    result = vision.observe_image(b"image", "image/png", focus="边刷")

    assert result["visibility"] == "unclear"
    assert result["part"] == "unknown"
    assert result["condition"] == "unknown"
    assert result["description"] == "图片不够清晰，无法确认可见状态。"


@pytest.mark.parametrize(
    ("visibility", "part", "condition", "expected"),
    [
        ("clear", "side_brush", "obstructed", "边刷可见，存在阻塞。"),
        ("clear", "side_brush", "clear", "边刷可见，未见阻塞。"),
        ("clear", "side_brush", "unknown", "边刷可见，无法确认是否阻塞。"),
        ("clear", "other", "obstructed", "其他部件可见，存在阻塞。"),
        ("clear", "other", "clear", "其他部件可见，未见阻塞。"),
        ("clear", "unknown", "clear", "部件可见，未见阻塞。"),
        ("unclear", "unknown", "unknown", "图片不够清晰，无法确认可见状态。"),
    ],
)
def test_returned_description_is_canonical_and_never_provider_text(
    monkeypatch, configured, visibility, part, condition, expected
):
    private_text = "PRIVATE 13800138000 sk-test-secret-value <script>"
    _install(
        monkeypatch,
        response=_completion(
            json.dumps(
                {
                    "visibility": visibility,
                    "part": part,
                    "condition": condition,
                    "description": private_text,
                }
            )
        ),
    )

    result = vision.observe_image(b"image", "image/png", focus="边刷")

    assert result["description"] == expected
    assert private_text not in result["description"]
    assert "13800138000" not in result["description"]
    assert "sk-test-secret-value" not in result["description"]
    assert "<script>" not in result["description"]


@pytest.mark.parametrize(
    "content",
    [
        "not json at all",
        "{broken json",
        "[]",
        json.dumps({"visibility": "clear"}),
        json.dumps(
            {
                "visibility": "maybe",
                "part": "side_brush",
                "condition": "clear",
                "description": "x",
            }
        ),
        json.dumps(
            {
                "visibility": "unknown",
                "part": "unknown",
                "condition": "unknown",
                "description": "x",
            }
        ),
        json.dumps(
            {
                "visibility": "unclear",
                "part": "side_brush",
                "condition": "obstructed",
                "description": "x",
            }
        ),
        json.dumps(
            {
                "visibility": "clear",
                "part": "side_brush",
                "condition": "clear",
                "description": "",
            }
        ),
        json.dumps(
            {
                "visibility": "clear",
                "part": "side_brush",
                "condition": "clear",
                "description": 123,
            }
        ),
    ],
)
def test_bad_structured_output_falls_back_to_safe_unclear(
    monkeypatch, configured, content
):
    _install(monkeypatch, response=_completion(content))

    result = vision.observe_image(b"image", "image/png", focus="边刷")

    assert result["visibility"] == "unclear"
    assert result["part"] == "unknown"
    assert result["condition"] == "unknown"
    assert result["description"]


@pytest.mark.parametrize(
    "payload",
    [
        b"",
        b"not-json",
        b"\xff\xfe",
        json.dumps({"choices": []}).encode("utf-8"),
        json.dumps({"choices": [{"message": {}}]}).encode("utf-8"),
        json.dumps({"choices": [{"message": {"content": None}}]}).encode("utf-8"),
    ],
)
def test_bad_response_shape_falls_back_to_safe_unclear(
    monkeypatch, configured, payload
):
    _install(monkeypatch, response=FakeResponse(payload))

    result = vision.observe_image(b"image", "image/png", focus="边刷")

    assert result["visibility"] == "unclear"
    assert result["part"] == "unknown"
    assert result["condition"] == "unknown"


def test_content_can_be_a_list_of_text_parts(monkeypatch, configured):
    content = [
        {
            "type": "text",
            "text": json.dumps(
                {
                    "visibility": "clear",
                    "part": "side_brush",
                    "condition": "clear",
                    "description": "边刷可见。",
                }
            ),
        }
    ]
    response = FakeResponse(
        json.dumps({"choices": [{"message": {"content": content}}]}).encode("utf-8")
    )
    _install(monkeypatch, response=response)

    result = vision.observe_image(b"image", "image/png", focus="边刷")

    assert result["visibility"] == "clear"
    assert result["part"] == "side_brush"


def test_generic_image_answer_uses_official_native_payload(
    monkeypatch, configured
):
    image = b"\x89PNG\r\n\x1a\n" + b"generic-image"
    opener = _install(
        monkeypatch,
        response=_completion("图片里是一只猫。"),
    )

    answer = vision.answer_image_question(
        image, "image/png", prompt="这张照片里是什么？"
    )

    assert answer == "图片里是一只猫。"
    request = opener.calls[0][0]
    assert request.full_url == vision.OFFICIAL_ENDPOINT
    body = json.loads(request.data.decode("utf-8"))
    assert body["model"] == "deepseek-flash"
    assert body["temperature"] == 0
    assert body["max_tokens"] == vision.MAX_TOKENS
    assert body["thinking"] == {"type": "disabled"}
    assert "response_format" not in body
    assert body["messages"][0]["role"] == "system"
    assert "T4" not in body["messages"][0]["content"]
    content = body["messages"][1]["content"]
    image_part = next(part for part in content if part["type"] == "image_url")
    text_part = next(part for part in content if part["type"] == "text")
    prefix = "data:image/png;base64,"
    assert image_part["image_url"]["url"].startswith(prefix)
    assert base64.b64decode(image_part["image_url"]["url"][len(prefix) :]) == image
    assert text_part["text"] == "这张照片里是什么？"


def test_generic_image_answer_failure_is_typed_and_sanitised(
    monkeypatch, configured
):
    secret = "sk-test-secret-value"
    raw_body = "raw generic provider body"

    class ProviderBoom(Exception):
        status_code = 502

        def __str__(self):
            return f"{secret} {raw_body}"

    _install(monkeypatch, exc=ProviderBoom())
    with pytest.raises(vision.VisionUnavailable) as caught:
        vision.answer_image_question(
            b"image", "image/png", prompt="这张照片里是什么？"
        )

    text = str(caught.value)
    assert caught.value.status == 502
    assert secret not in text
    assert raw_body not in text
    assert caught.value.__cause__ is None


def test_provider_exception_is_sanitised_and_keeps_only_status(
    monkeypatch, configured
):
    secret = "sk-test-secret-value"
    raw_body = '{"error":"raw provider body"}'
    image_hint = "iVBORw0KGgo="

    class ProviderBoom(Exception):
        status_code = 503

        def __str__(self):
            return f"key={secret} body={raw_body} image={image_hint}"

    _install(monkeypatch, exc=ProviderBoom())

    with pytest.raises(vision.VisionUnavailable) as caught:
        vision.observe_image(b"image", "image/png", focus="边刷")

    failure = caught.value
    assert failure.status == 503
    assert failure.status_code == 503
    assert failure.http_status == 503
    text = str(failure)
    assert "503" in text
    assert secret not in text
    assert raw_body not in text
    assert image_hint not in text
    assert failure.__cause__ is None
    assert failure.__suppress_context__ is True


def test_http_error_does_not_expose_provider_body(monkeypatch, configured):
    secret = "sk-test-secret-value"
    body = b'{"error":"raw provider body","key":"' + secret.encode("ascii") + b'"}'
    error = HTTPError(
        configured["endpoint"], 502, "Bad Gateway", {}, io.BytesIO(body)
    )
    _install(monkeypatch, exc=error)

    with pytest.raises(vision.VisionUnavailable) as caught:
        vision.observe_image(b"image", "image/png", focus="边刷")

    failure = caught.value
    assert failure.status == 502
    assert "502" in str(failure)
    assert secret not in str(failure)
    assert "raw provider body" not in str(failure)
    assert failure.__cause__ is None


def test_error_response_body_is_not_read(monkeypatch, configured):
    response = FakeResponse(b'{"error":"must not be read"}', status=500)
    _install(monkeypatch, response=response)

    with pytest.raises(vision.VisionUnavailable) as caught:
        vision.observe_image(b"image", "image/png", focus="边刷")

    assert caught.value.status == 500
    assert response.read_calls == []
    assert response.closed is True


def test_response_read_failure_is_sanitised(monkeypatch, configured):
    class BrokenResponse(FakeResponse):
        def read(self, size: int = -1) -> bytes:
            raise OSError("connection reset: raw-secret-body")

    _install(monkeypatch, response=BrokenResponse())

    with pytest.raises(vision.VisionUnavailable) as caught:
        vision.observe_image(b"image", "image/png", focus="边刷")

    assert "raw-secret-body" not in str(caught.value)
    assert caught.value.__cause__ is None


def test_missing_key_is_safe_and_does_not_call_network(monkeypatch):
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    opener = _install(monkeypatch, response=_completion("{}"))

    with pytest.raises(vision.VisionUnavailable) as caught:
        vision.observe_image(b"image", "image/png", focus="边刷")

    assert "DEEPSEEK_API_KEY" not in str(caught.value)
    assert "DASHSCOPE_API_KEY" not in str(caught.value)
    assert opener.calls == []


@pytest.mark.parametrize(
    "url",
    [
        "ftp://vision.example.test/v1",
        "http://vision.example.test/v1",
        "http://127.0.0.1:8000/v1",
        "http://localhost:8000/v1",
        "https://user:password@vision.example.test/v1",
        "https://user@vision.example.test/v1",
        "https://vision.example.test/v1#fragment",
        "https://vision.example.test/v1?token=secret",
        "https://vision.example.test:bad/v1",
    ],
)
def test_unsafe_endpoint_is_rejected_before_network(
    monkeypatch, configured, url
):
    monkeypatch.setenv("AH_VISION_BASE_URL", url)
    opener = _install(monkeypatch, response=_completion("{}"))

    with pytest.raises(vision.VisionUnavailable) as caught:
        vision.observe_image(b"image", "image/png", focus="边刷")

    text = str(caught.value)
    assert "password" not in text
    assert "token=secret" not in text
    assert url not in text
    assert opener.calls == []


def test_no_redirect_handler_declines_every_redirect():
    handler = vision._NoRedirectHandler()
    result = handler.redirect_request(
        object(),
        object(),
        302,
        "Found",
        {},
        "https://attacker.example.test/collect",
    )
    assert result is None


def test_build_opener_replaces_the_default_redirect_handler():
    opener = vision.build_opener(vision._NoRedirectHandler())
    redirect_handlers = [
        handler
        for handler in opener.handlers
        if isinstance(handler, vision.HTTPRedirectHandler)
    ]
    assert redirect_handlers
    assert all(
        isinstance(handler, vision._NoRedirectHandler)
        for handler in redirect_handlers
    )


def test_open_url_installs_the_no_redirect_handler(monkeypatch):
    seen = {}

    class DummyOpener:
        def open(self, request, timeout=None):
            seen["request"] = request
            seen["timeout"] = timeout
            return "response"

    def fake_build_opener(*handlers):
        seen["handlers"] = handlers
        return DummyOpener()

    monkeypatch.setattr(vision, "build_opener", fake_build_opener)
    request = object()

    result = vision._open_url(request, timeout=12.5)

    assert result == "response"
    assert seen["request"] is request
    assert seen["timeout"] == 12.5
    assert any(isinstance(item, vision._NoRedirectHandler) for item in seen["handlers"])


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_redirect_response_is_a_generic_failure_without_reading_body(
    monkeypatch, configured, status
):
    response = FakeResponse(b"private redirect body", status=status)
    _install(monkeypatch, response=response)

    with pytest.raises(vision.VisionUnavailable) as caught:
        vision.observe_image(b"image", "image/png", focus="边刷")

    assert caught.value.status == status
    assert response.read_calls == []
    assert response.closed is True
    assert "private redirect body" not in str(caught.value)


def test_input_size_and_mime_checks_happen_before_network(monkeypatch, configured):
    opener = _install(monkeypatch, response=_completion("{}"))

    with pytest.raises(ValueError):
        vision.observe_image(b"", "image/png", focus="边刷")
    with pytest.raises(ValueError):
        vision.observe_image(b"image", "text/plain", focus="边刷")
    with pytest.raises(TypeError):
        vision.observe_image("image", "image/png", focus="边刷")
    with pytest.raises(TypeError):
        vision.observe_image(b"image", "image/png", focus=123)

    assert opener.calls == []


def test_image_size_limit_is_enforced(monkeypatch, configured):
    monkeypatch.setattr(vision, "MAX_IMAGE_BYTES", 4)
    opener = _install(monkeypatch, response=_completion("{}"))

    with pytest.raises(ValueError):
        vision.observe_image(b"12345", "image/png", focus="边刷")

    assert opener.calls == []


def test_measured_crushed_dark_png_returns_unclear_without_network(
    monkeypatch, configured
):
    image = _dark_png()
    opener = _install(
        monkeypatch,
        response=_completion(
            json.dumps(
                {
                    "visibility": "clear",
                    "part": "side_brush",
                    "condition": "clear",
                    "description": "边刷干净。",
                }
            )
        ),
    )

    result = vision.observe_image(image, "image/png", focus="边刷")

    assert result == {
        "visibility": "unclear",
        "part": "unknown",
        "condition": "unknown",
        "description": "图片不够清晰，无法确认可见状态。",
    }
    assert opener.calls == []


@pytest.mark.parametrize(
    "image",
    [
        _gradient_png(36),  # dim but readable low-light image
        _uniform_png(36),
        _dark_with_bright_foreground_png(),
        _uniform_png(200),
    ],
    ids=["low_light_gradient", "low_light_uniform", "dark_bright_foreground", "bright"],
)
def test_readable_or_locally_bright_exposures_still_reach_the_model(
    monkeypatch, configured, image
):
    opener = _install(
        monkeypatch,
        response=_completion(
            json.dumps(
                {
                    "visibility": "clear",
                    "part": "side_brush",
                    "condition": "clear",
                    "description": "边刷可见。",
                }
            )
        ),
    )

    result = vision.observe_image(image, "image/png", focus="边刷")

    assert result["visibility"] == "clear"
    assert result["part"] == "side_brush"
    assert len(opener.calls) == 1


def test_arbitrary_bytes_preserve_malformed_image_path(monkeypatch, configured):
    opener = _install(
        monkeypatch,
        response=_completion(
            json.dumps(
                {
                    "visibility": "clear",
                    "part": "side_brush",
                    "condition": "clear",
                    "description": "边刷可见。",
                }
            )
        ),
    )

    result = vision.observe_image(b"not-a-real-image", "image/png", focus="边刷")

    assert result["visibility"] == "clear"
    assert len(opener.calls) == 1


def test_missing_key_still_fails_for_readable_png(monkeypatch, configured):
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    opener = _install(monkeypatch, response=_completion("{}"))

    with pytest.raises(vision.VisionUnavailable) as caught:
        vision.observe_image(_uniform_png(200), "image/png", focus="边刷")

    assert "DEEPSEEK_API_KEY" not in str(caught.value)
    assert opener.calls == []


def test_oversized_response_is_rejected_without_leaking_body(
    monkeypatch, configured
):
    monkeypatch.setattr(vision, "MAX_RESPONSE_BYTES", 8)
    response = FakeResponse(b"secret-body-that-is-too-large")
    _install(monkeypatch, response=response)

    with pytest.raises(vision.VisionUnavailable) as caught:
        vision.observe_image(b"image", "image/png", focus="边刷")

    assert "secret-body" not in str(caught.value)


def test_no_response_cache_means_every_call_hits_the_transport(
    monkeypatch, configured
):
    observation = json.dumps(
        {
            "visibility": "clear",
            "part": "side_brush",
            "condition": "clear",
            "description": "边刷可见。",
        }
    )
    opener = _install(monkeypatch, response=_completion(observation))

    first = vision.observe_image(b"first", "image/png", focus="边刷")
    second = vision.observe_image(b"second", "image/png", focus="边刷")

    assert first == second
    assert len(opener.calls) == 2
    first_url = json.loads(opener.calls[0][0].data.decode("utf-8"))
    second_url = json.loads(opener.calls[1][0].data.decode("utf-8"))
    assert first_url["messages"][1]["content"][0]["image_url"]["url"] != (
        second_url["messages"][1]["content"][0]["image_url"]["url"]
    )


def test_focus_is_collapsed_and_bounded(monkeypatch, configured):
    monkeypatch.setattr(vision, "MAX_FOCUS_CHARS", 5)
    opener = _install(
        monkeypatch,
        response=_completion(
            json.dumps(
                {
                    "visibility": "clear",
                    "part": "other",
                    "condition": "clear",
                    "description": "可见。",
                }
            )
        ),
    )

    vision.observe_image(b"image", "image/png", focus="  ab\ncd\nef  ")

    body = json.loads(opener.calls[0][0].data.decode("utf-8"))
    text = body["messages"][1]["content"][1]["text"]
    assert "观察重点：ab cd" in text
    assert "ef" not in text.split("观察重点：", 1)[1].split("\n", 1)[0]
