# -*- coding: utf-8 -*-
"""Image attachment / visual-guide helpers for the instance product.

This module owns four things and nothing else:

* validate and **re-encode** an uploaded PNG / JPEG / WebP with Pillow, so
  metadata (EXIF, ICC, text chunks) never reaches storage or the model;
* build the safe media descriptors the UI already consumes;
* load a session-scoped attachment from the independent knowledge store; and
* call the business pack's ``guide_image_turn`` hook with the structured
  observation returned by :mod:`core.llm.vision`.

No raw image bytes, base64 strings, DSNs or provider credentials are put in a
transcript, an SSE event, an exception message or a log line.  A dependency or
provider failure is raised as :class:`ImageDialogError` with a stable, safe
code; there is no fabricated vision result.
"""
from __future__ import annotations

import io
import os
import re
import uuid
import warnings
from typing import Any, Callable, Mapping, Sequence
from urllib.parse import quote

from modules.business.protocol import ObservationProfile, VisualRoute, VisualTurn

MAX_IMAGE_BYTES = 5 * 1024 * 1024
MAX_IMAGE_PIXELS = 20_000_000
ALLOWED_MIME_TYPES = frozenset({"image/png", "image/jpeg", "image/webp"})
_FORMAT_TO_MIME = {"PNG": "image/png", "JPEG": "image/jpeg", "WEBP": "image/webp"}
_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,120}")

#: Bounds for the optional DocAtlas citation object that a business pack may
#: return.  The platform only forwards this normalized shape, never arbitrary
#: bridge fields.
MAX_CITATIONS = 25
MIN_CITATION_PAGE = 1
MAX_CITATION_PAGE = 25
MAX_CITATION_QUOTE_CHARS = 300
_SHA256_RE = re.compile(r"[0-9a-f]{64}")

VISION_ENABLED_ENV = "AH_VISION_ENABLED"
ATTACHMENT_DSN_ENV = "RVS_ATTACHMENT_DSN"
KNOWLEDGE_DSN_ENV = "RVS_KNOWLEDGE_DSN"
VISION_FOCUS = (
    "side brush assembly of a robot vacuum, distinguish the hub and hair or "
    "thread visibly wound around the small side brush hub; if the hub is "
    "covered or cropped from view, report unclear"
)
#: Canonical safe message shared with ``core.llm.vision``.  Arbitrary observer
#: exceptions are never rendered with ``str(exc)`` at this boundary.
VISION_UNAVAILABLE_MESSAGE = "视觉服务暂时不可用，请稍后重试。"
GENERIC_IMAGE_ACTION = "generic_answer"
GENERIC_IMAGE_UPLOAD_ACTION = "request_image"
GENERIC_IMAGE_DEFAULT_PROMPT = "请描述这张图片中可见的内容。"
GENERIC_IMAGE_UPLOAD_ANSWER = (
    "我还没有收到图片，看不到你提到的内容，无法判断或描述。"
    "请上传一张清晰的图片（必要时说明你想让我重点看什么），我再回答。"
)

_TRUTHY = frozenset({"1", "true", "yes", "on"})


class ImageDialogError(RuntimeError):
    """A typed, safe failure that the HTTP layer can translate directly."""

    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(str(message))
        self.status_code = int(status_code)
        self.code = str(code)


# ---------------------------------------------------------------------------
# Feature switches / adapters
# ---------------------------------------------------------------------------


def vision_enabled() -> bool:
    """Whether the deployment explicitly opted in to the vision provider."""
    return str(os.getenv(VISION_ENABLED_ENV, "") or "").strip().lower() in _TRUTHY


def guide_hook(pack: Any) -> Callable[..., Any] | None:
    """Return the pack's public guide hook, or ``None`` for a generic pack."""
    hook = getattr(pack, "guide_image_turn", None)
    return hook if callable(hook) else None


def _construct_knowledge_store(value: str) -> Any:
    """Import the existing store lazily and return one side-effect-free handle."""
    try:
        try:
            from modules.knowledge.store import KnowledgeStore
        except ImportError:  # pragma: no cover - flat artifact runtime
            from knowledge.store import KnowledgeStore  # type: ignore
    except ImportError as exc:  # pragma: no cover - packaging defect
        raise ImageDialogError(
            503,
            "knowledge_unavailable",
            "知识库组件不可用",
        ) from exc
    return KnowledgeStore(value)


