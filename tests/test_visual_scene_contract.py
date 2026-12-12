# -*- coding: utf-8 -*-
"""Focused unit contracts for typed observation profiles and visual routes.

Scope: ``runtime/modules/business/protocol.py`` only.  These are component
contract tests for the pack-facing dataclasses; they do not start a product
server, call a provider/model or exercise the HTTP surface.  The second profile
and both scene ids are locally authored fixtures.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for path in (ROOT / "runtime", ROOT):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from modules.business.protocol import (  # noqa: E402
    MAX_OBSERVATION_ENUM_VALUE_LENGTH,
    MAX_OBSERVATION_ENUM_VALUES,
    MAX_OBSERVATION_FIELDS,
    MAX_OBSERVATION_FIELD_NAME_LENGTH,
    MAX_OBSERVATION_FOCUS_LENGTH,
    MAX_OBSERVATION_SCHEMA_LENGTH,
    VISUAL_SCENE_ID_PATTERN,
    ObservationProfile,
    VisualRoute,
)
from business.robot_vacuum_visual.observation import (  # noqa: E402
    SIDE_BRUSH_OBSERVATION_PROFILE,
    SIDE_BRUSH_SCENE_ID,
)

SECOND_SCENE_ID = "dock_contacts"

# A real second identifier/enum surface: charging contacts, not the side brush.
SECOND_PROFILE = ObservationProfile(
    focus=(
        "charging contacts on the robot underside and dock; distinguish clean "
        "metal contacts from dust, moisture or misalignment; report unknown if "
        "either side is cropped"
    ),
    fields={
        "surface": ("clean", "dusty", "wet", "unknown"),
        "alignment": ("aligned", "offset", "unknown"),
        "model": ("t4", "mijia_1c", "other", "unknown"),
    },
    fallback={
        "surface": "unknown",
        "alignment": "unknown",
        "model": "unknown",
    },
)


def make_profile(
    *,
    focus: str = "inspect the declared part",
    fields: dict[str, tuple[str, ...]] | None = None,
    fallback: dict[str, str] | None = None,
) -> ObservationProfile:
    fields = fields or {"state": ("clear", "obstructed", "unknown")}
    if fallback is None:
        fallback = {name: values[-1] for name, values in fields.items()}
    return ObservationProfile(focus=focus, fields=fields, fallback=fallback)


def boundary_fields(count: int = MAX_OBSERVATION_FIELDS) -> dict[str, tuple[str, ...]]:
    """Unique 48-character field names, each with one small enum."""
    return {
        f"f{index:02d}_" + "x" * (MAX_OBSERVATION_FIELD_NAME_LENGTH - 4): (
            f"value_{index}",
        )
        for index in range(count)
    }


def boundary_enum_values(
    count: int = MAX_OBSERVATION_ENUM_VALUES,
    *,
    prefix: str = "",
) -> tuple[str, ...]:
    """Unique enum values of exactly the maximum length."""
    return tuple(
        (f"{prefix}{index:04d}_" + "v" * MAX_OBSERVATION_ENUM_VALUE_LENGTH)[
            :MAX_OBSERVATION_ENUM_VALUE_LENGTH
        ]
        for index in range(count)
    )


# ---------------------------------------------------------------------------
# Current pack profile stays valid
# ---------------------------------------------------------------------------


def test_current_business_profile_and_guided_route_are_valid():
    profile = SIDE_BRUSH_OBSERVATION_PROFILE
    assert SIDE_BRUSH_SCENE_ID == "side_brush"
    assert len(profile.focus) <= MAX_OBSERVATION_FOCUS_LENGTH
    assert len(profile.fields) <= MAX_OBSERVATION_FIELDS
    for name, values in profile.fields.items():
        assert len(name) <= MAX_OBSERVATION_FIELD_NAME_LENGTH
        assert len(values) <= MAX_OBSERVATION_ENUM_VALUES
        assert all(
            len(value) <= MAX_OBSERVATION_ENUM_VALUE_LENGTH for value in values
        )

    route = VisualRoute(
        kind="guided",
        scene_id=SIDE_BRUSH_SCENE_ID,
        observation_profile=profile,
    )
    assert route.scene_id == SIDE_BRUSH_SCENE_ID
    assert route.observation_profile is profile

    optional_profile = VisualRoute(
        kind="guided", scene_id=SIDE_BRUSH_SCENE_ID
    )
    assert optional_profile.observation_profile is None


def test_second_real_scene_identifier_and_enum_profile_are_valid():
    route = VisualRoute(
        kind="guided",
        scene_id=SECOND_SCENE_ID,
        observation_profile=SECOND_PROFILE,
    )
    assert route.scene_id == SECOND_SCENE_ID
    assert route.observation_profile is SECOND_PROFILE
    assert route.observation_profile.fields["alignment"] == (
        "aligned",
        "offset",
        "unknown",
    )
    assert route.observation_profile.fallback["surface"] == "unknown"

    # The same second identifier also works without a profile.
    assert VisualRoute(kind="guided", scene_id=SECOND_SCENE_ID).scene_id == (
        SECOND_SCENE_ID
    )


# ---------------------------------------------------------------------------
# ObservationProfile bounds
# ---------------------------------------------------------------------------


def test_profile_boundaries_are_inclusive():
    fields = boundary_fields()
    profile = make_profile(
        focus="f" * MAX_OBSERVATION_FOCUS_LENGTH,
        fields=fields,
        fallback={name: values[0] for name, values in fields.items()},
    )
    assert len(profile.focus) == MAX_OBSERVATION_FOCUS_LENGTH
    assert len(profile.fields) == MAX_OBSERVATION_FIELDS
    assert all(
        len(name) == MAX_OBSERVATION_FIELD_NAME_LENGTH for name in profile.fields
    )

    values = boundary_enum_values()
    enum_profile = make_profile(
        fields={"state": values},
        fallback={"state": values[0]},
    )
    assert len(enum_profile.fields["state"]) == MAX_OBSERVATION_ENUM_VALUES
    assert all(
        len(value) == MAX_OBSERVATION_ENUM_VALUE_LENGTH
        for value in enum_profile.fields["state"]
    )


@pytest.mark.parametrize("focus", ["", "   "])
def test_empty_focus_is_rejected(focus):
    with pytest.raises(ValueError):
        make_profile(focus=focus)


def test_focus_over_limit_is_rejected():
    with pytest.raises(ValueError):
        make_profile(focus="f" * (MAX_OBSERVATION_FOCUS_LENGTH + 1))


def test_field_count_over_limit_is_rejected():
    with pytest.raises(ValueError):
        make_profile(fields=boundary_fields(MAX_OBSERVATION_FIELDS + 1))


def test_field_name_over_limit_is_rejected():
    with pytest.raises(ValueError):
        make_profile(
            fields={
                "n" * (MAX_OBSERVATION_FIELD_NAME_LENGTH + 1): ("clear",),
            }
        )


def test_enum_count_over_limit_is_rejected():
    values = boundary_enum_values(MAX_OBSERVATION_ENUM_VALUES + 1)
    with pytest.raises(ValueError):
        make_profile(fields={"state": values})


def test_enum_value_over_limit_is_rejected():
    with pytest.raises(ValueError):
        make_profile(
            fields={
                "state": (
                    "v" * (MAX_OBSERVATION_ENUM_VALUE_LENGTH + 1),
                ),
            }
        )


def test_compact_schema_over_limit_is_rejected():
    # Every individual field stays inside its own bound, but the accumulated
    # schema (16 fields x 16 enum values x 80 chars) exceeds the compact JSON
    # budget.
    fields = {
        name: boundary_enum_values(prefix=f"{index:02d}_")
        for index, name in enumerate(boundary_fields())
    }
    with pytest.raises(ValueError) as excinfo:
        make_profile(fields=fields)
    assert "schema" in str(excinfo.value)
    assert MAX_OBSERVATION_SCHEMA_LENGTH == 8192


# ---------------------------------------------------------------------------
# ObservationProfile conflicts
# ---------------------------------------------------------------------------


def test_fallback_keys_must_match_fields():
    with pytest.raises(ValueError):
        make_profile(
            fields={"part": ("side_brush", "other")},
            fallback={"part": "side_brush", "condition": "unknown"},
        )


def test_fallback_value_must_be_a_declared_enum():
    with pytest.raises(ValueError):
        make_profile(
            fields={"part": ("side_brush", "other")},
            fallback={"part": "unknown"},
        )


def test_enum_values_must_be_case_insensitively_unique():
    with pytest.raises(ValueError):
        make_profile(
            fields={"part": ("clear", "CLEAR")},
            fallback={"part": "clear"},
        )


# ---------------------------------------------------------------------------
# VisualRoute scene-id/profile rules
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["generic", "request_image"])
def test_generic_and_request_image_routes_are_empty(kind):
    route = VisualRoute(kind=kind)
    assert route.scene_id == ""
    assert route.observation_profile is None


@pytest.mark.parametrize("kind", ["generic", "request_image"])
def test_generic_and_request_image_reject_scene_id(kind):
    with pytest.raises(ValueError):
        VisualRoute(kind=kind, scene_id=SIDE_BRUSH_SCENE_ID)


@pytest.mark.parametrize("kind", ["generic", "request_image"])
def test_generic_and_request_image_reject_observation_profile(kind):
    with pytest.raises(ValueError):
        VisualRoute(
            kind=kind,
            observation_profile=SIDE_BRUSH_OBSERVATION_PROFILE,
        )


@pytest.mark.parametrize("scene_id", ["", None])
def test_guided_requires_a_scene_id(scene_id):
    with pytest.raises(ValueError):
        VisualRoute(kind="guided", scene_id=scene_id)


@pytest.mark.parametrize(
    "scene_id",
    [
        " side_brush",
        "side brush",
        "side/brush",
        "side\\brush",
        "../side_brush",
        "..",
        ".hidden",
        "_hidden",
        "-hidden",
        "side_brush!",
        "边刷",
        "a" * 65,
        "side_brush\n",
        "side_brush\x00",
    ],
)
def test_guided_rejects_unsafe_scene_ids(scene_id):
    with pytest.raises(ValueError):
        VisualRoute(kind="guided", scene_id=scene_id)


@pytest.mark.parametrize(
    "scene_id",
    ["a", "A", "0", "side_brush", "scene-1.2", "x" * 64],
)
def test_guided_accepts_stable_ascii_scene_ids(scene_id):
    route = VisualRoute(kind="guided", scene_id=scene_id)
    assert route.scene_id == scene_id
    assert route.observation_profile is None


def test_guided_profile_must_be_typed():
    with pytest.raises(ValueError):
        VisualRoute(
            kind="guided",
            scene_id=SIDE_BRUSH_SCENE_ID,
            observation_profile={"focus": "not a profile"},
        )


def test_scene_id_pattern_is_the_documented_ascii_bound():
    assert VISUAL_SCENE_ID_PATTERN == r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}"


# ---------------------------------------------------------------------------
# Registry load uses the hardened contract
# ---------------------------------------------------------------------------


def test_current_pack_still_loads_and_routes_without_contract_violations():
    from modules.business.protocol import VisualTurn
    from modules.business.registry import load_pack

    pack = load_pack("robot_vacuum_visual").pack
    generic = pack.select_visual_route(
        VisualTurn(prompt="你好", history=[], has_image=False)
    )
    request_image = pack.select_visual_route(
        VisualTurn(
            prompt="帮我看看这张照片里的猫",
            history=[],
            has_image=False,
        )
    )
    guided = pack.select_visual_route(
        VisualTurn(prompt="边刷缠毛了", history=[], has_image=True)
    )

    assert generic.kind == "generic"
    assert generic.scene_id == ""
    assert generic.observation_profile is None
    assert request_image.kind == "request_image"
    assert request_image.scene_id == ""
    assert request_image.observation_profile is None
    assert guided.kind == "guided"
    assert guided.scene_id == SIDE_BRUSH_SCENE_ID
    # The registry isolates the pack as ``rvs_pack_<id>``, so the loaded profile
    # is an equal copy rather than the same module object imported above.
    assert guided.observation_profile == SIDE_BRUSH_OBSERVATION_PROFILE
