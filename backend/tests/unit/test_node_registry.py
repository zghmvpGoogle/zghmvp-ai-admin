"""节点目录、判别联合和隐私规则必须一一对应。"""

from typing import Any, Literal

import pytest
from pydantic import ConfigDict, ValidationError

from app.engine.analytics.nodes import AggregateNode, SortConfig, SortNode, SplitNode, registry
from app.engine.analytics.plan import Plan
from app.engine.analytics.registry import BaseNode, NodeInfo, NodeRegistry


def test_privacy_and_contract() -> None:
    specs = registry.specs(manage=True, author=True)
    assert {s.type: s.privacy for s in specs} == {
        "dataset": "source",
        "excel": "source",
        "filter": "row_filter",
        "split": "row_filter",
        "trim": "row_filter",
        "convert_type": "row_filter",
        "missing_values": "row_filter",
        "validate_unique": "row_filter",
        "deduplicate": "row_filter",
        "clean": "row_filter",
        "drop_empty": "row_filter",
        "split_merge_columns": "row_filter",
        "standardize": "row_filter",
        "join": "combine",
        "lookup": "lookup",
        "org_match": "row_filter",
        "union": "combine",
        "formula": "post",
        "aggregate": "protect",
        "sql": "protect",
        "python": "protect",
        "post_calc": "post",
        "window_stats": "post",
        "cohort_retention": "post",
        "hypothesis_test": "post",
        "anova_test": "post",
        "weighted_stats": "post",
        "crosstab_analysis": "post",
        "ml_cluster": "post",
        "ml_supervised": "post",
        "anomaly_detect": "post",
        "ts_forecast": "post",
        "association_rules": "post",
        "subflow": "post",
        "select_rename": "post",
        "sort": "post",
        "output": "display",
        "chart": "display",
    }
    union = Plan.model_json_schema()["properties"]["nodes"]["items"]["discriminator"]["mapping"]
    assert set(union) == {s.type for s in specs}
    for spec in specs:
        assert spec.can_add
        assert spec.config_version == 1
        assert [p.name for p in spec.inputs] == (
            [] if spec.privacy == "source" else ["left", "right"] if spec.type in {"join", "lookup"} else ["main"]
        )
        assert all(p.multiple == (spec.type == "union") for p in spec.inputs)
        assert [p.name for p in spec.outputs] == (["matched", "unmatched"] if spec.type == "split" else ["output"])
        schema = spec.config_schema
        assert schema["additionalProperties"] is False
        if spec.type in {"lookup", "join"}:
            assert schema["properties"]["left_key"]["x-role"] == ("dimensions" if spec.type == "lookup" else "columns")
        assert not {"id", "type"}.intersection(schema["properties"])
        for model in [schema, *schema.get("$defs", {}).values()]:
            for field in model.get("properties", {}).values():
                if field.get("x-widget") in {"column", "columns", "mapping", "formula"}:
                    assert field["x-port"] in {p.name for p in spec.inputs}
    assert not any(s.can_add for s in registry.specs(manage=False, author=True))
    assert [s.type for s in registry.specs(manage=True, author=False) if not s.can_add] == ["python"]


def test_registry_rejects_invalid_metadata() -> None:
    local = NodeRegistry()
    local.register(SortNode)
    with pytest.raises(ValueError, match="重复"):
        local.register(SortNode)

    class Missing(BaseNode):
        type: Literal["missing"]

    class Permissive(BaseNode):
        info = SortNode.info
        model_config = ConfigDict(extra="ignore")
        type: Literal["permissive"]

    class DuplicatePort(BaseNode):
        info = SortNode.info.model_copy(update={"inputs": SortNode.info.inputs * 2})
        type: Literal["ports"]

    with pytest.raises(ValueError, match="必须声明"):
        local.register(Missing)
    with pytest.raises(ValueError, match="额外字段"):
        local.register(Permissive)
    with pytest.raises(ValueError, match="端口"):
        local.register(DuplicatePort)
    with pytest.raises(ValidationError):
        NodeInfo.model_validate({**SortNode.info.model_dump(), "privacy": "unknown"})
    with pytest.raises(ValidationError, match="extra_forbidden"):
        AggregateNode.model_validate(
            {
                "id": "a",
                "type": "aggregate",
                "config_version": 1,
                "config": {"measures": [{"op": "count", "alias": "n", "bad": 1}]},
            }
        )


def test_config_upgrade_and_deprecation() -> None:
    local = NodeRegistry()
    local.register(SortNode)

    @local.register
    class Earlier(BaseNode):
        type: Literal["earlier"]
        info = SortNode.info.model_copy(
            update={"config_version": 3, "deprecated": True, "deprecated_message": "请改用排序", "replaced_by": "sort"}
        )
        config: SortConfig

        @classmethod
        def migrate_config(cls, version: int, config: dict[str, Any]) -> dict[str, Any]:
            if version == 1:
                return {"field": config["key"]}
            return {"column": config["field"]}

    original = {"key": "score"}
    assert local.models() == (SortNode, Earlier)
    assert not local.specs(manage=True, author=True)[1].can_add
    current = local.parse("earlier", "a", 1, original)
    assert current == local.parse("earlier", "a", 3, {"column": "score"})
    assert original == {"key": "score"}
    for version in (0, 4):
        with pytest.raises(ValueError, match="版本"):
            local.parse("earlier", "a", version, {})
    with pytest.raises(ValidationError, match="extra_forbidden"):
        local.parse("sort", "a", 1, {"column": "x", "typo": 1})
    with pytest.raises(ValueError, match="extra_forbidden"):
        local.parse("sort", "a", 1, {"type": "dataset"})

    @local.register
    class Incompatible(BaseNode):
        type: Literal["other"]
        info = Earlier.info.model_copy(update={"outputs": SplitNode.info.outputs, "config_version": 1})
        config: SortConfig

    with pytest.raises(ValueError, match="端口不兼容"):
        local.models()