def open_knowledge_store(dsn: str | None = None) -> Any:
    """Construct a knowledge-store handle without touching the database.

    ``KnowledgeStore(dsn)`` is side-effect free; the first real query opens its
    own connection.  The DSN is never echoed in an exception message.
    """
    value = str(dsn if dsn is not None else os.getenv(KNOWLEDGE_DSN_ENV, "") or "").strip()
    if not value:
        raise ImageDialogError(
            503,
            "knowledge_not_configured",
            "知识库未配置（需要 RVS_KNOWLEDGE_DSN）",
        )
    return _construct_knowledge_store(value)


def open_attachment_store(dsn: str | None = None) -> Any:
    """Open the attachment store through the existing knowledge schema.

    ``RVS_ATTACHMENT_DSN`` is preferred when set, then the legacy
    ``RVS_KNOWLEDGE_DSN`` is used unchanged.  This is a separate entry point, so
    its not-configured code does not alter the legacy ``open_knowledge_store``
    contract.  No new service or database schema is introduced.
    """
    if dsn is not None:
        value = str(dsn).strip()
    else:
        value = str(os.getenv(ATTACHMENT_DSN_ENV, "") or "").strip()
        if not value:
            value = str(os.getenv(KNOWLEDGE_DSN_ENV, "") or "").strip()
    if not value:
        raise ImageDialogError(
            503,
            "attachment_store_not_configured",
            "图片存储未配置（需要 RVS_ATTACHMENT_DSN 或 RVS_KNOWLEDGE_DSN）",
        )
    return _construct_knowledge_store(value)


def observe_image(data: bytes, mime_type: str, *, focus: str) -> dict:
    """Call the real vision adapter; kept as a seam for component tests."""
    try:
        from core.llm.vision import observe_image as observe
    except ImportError as exc:  # pragma: no cover - old artifact
        raise ImageDialogError(
            503,
            "vision_unavailable",
            "视觉服务暂时不可用，请稍后重试。",
        ) from exc
    return observe(data, mime_type, focus=focus)


def observe_profile(
    data: bytes,
    mime_type: str,
    *,
    profile: ObservationProfile,
) -> dict[str, str]:
    """Call the pack-profile vision adapter; kept as a seam for tests."""
    from core.llm.vision import observe_profile as observe

    return observe(data, mime_type, profile=profile)


def answer_generic_image(data: bytes, mime_type: str, *, prompt: str) -> str:
    """Call the generic multimodal adapter; kept as a seam for tests."""
    try:
        from core.llm.vision import answer_image_question as answer
    except ImportError as exc:  # pragma: no cover - old artifact
        raise ImageDialogError(
            503,
            "vision_unavailable",
            VISION_UNAVAILABLE_MESSAGE,
        ) from exc
    return answer(data, mime_type, prompt=prompt)


# ---------------------------------------------------------------------------
# Image decoding / normalisation
# ---------------------------------------------------------------------------


def _pillow():
    try:
        from PIL import Image, UnidentifiedImageError
    except ImportError as exc:  # pragma: no cover - dependency missing
        raise ImageDialogError(
            503,
            "image_decoder_unavailable",
            "图片解码组件不可用",
        ) from exc
    return Image, UnidentifiedImageError


def _has_alpha(image, Image) -> bool:
    if image.mode in {"RGBA", "LA"}:
        return True
    return image.mode == "P" and "transparency" in image.info


def _clean_image(image, Image):
    """Copy pixels into a fresh image so metadata cannot survive the copy."""
    if _has_alpha(image, Image):
        clean = Image.new("RGBA", image.size)
        clean.paste(image.convert("RGBA"))
    else:
        clean = Image.new("RGB", image.size)
        clean.paste(image.convert("RGB"))
    return clean


