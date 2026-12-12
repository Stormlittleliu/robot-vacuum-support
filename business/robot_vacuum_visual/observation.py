# -*- coding: utf-8 -*-
"""Pack-owned side-brush observation profile and normalisation.

The observation *instructions* for the first specialist scene are no longer
embedded in this module.  They live in the independently packaged, selected
skill at ``skills/side_brush_observation/``:

* ``descriptor.json`` is small metadata (id/description/revision/inputs);
* ``SKILL.md`` is the trusted observation body.

Loading is deliberately lazy and selector-based: importing the pack (or
answering generic text/image or guided text) never reads the skill body.  Only
the typed guided side-brush route with an actual attachment calls
:func:`load_side_brush_observation_profile`.  There is no skill-directory scan
and no fake focus fallback; a missing or invalid selected skill raises
:class:`ObservationSkillError` and the caller fails safe.

This module stays free of provider, network, retrieval and instance
configuration dependencies.  The platform contract
(``modules.business.protocol``) owns the typed wrapper classes; ``plugin.py``
keeps the Chinese user-facing guidance, citations and public action/scene
aliases.
"""
from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from modules.business.protocol import (
    MAX_OBSERVATION_FOCUS_LENGTH,
    ObservationProfile,
    VisualRoute,
    VisualTurn,
)


#: The single specialist visual scene this pack owns.  The platform treats it
#: as opaque and passes it back to :meth:`guide_visual_turn`.
SIDE_BRUSH_SCENE_ID = "side_brush"

#: Fixed pack-relative selector.  There is intentionally no discovery loop:
#: the pack knows which one selected skill it needs.
SIDE_BRUSH_SKILL_ID = "side_brush_observation"
SIDE_BRUSH_SKILL_RELATIVE_DIR = f"skills/{SIDE_BRUSH_SKILL_ID}"
SIDE_BRUSH_SKILL_DIRECTORY = (
    Path(__file__).resolve().parent / "skills" / SIDE_BRUSH_SKILL_ID
)
SIDE_BRUSH_SKILL_DESCRIPTOR = SIDE_BRUSH_SKILL_DIRECTORY / "descriptor.json"
SIDE_BRUSH_SKILL_BODY = SIDE_BRUSH_SKILL_DIRECTORY / "SKILL.md"

#: Hard read bounds for the selected skill.  Reads ask for at most one byte
#: beyond the bound so an oversized file is detected instead of truncated.
MAX_SKILL_DESCRIPTOR_BYTES = 4096
MAX_SKILL_BODY_BYTES = 4096
MAX_SKILL_DESCRIPTION_LENGTH = 512

SKILL_SCHEMA_VERSION = 1

# Enum values are tuples because the shared ObservationProfile contract maps
# field names to accepted-value tuples.
VISIBILITY_VALUES = ("clear", "unclear")
PART_VALUES = ("side_brush", "other", "unknown")
CONDITION_VALUES = ("obstructed", "clear", "unknown")

SIDE_BRUSH_FIELDS: dict[str, tuple[str, ...]] = {
    "visibility": VISIBILITY_VALUES,
    "part": PART_VALUES,
    "condition": CONDITION_VALUES,
}

#: Exact key/value fallback for invalid or non-mapping observations.  Unknown
#: visibility is always treated as ``unclear`` (never as a positive verdict).
#: These values are also declared in ``descriptor.json``; loading verifies that
#: the selected skill and this legacy normaliser agree.
SIDE_BRUSH_FALLBACK: dict[str, str] = {
    "visibility": "unclear",
    "part": "unknown",
    "condition": "unknown",
}


