# -*- coding: utf-8 -*-
"""Contracts for the packaged side-brush observation skill.

Scope: the pack-owned selected skill and its lazy loader.  These are component
tests; they use the real pack assets and real loader (no provider, network or
database).  The focus text and observation are authored fixtures, not customer
photos.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for path in (ROOT / "runtime", ROOT):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from modules.business.protocol import VisualTurn  # noqa: E402
from modules.business.registry import load_pack  # noqa: E402

PACK_DIR = ROOT / "business" / "robot_vacuum_visual"
SKILL_DIR = PACK_DIR / "skills" / "side_brush_observation"
DESCRIPTOR_PATH = SKILL_DIR / "descriptor.json"
BODY_PATH = SKILL_DIR / "SKILL.md"

EXPECTED_FOCUS = (
    "side brush assembly of a robot vacuum, distinguish the hub and hair or "
    "thread visibly wound around the small side brush hub; if the hub is "
    "covered or cropped from view, report unclear"
)
EXPECTED_FIELDS = {
    "visibility": ("clear", "unclear"),
    "part": ("side_brush", "other", "unknown"),
    "condition": ("obstructed", "clear", "unknown"),
}
EXPECTED_FALLBACK = {
    "visibility": "unclear",
    "part": "unknown",
    "condition": "unknown",
}
OBS_OBSTRUCTED = {
    "visibility": "clear",
    "part": "side_brush",
    "condition": "obstructed",
    "description": "synthetic fixture: side brush wrapped by fibers",
}


@pytest.fixture()
def pack_and_observation():
    loaded = load_pack("robot_vacuum_visual")
    observation = sys.modules["rvs_pack_robot_vacuum_visual.observation"]
    return loaded.pack, observation


def record_skill_reads(monkeypatch, observation):
    """Record the exact skill files read while still loading their content."""
    reads: list[Path] = []
    original = observation._read_bounded_skill_bytes

    def recording_read(path, limit):
        reads.append(Path(path))
        return original(path, limit)

    monkeypatch.setattr(
        observation, "_read_bounded_skill_bytes", recording_read
    )
    return reads


def test_selected_skill_assets_have_real_metadata_and_trusted_body(
    pack_and_observation,
):
    _, observation = pack_and_observation

    descriptor = json.loads(DESCRIPTOR_PATH.read_text(encoding="utf-8"))
    assert descriptor["schema_version"] == 1
    assert descriptor["id"] == "side_brush_observation"
    assert isinstance(descriptor["description"], str)
    assert descriptor["description"].strip()
    assert descriptor["revision"] == 1
    assert {
        name: tuple(spec["values"])
        for name, spec in descriptor["inputs"].items()
    } == EXPECTED_FIELDS
    assert {
        name: spec["fallback"]
        for name, spec in descriptor["inputs"].items()
    } == EXPECTED_FALLBACK

    # The exact former in-code focus text now lives only in the trusted body.
    body = BODY_PATH.read_text(encoding="utf-8")
    assert body.strip() == EXPECTED_FOCUS
    assert EXPECTED_FOCUS not in (PACK_DIR / "observation.py").read_text(
        encoding="utf-8"
    )

    profile = observation.load_side_brush_observation_profile()
    assert profile.focus == EXPECTED_FOCUS
    assert dict(profile.fields) == EXPECTED_FIELDS
    assert dict(profile.fallback) == EXPECTED_FALLBACK


def test_generic_and_guided_text_turns_never_read_the_skill(
    pack_and_observation, monkeypatch
):
    pack, observation = pack_and_observation
    reads = record_skill_reads(monkeypatch, observation)

    generic_text = pack.select_visual_route(
        VisualTurn(prompt="你好", history=[], has_image=False)
    )
    assert generic_text.kind == "generic"

    generic_image = pack.select_visual_route(
        VisualTurn(
            prompt="帮我看看这张照片里的猫",
            history=[],
            has_image=True,
        )
    )
    assert generic_image.kind == "generic"
    assert generic_image.observation_profile is None

    request_image = pack.select_visual_route(
        VisualTurn(
            prompt="帮我看看这张照片里的猫",
            history=[],
            has_image=False,
        )
    )
    assert request_image.kind == "request_image"

    # Guided text selects the scene but has no attachment, so it must not open
    # the observation body or build a profile.
    guided_text = pack.select_visual_route(
        VisualTurn(prompt="边刷缠毛了", history=[], has_image=False)
    )
    assert guided_text.kind == "guided"
    assert guided_text.scene_id == "side_brush"
    assert guided_text.observation_profile is None

    # The legacy classifier hook and direct guide also stay read-free: the
    # direct guide already receives the observation and reuses the handler.
    assert pack.classify_scene(
        prompt="边刷缠毛了", history=[], has_image=True
    )["scene"] == "side_brush"
    legacy = pack.guide_image_turn(
        prompt="边刷缠毛了",
        history=[{"role": "user", "content": "我的型号是石头 T4"}],
        observation=OBS_OBSTRUCTED,
        lookup=lambda _model, _procedure: None,
    )
    assert legacy is not None
    assert legacy["action"] == "no_procedure"

    assert reads == []


def test_typed_guided_attachment_reads_the_selected_skill_once(
    pack_and_observation, monkeypatch
):
    pack, observation = pack_and_observation
    reads = record_skill_reads(monkeypatch, observation)

    route = pack.select_visual_route(
        VisualTurn(prompt="边刷缠毛了", history=[], has_image=True)
    )

    assert route.kind == "guided"
    assert route.scene_id == "side_brush"
    assert route.observation_profile is not None
    assert route.observation_profile.focus == EXPECTED_FOCUS
    assert dict(route.observation_profile.fields) == EXPECTED_FIELDS
    assert dict(route.observation_profile.fallback) == EXPECTED_FALLBACK

    # One bounded descriptor read and one bounded body read, both from the
    # fixed selected path; no directory scan or other skill is touched.
    assert reads == [DESCRIPTOR_PATH, BODY_PATH]
    assert reads.count(BODY_PATH) == 1
    assert all(path.parent == SKILL_DIR for path in reads)


def test_missing_selected_descriptor_fails_closed_not_generic(
    pack_and_observation, monkeypatch
):
    pack, observation = pack_and_observation
    missing = SKILL_DIR / "missing-selected-skill"
    monkeypatch.setattr(
        observation, "SIDE_BRUSH_SKILL_DESCRIPTOR", missing / "descriptor.json"
    )
    monkeypatch.setattr(
        observation, "SIDE_BRUSH_SKILL_BODY", missing / "SKILL.md"
    )

    with pytest.raises(observation.ObservationSkillError) as excinfo:
        observation.load_side_brush_observation_profile()
    assert excinfo.value.code == "skill_unavailable"

    # An attached side-brush turn must not downgrade to the unrestricted generic
    # image dialog when its selected skill is broken.  The typed error escapes to
    # the platform route boundary, which maps it to image_guide_failed before
    # any observer/provider call.
    with pytest.raises(observation.ObservationSkillError) as route_error:
        pack.select_visual_route(
            VisualTurn(prompt="边刷缠毛了", history=[], has_image=True)
        )
    assert route_error.value.code == "skill_unavailable"


def test_missing_selected_body_fails_closed_not_generic(
    pack_and_observation, monkeypatch
):
    pack, observation = pack_and_observation
    monkeypatch.setattr(
        observation,
        "SIDE_BRUSH_SKILL_BODY",
        SKILL_DIR / "missing-selected-skill" / "SKILL.md",
    )

    with pytest.raises(observation.ObservationSkillError) as excinfo:
        observation.load_side_brush_observation_profile()
    assert excinfo.value.code == "skill_unavailable"

    # Same fail-closed contract: no generic route and no fabricated focus.
    with pytest.raises(observation.ObservationSkillError) as route_error:
        pack.select_visual_route(
            VisualTurn(prompt="边刷缠毛了", history=[], has_image=True)
        )
    assert route_error.value.code == "skill_unavailable"


def test_oversized_selected_body_is_bounded(
    pack_and_observation, monkeypatch
):
    _, observation = pack_and_observation
    monkeypatch.setattr(observation, "MAX_SKILL_BODY_BYTES", 8)

    with pytest.raises(observation.ObservationSkillError) as excinfo:
        observation.load_side_brush_observation_profile()
    assert excinfo.value.code == "skill_too_large"