def normalize_image(data: bytes | bytearray | memoryview) -> tuple[bytes, str]:
    """Decode one PNG/JPEG/WebP, then return ``(clean_bytes, mime_type)``.

    The declared/decoder format must be one of the three browser-supported
    formats; animation and oversized inputs are rejected before the full
    decode.  The output is re-encoded from a fresh pixel buffer, which removes
    EXIF/ICC/text metadata and keeps the original format family.
    """
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise ImageDialogError(422, "invalid_image", "图片内容无效")
    raw = bytes(data)
    if not raw:
        raise ImageDialogError(422, "invalid_image", "图片内容为空")
    if len(raw) > MAX_IMAGE_BYTES:
        raise ImageDialogError(413, "image_too_large", "图片不能超过 5 MiB")

    Image, UnidentifiedImageError = _pillow()
    bomb_warning = getattr(Image, "DecompressionBombWarning", None)
    try:
        with warnings.catch_warnings():
            if bomb_warning is not None:
                warnings.simplefilter("error", bomb_warning)
            with Image.open(io.BytesIO(raw)) as image:
                fmt = str(image.format or "").upper()
                if fmt not in _FORMAT_TO_MIME:
                    raise ImageDialogError(
                        415,
                        "unsupported_image_type",
                        "只支持 PNG、JPEG 或 WebP 图片",
                    )
                if getattr(image, "is_animated", False) or int(
                    getattr(image, "n_frames", 1) or 1
                ) > 1:
                    raise ImageDialogError(
                        415,
                        "animated_image_unsupported",
                        "不支持动图，请上传单帧图片",
                    )
                width, height = image.size
                if width <= 0 or height <= 0 or width * height > MAX_IMAGE_PIXELS:
                    raise ImageDialogError(
                        413,
                        "image_too_large",
                        "图片分辨率过大",
                    )
                # Force a full decode; a truncated/corrupt file raises here.
                image.load()
                clean = _clean_image(image, Image)
                output = io.BytesIO()
                if fmt == "JPEG":
                    clean.convert("RGB").save(
                        output, format="JPEG", quality=92, optimize=False
                    )
                elif fmt == "WEBP":
                    clean.save(output, format="WEBP", quality=92, method=4)
                else:
                    clean.save(output, format="PNG", optimize=False)
                normalised = output.getvalue()
    except ImageDialogError:
        raise
    except UnidentifiedImageError as exc:
        raise ImageDialogError(415, "invalid_image", "无法识别图片格式") from exc
    except (OSError, ValueError) as exc:
        raise ImageDialogError(415, "invalid_image", "图片已损坏或无法解码") from exc
    except Exception as exc:  # noqa: BLE001 - Pillow bomb/format errors
        # DecompressionBombError / warning and any decoder-specific failure.
        if isinstance(exc, (MemoryError, OverflowError)):
            raise ImageDialogError(413, "image_too_large", "图片分辨率过大") from exc
        raise ImageDialogError(413, "image_too_large", "图片过大，无法安全解码") from exc

    if not normalised:
        raise ImageDialogError(415, "invalid_image", "图片已损坏或无法解码")
    if len(normalised) > MAX_IMAGE_BYTES:
        raise ImageDialogError(413, "image_too_large", "图片不能超过 5 MiB")
    return normalised, _FORMAT_TO_MIME[fmt]


# ---------------------------------------------------------------------------
# Descriptors
# ---------------------------------------------------------------------------


def _valid_id(value: Any) -> str:
    text = str(value or "").strip()
    if not _ID_RE.fullmatch(text):
        raise ImageDialogError(422, "invalid_attachment_id", "图片标识无效")
    return text


def _safe_http_url(value: Any) -> str | None:
    text = str(value or "").strip()
    lowered = text.lower()
    if lowered.startswith(("https://", "http://")) and len(text) > 8:
        return text
    return None


