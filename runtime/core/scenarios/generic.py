# -*- coding: utf-8 -*-
"""通用 spec 场景：不写代码，只靠 ``data/specs/<name>/`` 也能构建出可跑的场景。

工具来自 ``core.scenarios.pools`` 的同名工具盒（没有专属池就走 office 兜底），
所以代码场景和它的 spec 仿造版用的是同一批工具。

边界（刻意的，别绕开）：

- 工具不能在 spec 里凭空声明，只能引用工具盒里已有的名字；
- 没有 cases.jsonl 就没有行为用例，评测页会显示空——不假装有；
- 仍然走 ``ensure_spec_editable``：代码目录一旦存在并被改动，构建直接失败。

这样控制台里"新建场景 -> 保存 -> 立刻能选、能跑"是真的，而不是存一份死 JSON。
"""
from __future__ import annotations

import logging
from pathlib import Path

from core.agent.contracts import Scenario
from core.observability import latency
from core.prompts.assemble import context_from_scenario, get_assembled
from core.prompts.blocks import PromptBlock, PromptBook, load_book
from core.scenarios import pools
from core.scenarios.ownership import OWNER_CODE, ensure_spec_editable, load_state
from core.scenarios.spec import SpecError, build_from_spec, load_active_spec, resolve_cases_path
from core.scenarios.schemas import resolve as resolve_schema

from core.paths import PROJECT_ROOT, SPEC_ROOT

CODE_ROOT = PROJECT_ROOT / "core" / "scenarios"

#: Trusted blocks are composed in this order for a matching opted-in pack.
#: Optional ``prompt.yml`` blocks are appended afterwards; they can add scene
#: rules but cannot replace or truncate the trusted system/pack sections.
TRUSTED_SYSTEM_BLOCK = "system"
TRUSTED_PACK_BLOCK = "pack"
RUNTIME_SYSTEM_PROMPT = Path("config") / "prompts" / "system.md"

#: Trusted prompt files are small Markdown blocks.  Bound the byte read rather
#: than loading an unbounded file, so a broken deployment cannot hang or
#: exhaust the worker before it can report the fixed SpecError.
MAX_TRUSTED_PROMPT_BYTES = 64 * 1024
SYSTEM_PROMPT_SPEC_ERROR = "平台固定 system prompt 缺失或不可读"
PACK_PROMPT_SPEC_ERROR = "业务包 pack prompt 缺失或不可读"


def _read_bounded_utf8(path: Path, error: str) -> str:
    """Read one trusted prompt file with a fixed, path-free SpecError on failure."""
    try:
        if path.stat().st_size > MAX_TRUSTED_PROMPT_BYTES:
            raise OSError
        data = path.read_bytes()
        if len(data) > MAX_TRUSTED_PROMPT_BYTES:
            raise OSError
        text = data.decode("utf-8")
    except (OSError, UnicodeDecodeError):
        raise SpecError([error]) from None
    if not text.strip():
        raise SpecError([error])
    return text


def _runtime_system_prompt_path() -> Path:
    root = Path(PROJECT_ROOT).resolve()
    target = (root / RUNTIME_SYSTEM_PROMPT).resolve()
    if target == root or root not in target.parents or not target.is_file():
        raise SpecError([SYSTEM_PROMPT_SPEC_ERROR])
    return target


def _read_runtime_system_prompt() -> str:
    """Read the packaged runtime system block strictly for an opted-in pack."""
    return _read_bounded_utf8(
        _runtime_system_prompt_path(), SYSTEM_PROMPT_SPEC_ERROR
    )


def _selected_pack(name: str):
    """Return the matching selected pack, or ``None`` for no/unrelated pack."""
    try:
        from modules.business.errors import PackError
        from modules.business.registry import resolve_pack
    except ImportError:  # pragma: no cover - platform without business registry
        return None
    try:
        loaded = resolve_pack()
    except PackError as exc:
        # Legacy generic turns must survive a bad/unavailable pack selection,
        # matching the legacy server's startup fallback.  Log only the class:
        # exception text may carry paths or credentials.
        logging.getLogger("rvs.business").warning(
            "业务包解析失败，回退 generic 场景：%s", type(exc).__name__
        )
        return None
    if loaded is None:
        return None
    scenario_name = str((loaded.manifest.scenario or {}).get("name") or "").strip()
    return loaded if scenario_name == name else None


def _pack_prompt_relative(loaded: object) -> str:
    return str((getattr(loaded.manifest, "prompts", {}) or {}).get("pack") or "").strip()


def _pack_prompt_path(loaded: object) -> Path:
    root = Path(getattr(loaded, "root")).resolve()
    relative = _pack_prompt_relative(loaded)
    path = Path(relative)
    if (
        not relative
        or path.is_absolute()
        or ".." in path.parts
        or not path.name
    ):
        raise SpecError([PACK_PROMPT_SPEC_ERROR])
    target = (root / path).resolve()
    if target == root or root not in target.parents or not target.is_file():
        raise SpecError([PACK_PROMPT_SPEC_ERROR])
    return target


def _read_pack_prompt(loaded: object) -> str:
    return _read_bounded_utf8(_pack_prompt_path(loaded), PACK_PROMPT_SPEC_ERROR)


