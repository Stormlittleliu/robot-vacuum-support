# -*- coding: utf-8 -*-
"""``pack.json``（manifest v1）的解析、校验与规范化。

设计原则：

* **失败要早且可解释**：坏的 pack 在加载期就抛 :class:`PackInvalid`，错误信息
  指明字段与原因，而不是等到运行期某个工具 500。
* **路径不出包**：manifest 里所有路径都必须是包内相对路径，禁止绝对路径、
  ``..`` 与指向仓库外的符号链接，避免一个 pack 读到另一个 pack 或密钥文件。
* **数据可信度是一等字段**：``data_provenance`` 必填，构建产物与
  ``/api/health`` 原样带出（见 ``docs/design/business-packs.md`` §6）。

契约文档：``docs/design/business-packs.md``。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .errors import PackInvalid

MANIFEST_SCHEMA_VERSION = 1

#: 允许的数据来源类型；只用于声明与展示，不改变平台行为。
DATA_PROVENANCE_KINDS = ("synthetic", "public", "licensed", "internal")

PACK_ID_RE = re.compile(r"^[a-z][a-z0-9_]{1,31}$")
SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+$")
ENTRYPOINT_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_.]*):([A-Za-z_][A-Za-z0-9_]*)$")

#: capabilities 白名单：声明 true 的平台才调用对应钩子。
CAPABILITY_KEYS = (
    "typed_support_state",
    "handoff",
    "admin_console",
    "tools",
    "rag",
    "visual_dialog",
)


@dataclass(frozen=True)
class PackManifest:
    """一张校验通过的 pack 清单；所有路径都是相对 pack 根目录的 POSIX 路径。"""

    pack_id: str
    display_name: str
    version: str
    schema_version: int
    scenario: dict[str, Any]
    entrypoint: str
    tools: tuple[str, ...] = ()
    assets: dict[str, Any] = field(default_factory=dict)
    prompts: dict[str, str] = field(default_factory=dict)
    eval: dict[str, str] = field(default_factory=dict)
    ui: dict[str, Any] = field(default_factory=dict)
    data_provenance: dict[str, Any] = field(default_factory=dict)
    capabilities: dict[str, bool] = field(default_factory=dict)

    # ------------------------------------------------------------ helpers
    @property
    def entrypoint_module(self) -> str:
        return self.entrypoint.split(":", 1)[0]

    @property
    def entrypoint_attr(self) -> str:
        return self.entrypoint.split(":", 1)[1]

    def capability(self, name: str) -> bool:
        return bool(self.capabilities.get(name, False))

    def to_dict(self) -> dict[str, Any]:
        """JSON 可序列化的副本（构建产物与 /api/health 使用同一形状）。"""
        return {
            "schema_version": self.schema_version,
            "pack_id": self.pack_id,
            "display_name": self.display_name,
            "version": self.version,
            "scenario": dict(self.scenario),
            "entrypoint": self.entrypoint,
            "tools": list(self.tools),
            "assets": dict(self.assets),
            "prompts": dict(self.prompts),
            "eval": dict(self.eval),
            "ui": dict(self.ui),
            "data_provenance": dict(self.data_provenance),
            "capabilities": dict(self.capabilities),
        }


def _require(data: dict[str, Any], key: str, kind: type | tuple[type, ...], where: str):
    value = data.get(key)
    if value is None:
        raise PackInvalid(f"{where}: 缺少必填字段 {key!r}")
    if not isinstance(value, kind):
        expected = getattr(kind, "__name__", str(kind))
        raise PackInvalid(f"{where}: 字段 {key!r} 应为 {expected}，实际 {type(value).__name__}")
    return value


def _rel_path(value: Any, where: str, *, field_name: str, pack_dir: Path | None) -> str:
    """校验并规范化包内相对路径。"""
    if not isinstance(value, str) or not value.strip():
        raise PackInvalid(f"{where}: {field_name} 必须是非空字符串")
    text = value.strip().replace("\\", "/")
    if text.startswith("/") or re.match(r"^[A-Za-z]:", text):
        raise PackInvalid(f"{where}: {field_name} 必须是包内相对路径，不能是绝对路径：{text!r}")
    if ".." in Path(text).parts:
        raise PackInvalid(f"{where}: {field_name} 不得包含 '..'：{text!r}")
    if pack_dir is not None:
        root = pack_dir.resolve()
        target = (root / text).resolve()
        if target != root and root not in target.parents:
            # 符号链接可能把路径带出包外
            raise PackInvalid(f"{where}: {field_name} 解析后不在包内：{text!r}")
    return text


def _str_list(value: Any, where: str, field_name: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, (list, tuple)):
        raise PackInvalid(f"{where}: {field_name} 必须是数组")
    result: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise PackInvalid(f"{where}: {field_name} 只能包含非空字符串")
        text = item.strip()
        if text in result:
            raise PackInvalid(f"{where}: {field_name} 含重复项 {text!r}")
        result.append(text)
    return tuple(result)


def validate_manifest(
    data: Any,
    *,
    pack_dir: Path | str | None = None,
    expected_pack_id: str | None = None,
    strict_paths: bool = False,
) -> PackManifest:
    """校验原始 manifest 字典并返回 :class:`PackManifest`。

    :param pack_dir: 已知包目录时校验路径解析结果不逃逸出包。
    :param expected_pack_id: 目录名与 pack_id 不一致时报错（发现期使用）。
    :param strict_paths: 为 True 时进一步要求声明的目录/文件真实存在。
    """
    if not isinstance(data, dict):
        raise PackInvalid("pack.json 顶层必须是对象")
    where = "pack.json"
    root = Path(pack_dir) if pack_dir is not None else None

    schema_version = _require(data, "schema_version", int, where)
    if schema_version != MANIFEST_SCHEMA_VERSION:
        raise PackInvalid(
            f"{where}: 不支持的 schema_version={schema_version}，本平台支持 {MANIFEST_SCHEMA_VERSION}"
        )

    pack_id = _require(data, "pack_id", str, where).strip()
    if not PACK_ID_RE.match(pack_id):
        raise PackInvalid(
            f"{where}: pack_id={pack_id!r} 不合法（小写字母开头，2-32 位 [a-z0-9_]）"
        )
    if expected_pack_id is not None and pack_id != expected_pack_id:
        raise PackInvalid(
            f"{where}: pack_id={pack_id!r} 与目录名 {expected_pack_id!r} 不一致"
        )

    display_name = _require(data, "display_name", str, where).strip()
    if not display_name:
        raise PackInvalid(f"{where}: display_name 不能为空")

    version = _require(data, "version", str, where).strip()
    if not SEMVER_RE.match(version):
        raise PackInvalid(f"{where}: version={version!r} 必须是 semver（如 1.0.0）")

    scenario_raw = _require(data, "scenario", dict, where)
    scenario_name = _require(scenario_raw, "name", str, f"{where}.scenario").strip()
    if not scenario_name:
        raise PackInvalid(f"{where}.scenario: name 不能为空")
    scenario = {
        "name": scenario_name,
        "spec": _rel_path(
            scenario_raw.get("spec"),
            f"{where}.scenario",
            field_name="spec",
            pack_dir=root,
        ),
        "default_workflow": str(scenario_raw.get("default_workflow") or "") or None,
    }

    entrypoint = _require(data, "entrypoint", str, where).strip()
    if not ENTRYPOINT_RE.match(entrypoint):
        raise PackInvalid(
            f"{where}: entrypoint={entrypoint!r} 必须是 'module:Attr'（如 plugin:DemoPack）"
        )

    tools = _str_list(data.get("tools"), where, "tools")

    assets_raw = data.get("assets") or {}
    if not isinstance(assets_raw, dict):
        raise PackInvalid(f"{where}: assets 必须是对象")
    assets: dict[str, Any] = {}
    for key in ("knowledge_dir", "rag_index_dir"):
        if assets_raw.get(key) is not None:
            assets[key] = _rel_path(
                assets_raw[key], f"{where}.assets", field_name=key, pack_dir=root
            )
    for key in ("models", "external"):
        if assets_raw.get(key) is not None:
            assets[key] = list(_str_list(assets_raw[key], f"{where}.assets", key))
    # 由部署侧提供、不随包分发的资产（例如授权不明的第三方语料）：
    # 声明 ``provisioned`` 表示"平台/运维负责挂载"，包内不需要也不应有该目录。
    if assets_raw.get("provisioned") is not None:
        provisioned = _str_list(assets_raw["provisioned"], f"{where}.assets", "provisioned")
        unknown = [item for item in provisioned if item not in {"knowledge", "rag_index"}]
        if unknown:
            raise PackInvalid(
                f"{where}.assets.provisioned 只支持 knowledge/rag_index，收到 {unknown}"
            )
        assets["provisioned"] = list(provisioned)

    prompts_raw = data.get("prompts") or {}
    if not isinstance(prompts_raw, dict):
        raise PackInvalid(f"{where}: prompts 必须是对象")
    prompts: dict[str, str] = {}
    for key, value in prompts_raw.items():
        if not isinstance(key, str) or not key.strip():
            raise PackInvalid(f"{where}.prompts: 键必须是非空字符串")
        prompts[key.strip()] = _rel_path(
            value, f"{where}.prompts", field_name=key, pack_dir=root
        )

    eval_raw = data.get("eval") or {}
    if not isinstance(eval_raw, dict):
        raise PackInvalid(f"{where}: eval 必须是对象")
    eval_cfg: dict[str, str] = {}
    for key in ("suite", "cases", "dir", "adapter"):
        if eval_raw.get(key) is not None:
            eval_cfg[key] = _rel_path(
                eval_raw[key], f"{where}.eval", field_name=key, pack_dir=root
            )

    ui_raw = data.get("ui") or {}
    if not isinstance(ui_raw, dict):
        raise PackInvalid(f"{where}: ui 必须是对象")
    ui = dict(ui_raw)
    for key in ("title", "welcome", "empty_state", "badge"):
        if key in ui and not isinstance(ui[key], str):
            raise PackInvalid(f"{where}.ui.{key} 必须是字符串")
    if "examples" in ui:
        examples = ui["examples"]
        if not isinstance(examples, (list, tuple)) or not all(
            isinstance(item, str) for item in examples
        ):
            raise PackInvalid(f"{where}.ui.examples 必须是字符串数组")
        ui["examples"] = list(examples)

    provenance_raw = _require(data, "data_provenance", dict, where)
    kind = str(provenance_raw.get("kind") or "").strip()
    if kind not in DATA_PROVENANCE_KINDS:
        raise PackInvalid(
            f"{where}.data_provenance.kind={kind!r} 必须是 {DATA_PROVENANCE_KINDS} 之一"
        )
    provenance: dict[str, Any] = {
        "kind": kind,
        "sources": list(provenance_raw.get("sources") or []),
        "reviewed_by": provenance_raw.get("reviewed_by"),
        "notes": str(provenance_raw.get("notes") or ""),
    }

    capabilities_raw = data.get("capabilities") or {}
    if not isinstance(capabilities_raw, dict):
        raise PackInvalid(f"{where}: capabilities 必须是对象")
    capabilities: dict[str, bool] = {}
    for key, value in capabilities_raw.items():
        if key not in CAPABILITY_KEYS:
            raise PackInvalid(
                f"{where}.capabilities: 未知能力 {key!r}（允许：{CAPABILITY_KEYS}）"
            )
        capabilities[key] = bool(value)

    manifest = PackManifest(
        pack_id=pack_id,
        display_name=display_name,
        version=version,
        schema_version=schema_version,
        scenario=scenario,
        entrypoint=entrypoint,
        tools=tools,
        assets=assets,
        prompts=prompts,
        eval=eval_cfg,
        ui=ui,
        data_provenance=provenance,
        capabilities=capabilities,
    )
    if strict_paths and root is not None:
        _check_paths_exist(manifest, root)
    return manifest


def _check_paths_exist(manifest: PackManifest, root: Path) -> None:
    """严格模式下校验声明路径真实存在（构建/发现期使用）。"""
    targets: list[tuple[str, str]] = [
        ("scenario.spec", manifest.scenario["spec"]),
    ]
    for key in ("knowledge_dir", "rag_index_dir"):
        if key in manifest.assets:
            targets.append((f"assets.{key}", manifest.assets[key]))
    for key, value in manifest.prompts.items():
        targets.append((f"prompts.{key}", value))
    for key, value in manifest.eval.items():
        targets.append((f"eval.{key}", value))
    for label, rel in targets:
        path = root / rel
        if not path.exists():
            raise PackInvalid(f"{label}: 声明路径不存在：{rel}")


def load_manifest(
    pack_dir: Path | str,
    *,
    expected_pack_id: str | None = None,
    strict_paths: bool = False,
) -> PackManifest:
    """读取 ``<pack_dir>/pack.json`` 并校验。"""
    import json

    root = Path(pack_dir)
    path = root / "pack.json"
    if not path.is_file():
        raise PackInvalid(f"{root.name}: 缺少 pack.json")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise PackInvalid(f"{root.name}: pack.json 无法解析：{exc}") from exc
    return validate_manifest(
        data,
        pack_dir=root,
        expected_pack_id=expected_pack_id,
        strict_paths=strict_paths,
    )


__all__ = [
    "CAPABILITY_KEYS",
    "DATA_PROVENANCE_KINDS",
    "MANIFEST_SCHEMA_VERSION",
    "PackManifest",
    "load_manifest",
    "validate_manifest",
]
