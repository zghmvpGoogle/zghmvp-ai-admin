"""非涉人数据整理。静态推导与运行共用列白名单和 Polars 表达式。"""

from dataclasses import replace
from typing import Annotated, Literal

import polars as pl
from pydantic import Field

from app.engine.analytics.registry import BaseNode, FieldName, NodeInfo, Strict
from app.engine.analytics.sandbox import ROW_DEPARTMENT, View

Column = Annotated[FieldName, Field(title="处理列", json_schema_extra={"x-widget": "column", "x-port": "main"})]


class TrimConfig(Strict):
    column: Column
    side: Literal["both", "start", "end"] = Field(
        "both", title="清理位置", json_schema_extra={"x-labels": {"both": "两端", "start": "开头", "end": "结尾"}}
    )


class ConvertConfig(Strict):
    column: Column
    target: Literal["date", "integer", "float", "text"] = Field(
        "date",
        title="转换为",
        json_schema_extra={"x-labels": {"date": "日期", "integer": "整数", "float": "小数", "text": "文本"}},
    )
    date_format: Literal["iso", "slash", "compact"] = Field(
        "iso",
        title="原文本日期格式",
        json_schema_extra={
            "x-visible-if": {"target": "date"},
            "x-labels": {"iso": "年-月-日", "slash": "年/月/日", "compact": "年月日（8 位）"},
        },
    )


class MissingConfig(Strict):
    column: Column
    action: Literal["reject", "drop", "zero", "empty"] = Field(
        "reject",
        title="空值处理方式",
        json_schema_extra={"x-labels": {"reject": "报错", "drop": "移除所在行", "zero": "填零", "empty": "填空文本"}},
    )


class UniqueConfig(Strict):
    keys: list[FieldName] = Field(
        title="判重列（可多选）",
        min_length=1,
        max_length=64,
        json_schema_extra={"x-widget": "columns", "x-port": "main"},
    )


class DeduplicateConfig(UniqueConfig):
    order_by: FieldName = Field(title="优先排序列", json_schema_extra={"x-widget": "column", "x-port": "main"})
    descending: bool = Field(False, title="优先保留较大值（空值始终排在最后）")


class TrimNode(BaseNode):
    info = NodeInfo(
        label="去除空白",
        category="整理数据",
        description="清除文本首尾的空格、制表符和换行",
        icon="columns",
        privacy="row_filter",
    )
    type: Literal["trim"]
    config: TrimConfig


class ConvertNode(BaseNode):
    info = NodeInfo(
        label="类型转换",
        category="整理数据",
        description="转换日期、整数、小数或文本，转换失败时停止",
        icon="columns",
        privacy="row_filter",
    )
    type: Literal["convert_type"]
    config: ConvertConfig


class MissingNode(BaseNode):
    info = NodeInfo(
        label="处理缺失值",
        category="整理数据",
        description="检查、移除或填充空值和非数值 NaN",
        icon="funnel",
        privacy="row_filter",
    )
    type: Literal["missing_values"]
    config: MissingConfig


class UniqueNode(BaseNode):
    info = NodeInfo(
        label="唯一性校验",
        category="整理数据",
        description="检查组合键是否非空且唯一，保留部门归属时按部门检查",
        icon="lookup",
        privacy="row_filter",
    )
    type: Literal["validate_unique"]
    config: UniqueConfig


class DeduplicateNode(BaseNode):
    info = NodeInfo(
        label="去重",
        category="整理数据",
        description="每个键保留排序首行，同值按其余列升序，保留部门归属时按部门去重",
        icon="order",
        privacy="row_filter",
    )
    type: Literal["deduplicate"]
    config: DeduplicateConfig


ProcessingNode = TrimNode | ConvertNode | MissingNode | UniqueNode | DeduplicateNode
PROCESSING_MODELS = (TrimNode, ConvertNode, MissingNode, UniqueNode, DeduplicateNode)


class ProcessingError(ValueError):
    def __init__(self, code: str, field: str, *, node_id: str | None = None) -> None:
        super().__init__(code)
        self.code, self.field, self.node_id = code, field, node_id


# 隔离进程只传固定错误标识，禁止传出失败值或底层异常文本。
DATA_ERRORS = {
    b"duplicate_key": "keys",
    b"missing_key": "keys",
    b"missing_value": "column",
    b"conversion_failed": "column",
}


def _missing(column: str, dtype: pl.DataType) -> pl.Expr:
    value = pl.col(column)
    return value.is_null() | value.is_nan() if dtype.is_float() else value.is_null()


