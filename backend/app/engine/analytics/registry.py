"""仅注册仓内显式导入的分析节点。配置版本独立于画布版本和整图格式。"""

from typing import Any, ClassVar, Literal, get_args

from pydantic import BaseModel, ConfigDict, Field

type Privacy = Literal["source", "row_filter", "protect", "post", "display"]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class Port(Strict, frozen=True):
    name: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    label: str = Field(min_length=1)
    kind: Literal["table"] = "table"
    required: bool = True
    multiple: bool = False


class NodeInfo(Strict, frozen=True):
    label: str = Field(min_length=1)
    category: str = Field(min_length=1)
    description: str = Field(min_length=1)
    icon: Literal["database", "funnel", "sigma", "divide", "columns", "order", "chart", "query", "braces"]
    privacy: Privacy
    inputs: tuple[Port, ...] = (Port(name="main", label="输入"),)
    outputs: tuple[Port, ...] = (Port(name="output", label="输出", required=False, multiple=True),)
    min_measures: int = Field(default=0, ge=0)
    requires_grouped: bool = False
    author_only: bool = False
    config_version: int = Field(default=1, ge=1, strict=True)
    deprecated: bool = False
    deprecated_message: str | None = None
    replaced_by: str | None = None


class NodeSpec(NodeInfo):
    type: str
    config_schema: dict[str, Any]
    can_add: bool


class BaseNode(Strict):
    # 树形协议将配置平铺在节点上，类本身就是配置模型。目录中剔除图管理的字段。
    id: str = Field(pattern=r"^[a-z][a-z0-9_]{0,62}$")
    info: ClassVar[NodeInfo]

    @classmethod
    def migrate_config(cls, version: int, config: dict[str, Any]) -> dict[str, Any]:
        """每次只迁移到下一版，缺少迁移时禁止执行。"""
        raise ValueError(f"缺少从第 {version} 版起的配置迁移")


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
        for ports in (info.inputs, info.outputs):
            if len({p.name for p in ports}) != len(ports):
                raise ValueError("端口名称重复")
        if info.deprecated != bool(info.deprecated_message) or (info.replaced_by and not info.deprecated):
            raise ValueError("请核对节点弃用说明")
        if info.config_version > 1 and "migrate_config" not in vars(model):
            raise ValueError("升级节点配置必须提供迁移")
        self._models[kind] = model
        return model

    def models(self) -> tuple[type[BaseNode], ...]:
        for model in self._models.values():
            target = model.info.replaced_by
            if target is not None and (target not in self._models or self._models[target].info.deprecated):
                raise ValueError("替代节点不存在或已弃用")
        return tuple(self._models.values())

    def parse(self, kind: str, identifier: str, version: int, config: dict[str, Any]) -> BaseNode:
        """端口图读取配置的入口。当前树形协议只存第一版，由判别联合直接校验。"""
        model = self._models.get(kind)
        if model is None or type(version) is not int or not 1 <= version <= model.info.config_version:
            raise ValueError("未知节点类型或配置版本")
        for current in range(version, model.info.config_version):
            config = model.migrate_config(current, config)
        if {"id", "type"}.intersection(config):
            raise ValueError("配置不能覆盖节点标识")
        return model.model_validate({"type": kind, "id": identifier, **config})

    def specs(self, *, manage: bool, author: bool) -> list[NodeSpec]:
        result = []
        for kind, model in self._models.items():
            info = model.info
            schema = model.model_json_schema()
            for key in ("id", "type"):
                del schema["properties"][key]
                schema["required"].remove(key)
            result.append(
                NodeSpec(
                    **info.model_dump(),
                    type=kind,
                    config_schema=schema,
                    can_add=manage and not info.deprecated and (not info.author_only or author),
                )
            )
        return result