class ObservationSkillError(RuntimeError):
    """The selected observation skill is missing, invalid or inconsistent.

    The pack never fabricates a focus string or schema in this situation.  The
    message is a stable, path-free code so callers can fail safe without
    leaking local filesystem details.
    """

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _read_bounded_skill_bytes(path: Path, limit: int) -> bytes:
    """Read at most ``limit`` bytes from one fixed skill path.

    ``limit + 1`` is requested so callers can distinguish an exactly-bounded
    file from an oversized one.  This function is the single read seam used by
    the loader and by the tests that prove which turns read the skill.
    """
    try:
        with path.open("rb") as handle:
            data = handle.read(limit + 1)
    except OSError as exc:
        raise ObservationSkillError("skill_unavailable") from exc
    if len(data) > limit:
        raise ObservationSkillError("skill_too_large")
    return data


def _decode_skill_text(data: bytes, *, code: str) -> str:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ObservationSkillError(code) from exc


def _skill_mapping(value: Any) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ObservationSkillError("skill_descriptor_invalid")
    return value


def _load_side_brush_descriptor() -> tuple[
    str, dict[str, tuple[str, ...]], dict[str, str]
]:
    """Load and validate the selected skill's small metadata descriptor."""
    raw = _read_bounded_skill_bytes(
        SIDE_BRUSH_SKILL_DESCRIPTOR, MAX_SKILL_DESCRIPTOR_BYTES
    )
    text = _decode_skill_text(raw, code="skill_descriptor_invalid")
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ObservationSkillError("skill_descriptor_invalid") from exc
    descriptor = _skill_mapping(payload)

    if descriptor.get("schema_version") != SKILL_SCHEMA_VERSION:
        raise ObservationSkillError("skill_descriptor_invalid")
    if descriptor.get("id") != SIDE_BRUSH_SKILL_ID:
        raise ObservationSkillError("skill_descriptor_invalid")

    description = descriptor.get("description")
    if (
        not isinstance(description, str)
        or not description.strip()
        or len(description) > MAX_SKILL_DESCRIPTION_LENGTH
    ):
        raise ObservationSkillError("skill_descriptor_invalid")

    revision = descriptor.get("revision")
    if isinstance(revision, bool) or not isinstance(revision, int) or revision < 1:
        raise ObservationSkillError("skill_descriptor_invalid")

    inputs = descriptor.get("inputs")
    if not isinstance(inputs, Mapping) or not inputs:
        raise ObservationSkillError("skill_descriptor_invalid")

    fields: dict[str, tuple[str, ...]] = {}
    fallback: dict[str, str] = {}
    for name, raw_spec in inputs.items():
        if not isinstance(name, str) or not name or name != name.strip():
            raise ObservationSkillError("skill_descriptor_invalid")
        spec = _skill_mapping(raw_spec)
        values = spec.get("values")
        if (
            isinstance(values, (str, bytes, bytearray))
            or not isinstance(values, Sequence)
            or not values
        ):
            raise ObservationSkillError("skill_descriptor_invalid")
        enum_values = tuple(values)
        if any(
            not isinstance(value, str) or not value or value != value.strip()
            for value in enum_values
        ):
            raise ObservationSkillError("skill_descriptor_invalid")
        if len({value.lower() for value in enum_values}) != len(enum_values):
            raise ObservationSkillError("skill_descriptor_invalid")

        declared_fallback = spec.get("fallback")
        if not isinstance(declared_fallback, str):
            raise ObservationSkillError("skill_descriptor_invalid")
        matched = [
            value
            for value in enum_values
            if value.lower() == declared_fallback.strip().lower()
        ]
        if not matched:
            raise ObservationSkillError("skill_descriptor_invalid")

        fields[name] = enum_values
        fallback[name] = matched[0]

    # The skill is the source of the typed profile, but the legacy
    # normaliser's stable enums/fallback must remain identical.  A divergent
    # descriptor is an explicit configuration error, not a new schema.
    if fields != SIDE_BRUSH_FIELDS or fallback != SIDE_BRUSH_FALLBACK:
        raise ObservationSkillError("skill_schema_mismatch")

    return description, fields, fallback


