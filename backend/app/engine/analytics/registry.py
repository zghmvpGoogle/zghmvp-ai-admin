"""仅注册仓内显式导入的分析节点。配置版本独立于画布版本和整图格式。"""

from copy import deepcopy
from functools import cache
from typing import Annotated, Any, ClassVar, Literal, get_args

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

FIELD_NAME_PATTERN = r"^[a-zA-Z\u4e00-\u9fff][a-zA-Z0-9_\u4e00-\u9fff]{0,62}$"
Key = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,62}$")]
FieldName = Annotated[str, Field(pattern=FIELD_NAME_PATTERN)]
NodeLabel = Annotated[str, Field(min_length=1, max_length=40)]
type Privacy = Literal["source", "row_filter", "protect", "post", "display", "combine", "lookup"]


def _is_none(value: object) -> bool:
    return value is None


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class Port(Strict, frozen=True):
    name: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    label: str = Field(min_length=1)
    kind: Literal["table"] = "table"
    required: bool = True
    multiple: bool = False


PAIR_INPUTS = (Port(name="left", label="左表"), Port(name="right", label="右表"))
UNION_INPUTS = (Port(name="main", label="追加表", multiple=True),)
COMBINATION_INPUTS = {"join": PAIR_INPUTS, "lookup": PAIR_INPUTS, "union": UNION_INPUTS}


class NodeInfo(Strict, frozen=True):
    label: str = Field(min_length=1)
    category: str = Field(min_length=1)
    description: str = Field(min_length=1)
    icon: Literal[
        "database",
        "funnel",
        "sigma",
        "divide",
        "columns",
        "order",
        "chart",
        "query",
        "braces",
        "split",
        "join",
        "union",
        "lookup",
    ]
    privacy: Privacy
    transform: Literal["identity", "aggregate", "ratio", "rename", "formula", "sql", "python", "join", "lookup"] = (
        "identity"
    )
    inputs: tuple[Port, ...] = (Port(name="main", label="输入"),)
    outputs: tuple[Port, ...] = (Port(name="output", label="输出", required=False, multiple=True),)
    min_measures: int = Field(default=0, ge=0)
    requires_grouped: bool = False
    author_only: bool = False
    config_version: int = Field(default=1, ge=1, strict=True)
    deprecated: bool = False
    deprecated_message: str | None = None
    replaced_by: str | None = None


# 受控外存引擎支持算子类型集合（单一真相源：registry.specs / out_of_core / validation 共同校验）
OOC_SUPPORTED_TYPE_NAMES: frozenset[str] = frozenset(
    {
        "dataset",
        "filter",
        "split",
        "join",
        "union",
        "aggregate",
        "post_calc",
        "select_rename",
        "sort",
        "output",
        "chart",
        "deduplicate",
        "trim",
        "missing_values",
        "validate_unique",
        "convert_type",
        "clean",
        "standardize",
        "formula",
    }
)


class NodeSpec(NodeInfo):
    type: str
    config_schema: dict[str, Any]
    can_add: bool
    out_of_core_supported: bool = False


class BaseNode(Strict):
    config_version: int = Field(ge=1, strict=True)
    id: str = Field(pattern=r"^[a-z][a-z0-9_]{0,62}$")
    label: NodeLabel | None = Field(default=None, exclude_if=_is_none)
    info: ClassVar[NodeInfo]

    @field_validator("label", mode="before")
    @classmethod
    def normalize_label(cls, value: object) -> object:
        if isinstance(value, str):
            stripped = value.strip()
            return stripped or None
        return value

    @model_validator(mode="before")
    @classmethod
    def upgrade(cls, value: object) -> object:
        if not isinstance(value, dict):
            return value
        version = value.get("config_version")
        config = value.get("config")
        if type(version) is not int or not 1 <= version <= cls.info.config_version:
            raise ValueError("未知节点配置版本")
        if version == cls.info.config_version:
            return value
        if not isinstance(config, dict):
            raise ValueError("缺少节点配置")
        for current in range(version, cls.info.config_version):
            try:
                config = cls.migrate_config(current, config)
            except (KeyError, TypeError) as exc:
                raise ValueError("配置迁移失败") from exc
        return {**value, "config": config, "config_version": cls.info.config_version}

    @classmethod
    def migrate_config(cls, version: int, config: dict[str, Any]) -> dict[str, Any]:
        """每次只迁移到下一版，缺少迁移时禁止执行。"""
        raise ValueError(f"缺少从第 {version} 版起的配置迁移")