def _safe_source_page(value: Any) -> int | None:
    """Accept only a positive page integer, never a path-like string."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str) and value.strip().isdigit():
        parsed = int(value.strip())
        return parsed if parsed > 0 else None
    return None


def _safe_citations(value: Any) -> list[dict[str, Any]]:
    """Normalize and bound ordered ``{page, quote}`` citations.

    A malformed citation is a pack contract error, not something to pass
    through to the SSE/transcript boundary.  Extra keys on a citation are
    dropped.
    """
    if not isinstance(value, (list, tuple)):
        raise ImageDialogError(502, "image_guide_invalid", "图片引导返回了无效结果")
    if len(value) > MAX_CITATIONS:
        raise ImageDialogError(502, "image_guide_invalid", "图片引导返回了无效结果")
    citations: list[dict[str, Any]] = []
    for item in value:
        if not isinstance(item, Mapping):
            raise ImageDialogError(502, "image_guide_invalid", "图片引导返回了无效结果")
        page = item.get("page")
        if isinstance(page, bool) or not isinstance(page, int):
            raise ImageDialogError(502, "image_guide_invalid", "图片引导返回了无效结果")
        if not MIN_CITATION_PAGE <= page <= MAX_CITATION_PAGE:
            raise ImageDialogError(502, "image_guide_invalid", "图片引导返回了无效结果")
        quote = item.get("quote")
        if not isinstance(quote, str):
            raise ImageDialogError(502, "image_guide_invalid", "图片引导返回了无效结果")
        quote = " ".join(quote.split())
        if not quote or len(quote) > MAX_CITATION_QUOTE_CHARS:
            raise ImageDialogError(502, "image_guide_invalid", "图片引导返回了无效结果")
        citations.append({"page": page, "quote": quote})
    return citations


def _safe_source_sha256(value: Any) -> str:
    if not isinstance(value, str):
        raise ImageDialogError(502, "image_guide_invalid", "图片引导返回了无效结果")
    digest = value.strip().lower()
    if not _SHA256_RE.fullmatch(digest):
        raise ImageDialogError(502, "image_guide_invalid", "图片引导返回了无效结果")
    return digest


def session_image_descriptor(
    session_id: str,
    image_id: str,
    mime_type: str,
    *,
    alt: str = "用户上传的图片",
) -> dict[str, Any]:
    session = _valid_id(session_id)
    asset = _valid_id(image_id)
    mime = str(mime_type or "").strip().lower()
    if mime not in ALLOWED_MIME_TYPES:
        mime = "image/png"
    return {
        "id": asset,
        "href": f"/sessions/{quote(session, safe='')}/images/{quote(asset, safe='')}",
        "mime_type": mime,
        "alt": alt,
    }


def media_descriptor(
    media_id: str,
    mime_type: str,
    *,
    alt: str = "边刷处理示意图",
    source_url: Any = None,
    source_page: Any = None,
) -> dict[str, Any]:
    asset = _valid_id(media_id)
    mime = str(mime_type or "").strip().lower()
    if mime not in ALLOWED_MIME_TYPES:
        mime = "image/png"
    descriptor: dict[str, Any] = {
        "id": asset,
        "href": f"/knowledge/media/{quote(asset, safe='')}",
        "mime_type": mime,
        "alt": alt,
    }
    url = _safe_http_url(source_url)
    if url:
        descriptor["source_url"] = url
    if source_page is not None and str(source_page).strip():
        descriptor["source_page"] = source_page
    return descriptor


# ---------------------------------------------------------------------------
# Knowledge-store access
# ---------------------------------------------------------------------------


def _content_record(record: Any, *, not_found_code: str, not_found: str) -> dict[str, Any]:
    if not isinstance(record, Mapping):
        raise ImageDialogError(404, not_found_code, not_found)
    data = record.get("data")
    mime = str(record.get("mime_type") or "").strip().lower()
    if not isinstance(data, (bytes, bytearray, memoryview)) or not bytes(data):
        raise ImageDialogError(404, not_found_code, not_found)
    if mime not in ALLOWED_MIME_TYPES:
        raise ImageDialogError(404, not_found_code, not_found)
    return {
        "id": str(record.get("id") or ""),
        "mime_type": mime,
        "data": bytes(data),
    }


def load_attachment_records(
    knowledge: Any,
    session_id: str,
    attachment_ids: Sequence[str],
) -> list[dict[str, Any]]:
    """Load exactly zero/one session attachment, scoped by ``session_id``.

    A different session with the same user gets a plain 404: the query itself
    is scoped by ``(session_id, asset_id)``, so a guessed id cannot reveal
    whether an image exists in another session.
    """
    if isinstance(attachment_ids, (str, bytes)) or not isinstance(
        attachment_ids, (list, tuple)
    ):
        raise ImageDialogError(422, "invalid_attachment_ids", "图片附件格式无效")
    if len(attachment_ids) > 1:
        raise ImageDialogError(422, "too_many_attachments", "一次只能附带一张图片")
    records: list[dict[str, Any]] = []
    for raw_id in attachment_ids:
        asset_id = _valid_id(raw_id)
        try:
            record = knowledge.get_image(session_id, asset_id)
        except Exception as exc:  # noqa: BLE001 - never echo a DSN/driver error
            raise ImageDialogError(
                503,
                "knowledge_unavailable",
                "知识库暂时不可用",
            ) from exc
        content = _content_record(
            record,
            not_found_code="attachment_not_found",
            not_found="图片不存在或不属于当前会话",
        )
        content["id"] = asset_id
        records.append(content)
    return records


def load_media_record(knowledge: Any, media_id: str) -> dict[str, Any]:
    asset_id = _valid_id(media_id)
    try:
        record = knowledge.get_media(asset_id)
    except Exception as exc:  # noqa: BLE001 - never echo a DSN/driver error
        raise ImageDialogError(
            503,
            "knowledge_unavailable",
            "知识库暂时不可用",
        ) from exc
    content = _content_record(
        record,
        not_found_code="media_not_found",
        not_found="图片不存在",
    )
    content["id"] = asset_id
    return content


def put_session_image(
    knowledge: Any,
    session_id: str,
    asset_id: str,
    mime_type: str,
    data: bytes,
) -> None:
    try:
        knowledge.put_image(session_id, asset_id, mime_type, data)
    except Exception as exc:  # noqa: BLE001 - never echo a DSN/driver error
        raise ImageDialogError(
            503,
            "knowledge_unavailable",
            "图片保存失败，请稍后重试",
        ) from exc


def new_image_id() -> str:
    """Return a fresh opaque uuid4 id (never derived from the filename)."""
    return uuid.uuid4().hex


# ---------------------------------------------------------------------------
# Visual turn
# ---------------------------------------------------------------------------


def procedure_lookup(knowledge: Any) -> Callable[[str, str], Any]:
    """Wire the pack's lookup to the knowledge store's model-scoped query."""
    if knowledge is None or not callable(getattr(knowledge, "find_procedure", None)):
        raise ImageDialogError(
            503,
            "knowledge_unavailable",
            "知识库未配置，无法读取操作步骤",
        )
    return knowledge.find_procedure


def scene_hook(pack: Any) -> Callable[..., Any] | None:
    """Return the pack's optional pre-observation scene hook, if any."""
    hook = getattr(pack, "classify_scene", None)
    return hook if callable(hook) else None


