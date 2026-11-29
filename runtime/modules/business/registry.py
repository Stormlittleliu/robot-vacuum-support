# -*- coding: utf-8 -*-
"""业务包发现与加载。

发现规则：``business/<pack_id>/pack.json``；目录名以 ``_`` 或 ``.`` 开头的不参与
（``_template`` 脚手架）。加载时把包目录当作独立 package（``rvs_pack_<id>``）
挂进 ``sys.modules``，因此包内可以用相对 import，而平台与其它包看不到它的
模块名，天然隔离。

契约文档：``docs/design/business-packs.md`` §2/§3/§7。
"""
from __future__ import annotations

import importlib
import importlib.util
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .errors import PackInvalid, PackLoadError, PackNotFound
from .manifest import PackManifest, load_manifest
from .protocol import BusinessPack, NullPack, PackContext

#: 选择业务包的环境变量（构建/运行/发布共用）。
DEFAULT_PACK_ENV = "RVS_BUSINESS_PACK"


def _repo_root() -> Path:
    """仓库根：优先环境变量，其次按本文件位置推断（runtime/modules/business/）。"""
    override = str(os.getenv("RVS_REPO_ROOT", "") or "").strip()
    if override:
        return Path(override).resolve()
    here = Path(__file__).resolve()
    for candidate in (here.parents[3], here.parents[2], Path.cwd()):
        if (candidate / "business").is_dir():
            return candidate
    return here.parents[3]


PACKS_ROOT: Path = _repo_root() / "business"


@dataclass(frozen=True)
class LoadedPack:
    """一个已加载（但未初始化）的业务包。"""

    manifest: PackManifest
    pack: BusinessPack
    root: Path

    @property
    def pack_id(self) -> str:
        return self.manifest.pack_id

    @property
    def display_name(self) -> str:
        return self.manifest.display_name

    @property
    def version(self) -> str:
        return self.manifest.version

    @property
    def data_provenance(self) -> dict[str, Any]:
        return dict(self.manifest.data_provenance)

    def health(self) -> dict[str, Any]:
        from .protocol import call_hook

        payload = {
            "pack_id": self.pack_id,
            "display_name": self.display_name,
            "version": self.version,
            "capabilities": dict(self.manifest.capabilities),
            "data_provenance": self.data_provenance,
        }
        extra = call_hook(self.pack, "health", default=None)
        if isinstance(extra, dict):
            payload.update({f"pack_{key}": value for key, value in extra.items()})
        return payload

    # ------------------------------------------------------------ assets
    def asset_dir(self, kind: str) -> Path | None:
        """包内自带的资产目录（``kind`` = knowledge / rag_index），没有则 None。

        大多数部署把语料/索引放在共享资产卷上（路径由平台环境变量提供），
        只有自包含的小包才会随包携带；两者不冲突：返回 None 时平台用自己的默认。
        """
        key = f"{kind}_dir"
        relative = self.manifest.assets.get(key)
        if not relative:
            return None
        candidate = (self.root / relative).resolve()
        root = self.root.resolve()
        if candidate != root and root not in candidate.parents:
            return None
        return candidate if candidate.is_dir() else None

    def provisioned_assets(self) -> tuple[str, ...]:
        """声明为由部署侧提供的资产种类（不随包分发）。"""
        return tuple(self.manifest.assets.get("provisioned") or ())

    # ------------------------------------------------------------ eval
    def eval_dir(self) -> Path | None:
        """本包自带的评测数据目录（suite.json + cases.jsonl），没有则 None。"""
        relative = self.manifest.eval.get("dir")
        if not relative:
            return None
        candidate = (self.root / relative).resolve()
        root = self.root.resolve()
        if candidate != root and root not in candidate.parents:
            return None
        return candidate if candidate.is_dir() else None

    def eval_adapter_path(self) -> Path | None:
        """本包的评测适配层（可选）：把域相关的 state/topic 逻辑从平台 runner 里挪走。"""
        relative = self.manifest.eval.get("adapter")
        if not relative:
            return None
        candidate = (self.root / relative).resolve()
        root = self.root.resolve()
        if candidate != root and root not in candidate.parents:
            return None
        return candidate if candidate.is_file() else None