def _schema(model: type[BaseNode]) -> dict[str, Any]:
    return deepcopy(_cached_schema(model))


@cache
def _cached_schema(model: type[BaseNode]) -> dict[str, Any]:
    config = model.model_fields["config"].annotation
    if not isinstance(config, type) or not issubclass(config, Strict) or config.model_config.get("extra") != "forbid":
        raise ValueError("节点配置必须拒绝额外字段")
    return config.model_json_schema()


def _signature(ports: tuple[Port, ...]) -> set[tuple[str, str, bool, bool]]:
    return {(p.name, p.kind, p.required, p.multiple) for p in ports}


class NodeRegistry:
    def __init__(self) -> None:
        self._models: dict[str, type[BaseNode]] = {}

    def register[T: BaseNode](self, model: type[T]) -> type[T]:
        info = vars(model).get("info")
        if not isinstance(info, NodeInfo) or any(not v.strip() for v in (info.label, info.category, info.description)):
            raise ValueError("节点必须声明名称、分类、描述和隐私规则")
        if model.model_config.get("extra") != "forbid":
            raise ValueError("节点配置必须拒绝额外字段")
        field = model.model_fields.get("type")
        tags = get_args(field.annotation) if field else ()
        if len(tags) != 1 or not isinstance(tags[0], str) or not tags[0].isidentifier():
            raise ValueError("节点必须声明唯一的 type 字面量")
        kind = tags[0]
        if kind in self._models:
            raise ValueError(f"节点类型重复：{kind}")
        if (info.privacy == "source") != (not info.inputs) or not info.outputs:
            raise ValueError("节点端口与隐私规则不匹配")
        if kind in COMBINATION_INPUTS and _signature(info.inputs) != _signature(COMBINATION_INPUTS[kind]):
            raise ValueError("组合节点输入端口不符合约定")
        for ports in (info.inputs, info.outputs):
            if len(ports) > 8 or len({p.name for p in ports}) != len(ports):
                raise ValueError("端口名称重复")
        if any(p.required or not p.multiple for p in info.outputs):
            raise ValueError("输出端口须允许未连接及分叉")
        if info.deprecated != bool(info.deprecated_message) or (info.replaced_by and not info.deprecated):
            raise ValueError("请核对节点弃用说明")
        if info.config_version > 1 and "migrate_config" not in vars(model):
            raise ValueError("升级节点配置必须提供迁移")
        if "config" not in model.model_fields:
            raise ValueError("节点缺少配置模型")
        _schema(model)
        self._models[kind] = model
        return model

    def models(self) -> tuple[type[BaseNode], ...]:
        for model in self._models.values():
            target = model.info.replaced_by
            if target is not None and (target not in self._models or self._models[target].info.deprecated):
                raise ValueError("替代节点不存在或已弃用")
            if target is not None:
                replacement = self._models[target].info
                if _signature(model.info.inputs) != _signature(replacement.inputs) or _signature(
                    model.info.outputs
                ) != _signature(replacement.outputs):
                    raise ValueError("替代节点端口不兼容")
        return tuple(self._models.values())

    def parse(self, kind: str, identifier: str, version: int, config: dict[str, Any]) -> BaseNode:
        """单节点和整图共用 BaseNode 的配置升级。"""
        model = self._models.get(kind)
        if model is None or type(version) is not int or not 1 <= version <= model.info.config_version:
            raise ValueError("未知节点类型或配置版本")
        return model.model_validate({"type": kind, "id": identifier, "config_version": version, "config": config})

    def specs(self, *, manage: bool, author: bool) -> list[NodeSpec]:
        result = []
        for kind, model in self._models.items():
            info = model.info
            schema = _schema(model)
            result.append(
                NodeSpec(
                    **info.model_dump(),
                    type=kind,
                    config_schema=schema,
                    can_add=manage and not info.deprecated and (not info.author_only or author),
                    out_of_core_supported=kind in OOC_SUPPORTED_TYPE_NAMES,
                )
            )
        return result