def select_scene(
    *,
    pack: Any,
    prompt: str,
    history: Any,
    has_image: bool,
) -> dict[str, Any] | None:
    """Select a scene before any vision observer call.

    ``None`` means the pack has no optional routing hook, so the legacy
    visual-hook contract is used unchanged.
    """
    hook = scene_hook(pack)
    if hook is None:
        return None
    try:
        result = hook(prompt=prompt, history=history, has_image=bool(has_image))
    except ImageDialogError:
        raise
    except Exception as exc:  # noqa: BLE001 - business routing boundary
        raise ImageDialogError(
            502,
            "image_guide_failed",
            "图片引导暂时不可用，请稍后重试",
        ) from exc
    if isinstance(result, str):
        scene = result
        needs_attachment = False
    elif isinstance(result, Mapping):
        scene = result.get("scene")
        needs_attachment = bool(result.get("needs_attachment"))
    else:
        raise ImageDialogError(502, "image_guide_invalid", "图片引导返回了无效结果")
    if not isinstance(scene, str) or scene not in {"side_brush", "generic"}:
        raise ImageDialogError(502, "image_guide_invalid", "图片引导返回了无效结果")
    return {
        "scene": str(scene),
        "needs_attachment": bool(needs_attachment and not has_image),
    }


def typed_scene_hook(pack: Any) -> Callable[..., Any] | None:
    """Return the pack's optional typed route selector, if any."""
    hook = getattr(pack, "select_visual_route", None)
    return hook if callable(hook) else None