def load_side_brush_observation_profile() -> ObservationProfile:
    """Build the side-brush profile from the selected skill, on demand.

    The descriptor is read first and the trusted body second.  No module-level
    profile is built at import time, and no default focus is used when either
    file is unavailable.
    """
    _description, fields, fallback = _load_side_brush_descriptor()
    raw = _read_bounded_skill_bytes(SIDE_BRUSH_SKILL_BODY, MAX_SKILL_BODY_BYTES)
    focus = _decode_skill_text(raw, code="skill_body_invalid").strip()

    if not focus:
        raise ObservationSkillError("skill_body_empty")
    if len(focus) > MAX_OBSERVATION_FOCUS_LENGTH:
        raise ObservationSkillError("skill_body_too_long")

    try:
        return ObservationProfile(
            focus=focus,
            fields=fields,
            fallback=fallback,
        )
    except (TypeError, ValueError) as exc:
        raise ObservationSkillError("skill_profile_invalid") from exc


def _text(value: Any) -> str:
    """Return compact text; never let ``None`` become the literal 'None'."""
    if value is None:
        return ""
    if isinstance(value, str):
        return re.sub(r"\s+", " ", value).strip()
    return re.sub(r"\s+", " ", str(value)).strip()


def normalise_observation(observation: Any) -> dict[str, str] | None:
    """Normalise one observer result using the pack-owned enum contract.

    This legacy/typed-handler path never reads the selected skill body: the
    caller already has the observation.  ``None`` means no image was observed.
    A non-mapping result and every invalid/missing enum fall back to the exact
    safe values above.  The display-only ``description`` is still flattened
    from the input, preserving the previous Chinese-safe behaviour.
    """
    if observation is None:
        return None
    if not isinstance(observation, Mapping):
        return {**SIDE_BRUSH_FALLBACK, "description": ""}

    normalised: dict[str, str] = {}
    for field_name, allowed in SIDE_BRUSH_FIELDS.items():
        raw = _text(observation.get(field_name)).lower()
        normalised[field_name] = (
            raw if raw in allowed else SIDE_BRUSH_FALLBACK[field_name]
        )
    normalised["description"] = _text(observation.get("description"))
    return normalised


_LAZY_PROFILE_NAMES = frozenset(
    {"SIDE_BRUSH_OBSERVATION_PROFILE", "SIDE_BRUSH_PROFILE", "PROFILE"}
)


def __getattr__(name: str) -> Any:
    """Keep the old module-level profile names lazily available.

    Merely importing the pack does not resolve these names, so it performs no
    skill I/O.  Explicit legacy callers still receive a profile built from the
    selected skill; nothing is fabricated.
    """
    if name in _LAZY_PROFILE_NAMES:
        return load_side_brush_observation_profile()
    if name == "SIDE_BRUSH_FOCUS":
        return load_side_brush_observation_profile().focus
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "CONDITION_VALUES",
    "MAX_SKILL_BODY_BYTES",
    "MAX_SKILL_DESCRIPTOR_BYTES",
    "MAX_SKILL_DESCRIPTION_LENGTH",
    "ObservationSkillError",
    "PART_VALUES",
    "PROFILE",
    "SIDE_BRUSH_FALLBACK",
    "SIDE_BRUSH_FIELDS",
    "SIDE_BRUSH_FOCUS",
    "SIDE_BRUSH_OBSERVATION_PROFILE",
    "SIDE_BRUSH_PROFILE",
    "SIDE_BRUSH_SCENE_ID",
    "SIDE_BRUSH_SKILL_BODY",
    "SIDE_BRUSH_SKILL_DESCRIPTOR",
    "SIDE_BRUSH_SKILL_DIRECTORY",
    "SIDE_BRUSH_SKILL_ID",
    "SIDE_BRUSH_SKILL_RELATIVE_DIR",
    "SKILL_SCHEMA_VERSION",
    "VISIBILITY_VALUES",
    "load_side_brush_observation_profile",
    "normalise_observation",
]
