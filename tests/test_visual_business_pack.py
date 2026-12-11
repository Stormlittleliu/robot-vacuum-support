# -*- coding: utf-8 -*-
"""Unit contracts for the ``robot_vacuum_visual`` business pack.

Scope: the pack manifest/spec shape, the public ``guide_image_turn`` contract,
model confirmation (including Mijia 1C and conflicting/missing models), the
observation-driven branches, history correction and missing lookups.

The observations below are synthetic, authored test data.  No customer photo,
external image or network call is used by these tests.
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

from modules.business.manifest import load_manifest  # noqa: E402
from modules.business.registry import load_pack  # noqa: E402

PACK_DIR = ROOT / "business" / "robot_vacuum_visual"

OFFICIAL_T4_URL = (
    "https://files.roborock.com/uploadImages/images/upload/File/"
    "%E7%9F%B3%E5%A4%B4%E6%89%AB%E5%9C%B0%E6%9C%BA%E5%99%A8%E4%BA%BAT4.pdf"
)
PROCEDURE_KEY = "side-brush-replacement"
MODEL_T4 = "roborock-t4"
MODEL_MIJIA_1C = "mijia-1c"

# Synthetic observation fixtures: one canvas-independent dict per image scene.
OBS_OBSTRUCTED = {
    "visibility": "clear",
    "part": "side_brush",
    "condition": "obstructed",
    "description": "synthetic fixture: side brush wrapped by fibers",
}
OBS_CLEAR = {
    "visibility": "clear",
    "part": "side_brush",
    "condition": "clear",
    "description": "synthetic fixture: side brush visible without obstruction",
}
OBS_UNCLEAR = {
    "visibility": "unclear",
    "part": "unknown",
    "condition": "unknown",
    "description": "synthetic fixture: cropped/too blurry to judge",
}
OBS_OTHER_PART = {
    "visibility": "clear",
    "part": "other",
    "condition": "clear",
    "description": "synthetic fixture: drive wheel visible instead of the brush",
}


def t4_history() -> list[dict[str, str]]:
    return [{"role": "user", "content": "我的型号是石头 T4"}]


def stored_procedure() -> dict:
    return {
        "model_key": MODEL_T4,
        "procedure_key": PROCEDURE_KEY,
        "title": "T4 边刷更换",
        "source_url": OFFICIAL_T4_URL,
        "source_page": 16,
        "steps": [
            {
                "id": "step-1",
                "text": "关机并断开电源，将机器人翻转到底部朝上。",
                "media_id": "media-generic-tool",
            },
            {
                "id": "step-2",
                "text": "拆下边刷固定螺丝，取下旧的边刷。",
                "media_id": "media-brush-remove",
            },
            {
                "id": "step-3",
                "text": "装回新的边刷并拧紧固定螺丝。",
                "media_id": "media-brush-install",
            },
        ],
    }


class LookupRecorder:
    def __init__(self, result=None, error: BaseException | None = None):
        self.result = result
        self.error = error
        self.calls: list[tuple[str, str]] = []

    def __call__(self, model_key: str, procedure_key: str):
        self.calls.append((model_key, procedure_key))
        if self.error is not None:
            raise self.error
        return self.result


@pytest.fixture(scope="module")
def pack():
    return load_pack("robot_vacuum_visual").pack


# ---------------------------------------------------------------------------
# Manifest / spec shape
# ---------------------------------------------------------------------------


def test_manifest_is_v1_and_spec_is_minimal_v2():
    manifest = load_manifest(
        PACK_DIR, expected_pack_id="robot_vacuum_visual", strict_paths=True
    )
    assert manifest.schema_version == 1
    assert manifest.pack_id == "robot_vacuum_visual"
    assert manifest.scenario["default_workflow"] == "agent"
    assert manifest.scenario["spec"] == "spec/v1.json"
    assert manifest.tools == ()
    assert manifest.capability("tools") is False
    assert manifest.capability("rag") is False
    assert manifest.capability("typed_support_state") is False
    assert manifest.data_provenance["kind"] == "public"
    assert any(
        "roborock" in str(source.get("url", "")).lower()
        for source in manifest.data_provenance["sources"]
    )

    spec = json.loads((PACK_DIR / "spec" / "v1.json").read_text(encoding="utf-8"))
    assert spec["schema_version"] == 2
    assert spec["name"] == "robot_vacuum_visual"
    assert spec["kind"] == "agent"
    assert spec["tools"] == []
    assert "agent" in spec["workflows"]
    assert spec["workflows"]["agent"]["nodes"]

    active = json.loads(
        (PACK_DIR / "spec" / "active.json").read_text(encoding="utf-8")
    )
    assert active == {"version": 1, "file": "v1.json"}

    serialized = json.dumps(
        [manifest.to_dict(), spec], ensure_ascii=False
    )
    for legacy in ("rag_summarize", "rag_retrieve", "typed_support_state", "new_state"):
        assert legacy not in serialized


def test_pack_loads_through_the_registry(pack):
    assert pack.pack_id == "robot_vacuum_visual"
    assert callable(getattr(pack, "guide_image_turn", None))
    assert pack.tools(ctx=None) == []


# ---------------------------------------------------------------------------
# Explicit scene routing
# ---------------------------------------------------------------------------


def test_scene_router_keeps_generic_and_model_only_turns_generic(pack):
    assert pack.classify_scene(prompt="你好", history=[], has_image=False) == {
        "scene": "generic",
        "needs_attachment": False,
    }
    assert pack.classify_scene(
        prompt="我的机器是石头 T4", history=[], has_image=False
    ) == {"scene": "generic", "needs_attachment": False}
    assert pack.classify_scene(
        prompt="帮我看看这张照片里的猫", history=[], has_image=False
    ) == {"scene": "generic", "needs_attachment": True}
    assert pack.classify_scene(
        prompt="帮我看看这张照片里的猫", history=[], has_image=True
    ) == {"scene": "generic", "needs_attachment": False}

    lookup = LookupRecorder(stored_procedure())
    assert (
        pack.guide_image_turn(
            prompt="帮我看看这张照片里的猫",
            history=[],
            observation=OBS_OBSTRUCTED,
            lookup=lookup,
        )
        is None
    )
    assert lookup.calls == []


def test_scene_router_side_brush_direct_and_elliptical_followup(pack):
    assert pack.classify_scene(
        prompt="边刷缠毛了", history=[], has_image=False
    )["scene"] == "side_brush"
    history = [
        {"role": "user", "content": "边刷缠毛了"},
        {"role": "assistant", "content": "请确认型号是石头 T4 还是米家 1C。"},
    ]
    assert pack.classify_scene(
        prompt="石头 T4", history=history, has_image=False
    )["scene"] == "side_brush"
    assert pack.classify_scene(
        prompt="那怎么拆？", history=history, has_image=False
    )["scene"] == "side_brush"


def test_scene_router_new_topic_and_historic_incident_do_not_force_scene(pack):
    history = [
        {"role": "user", "content": "你好"},
        {"role": "assistant", "content": "你好，有什么可以帮你？"},
        {"role": "user", "content": "边刷缠毛了怎么清理？"},
        {"role": "assistant", "content": "请先确认型号。"},
        {"role": "user", "content": "怎么连接 WiFi？"},
        {"role": "assistant", "content": "可以在 APP 里按提示配网。"},
    ]
    assert pack.classify_scene(
        prompt="那密码忘了怎么办？", history=history, has_image=False
    )["scene"] == "generic"
    assert pack.classify_scene(
        prompt="我的机器是石头 T4", history=history, has_image=False
    )["scene"] == "generic"
    assert pack.classify_scene(
        prompt="边刷缠毛了", history=history, has_image=False
    )["scene"] == "side_brush"


def test_scene_router_narrows_bare_english_brush_and_main_brush_negation(pack):
    for prompt in (
        "不是边刷，是主刷卡了怎么办？",
        "How do I replace the main brush on my T4?",
        "T4 主刷怎么更换？",
    ):
        assert pack.classify_scene(
            prompt=prompt, history=[], has_image=False
        )["scene"] == "generic"
    assert pack.classify_scene(
        prompt="How do I clean hair from the side brush on my T4?",
        history=[],
        has_image=False,
    )["scene"] == "side_brush"


def test_scene_router_pending_retake_needs_structured_action_and_side_context(pack):
    pending = [
        {"role": "user", "content": "边刷缠毛了"},
        {"role": "assistant", "content": "请靠近边刷重拍一张。"},
        {"role": "assistant", "content": "请靠近边刷重拍一张。", "action": "request_closer_photo"},
    ]
    # A valid retake (image-only or the exact short reply) stays in the same
    # scene even though neither text contains a side-brush keyword.
    assert pack.classify_scene(
        prompt="", history=pending, has_image=True
    )["scene"] == "side_brush"
    assert pack.classify_scene(
        prompt="拍好了，给你看看", history=pending, has_image=True
    )["scene"] == "side_brush"
    # An explicit new topic or a generic photo request wins over the pending
    # retake instead of being captured by the old visual scene.
    assert pack.classify_scene(
        prompt="怎么连接 WiFi？", history=pending, has_image=True
    )["scene"] == "generic"
    assert pack.classify_scene(
        prompt="帮我看看这张照片里的猫", history=pending, has_image=True
    )["scene"] == "generic"
    # Plain earlier T4/side-brush history has no structured request action and
    # therefore must not capture an unrelated image.
    history_only = [
        {"role": "user", "content": "我的机器是石头 T4，边刷缠毛了"},
        {"role": "assistant", "content": "请先确认型号。"},
    ]
    assert pack.classify_scene(
        prompt="", history=history_only, has_image=True
    )["scene"] == "generic"


def test_bare_operation_follows_side_brush_only_with_side_brush_segment(pack):
    side_history = [
        {"role": "user", "content": "我的石头 T4 边刷怎么更换？"},
        {
            "role": "assistant",
            "content": "请先关机并断开电源，再按步骤拆下边刷。",
            "action": "show_procedure",
        },
    ]
    for prompt in ("怎么更换？", "如何清理？", "怎样拆卸？", "怎么处理？"):
        assert pack.classify_scene(
            prompt=prompt, history=side_history, has_image=False
        )["scene"] == "side_brush"

    # A switched topic or a prior generic segment must not inherit the T4 scene.
    assert pack.classify_scene(
        prompt="怎么更换主刷？", history=side_history, has_image=False
    )["scene"] == "generic"
    assert pack.classify_scene(
        prompt="怎么更换滤网？", history=side_history, has_image=False
    )["scene"] == "generic"
    generic_history = [
        {"role": "user", "content": "怎么连接 WiFi？"},
        {"role": "assistant", "content": "可以在 APP 里按提示配网。"},
    ]
    assert pack.classify_scene(
        prompt="怎么更换？", history=generic_history, has_image=False
    )["scene"] == "generic"


def test_observation_only_image_request_stays_generic(pack):
    prompt = (
        "请描述这张图片的主要内容；它是扫地机器人底部的边刷吗？"
        "不需要做故障判断。"
    )
    lookup = LookupRecorder(stored_procedure())
    assert pack.classify_scene(
        prompt=prompt, history=[], has_image=True
    )["scene"] == "generic"
    assert (
        pack.guide_image_turn(
            prompt=prompt,
            history=[],
            observation=OBS_OBSTRUCTED,
            lookup=lookup,
        )
        is None
    )
    assert lookup.calls == []

    # An explicit real obstruction/cleaning request still enters the specialist
    # scene even when it also says diagnosis is not needed.
    guided_prompt = "边刷缠毛了，怎么清理？不需要做故障判断。"
    assert pack.classify_scene(
        prompt=guided_prompt, history=[], has_image=True
    )["scene"] == "side_brush"
    guided = pack.guide_image_turn(
        prompt=guided_prompt,
        history=t4_history(),
        observation=OBS_OBSTRUCTED,
        lookup=LookupRecorder(stored_procedure()),
    )
    assert guided is not None
    assert guided["action"] == "clean_side_brush"
    assert stored_procedure()["steps"][1]["text"] in guided["answer"]


def test_pending_retake_only_inherits_blank_or_real_upload_ack(pack):
    history = [
        {"role": "user", "content": "边刷缠毛了，帮我看看这张照片"},
        {
            "role": "assistant",
            "content": "这张照片不够清晰，请靠近边刷重拍一张。",
            "action": "request_closer_photo",
        },
    ]
    lookup = LookupRecorder(stored_procedure())

    assert pack.classify_scene(
        prompt="", history=history, has_image=True
    )["scene"] == "side_brush"
    assert pack.classify_scene(
        prompt="拍好了，给你看看", history=history, has_image=True
    )["scene"] == "side_brush"
    assert pack.classify_scene(
        prompt="重拍好了", history=history, has_image=True
    )["scene"] == "side_brush"
    assert pack.classify_scene(
        prompt="这张呢？", history=history, has_image=True
    )["scene"] == "side_brush"

    # A new image subject is not captured by the pending side-brush retake.
    assert pack.classify_scene(
        prompt="这张照片里的猫是什么品种？",
        history=history,
        has_image=True,
    )["scene"] == "generic"

    # Pending text without an image: scene follow-ups and upload acks inherit;
    # unrelated text stays generic.
    assert pack.classify_scene(
        prompt="那怎么拆？", history=history, has_image=False
    )["scene"] == "side_brush"
    assert pack.classify_scene(
        prompt="拍好了，给你看看", history=history, has_image=False
    )["scene"] == "side_brush"
    assert pack.classify_scene(
        prompt="帮我写一封求职信。", history=history, has_image=False
    )["scene"] == "generic"
    assert pack.classify_scene(
        prompt="今天天气怎么样？", history=history, has_image=False
    )["scene"] == "generic"

    upload = pack.guide_image_turn(
        prompt="拍好了，给你看看",
        history=history,
        observation=None,
        lookup=lookup,
    )
    assert upload is not None
    assert upload["action"] == "request_closer_photo"
    assert "上传" in upload["answer"]
    assert lookup.calls == []

    unrelated = pack.guide_image_turn(
        prompt="帮我写一封求职信。",
        history=history,
        observation=None,
        lookup=lookup,
    )
    assert unrelated is None
    assert lookup.calls == []


def test_scene_router_unknown_other_brand_still_uses_unsupported_guard(pack):
    lookup = LookupRecorder(stored_procedure())
    result = pack.guide_image_turn(
        prompt="我的机器是科沃斯 T4，边刷怎么更换？",
        history=[],
        observation=None,
        lookup=lookup,
    )
    assert result is not None
    assert result["action"] == "no_procedure"
    assert "T4" in result["answer"]
    assert lookup.calls == []
    for step in stored_procedure()["steps"]:
        assert step["text"] not in result["answer"]


# ---------------------------------------------------------------------------
# Affiliation / model confirmation
# ---------------------------------------------------------------------------


def test_unaffiliated_text_returns_none_without_lookup(pack):
    lookup = LookupRecorder(stored_procedure())
    assert (
        pack.guide_image_turn(
            prompt="今天天气怎么样？",
            history=[],
            observation=None,
            lookup=lookup,
        )
        is None
    )
    # A robot question that is not about the side brush also stays with the
    # normal agent workflow instead of being hijacked by this pack.
    assert (
        pack.guide_image_turn(
            prompt="我的石头 T4 怎么连接 WiFi？",
            history=[],
            observation=None,
            lookup=lookup,
        )
        is None
    )
    assert lookup.calls == []


@pytest.mark.parametrize(
    "prompt",
    [
        "边刷缠毛了",
        "我的扫地机器人边刷不转了",
    ],
)
def test_missing_model_requires_confirmation_before_procedure(pack, prompt):
    lookup = LookupRecorder(stored_procedure())
    result = pack.guide_image_turn(
        prompt=prompt,
        history=[],
        observation=OBS_OBSTRUCTED,
        lookup=lookup,
    )
    assert result["action"] == "confirm_model"
    assert "T4" in result["answer"] and "1C" in result["answer"]
    assert "source_url" not in result and "source_page" not in result
    assert lookup.calls == []


def test_conflicting_models_require_confirmation(pack):
    lookup = LookupRecorder(stored_procedure())
    result = pack.guide_image_turn(
        prompt="我有一台 T4 还有一台米家 1C，边刷缠住了",
        history=[],
        observation=OBS_OBSTRUCTED,
        lookup=lookup,
    )
    assert result["action"] == "confirm_model"
    assert "冲突" in result["answer"]
    assert lookup.calls == []


def test_mijia_1c_is_distinguished_and_never_uses_the_t4_procedure(pack):
    lookup = LookupRecorder(stored_procedure())
    result = pack.guide_image_turn(
        prompt="米家 1C 的边刷缠住了，怎么拆？",
        history=[],
        observation=OBS_OBSTRUCTED,
        lookup=lookup,
    )
    assert result["action"] == "no_procedure"
    assert "米家 1C" in result["answer"]
    assert "T4" in result["answer"]
    assert "不能" in result["answer"]
    assert "source_url" not in result and "source_page" not in result
    assert lookup.calls == []


# ---------------------------------------------------------------------------
# Observation-driven branches
# ---------------------------------------------------------------------------


def test_same_prompt_uses_different_observation_branches(pack):
    prompt = "帮我看看边刷这里"
    history = t4_history()

    obstructed = pack.guide_image_turn(
        prompt=prompt,
        history=history,
        observation=OBS_OBSTRUCTED,
        lookup=LookupRecorder(stored_procedure()),
    )
    clear = pack.guide_image_turn(
        prompt=prompt,
        history=history,
        observation=OBS_CLEAR,
        lookup=LookupRecorder(stored_procedure()),
    )
    unclear = pack.guide_image_turn(
        prompt=prompt,
        history=history,
        observation=OBS_UNCLEAR,
        lookup=LookupRecorder(stored_procedure()),
    )
    other = pack.guide_image_turn(
        prompt=prompt,
        history=history,
        observation=OBS_OTHER_PART,
        lookup=LookupRecorder(stored_procedure()),
    )

    assert obstructed["action"] == "clean_side_brush"
    assert clear["action"] == "ask_observed_symptoms"
    assert unclear["action"] == "request_closer_photo"
    assert other["action"] == "identify_correct_part"


def test_clear_obstructed_uses_stored_procedure_and_power_off_first(pack):
    lookup = LookupRecorder(stored_procedure())
    result = pack.guide_image_turn(
        prompt="边刷缠住了怎么清理",
        history=t4_history(),
        observation=OBS_OBSTRUCTED,
        lookup=lookup,
    )

    assert result["action"] == "clean_side_brush"
    assert lookup.calls == [(MODEL_T4, PROCEDURE_KEY)]
    assert result["source_url"] == OFFICIAL_T4_URL
    assert result["source_page"] == 16
    assert result["media_id"] == "media-brush-remove"

    answer = result["answer"]
    for step in stored_procedure()["steps"]:
        assert step["text"] in answer
    assert answer.index("关机") < answer.index("拆下边刷固定螺丝")
    for false_claim in ("已修复", "修好", "修复成功", "问题已解决"):
        assert false_claim not in answer


def test_clear_unobstructed_asks_for_observed_symptom(pack):
    lookup = LookupRecorder(stored_procedure())
    result = pack.guide_image_turn(
        prompt="帮我看看边刷",
        history=t4_history(),
        observation=OBS_CLEAR,
        lookup=lookup,
    )
    assert result["action"] == "ask_observed_symptoms"
    assert "现象" in result["answer"]
    assert lookup.calls == [(MODEL_T4, PROCEDURE_KEY)]
    assert result["media_id"] == "media-brush-remove"
    assert result["source_url"] == OFFICIAL_T4_URL
    assert result["source_page"] == 16


def test_unclear_image_requests_a_closer_photo(pack):
    lookup = LookupRecorder(stored_procedure())
    result = pack.guide_image_turn(
        prompt="帮我看看边刷",
        history=t4_history(),
        observation=OBS_UNCLEAR,
        lookup=lookup,
    )
    assert result["action"] == "request_closer_photo"
    assert "重拍" in result["answer"]
    assert lookup.calls == [(MODEL_T4, PROCEDURE_KEY)]
    assert result["media_id"] == "media-brush-remove"
    assert result["source_url"] == OFFICIAL_T4_URL
    assert result["source_page"] == 16


def test_visible_other_part_identifies_the_mismatch(pack):
    lookup = LookupRecorder(stored_procedure())
    result = pack.guide_image_turn(
        prompt="帮我看看边刷",
        history=t4_history(),
        observation=OBS_OTHER_PART,
        lookup=lookup,
    )
    assert result["action"] == "identify_correct_part"
    assert "不是边刷" in result["answer"]
    assert lookup.calls == [(MODEL_T4, PROCEDURE_KEY)]
    assert result["media_id"] == "media-brush-remove"
    assert result["source_url"] == OFFICIAL_T4_URL
    assert result["source_page"] == 16


def test_unknown_visibility_is_treated_as_unclear(pack):
    lookup = LookupRecorder(stored_procedure())
    result = pack.guide_image_turn(
        prompt="帮我看看边刷",
        history=t4_history(),
        observation={
            "visibility": "unknown",
            "part": "side_brush",
            "condition": "obstructed",
            "description": "synthetic invalid enum",
        },
        lookup=lookup,
    )
    assert result["action"] == "request_closer_photo"
    assert lookup.calls == [(MODEL_T4, PROCEDURE_KEY)]
    assert result["source_page"] == 16


def test_picture_verdict_unchanged_when_t4_lookup_has_no_asset(pack):
    result = pack.guide_image_turn(
        prompt="帮我看看边刷",
        history=t4_history(),
        observation=OBS_CLEAR,
        lookup=LookupRecorder(None),
    )
    assert result["action"] == "ask_observed_symptoms"
    assert "media_id" not in result
    assert "source_url" not in result
    assert "source_page" not in result


def test_picture_verdict_does_not_attach_t4_guidance_for_another_model(pack):
    lookup = LookupRecorder(stored_procedure())
    result = pack.guide_image_turn(
        prompt="帮我看看边刷",
        history=[{"role": "user", "content": "我的型号是米家 1C"}],
        observation=OBS_CLEAR,
        lookup=lookup,
    )
    assert result["action"] == "ask_observed_symptoms"
    assert "media_id" not in result
    assert "source_url" not in result
    assert "source_page" not in result
    assert lookup.calls == []


# ---------------------------------------------------------------------------
# Text-only procedure / lookup gaps
# ---------------------------------------------------------------------------


def test_no_attachment_photo_request_asks_to_upload_without_visual_claims(pack):
    lookup = LookupRecorder(stored_procedure())
    result = pack.guide_image_turn(
        prompt=(
            "请确认图片里的机器是不是石头 T4，"
            "并看看底部边刷有没有被头发缠住。"
        ),
        history=[],
        observation=None,
        lookup=lookup,
    )
    assert result is not None
    assert result["action"] == "request_closer_photo"
    assert "上传" in result["answer"]
    assert "照片" in result["answer"]
    for false_claim in (
        "照片显示",
        "从照片看",
        "图片中可见",
        "照片里可见",
        "未见明显",
        "边刷可见",
    ):
        assert false_claim not in result["answer"]
    assert "media_id" not in result
    assert "source_url" not in result
    assert "source_page" not in result
    assert lookup.calls == []


def test_no_attachment_photo_request_with_confirmed_t4_uploads_only(pack):
    lookup = LookupRecorder(stored_procedure())
    result = pack.guide_image_turn(
        prompt="帮我看看这张照片，边刷缠毛了吗？",
        history=t4_history(),
        observation=None,
        lookup=lookup,
    )
    assert result["action"] == "request_closer_photo"
    assert "上传" in result["answer"]
    assert "照片显示" not in result["answer"]
    assert "media_id" not in result
    assert "source_url" not in result
    assert "source_page" not in result
    assert lookup.calls == []


def test_text_symptom_without_observation_has_no_visual_claim(pack):
    result = pack.guide_image_turn(
        prompt="边刷不转了",
        history=t4_history(),
        observation=None,
        lookup=LookupRecorder(stored_procedure()),
    )
    assert result["action"] == "ask_observed_symptoms"
    assert "现象" in result["answer"]
    assert "照片显示" not in result["answer"]
    assert "图片" not in result["answer"]


def test_unrelated_image_text_still_returns_none(pack):
    lookup = LookupRecorder(stored_procedure())
    assert (
        pack.guide_image_turn(
            prompt="帮我看看这张照片里的猫",
            history=[],
            observation=None,
            lookup=lookup,
        )
        is None
    )
    assert lookup.calls == []


def test_text_procedure_request_without_observation_shows_procedure(pack):
    lookup = LookupRecorder(stored_procedure())
    result = pack.guide_image_turn(
        prompt="石头 T4 的边刷怎么更换？",
        history=[],
        observation=None,
        lookup=lookup,
    )
    assert result["action"] == "show_procedure"
    assert lookup.calls == [(MODEL_T4, PROCEDURE_KEY)]
    assert result["source_url"] == OFFICIAL_T4_URL
    assert result["source_page"] == 16
    assert result["media_id"] == "media-brush-remove"
    assert stored_procedure()["steps"][1]["text"] in result["answer"]
    for false_claim in ("已修复", "修好", "修复成功", "问题已解决"):
        assert false_claim not in result["answer"]


def test_missing_lookup_returns_no_procedure_without_sources(pack):
    result = pack.guide_image_turn(
        prompt="T4 边刷缠住了，怎么清理？",
        history=t4_history(),
        observation=OBS_OBSTRUCTED,
        lookup=LookupRecorder(None),
    )
    assert result["action"] == "no_procedure"
    assert "没有查到" in result["answer"]
    assert "source_url" not in result and "source_page" not in result
    assert "media_id" not in result


def test_lookup_exception_is_treated_as_missing(pack):
    result = pack.guide_image_turn(
        prompt="T4 边刷缠住了，怎么清理？",
        history=t4_history(),
        observation=OBS_OBSTRUCTED,
        lookup=LookupRecorder(error=KeyError("no stored procedure")),
    )
    assert result["action"] == "no_procedure"
    assert "source_url" not in result and "source_page" not in result


def test_procedure_visual_prefers_the_brush_specific_media_id(pack):
    procedure = stored_procedure()
    procedure["steps"] = [
        {
            "id": "step-1",
            "text": "准备一把十字螺丝刀。",
            "media_id": "media-generic-tool",
        },
        {
            "id": "step-2",
            "text": "拆下边刷固定螺丝，取下旧的边刷。",
            "media_id": "media-brush-specific",
        },
    ]
    result = pack.guide_image_turn(
        prompt="T4 边刷怎么更换",
        history=t4_history(),
        observation=None,
        lookup=LookupRecorder(procedure),
    )
    assert result["action"] == "show_procedure"
    assert result["media_id"] == "media-brush-specific"


# ---------------------------------------------------------------------------
# History correction
# ---------------------------------------------------------------------------


def test_history_correction_from_mijia_to_t4_uses_the_t4_procedure(pack):
    history = [{"role": "user", "content": "我的型号是米家 1C"}]
    lookup = LookupRecorder(stored_procedure())
    result = pack.guide_image_turn(
        prompt="不对，我之前说错了，实际是石头 T4，边刷缠住了",
        history=history,
        observation=OBS_OBSTRUCTED,
        lookup=lookup,
    )
    assert result["action"] == "clean_side_brush"
    assert lookup.calls == [(MODEL_T4, PROCEDURE_KEY)]


def test_history_correction_from_t4_to_mijia_stops_the_t4_procedure(pack):
    lookup = LookupRecorder(stored_procedure())
    result = pack.guide_image_turn(
        prompt="不是 T4，是米家 1C，边刷缠住了",
        history=t4_history(),
        observation=OBS_OBSTRUCTED,
        lookup=lookup,
    )
    assert result["action"] == "no_procedure"
    assert "米家 1C" in result["answer"]
    assert lookup.calls == []


def test_history_model_is_used_when_the_latest_turn_only_confirms(pack):
    history = [
        {"role": "assistant", "content": "请确认你的扫地机器人型号。"},
        {"role": "user", "content": "是石头 T4"},
    ]
    lookup = LookupRecorder(stored_procedure())
    result = pack.guide_image_turn(
        prompt="对，就是它，请给边刷更换步骤",
        history=history,
        observation=None,
        lookup=lookup,
    )
    assert result["action"] == "show_procedure"
    assert lookup.calls == [(MODEL_T4, PROCEDURE_KEY)]