def _compose_trusted_prompt(
    scenario: Scenario,
    spec: object,
    book: PromptBook,
    selected_pack: object | None = None,
) -> None:
    """Apply SYSTEM → PACK → legacy blocks to the model's actual system prompt.

    A matching selected pack that declares ``prompts.pack`` is strict: both the
    fixed system block and the pack block must be non-empty bounded UTF-8, or
    the build raises a fixed :class:`SpecError`.  No scenario with an opted-in
    pack is ever silently left with an empty trusted prompt.

    Packs without ``prompts.pack`` (and unconfigured/unrelated packs) keep the
    legacy ``system_prompt`` / ``prompt.yml`` behavior.
    """
    if selected_pack is None:
        return
    if not _pack_prompt_relative(selected_pack):
        return

    system_text = _read_runtime_system_prompt()
    pack_text = _read_pack_prompt(selected_pack)
    blocks = {
        TRUSTED_SYSTEM_BLOCK: PromptBlock(
            id=TRUSTED_SYSTEM_BLOCK,
            title="平台固定系统约束",
            body=system_text,
        ),
        TRUSTED_PACK_BLOCK: PromptBlock(
            id=TRUSTED_PACK_BLOCK,
            title="业务包提示词",
            body=pack_text,
        ),
    }
    order = [TRUSTED_SYSTEM_BLOCK, TRUSTED_PACK_BLOCK]

    context = context_from_scenario(scenario, workflows=list(getattr(spec, "workflows", {}) or {}))
    trusted = get_assembled(
        order, PromptBook(blocks=blocks, order=tuple(order)), context
    ).strip()
    if not trusted:
        raise SpecError([PACK_PROMPT_SPEC_ERROR])

    legacy = ""
    prompt_spec = getattr(spec, "prompt", None)
    if prompt_spec is not None and getattr(prompt_spec, "blocks", None):
        legacy = get_assembled(
            list(prompt_spec.blocks),
            book,
            context,
            dict(getattr(prompt_spec, "overrides", {}) or {}),
        ).strip()

    text = "\n\n".join(part for part in (trusted, legacy) if part)
    if not text:
        raise SpecError([PACK_PROMPT_SPEC_ERROR])
    scenario.system_prompt = text


def spec_tool_pool() -> tuple:
    """通用兜底池（控制台里新建、没有专属工具盒的场景用它）。"""
    return pools.toolbox("office").tools


def spec_tool_names() -> list[str]:
    return list(pools.tool_names("office"))


def spec_scenario_names(root: Path | str = SPEC_ROOT) -> list[str]:
    """列出"可以用 spec 构建"的场景：有 active.json 且没有 eject 过。"""
    directory_root = Path(root)
    if not directory_root.is_dir():
        return []
    names: list[str] = []
    for directory in sorted(directory_root.iterdir()):
        if not directory.is_dir():
            continue
        if not (directory / "active.json").is_file():
            continue
        state = load_state(directory.name, root)
        if state is not None and state.owner == OWNER_CODE:
            continue
        names.append(directory.name)
    return names


def is_spec_scenario(name: str, root: Path | str = SPEC_ROOT) -> bool:
    return name in spec_scenario_names(root)


def build_generic_spec_scenario(
    name: str,
    root: Path | str = SPEC_ROOT,
) -> Scenario:
    """用 spec + 同名工具盒构建一个场景。"""
    # The model factory's import is the eager LangChain/provider import; keep it
    # as a real child span instead of guessing from the outer resolve total.
    with latency.span("worker.model_import_config", scenario=name):
        from core.llm.factory import chat_model

    # spec 是权威：原代码目录（如果有）只剩参考价值，不再参与 hash 守卫。
    with latency.span("worker.spec_read_validate", scenario=name):
        ensure_spec_editable(name, root=root, code_root=CODE_ROOT, track_code=False)
        spec = load_active_spec(name, root=root)
        if spec is None:
            raise SpecError([f"没有找到 {name} 的 active spec：{Path(root) / name / 'active.json'}"])
    selected_pack = _selected_pack(name)
    zero_tool_opted_in = bool(
        selected_pack is not None
        and _pack_prompt_relative(selected_pack)
        and not spec.tools
    )
    if zero_tool_opted_in:
        # No tools are declared and the matching pack has opted into trusted
        # prompts: do not open the default toolbox at all.  This keeps the
        # runtime semantics of a genuinely tool-less scenario and avoids the
        # office fallback silently attaching tools.
        tools: list[object] = []
        runtime = None
        defaults: dict[str, object] = {}
        available: set[str] = set()
        missing: list[str] = []
        toolbox_name = "none"
    else:
        with latency.span("worker.toolbox_build", scenario=name):
            box = pools.toolbox(name)
            available = {
                str(getattr(tool, "name", "")) for tool in box.tools
            }
            missing = [tool for tool in spec.tools if tool not in available]
            tools = list(box.tools)
            runtime = box.runtime
            defaults = box.defaults
            toolbox_name = box.name
    if missing:
        raise SpecError([
            f"spec 引用了工具盒 {toolbox_name} 里没有的工具：{', '.join(missing)}；"
            f"可用：{', '.join(sorted(available)) or '（空）'}"
        ])
    with latency.span("worker.prompt_book_load", scenario=name):
        book = load_book(Path(root) / name / "prompt.yml")
    with latency.span("worker.scenario_assemble", scenario=name):
        scenario = build_from_spec(
            spec,
            tools=tools,
            model=chat_model,
            cases_path=resolve_cases_path(spec, root),
            checkpoint_backend="sqlite",
            checkpoint_path=f"data/runtime/spec_{name}_checkpoints.sqlite",
            runtime=runtime,
            response_format=resolve_schema(spec.response_format),
            defaults=defaults,
            prompt_book=book,
        )
        _compose_trusted_prompt(scenario, spec, book, selected_pack)
        return scenario
