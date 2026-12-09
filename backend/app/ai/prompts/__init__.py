"""提示词代码版本库统一查询入口（6 场景只读版本目录 + versions.lock.json 不可变锁校验）。"""

from collections.abc import Mapping
from types import MappingProxyType
from typing import Final

from app.ai.prompts import (
    announcement_draft,
    assessment_extract,
    assistant_chat,
    form_fill,
    list_filter,
    record_summary,
)
from app.ai.prompts.base import (
    COMMON_SAFETY_INSTRUCTIONS,
    LOCKFILE_PATH,
    PromptVersion,
    compute_prompt_hash,
    load_prompt_lockfile,
)
from app.core.errors import AppError, ErrorCode
from app.db.ai_enums import AiScene

DEFAULT_PROMPT_VERSIONS: Final[Mapping[AiScene, str]] = MappingProxyType(
    {
        AiScene.LIST_FILTER: list_filter.DEFAULT_VERSION,
        AiScene.RECORD_SUMMARY: record_summary.DEFAULT_VERSION,
        AiScene.ANNOUNCEMENT_DRAFT: announcement_draft.DEFAULT_VERSION,
        AiScene.FORM_FILL: form_fill.DEFAULT_VERSION,
        AiScene.ASSISTANT_CHAT: assistant_chat.DEFAULT_VERSION,
        AiScene.ASSESSMENT_EXTRACT: assessment_extract.DEFAULT_VERSION,
    }
)

_SCENE_VERSIONS: Final[Mapping[AiScene, Mapping[str, PromptVersion]]] = MappingProxyType(
    {
        AiScene.LIST_FILTER: MappingProxyType({p.version: p for p in list_filter.VERSIONS}),
        AiScene.RECORD_SUMMARY: MappingProxyType({p.version: p for p in record_summary.VERSIONS}),
        AiScene.ANNOUNCEMENT_DRAFT: MappingProxyType({p.version: p for p in announcement_draft.VERSIONS}),
        AiScene.FORM_FILL: MappingProxyType({p.version: p for p in form_fill.VERSIONS}),
        AiScene.ASSISTANT_CHAT: MappingProxyType({p.version: p for p in assistant_chat.VERSIONS}),
        AiScene.ASSESSMENT_EXTRACT: MappingProxyType({p.version: p for p in assessment_extract.VERSIONS}),
    }
)


def get_default_prompt_version(scene: AiScene) -> str:
    """获取指定场景的默认提示词版本号。"""
    return DEFAULT_PROMPT_VERSIONS[scene]


def get_prompt_version(
    scene: AiScene,
    version: str,
    *,
    field_loc: tuple[str, ...] = ("body", "prompt_version"),
) -> PromptVersion:
    """按场景与版本号查询已登记提示词版本；未知版本抛出 VALIDATION_FAILED (ai_prompt_version_unknown)。"""
    clean = version.strip()
    found = _SCENE_VERSIONS[scene].get(clean)
    if found is None:
        msg = f"场景 {scene.value} 不存在提示词版本：{clean or '(空)'}"
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            msg,
            detail={"fields": [{"loc": list(field_loc), "code": "ai_prompt_version_unknown", "message": msg}]},
        )
    return found


def list_prompt_versions(scene: AiScene | None = None) -> tuple[PromptVersion, ...]:
    """返回全部（或指定场景）已登记提示词版本（顺序稳定）。"""
    scenes = (scene,) if scene is not None else tuple(AiScene)
    items: list[PromptVersion] = []
    for sc in scenes:
        items.extend(_SCENE_VERSIONS[sc].values())
    return tuple(items)


def compute_all_prompt_hashes() -> dict[str, str]:
    """计算全部已登记提示词版本的 SHA-256 哈希映射，键为 '<scene>/<version>'。"""
    return {f"{pv.scene.value}/{pv.version}": compute_prompt_hash(pv) for pv in list_prompt_versions()}


__all__ = [
    "COMMON_SAFETY_INSTRUCTIONS",
    "DEFAULT_PROMPT_VERSIONS",
    "LOCKFILE_PATH",
    "PromptVersion",
    "compute_all_prompt_hashes",
    "compute_prompt_hash",
    "get_default_prompt_version",
    "get_prompt_version",
    "list_prompt_versions",
    "load_prompt_lockfile",
]