def _iter_pack_dirs(root: Path | str | None = None) -> list[Path]:
    base = Path(root) if root is not None else PACKS_ROOT
    if not base.is_dir():
        return []
    found: list[Path] = []
    for child in sorted(base.iterdir(), key=lambda item: item.name):
        if not child.is_dir():
            continue
        if child.name.startswith(("_", ".")):
            continue
        if (child / "pack.json").is_file():
            found.append(child)
    return found


def discover_packs(root: Path | str | None = None) -> dict[str, Path]:
    """返回 ``{pack_id: 包目录}``；manifest 不合法的包会被跳过并告警。"""
    import logging

    logger = logging.getLogger("rvs.business")
    result: dict[str, Path] = {}
    for directory in _iter_pack_dirs(root):
        try:
            manifest = load_manifest(directory, expected_pack_id=directory.name)
        except PackInvalid as exc:
            logger.warning("跳过不合法的业务包 %s：%s", directory.name, exc)
            continue
        result[manifest.pack_id] = directory
    return result


def available_packs(root: Path | str | None = None) -> list[str]:
    """可用 pack id 列表（已排序，供 CLI/健康接口展示）。"""
    return sorted(discover_packs(root))


def _load_pack_package(pack_dir: Path, pack_id: str) -> Any:
    """把包目录装载成 ``rvs_pack_<id>`` 包，返回该包模块。"""
    module_name = f"rvs_pack_{pack_id}"
    existing = sys.modules.get(module_name)
    if existing is not None:
        return existing
    init_py = pack_dir / "__init__.py"
    if not init_py.is_file():
        raise PackLoadError(f"{pack_id}: 包目录缺少 __init__.py，无法作为 package 加载")
    spec = importlib.util.spec_from_file_location(
        module_name,
        init_py,
        submodule_search_locations=[str(pack_dir)],
    )
    if spec is None or spec.loader is None:
        raise PackLoadError(f"{pack_id}: 无法为 {init_py} 创建 import spec")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except Exception as exc:  # noqa: BLE001 - 统一转 PackLoadError
        sys.modules.pop(module_name, None)
        raise PackLoadError(f"{pack_id}: 导入包 __init__ 失败：{exc}") from exc
    return module


def _resolve_entrypoint_module(pack_dir: Path, pack_id: str, manifest: PackManifest) -> Any:
    module_path = manifest.entrypoint_module
    relative = module_path.replace(".", "/") + ".py"
    candidate = (pack_dir / relative).resolve()
    root = pack_dir.resolve()
    if candidate != root and root not in candidate.parents:
        raise PackLoadError(f"{pack_id}: entrypoint 模块逃出包目录：{module_path!r}")
    if not candidate.is_file():
        raise PackLoadError(f"{pack_id}: entrypoint 模块不存在：{relative}")
    _load_pack_package(pack_dir, pack_id)
    qualified = ".".join(part for part in (f"rvs_pack_{pack_id}", module_path) if part)
    try:
        return importlib.import_module(qualified)
    except Exception as exc:  # noqa: BLE001
        raise PackLoadError(f"{pack_id}: 导入 entrypoint {qualified} 失败：{exc}") from exc