def select_typed_scene(
    *,
    pack: Any,
    turn: VisualTurn,
) -> VisualRoute | None:
    """Select and validate the pack's typed route before any observer call.

    ``None`` means the pack has no typed selector, so the caller keeps the
    legacy scene contract.  Anything other than a shared :class:`VisualRoute`
    is a pack contract error, never a route the platform tries to interpret.
    """
    hook = typed_scene_hook(pack)
    if hook is None:
        return None
    try:
        route = hook(turn)
    except ImageDialogError:
        raise
    except Exception as exc:  # noqa: BLE001 - business routing boundary
        raise ImageDialogError(
            502,
            "image_guide_failed",
            "图片引导暂时不可用，请稍后重试",
        ) from exc
    if not isinstance(route, VisualRoute):
        raise ImageDialogError(502, "image_guide_invalid", "图片引导返回了无效结果")
    return route


def run_generic_image_turn(
    *,
    records: Sequence[Mapping[str, Any]],
    prompt: str,
    answerer: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Answer an ordinary image through the separate generic adapter."""
    if not records:
        raise ImageDialogError(422, "image_required", "请上传一张图片")
    record = records[0]
    data = record.get("data")
    mime_type = str(record.get("mime_type") or "").strip().lower()
    if not isinstance(data, (bytes, bytearray, memoryview)) or not bytes(data):
        raise ImageDialogError(422, "invalid_image", "图片内容无效")
    if mime_type not in ALLOWED_MIME_TYPES:
        raise ImageDialogError(415, "unsupported_image_type", "只支持 PNG、JPEG 或 WebP 图片")
    call_answerer = answerer or answer_generic_image
    try:
        answer = call_answerer(
            bytes(data),
            mime_type,
            prompt=prompt or GENERIC_IMAGE_DEFAULT_PROMPT,
        )
    except ImageDialogError:
        raise
    except Exception as exc:  # noqa: BLE001 - provider/transport boundary
        raise ImageDialogError(
            503,
            "vision_unavailable",
            VISION_UNAVAILABLE_MESSAGE,
        ) from exc
    if not isinstance(answer, str) or not answer.strip():
        raise ImageDialogError(502, "vision_invalid", "视觉服务返回了无效结果")
    return {
        "answer": answer.strip(),
        "action": GENERIC_IMAGE_ACTION,
    }


def generic_attachment_request_payload() -> dict[str, Any]:
    """Deterministic upload request for a photo-dependent generic text turn."""
    return {
        "answer": GENERIC_IMAGE_UPLOAD_ANSWER,
        "action": GENERIC_IMAGE_UPLOAD_ACTION,
    }


def _first_image_payload(
    records: Sequence[Mapping[str, Any]],
) -> tuple[bytes, str] | None:
    """Validate and return the single already-loaded image, if any."""
    if not records:
        return None
    record = records[0]
    data = record.get("data")
    mime_type = str(record.get("mime_type") or "").strip().lower()
    if not isinstance(data, (bytes, bytearray, memoryview)) or not bytes(data):
        raise ImageDialogError(422, "invalid_image", "图片内容无效")
    if mime_type not in ALLOWED_MIME_TYPES:
        raise ImageDialogError(415, "unsupported_image_type", "只支持 PNG、JPEG 或 WebP 图片")
    return bytes(data), mime_type


def _validated_guide_result(result: Any) -> dict[str, Any] | None:
    """Normalize a pack guide result to the safe, bounded public payload."""
    if result is None:
        return None
    if not isinstance(result, Mapping):
        raise ImageDialogError(502, "image_guide_invalid", "图片引导返回了无效结果")
    answer = result.get("answer")
    action = result.get("action")
    if not isinstance(answer, str) or not answer.strip():
        raise ImageDialogError(502, "image_guide_invalid", "图片引导返回了无效结果")
    if not isinstance(action, str) or not action.strip():
        raise ImageDialogError(502, "image_guide_invalid", "图片引导返回了无效结果")
    payload: dict[str, Any] = {
        "answer": answer.strip(),
        "action": action.strip(),
    }
    if result.get("media_id") not in (None, ""):
        payload["media_id"] = str(result.get("media_id")).strip()
    if result.get("source_url") not in (None, ""):
        source_url = _safe_http_url(result.get("source_url"))
        if source_url is None:
            raise ImageDialogError(502, "image_guide_invalid", "图片引导返回了无效结果")
        payload["source_url"] = source_url
    if result.get("source_page") not in (None, ""):
        source_page = _safe_source_page(result.get("source_page"))
        if source_page is None:
            raise ImageDialogError(502, "image_guide_invalid", "图片引导返回了无效结果")
        payload["source_page"] = source_page

    # Optional structured evidence.  Only the normalized citation shape and a
    # bare digest may cross this boundary; local paths or arbitrary bridge
    # fields are dropped by construction.
    if result.get("citations") is not None:
        citations = _safe_citations(result.get("citations"))
        if citations:
            payload["citations"] = citations
    if result.get("source_sha256") not in (None, ""):
        payload["source_sha256"] = _safe_source_sha256(result.get("source_sha256"))
    return payload


def run_visual_turn(
    *,
    pack: Any,
    records: Sequence[Mapping[str, Any]],
    prompt: str,
    history: Any,
    lookup: Callable[[str, str], Any] | None = None,
    observer: Callable[..., Any] | None = None,
) -> dict[str, Any] | None:
    """Run the pack hook for one already-loaded image (or return ``None``).

    ``None`` means the pack explicitly declined the turn (unaffiliated text).
    Provider failures are propagated as :class:`ImageDialogError`; the safe
    ``unclear`` observation only comes from the vision adapter's validated
    schema, never from a fabricated fallback here.
    """
    hook = guide_hook(pack)
    if hook is None:
        raise ImageDialogError(
            503,
            "image_guide_unavailable",
            "当前业务包不支持图片引导",
        )
    image = _first_image_payload(records)
    observation = None
    if image is not None:
        data, mime_type = image
        call_observer = observer or observe_image
        try:
            observation = call_observer(data, mime_type, focus=VISION_FOCUS)
        except ImageDialogError:
            raise
        except Exception as exc:  # noqa: BLE001 - provider/transport boundary
            # Never serialise an arbitrary observer/provider exception.  The
            # canonical generic VisionUnavailable text is the only user-facing
            # detail; the original exception is kept as the cause for local
            # debugging but is not written to the event/transcript.
            raise ImageDialogError(
                503,
                "vision_unavailable",
                VISION_UNAVAILABLE_MESSAGE,
            ) from exc
        if not isinstance(observation, Mapping) or not observation:
            raise ImageDialogError(
                502,
                "vision_invalid",
                "视觉服务返回了无效结果",
            )

    if lookup is None:
        raise ImageDialogError(
            503,
            "knowledge_unavailable",
            "知识库未配置，无法读取操作步骤",
        )
    try:
        result = hook(
            prompt=prompt,
            history=history,
            observation=observation,
            lookup=lookup,
        )
    except ImageDialogError:
        raise
    except Exception as exc:  # noqa: BLE001 - business hook failure
        raise ImageDialogError(
            502,
            "image_guide_failed",
            "图片引导暂时不可用，请稍后重试",
        ) from exc
    return _validated_guide_result(result)


def run_typed_visual_turn(
    *,
    pack: Any,
    turn: VisualTurn,
    route: VisualRoute,
    records: Sequence[Mapping[str, Any]],
    lookup: Callable[[str, str], Any] | None = None,
    observer: Callable[..., Any] | None = None,
) -> dict[str, Any] | None:
    """Run one already-selected guided scene without reclassifying the turn.

    The route's opaque ``scene_id`` and the exact same ``turn`` object are
    passed back to the pack's typed guide hook.  An image is observed only when
    a record and a pack-declared observation profile both exist; a generic or
    request-image route never reaches the specialist hook.  The final payload
    is normalized by the same validator used by :func:`run_visual_turn`.
    """
    if not isinstance(route, VisualRoute):
        raise ImageDialogError(502, "image_guide_invalid", "图片引导返回了无效结果")
    if route.kind != "guided":
        raise ImageDialogError(502, "image_guide_invalid", "图片引导返回了无效结果")
    profile = route.observation_profile
    if profile is not None and not isinstance(profile, ObservationProfile):
        raise ImageDialogError(502, "image_guide_invalid", "图片引导返回了无效结果")
    hook = getattr(pack, "guide_visual_turn", None)
    if not callable(hook):
        raise ImageDialogError(
            503,
            "image_guide_unavailable",
            "当前业务包不支持图片引导",
        )

    image = _first_image_payload(records)
    observation = None
    if image is not None and profile is not None:
        data, mime_type = image
        call_observer = observer or observe_profile
        try:
            observation = call_observer(data, mime_type, profile=profile)
        except ImageDialogError:
            raise
        except Exception as exc:  # noqa: BLE001 - provider/transport boundary
            raise ImageDialogError(
                503,
                "vision_unavailable",
                VISION_UNAVAILABLE_MESSAGE,
            ) from exc
        if not isinstance(observation, Mapping) or not observation:
            raise ImageDialogError(
                502,
                "vision_invalid",
                "视觉服务返回了无效结果",
            )

    if lookup is None:
        raise ImageDialogError(
            503,
            "knowledge_unavailable",
            "知识库未配置，无法读取操作步骤",
        )
    try:
        result = hook(
            scene_id=route.scene_id,
            turn=turn,
            observation=observation,
            lookup=lookup,
        )
    except ImageDialogError:
        raise
    except Exception as exc:  # noqa: BLE001 - business hook failure
        raise ImageDialogError(
            502,
            "image_guide_failed",
            "图片引导暂时不可用，请稍后重试",
        ) from exc
    return _validated_guide_result(result)


def assistant_media_descriptors(
    knowledge: Any,
    result: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Resolve the pack's optional ``media_id`` into one safe descriptor.

    The descriptor is emitted only after the referenced media record is loaded
    and validated.  A stale/missing ``media_id`` must not become a broken image
    reference in the answer or transcript.
    """
    media_id = str(result.get("media_id") or "").strip()
    if not media_id:
        return []
    asset_id = _valid_id(media_id)
    get_media = (
        getattr(knowledge, "get_media", None) if knowledge is not None else None
    )
    if not callable(get_media):
        return []
    try:
        record = get_media(asset_id)
    except Exception:  # noqa: BLE001 - the answer/transcript still stand
        return []
    try:
        content = _content_record(
            record,
            not_found_code="media_not_found",
            not_found="图片不存在",
        )
    except ImageDialogError:
        return []
    return [
        media_descriptor(
            asset_id,
            content["mime_type"],
            source_url=result.get("source_url"),
            source_page=result.get("source_page"),
        )
    ]


__all__ = [
    "ALLOWED_MIME_TYPES",
    "ATTACHMENT_DSN_ENV",
    "GENERIC_IMAGE_ACTION",
    "GENERIC_IMAGE_DEFAULT_PROMPT",
    "GENERIC_IMAGE_UPLOAD_ACTION",
    "GENERIC_IMAGE_UPLOAD_ANSWER",
    "ImageDialogError",
    "KNOWLEDGE_DSN_ENV",
    "MAX_IMAGE_BYTES",
    "MAX_IMAGE_PIXELS",
    "VISION_ENABLED_ENV",
    "VISION_FOCUS",
    "VISION_UNAVAILABLE_MESSAGE",
    "answer_generic_image",
    "assistant_media_descriptors",
    "generic_attachment_request_payload",
    "guide_hook",
    "load_attachment_records",
    "load_media_record",
    "media_descriptor",
    "new_image_id",
    "normalize_image",
    "observe_image",
    "observe_profile",
    "open_attachment_store",
    "open_knowledge_store",
    "procedure_lookup",
    "put_session_image",
    "run_generic_image_turn",
    "run_typed_visual_turn",
    "run_visual_turn",
    "scene_hook",
    "select_scene",
    "select_typed_scene",
    "session_image_descriptor",
    "typed_scene_hook",
    "vision_enabled",
]
