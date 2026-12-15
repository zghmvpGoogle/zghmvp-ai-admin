"""非涉人数据整理。静态推导与运行共用列白名单和 Polars 表达式。"""

import re
from dataclasses import replace
from typing import Annotated, Literal, Self

import polars as pl
from pydantic import Field, model_validator

from app.engine.analytics.registry import FIELD_NAME_PATTERN, BaseNode, FieldName, NodeInfo, Strict
from app.engine.analytics.rules import MAX_REGEX_LENGTH, validate_safe_regex
from app.engine.analytics.sandbox import ROW_DEPARTMENT, View

_FIELD_NAME_RE = re.compile(FIELD_NAME_PATTERN)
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


class CleanConfig(Strict):
    """高级清洗配置：受控正则替换/提取与纯 Polars 异常值标记（Q27）。"""

    action: Literal["regex_replace", "regex_extract", "outlier_flag"] = Field(
        title="清洗动作",
        json_schema_extra={
            "x-labels": {
                "regex_replace": "正则替换",
                "regex_extract": "正则提取",
                "outlier_flag": "异常值标记（IQR / Z-Score）",
            }
        },
    )
    column: Column
    output_column: FieldName | None = Field(default=None, title="输出列名（留空使用默认命名）")
    pattern: str | None = Field(
        default=None,
        min_length=1,
        max_length=MAX_REGEX_LENGTH,
        title="安全正则表达式",
        json_schema_extra={"x-visible-if": {"action": ["regex_replace", "regex_extract"]}},
    )
    replacement: str = Field(
        default="",
        max_length=MAX_REGEX_LENGTH,
        title="替换文本",
        json_schema_extra={"x-visible-if": {"action": "regex_replace"}},
    )
    group_index: int = Field(
        default=0,
        ge=0,
        le=16,
        title="提取捕获组序号",
        json_schema_extra={"x-visible-if": {"action": "regex_extract"}},
    )
    max_input_length: int = Field(
        default=4096,
        ge=1,
        le=16384,
        title="单值最大字符长度限制",
        json_schema_extra={"x-visible-if": {"action": ["regex_replace", "regex_extract"]}},
    )
    method: Literal["iqr", "zscore"] = Field(
        default="iqr",
        title="异常值检测方法",
        json_schema_extra={
            "x-visible-if": {"action": "outlier_flag"},
            "x-labels": {"iqr": "四分位距（IQR）", "zscore": "标准分（Z-Score）"},
        },
    )
    threshold: float | None = Field(
        default=None,
        gt=0.0,
        le=100.0,
        title="异常阈值（IQR 默认 1.5，Z-Score 默认 3.0）",
        json_schema_extra={"x-visible-if": {"action": "outlier_flag"}},
    )
    filter_outliers: bool = Field(
        default=False,
        title="过滤已标记异常行（默认仅标记不删行）",
        json_schema_extra={"x-visible-if": {"action": "outlier_flag"}},
    )

    @model_validator(mode="after")
    def _validate_clean_config(self) -> Self:
        if self.action in {"regex_replace", "regex_extract"}:
            if self.pattern is None:
                raise ValueError("正则清洗动作必须提供正则表达式")
            validate_safe_regex(self.pattern)
            if self.action == "regex_extract" and self.group_index > 0:
                compiled = re.compile(self.pattern)
                if self.group_index > compiled.groups:
                    raise ValueError("正则提取捕获组序号超出表达式分组数量")
        elif self.pattern is not None:
            raise ValueError("异常值标记动作不支持正则表达式参数")
        return self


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


class CleanNode(BaseNode):
    info = NodeInfo(
        label="高级清洗",
        category="整理数据",
        description="受控正则替换、正则提取与纯 Polars 异常值标记（IQR / Z-Score）",
        icon="columns",
        privacy="row_filter",
    )
    type: Literal["clean"]
    config: CleanConfig


ProcessingNode = TrimNode | ConvertNode | MissingNode | UniqueNode | DeduplicateNode | CleanNode
PROCESSING_MODELS = (TrimNode, ConvertNode, MissingNode, UniqueNode, DeduplicateNode, CleanNode)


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
    b"regex_input_too_long": "column",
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


def _clean(node: CleanNode, view: View) -> View:
    config = node.config
    column = config.column
    frame = view.frame
    dtype = frame.schema[column]
    public_width = len(view.dimensions) + len(view.measures)

    def _validate_target(target: str, *, allow_inplace: bool) -> bool:
        if not _FIELD_NAME_RE.fullmatch(target) or target == "suppressed":
            raise ProcessingError("invalid_config", "output_column")
        if target == column:
            if not allow_inplace:
                raise ProcessingError("invalid_config", "output_column")
            return False
        if target in frame.columns or public_width + 1 > 64:
            raise ProcessingError("invalid_config", "output_column")
        return True

    if config.action in {"regex_replace", "regex_extract"}:
        if dtype != pl.String:
            raise ProcessingError("text_required", "column")
        assert config.pattern is not None
        if frame.lazy().select((pl.col(column).str.len_chars() > config.max_input_length).any()).collect().item():
            raise ProcessingError("regex_input_too_long", "column")
        default_target = column if config.action == "regex_replace" else f"{column}_extracted"
        target = config.output_column or default_target
        is_new = _validate_target(target, allow_inplace=True)
        expr = (
            pl.col(column).str.replace_all(config.pattern, config.replacement)
            if config.action == "regex_replace"
            else pl.col(column).str.extract(config.pattern, group_index=config.group_index)
        )
        try:
            result = frame.lazy().with_columns(expr.alias(target)).collect()
        except pl.exceptions.PolarsError:
            raise ProcessingError("conversion_failed", "column") from None
        if is_new:
            return replace(view, frame=result, dimensions=(*view.dimensions, target))
        return replace(view, frame=result)

    # outlier_flag
    if not dtype.is_numeric():
        raise ProcessingError("numeric_required", "column")
    target = config.output_column or f"{column}_is_outlier"
    _validate_target(target, allow_inplace=False)
    k = config.threshold if config.threshold is not None else (3.0 if config.method == "zscore" else 1.5)
    val = pl.col(column).cast(pl.Float64)
    valid = val.is_not_null() & val.is_finite()
    if config.method == "zscore":
        mean = val.filter(valid).mean()
        std = val.filter(valid).std()
        flag_expr = (
            pl.when(valid & std.is_not_null() & (std > 0)).then(((val - mean).abs() / std) > k).otherwise(pl.lit(False))
        )
    else:
        q1 = val.filter(valid).quantile(0.25, interpolation="linear")
        q3 = val.filter(valid).quantile(0.75, interpolation="linear")
        iqr = q3 - q1
        flag_expr = (
            pl.when(valid & q1.is_not_null() & q3.is_not_null())
            .then((val < (q1 - k * iqr)) | (val > (q3 + k * iqr)))
            .otherwise(pl.lit(False))
        )
    lf = frame.lazy().with_columns(flag_expr.alias(target))
    if config.filter_outliers:
        lf = lf.filter(~pl.col(target))
    result = lf.collect()
    return replace(view, frame=result, dimensions=(*view.dimensions, target))


def process(node: ProcessingNode, view: View) -> View:
    if view.person_key is not None or view.lookup is not None:
        raise ValueError("涉人数据不允许逐行整理")
    allowed = set(view.dimensions) | view.measures
    if isinstance(node, UniqueNode | DeduplicateNode):
        return replace(view, frame=_keys(node, view, allowed))
    column = node.config.column
    if column not in allowed:
        raise ProcessingError("invalid_config", "column")
    if isinstance(node, CleanNode):
        return _clean(node, view)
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