def load_pack(
    pack: str | Path,
    *,
    root: Path | str | None = None,
    strict_paths: bool = False,
) -> LoadedPack:
    """按 pack_id 或包目录加载业务包。

    :param pack: ``pack_id``（在 ``business/`` 下发现）或包目录路径。
    :param root: 覆盖 ``business/`` 根（测试用）。
    :param strict_paths: 为 True 时校验 manifest 声明的路径真实存在。
    :raises PackNotFound: pack_id 不存在。
    :raises PackInvalid: manifest 不合法。
    :raises PackLoadError: 入口模块/类加载失败或未实现协议。
    """
    if isinstance(pack, Path) or (isinstance(pack, str) and ("/" in pack or "\\" in pack)):
        pack_dir = Path(pack)
        if not (pack_dir / "pack.json").is_file():
            raise PackNotFound(f"不是业务包目录（缺少 pack.json）：{pack_dir}")
    else:
        pack_id = str(pack or "").strip()
        if not pack_id:
            raise PackNotFound("pack id 不能为空")
        discovered = discover_packs(root)
        if pack_id not in discovered:
            raise PackNotFound(
                f"未找到业务包 {pack_id!r}；可用：{sorted(discovered) or '（无）'}"
            )
        pack_dir = discovered[pack_id]

    manifest = load_manifest(
        pack_dir,
        expected_pack_id=pack_dir.name if pack_dir.name else None,
        strict_paths=strict_paths,
    )
    module = _resolve_entrypoint_module(pack_dir, manifest.pack_id, manifest)
    factory = getattr(module, manifest.entrypoint_attr, None)
    if factory is None:
        raise PackLoadError(
            f"{manifest.pack_id}: entrypoint {manifest.entrypoint!r} 指向的属性不存在"
        )
    try:
        instance = factory() if callable(factory) else factory
    except Exception as exc:  # noqa: BLE001
        raise PackLoadError(f"{manifest.pack_id}: 实例化入口失败：{exc}") from exc
    if not hasattr(instance, "tools") or not callable(getattr(instance, "tools", None)):
        raise PackLoadError(f"{manifest.pack_id}: 入口对象缺少 tools(ctx) 方法")
    if str(getattr(instance, "pack_id", "") or "") != manifest.pack_id:
        raise PackLoadError(
            f"{manifest.pack_id}: 入口对象 pack_id={getattr(instance, 'pack_id', None)!r} "
            "与 manifest 不一致"
        )
    return LoadedPack(manifest=manifest, pack=instance, root=pack_dir.resolve())


def resolve_pack(
    name: str | None = None,
    *,
    root: Path | str | None = None,
    default: str | None = None,
    allow_generic: bool = True,
) -> LoadedPack | None:
    """按环境变量/显式名字/默认名解析业务包。

    优先级：``name`` 参数 > ``RVS_BUSINESS_PACK`` > ``default``。三者都为空时，
    ``allow_generic=True`` 返回 ``None``（纯 agent 模式），否则抛错。

    显式把环境变量设置为空字符串或 ``none`` 表示"明确不要业务包"。
    """
    explicit = name if name is not None else os.getenv(DEFAULT_PACK_ENV, None)
    pack_id = str(explicit or "").strip()
    if not pack_id:
        pack_id = str(default or "").strip()
    if not pack_id or pack_id.lower() == "none":
        if allow_generic:
            return None
        raise PackNotFound(f"未配置业务包（环境变量 {DEFAULT_PACK_ENV} 为空）")
    return load_pack(pack_id, root=root)


def pack_context(
    loaded: LoadedPack | None,
    *,
    instance_config: Any = None,
    data_root: Any = None,
    read_asset=None,
    logger=None,
    audit=None,
    metrics=None,
) -> PackContext:
    """构造交给业务包的上下文；generic 模式给空包上下文。"""
    return PackContext(
        instance_config=instance_config,
        data_root=Path(data_root) if data_root is not None else None,
        read_asset=read_asset,
        logger=logger,
        audit=audit,
        metrics=metrics,
        extras={"pack_root": loaded.root if loaded is not None else None},
    )


__all__ = [
    "DEFAULT_PACK_ENV",
    "PACKS_ROOT",
    "BusinessPack",
    "LoadedPack",
    "NullPack",
    "available_packs",
    "discover_packs",
    "load_pack",
    "pack_context",
    "resolve_pack",
]