def _convert(config: ConvertConfig, frame: pl.DataFrame) -> pl.Expr:
    dtype = frame.schema[config.column]
    value = pl.col(config.column)
    if config.target == "text":
        return value.cast(pl.String)
    if config.target == "date":
        if dtype == pl.String:
            pattern = {"iso": "%Y-%m-%d", "slash": "%Y/%m/%d", "compact": "%Y%m%d"}[config.date_format]
            return value.str.to_date(pattern, strict=True)
        if dtype == pl.Date or isinstance(dtype, pl.Datetime):
            return value.cast(pl.Date)
    elif dtype.is_numeric() or dtype == pl.String:
        if config.target == "float":
            return value.cast(pl.Float64, strict=True)
        if dtype.is_float() and frame.lazy().select((value != value.floor()).any()).collect().item():
            raise ProcessingError("conversion_failed", "column")
        return value.cast(pl.Int64, strict=True)
    raise ProcessingError("unsupported_conversion", "target")


def _keys(node: UniqueNode | DeduplicateNode, view: View, allowed: set[str]) -> pl.DataFrame:
    keys = node.config.keys
    if not set(keys) <= allowed or len(set(keys)) != len(keys):
        raise ProcessingError("invalid_config", "keys")
    frame = view.frame
    if isinstance(node, DeduplicateNode) and node.config.order_by not in allowed:
        raise ProcessingError("invalid_config", "order_by")
    if frame.lazy().select(pl.any_horizontal(_missing(k, frame.schema[k]) for k in keys).any()).collect().item():
        raise ProcessingError("missing_key", "keys")
    # 逐行部门归属参与判重，不允许不同部门相互覆盖或影响查维结果。
    subset = [ROW_DEPARTMENT, *keys] if ROW_DEPARTMENT in frame.columns else keys
    if isinstance(node, UniqueNode):
        if frame.lazy().select(pl.struct(subset).is_duplicated().any()).collect().item():
            raise ProcessingError("duplicate_key", "keys")
        return frame
    # 外表读取没有稳定行序。优先列相同时按剩余列名升序逐列比较，完整相同的行可互换。
    order = node.config.order_by
    rest = sorted(set(frame.columns) - {order})
    return (
        frame.lazy()
        .sort([order, *rest], descending=[node.config.descending, *[False] * len(rest)], nulls_last=True)
        .unique(subset=subset, keep="first", maintain_order=True)
        .collect()
    )


def process(node: ProcessingNode, view: View) -> View:
    if view.person_key is not None or view.lookup is not None:
        raise ValueError("涉人数据不允许逐行整理")
    allowed = set(view.dimensions) | view.measures
    if isinstance(node, UniqueNode | DeduplicateNode):
        return replace(view, frame=_keys(node, view, allowed))
    column = node.config.column
    if column not in allowed:
        raise ProcessingError("invalid_config", "column")
    frame = view.frame
    dtype = frame.schema[column]
    value = pl.col(column)
    if isinstance(node, TrimNode):
        if dtype != pl.String:
            raise ProcessingError("text_required", "column")
        expr = {"both": value.str.strip_chars, "start": value.str.strip_chars_start, "end": value.str.strip_chars_end}[
            node.config.side
        ]()
    elif isinstance(node, MissingNode):
        missing = _missing(column, dtype)
        action = node.config.action
        if action == "reject":
            if frame.lazy().select(missing.any()).collect().item():
                raise ProcessingError("missing_value", "column")
            return view
        if action == "drop":
            return replace(view, frame=frame.lazy().filter(~missing).collect())
        if (action == "zero" and not dtype.is_numeric()) or (action == "empty" and dtype != pl.String):
            raise ProcessingError("invalid_fill", "action")
        expr = pl.when(missing).then(pl.lit(0 if action == "zero" else "", dtype=dtype)).otherwise(value)
    else:
        expr = _convert(node.config, frame)
    try:
        result = frame.lazy().with_columns(expr.alias(column)).collect()
    except pl.exceptions.PolarsError:
        raise ProcessingError("conversion_failed", "column") from None
    if isinstance(node, ConvertNode) and node.config.target == "float" and result[column].is_finite().not_().any():
        raise ProcessingError("conversion_failed", "column")
    # 数值型维度仍是维度，转成文本的度量不能再参与数值汇总。
    if column in view.measures and not result.schema[column].is_numeric():
        return replace(view, frame=result, measures=view.measures - {column}, dimensions=(*view.dimensions, column))
    return replace(view, frame=result)
