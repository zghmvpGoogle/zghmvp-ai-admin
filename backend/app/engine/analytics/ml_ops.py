"""第三阶段可控机器学习、异常检测、时间序列预测与关联规则算子（Q31；严禁 Q32 地理空间能力）。

设计约束：
1. 纯 Polars 向量化表达式 + Python 标准库实现，零外部新增依赖，严禁调用 map_elements/map_rows/iter_rows；
2. 确定性可控（显式固定随机种子、有界迭代与样本上限）；
3. 涉人保护红线：输入为未汇总涉人明细（person_key is not None 或 lookup is not None）时一律拒绝，
   已保护涉人汇总（person_aggregate=True）同样禁止再次建模、聚类、预测或关联挖掘；
4. 全部算子显式产出结构化评估指标摘要与中文局限提示（limitation_notice），绝不输出伪精确结论。
"""

from __future__ import annotations

import itertools
import math
import random
import re
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import timedelta
from statistics import NormalDist
from typing import Any, Literal, Self

import duckdb
import polars as pl
from pydantic import Field, JsonValue, model_validator

from app.engine.analytics.arrow import ArrowStreamAdapter
from app.engine.analytics.registry import FIELD_NAME_PATTERN, BaseNode, FieldName, NodeInfo, Strict
from app.engine.analytics.sandbox import ROW_DEPARTMENT, View

_FIELD_NAME_RE = re.compile(FIELD_NAME_PATTERN)

# 标准正态分布 75% 分位数与平均绝对偏差缩放常数（Iglewicz & Hoaglin 1993）
_MAD_SCALE: float = NormalDist().inv_cdf(0.75)  # 0.6744897501960817
_MEAN_AD_SCALE: float = math.sqrt(math.pi / 2.0)  # 1.2533141373155001

_SILHOUETTE_MAX_SAMPLES: int = 500
_APRIORI_MAX_FREQUENT_ITEMS: int = 200
_APRIORI_MAX_L2_FOR_L3: int = 2000

ML_NODE_TYPES: frozenset[str] = frozenset(
    {
        "ml_cluster",
        "ml_supervised",
        "anomaly_detect",
        "ts_forecast",
        "association_rules",
    }
)

ML_NODE_LABELS: dict[str, str] = {
    "ml_cluster": "可控聚类分析（K-Means++）",
    "ml_supervised": "受控回归与二分类",
    "anomaly_detect": "异常检测",
    "ts_forecast": "时间序列预测",
    "association_rules": "关联规则挖掘（Apriori）",
}

_SUPERVISED_TASK_LABELS: dict[str, JsonValue] = {
    "regression": "线性 / 岭回归（Ridge / OLS）",
    "binary_classification": "L2 逻辑回归二分类",
}
_ANOMALY_METHOD_LABELS: dict[str, JsonValue] = {
    "mad_z": "稳健中位数绝对偏差（MAD Z-Score）",
    "zscore": "均值标准差（Z-Score）",
    "iqr": "四分位距（IQR）",
}
_FORECAST_METHOD_LABELS: dict[str, JsonValue] = {
    "holt_linear": "Holt 线性趋势指数平滑",
    "moving_avg": "移动平均外推",
}


class MlClusterConfig(Strict):
    """确定性 K-Means++ 数值特征聚类节点配置。"""

    feature_columns: list[FieldName] = Field(
        min_length=1,
        max_length=16,
        title="聚类特征列",
        description="用于聚类的数值度量列，建议选择量纲可比或启用标准化。",
        json_schema_extra={"x-widget": "columns", "x-port": "main", "x-role": "measures"},
    )
    k: int = Field(
        default=3,
        ge=2,
        le=12,
        strict=True,
        title="聚类簇数（k）",
        description="预设聚类数量，范围 2 至 12。",
    )
    standardize: bool = Field(
        default=True,
        title="Z-Score 特征标准化",
        description="按特征均值与标准差归一化，避免大数值量纲主导聚类结果。",
    )
    max_iter: int = Field(
        default=50,
        ge=1,
        le=200,
        strict=True,
        title="最大迭代轮数",
    )
    seed: int = Field(
        default=42,
        ge=0,
        le=2_147_483_647,
        strict=True,
        title="确定性随机种子",
    )
    output_column: FieldName = Field(
        default="cluster_id",
        title="聚类编号输出列",
    )

    @model_validator(mode="after")
    def _validate_cluster(self) -> Self:
        if len(set(self.feature_columns)) != len(self.feature_columns):
            raise ValueError("聚类特征列不能重复")
        if self.output_column in {"suppressed", "persons"}:
            raise ValueError("聚类输出列名与系统保留字冲突")
        return self


class MlSupervisedConfig(Strict):
    """受控回归与二分类节点配置（Ridge/OLS 与 L2 逻辑回归，带留出集评估与置换特征重要性）。"""

    task_kind: Literal["regression", "binary_classification"] = Field(
        title="建模任务类型",
        json_schema_extra={"x-labels": _SUPERVISED_TASK_LABELS},
    )
    feature_columns: list[FieldName] = Field(
        min_length=1,
        max_length=32,
        title="特征列（自变量）",
        json_schema_extra={"x-widget": "columns", "x-port": "main", "x-role": "measures"},
    )
    target_column: FieldName = Field(
        title="目标列（因变量）",
        description="回归任务需连续数值列；二分类任务仅接受 0/1 或布尔值列。",
        json_schema_extra={"x-widget": "column", "x-port": "main", "x-role": "measures"},
    )
    regularization: float = Field(
        default=1e-4,
        ge=0.0,
        le=10_000.0,
        title="L2 正则化系数",
    )
    test_ratio: float = Field(
        default=0.2,
        ge=0.05,
        le=0.5,
        title="留出测试集比例",
    )
    seed: int = Field(
        default=42,
        ge=0,
        le=2_147_483_647,
        strict=True,
        title="确定性随机种子",
    )
    prediction_column: FieldName = Field(
        default="predicted_value",
        title="预测值输出列",
    )

    @model_validator(mode="after")
    def _validate_supervised(self) -> Self:
        if len(set(self.feature_columns)) != len(self.feature_columns):
            raise ValueError("特征列不能重复")
        if self.target_column in self.feature_columns:
            raise ValueError("目标列不能同时出现在特征列中，避免数据泄漏")
        if self.prediction_column in {"suppressed", "persons"}:
            raise ValueError("预测输出列名与系统保留字冲突")
        return self


class AnomalyDetectConfig(Strict):
    """纯 Polars 向量化异常检测节点配置（支持全局或分组 IQR / Z-Score / MAD Z-Score）。"""

    value_column: FieldName = Field(
        title="检测数值列",
        json_schema_extra={"x-widget": "column", "x-port": "main", "x-role": "measures"},
    )
    group_by: list[FieldName] = Field(
        default_factory=list,
        max_length=8,
        title="可选分组维度",
        json_schema_extra={"x-widget": "columns", "x-port": "main", "x-role": "dimensions"},
    )
    method: Literal["iqr", "zscore", "mad_z"] = Field(
        default="mad_z",
        title="异常检测算法",
        json_schema_extra={"x-labels": _ANOMALY_METHOD_LABELS},
    )
    threshold: float = Field(
        default=3.0,
        gt=0.0,
        le=100.0,
        title="异常判定阈值",
        description="高于该阈值标记为异常（MAD/Z-Score 常用 3.0，IQR 常用 1.5）。",
    )
    output_score_column: FieldName = Field(
        default="anomaly_score",
        title="异常分值输出列",
    )
    output_flag_column: FieldName = Field(
        default="is_anomaly",
        title="异常标记输出列",
    )

    @model_validator(mode="after")
    def _validate_anomaly(self) -> Self:
        if len(set(self.group_by)) != len(self.group_by):
            raise ValueError("异常检测分组维度不能重复")
        if self.output_score_column == self.output_flag_column:
            raise ValueError("异常分值列与异常标记列不能同名")
        if {self.output_score_column, self.output_flag_column} & {"suppressed", "persons"}:
            raise ValueError("异常检测输出列名与系统保留字冲突")
        return self


class TsForecastConfig(Strict):
    """确定性时间序列预测节点配置（移动平均与 Holt 线性平滑，附回测误差与置信区间）。"""

    time_column: FieldName = Field(
        title="时间周期列",
        description="支持日期、时间戳、递增数值期数或标准周期文本（如 2026-01 / 2026Q1）。",
        json_schema_extra={"x-widget": "column", "x-port": "main"},
    )
    value_column: FieldName = Field(
        title="预测数值列",
        json_schema_extra={"x-widget": "column", "x-port": "main", "x-role": "measures"},
    )
    group_by: list[FieldName] = Field(
        default_factory=list,
        max_length=6,
        title="可选分组维度",
        json_schema_extra={"x-widget": "columns", "x-port": "main", "x-role": "dimensions"},
    )
    method: Literal["moving_avg", "holt_linear"] = Field(
        default="holt_linear",
        title="预测方法",
        json_schema_extra={"x-labels": _FORECAST_METHOD_LABELS},
    )
    horizon: int = Field(
        default=3,
        ge=1,
        le=36,
        strict=True,
        title="预测步长（期数）",
    )
    window: int = Field(
        default=3,
        ge=2,
        le=60,
        strict=True,
        title="移动平均窗口",
        json_schema_extra={"x-visible-if": {"method": "moving_avg"}},
    )
    alpha: float = Field(
        default=0.4,
        gt=0.0,
        lt=1.0,
        title="水平平滑系数（alpha）",
        json_schema_extra={"x-visible-if": {"method": "holt_linear"}},
    )
    beta: float = Field(
        default=0.2,
        ge=0.0,
        lt=1.0,
        title="趋势平滑系数（beta）",
        json_schema_extra={"x-visible-if": {"method": "holt_linear"}},
    )
    confidence_level: float = Field(
        default=0.95,
        ge=0.5,
        le=0.999,
        title="预测区间置信水平",
    )

    @model_validator(mode="after")
    def _validate_forecast(self) -> Self:
        if len(set(self.group_by)) != len(self.group_by):
            raise ValueError("时间序列分组维度不能重复")
        if self.time_column == self.value_column:
            raise ValueError("时间列与预测数值列不能相同")
        if self.time_column in self.group_by or self.value_column in self.group_by:
            raise ValueError("分组维度不能包含时间列或预测数值列")
        return self


class AssociationRulesConfig(Strict):
    """Apriori 关联规则挖掘节点配置（显式输出支持度、置信度、提升度、共现次数与非因果局限提示）。"""

    transaction_column: FieldName = Field(
        title="事务/订单标识列",
        json_schema_extra={"x-widget": "column", "x-port": "main", "x-role": "dimensions"},
    )
    item_column: FieldName = Field(
        title="商品/项标识列",
        json_schema_extra={"x-widget": "column", "x-port": "main", "x-role": "dimensions"},
    )
    min_support: float = Field(
        default=0.05,
        gt=0.0,
        le=1.0,
        title="最小支持度",
    )
    min_confidence: float = Field(
        default=0.3,
        gt=0.0,
        le=1.0,
        title="最小置信度",
    )
    min_lift: float = Field(
        default=1.0,
        ge=0.0,
        le=1000.0,
        title="最小提升度",
    )
    max_rules: int = Field(
        default=50,
        ge=1,
        le=500,
        strict=True,
        title="最大输出规则数",
    )

    @model_validator(mode="after")
    def _validate_rules(self) -> Self:
        if self.transaction_column == self.item_column:
            raise ValueError("事务标识列与项标识列不能相同")
        return self


class MlClusterNode(BaseNode):
    info = NodeInfo(
        label="聚类分析",
        category="高级分析",
        description="确定性 K-Means++ 数值特征聚类，输出聚类编号、到质心特征偏差及轮廓系数评估摘要",
        icon="sigma",
        privacy="post",
    )
    type: Literal["ml_cluster"]
    config: MlClusterConfig


class MlSupervisedNode(BaseNode):
    info = NodeInfo(
        label="回归与分类",
        category="高级分析",
        description="受控 Ridge/OLS 回归与 L2 逻辑回归二分类，输出预测值、留出集指标与置换特征重要性",
        icon="sigma",
        privacy="post",
    )
    type: Literal["ml_supervised"]
    config: MlSupervisedConfig


class AnomalyDetectNode(BaseNode):
    info = NodeInfo(
        label="异常检测",
        category="高级分析",
        description="按全局或分组执行 MAD Z-Score、Z-Score 或 IQR 异常检测，输出异常分值、标记与占比摘要",
        icon="funnel",
        privacy="post",
    )
    type: Literal["anomaly_detect"]
    config: AnomalyDetectConfig


class TsForecastNode(BaseNode):
    info = NodeInfo(
        label="时间序列预测",
        category="高级分析",
        description="支持移动平均与 Holt 线性平滑预测，输出历史与预测行、置信区间、回测误差与预测局限提示",
        icon="chart",
        privacy="post",
    )
    type: Literal["ts_forecast"]
    config: TsForecastConfig


class AssociationRulesNode(BaseNode):
    info = NodeInfo(
        label="关联规则",
        category="高级分析",
        description="基于 Apriori 挖掘事务共现关联规则，输出支持度、置信度、提升度与非因果局限提示",
        icon="sigma",
        privacy="post",
    )
    type: Literal["association_rules"]
    config: AssociationRulesConfig


MlNode = MlClusterNode | MlSupervisedNode | AnomalyDetectNode | TsForecastNode | AssociationRulesNode
ML_NODE_MODELS: tuple[type[BaseNode], ...] = (
    MlClusterNode,
    MlSupervisedNode,
    AnomalyDetectNode,
    TsForecastNode,
    AssociationRulesNode,
)


@dataclass(frozen=True, slots=True)
class MlOpOutput:
    """高级分析算子输出：结果视图、是否归约为汇总表、核查说明行与结构化评估报告字典。"""

    view: View
    grouped: bool
    notes: tuple[str, ...]
    evaluation: dict[str, Any]


def format_ml_evaluation_notes(evaluation: Mapping[str, Any]) -> tuple[str, ...]:
    """将结构化 ML 评估摘要转换为简洁中文核查说明（仅含聚合指标与局限提示，零原始业务行）。"""
    op = str(evaluation.get("operator", ""))
    lines: list[str] = []
    if op == "ml_cluster":
        sil = evaluation.get("silhouette_score")
        sil_text = f"{sil:.4f}" if isinstance(sil, int | float) else "无定义"
        inertia = evaluation.get("inertia")
        inertia_text = f"{inertia:.4f}" if isinstance(inertia, int | float) else "-"
        lines.append(
            f"K-Means++ 聚类（k={evaluation.get('k')}，有效样本 n={evaluation.get('n_samples')}）："
            f"惯性={inertia_text}，轮廓系数={sil_text}"
        )
    elif op == "ml_supervised":
        kind = evaluation.get("task_kind")
        if kind == "regression":
            lines.append(
                f"受控回归评估（训练 {evaluation.get('train_size')} / 留出 {evaluation.get('test_size')}）："
                f"R²={evaluation.get('r2'):.4f}，RMSE={evaluation.get('rmse'):.4f}，MAE={evaluation.get('mae'):.4f}"
            )
        else:
            lines.append(
                f"受控二分类评估（训练 {evaluation.get('train_size')} / 留出 {evaluation.get('test_size')}）："
                f"Accuracy={evaluation.get('accuracy'):.4f}，Precision={evaluation.get('precision'):.4f}，"
                f"Recall={evaluation.get('recall'):.4f}，F1={evaluation.get('f1'):.4f}"
            )
    elif op == "anomaly_detect":
        ratio = float(evaluation.get("anomaly_ratio", 0.0)) * 100.0
        lines.append(
            f"异常检测（{evaluation.get('method')}，阈值 {evaluation.get('threshold')}）："
            f"检出异常 {evaluation.get('anomaly_count')} / {evaluation.get('valid_rows')} 行（{ratio:.2f}%）"
        )
    elif op == "ts_forecast":
        mae_val = evaluation.get("backtest_mae")
        rmse_val = evaluation.get("backtest_rmse")
        mape = evaluation.get("backtest_mape")
        mae_text = f"{mae_val:.4f}" if isinstance(mae_val, int | float) else "未计算"
        rmse_text = f"{rmse_val:.4f}" if isinstance(rmse_val, int | float) else "未计算"
        mape_text = (
            f"{mape * 100:.2f}%"
            if isinstance(mape, int | float)
            else ("未计算" if mae_val is None else "不可计算（基准含零）")
        )
        lines.append(
            f"时间序列预测（{evaluation.get('method')}，预测 {evaluation.get('horizon')} 期）："
            f"回测 MAE={mae_text}，RMSE={rmse_text}，MAPE={mape_text}"
        )
    elif op == "association_rules":
        lines.append(
            f"Apriori 关联规则（事务数 {evaluation.get('transaction_count')}）："
            f"输出 {evaluation.get('rule_count')} 条规则"
            f"（min_support={evaluation.get('min_support')}，min_confidence={evaluation.get('min_confidence')}，"
            f"min_lift={evaluation.get('min_lift')}）"
        )
    notice = evaluation.get("limitation_notice")
    if isinstance(notice, str) and notice.strip():
        lines.append(notice.strip())
    return tuple(lines)


def build_ml_evaluation_report(
    node_type: str,
    evaluation: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    """构造可供上游服务或证据层读取的结构化 ML 评估报告字典（校验局限提示非空）。"""
    if evaluation is None:
        return None
    report = dict(evaluation)
    report.setdefault("operator", node_type)
    notice = report.get("limitation_notice")
    if not isinstance(notice, str) or not notice.strip():
        raise ValueError("高级分析算子必须提供明确的模型/预测局限提示（limitation_notice）")
    return report


def _sanitize_float(expr: pl.Expr) -> pl.Expr:
    return pl.when(expr.is_finite()).then(expr.cast(pl.Float64)).otherwise(pl.lit(None, dtype=pl.Float64))


def _over(expr: pl.Expr, group_by: list[str]) -> pl.Expr:
    return expr.over(group_by) if group_by else expr


def _ensure_new_columns(existing: set[str], names: list[str], *, public_width: int) -> None:
    if len(set(names)) != len(names):
        raise ValueError("输出列名重复")
    for name in names:
        if not _FIELD_NAME_RE.fullmatch(name) or name in {"suppressed", "persons"} or name in existing:
            raise ValueError(f"输出列名无效或与既有列冲突：{name}")
    if public_width + len(names) > 64:
        raise ValueError("输出列数量超过上限（最多 64 列）")


def _wrap_row_preserving_view(
    view: View,
    frame: pl.DataFrame,
    *,
    dimensions: tuple[str, ...],
    measures: frozenset[str],
) -> View:
    if view.department_identity == ROW_DEPARTMENT:
        if frame.width > 65 or "suppressed" in frame.columns:
            raise ValueError("输出列无效")
        return replace(view, frame=frame, dimensions=dimensions, measures=measures)
    if frame.width > 64 or "suppressed" in frame.columns:
        raise ValueError("输出列无效")
    return View(
        "dataset",
        frame,
        measures,
        dimensions,
        None,
        combine_allowed=False,
        cross_source_combine=False,
        code_allowed=view.code_allowed,
        restricted=view.restricted,
    )


def _solve_linear_system(matrix: list[list[float]], rhs: list[float]) -> list[float]:
    """带列主元的高斯消元法求解线性方程组 Ax = b，奇异时立即 Fail-Fast 报错。"""
    n = len(rhs)
    if n == 0 or any(len(row) != n for row in matrix):
        raise ValueError("线性方程组维度无效")
    aug = [[*matrix[i], rhs[i]] for i in range(n)]
    for col in range(n):
        pivot_row = max(range(col, n), key=lambda r: abs(aug[r][col]))
        pivot_val = aug[pivot_row][col]
        if not math.isfinite(pivot_val) or abs(pivot_val) < 1e-12:
            raise ValueError("特征矩阵存在完全共线性或数值退化，无法稳定求解线性方程（请增大正则化或移除冗余特征）")
        if pivot_row != col:
            aug[col], aug[pivot_row] = aug[pivot_row], aug[col]
        pivot_inv = 1.0 / aug[col][col]
        for r in range(col + 1, n):
            factor = aug[r][col] * pivot_inv
            if factor == 0.0:
                continue
            aug[r][col] = 0.0
            for c in range(col + 1, n + 1):
                aug[r][c] -= factor * aug[col][c]

    sol = [0.0] * n
    for i in range(n - 1, -1, -1):
        acc = aug[i][n]
        for j in range(i + 1, n):
            acc -= aug[i][j] * sol[j]
        val = acc / aug[i][i]
        if not math.isfinite(val):
            raise ValueError("线性求解结果非有限数值，请检查特征量纲或增大正则化系数")
        sol[i] = val
    return sol


# ---------------------------------------------------------------------------
# 1. 可控 K-Means++ 聚类（ml_cluster）
# ---------------------------------------------------------------------------


def _compute_silhouette_score(
    valid_df: pl.DataFrame,
    scaled_cols: list[str],
    labels_col: str,
    *,
    seed: int,
) -> tuple[float | None, bool]:
    """在有效样本（超过上限时确定性采样）上计算平均轮廓系数。"""
    n = valid_df.height
    sampled = False
    work = valid_df
    if n > _SILHOUETTE_MAX_SAMPLES:
        rng = random.Random(seed + 7919)
        chosen = sorted(rng.sample(range(n), _SILHOUETTE_MAX_SAMPLES))
        work = valid_df.gather(chosen)
        n = work.height
        sampled = True

    labels: list[int] = [int(v) for v in work[labels_col].to_list()]
    cluster_indices: dict[int, list[int]] = {}
    for idx, cid in enumerate(labels):
        cluster_indices.setdefault(cid, []).append(idx)
    if len(cluster_indices) < 2 or n < 2:
        return None, sampled

    col_vectors: list[list[float]] = [[float(v) for v in work[c].to_list()] for c in scaled_cols]
    n_features = len(col_vectors)
    points: list[tuple[float, ...]] = [tuple(col_vectors[f][i] for f in range(n_features)) for i in range(n)]

    total_sil = 0.0
    for i in range(n):
        ci = labels[i]
        same = cluster_indices[ci]
        if len(same) <= 1:
            continue
        pi = points[i]
        a_sum = 0.0
        for j in same:
            if j != i:
                a_sum += math.dist(pi, points[j])
        a_i = a_sum / (len(same) - 1)

        b_i = math.inf
        for other_cid, members in cluster_indices.items():
            if other_cid == ci:
                continue
            avg_d = sum(math.dist(pi, points[j]) for j in members) / len(members)
            if avg_d < b_i:
                b_i = avg_d

        denom = max(a_i, b_i)
        if denom > 0.0:
            total_sil += (b_i - a_i) / denom
    return total_sil / n, sampled


def _apply_ml_cluster(
    config: MlClusterConfig,
    view: View,
    *,
    grouped: bool,
    schema_only: bool,
) -> MlOpOutput:
    frame = view.frame
    features = list(config.feature_columns)
    for col in features:
        if col not in view.measures or not frame.schema[col].is_numeric():
            raise ValueError(f"聚类特征列必须为获批数值度量：{col}")

    out_col = config.output_column
    dist_col = "centroid_distance" if out_col == "cluster_id" else f"{out_col}_centroid_distance"
    public_width = len(view.dimensions) + len(view.measures)
    _ensure_new_columns(set(frame.columns), [out_col, dist_col], public_width=public_width)

    new_dims = (*view.dimensions, out_col)
    new_measures = view.measures | {dist_col}
    base_notice = (
        "模型局限提示：K-Means++ 假设特征空间簇近似球形且对异常值与预设簇数 k 敏感，"
        "聚类结果仅反映统计特征相似性，不代表因果分类或业务定性结论。"
    )

    if schema_only:
        out_frame = frame.clear().with_columns(
            pl.lit(None, dtype=pl.Int64).alias(out_col),
            pl.lit(None, dtype=pl.Float64).alias(dist_col),
        )
        evaluation: dict[str, Any] = {
            "operator": "ml_cluster",
            "k": config.k,
            "n_samples": 0,
            "dropped_null_rows": 0,
            "standardized": config.standardize,
            "iterations": 0,
            "converged": False,
            "inertia": 0.0,
            "silhouette_score": None,
            "cluster_sizes": {str(c): 0 for c in range(config.k)},
            "limitation_notice": base_notice,
        }
        return MlOpOutput(
            view=_wrap_row_preserving_view(view, out_frame, dimensions=new_dims, measures=new_measures),
            grouped=grouped,
            notes=format_ml_evaluation_notes(evaluation),
            evaluation=evaluation,
        )

    indexed = frame.with_row_index("_ml_row_idx")
    valid_exprs = [pl.col(c).cast(pl.Float64).is_not_null() & pl.col(c).cast(pl.Float64).is_finite() for c in features]
    valid_mask = pl.all_horizontal(valid_exprs)
    valid_raw = indexed.filter(valid_mask).select("_ml_row_idx", *(pl.col(c).cast(pl.Float64) for c in features))
    n_total = frame.height
    n_valid = valid_raw.height
    if n_valid < config.k:
        raise ValueError(f"有效样本数（{n_valid}）少于聚类数 k={config.k}，无法执行聚类")

    scaled_cols = [f"_s_{i}" for i in range(len(features))]
    if config.standardize:
        stats_row = valid_raw.select(
            *(pl.col(c).mean().alias(f"m_{i}") for i, c in enumerate(features)),
            *(pl.col(c).std(ddof=0).alias(f"s_{i}") for i, c in enumerate(features)),
        )
        scale_exprs: list[pl.Expr] = []
        for i, c in enumerate(features):
            mean_val = float(stats_row[f"m_{i}"].item())
            std_val = float(stats_row[f"s_{i}"].item())
            if std_val > 0.0 and math.isfinite(std_val):
                scale_exprs.append(((pl.col(c) - mean_val) / std_val).alias(scaled_cols[i]))
            else:
                scale_exprs.append(pl.lit(0.0, dtype=pl.Float64).alias(scaled_cols[i]))
        work = valid_raw.select("_ml_row_idx", *scale_exprs)
    else:
        work = valid_raw.select("_ml_row_idx", *(pl.col(c).alias(scaled_cols[i]) for i, c in enumerate(features)))

    def _point_at(pos: int) -> list[float]:
        row = work.slice(pos, 1)
        return [float(row[sc].item()) for sc in scaled_cols]

    def _sq_dist_expr(center: list[float]) -> pl.Expr:
        expr: pl.Expr = (pl.col(scaled_cols[0]) - center[0]).pow(2)
        for j in range(1, len(scaled_cols)):
            expr = expr + (pl.col(scaled_cols[j]) - center[j]).pow(2)
        return expr

    # 确定性 K-Means++ 初始化（向量化距离计算 + search_sorted 概率采样）
    rng = random.Random(config.seed)
    chosen_indices: list[int] = [rng.randrange(n_valid)]
    chosen_set: set[int] = {chosen_indices[0]}
    centroids: list[list[float]] = [_point_at(chosen_indices[0])]
    min_d2_series: pl.Series = work.select(_sq_dist_expr(centroids[0]).alias("_d2"))["_d2"]

    for _ in range(1, config.k):
        total_d2 = float(min_d2_series.sum())
        if total_d2 <= 0.0 or not math.isfinite(total_d2):
            next_idx = next((idx for idx in range(n_valid) if idx not in chosen_set), 0)
        else:
            target = rng.random() * total_d2
            cum = min_d2_series.cum_sum()
            cand = int(cum.search_sorted(target, side="left"))
            next_idx = min(cand, n_valid - 1)
            if next_idx in chosen_set:
                next_idx = next((idx for idx in range(n_valid) if idx not in chosen_set), next_idx)
        chosen_indices.append(next_idx)
        chosen_set.add(next_idx)
        new_center = _point_at(next_idx)
        centroids.append(new_center)
        new_d2 = work.select(_sq_dist_expr(new_center).alias("_d2"))["_d2"]
        min_d2_series = pl.DataFrame({"a": min_d2_series, "b": new_d2}).select(pl.min_horizontal("a", "b").alias("_m"))[
            "_m"
        ]

    # Lloyd 迭代（纯 Polars 向量化距离矩阵 + group_by 均值更新）
    prev_assign: pl.Series | None = None
    iterations_done = 0
    converged = False
    for it in range(1, config.max_iter + 1):
        iterations_done = it
        d2_cols = [f"_d2_{j}" for j in range(config.k)]
        d2_exprs = [_sq_dist_expr(centroids[j]).alias(d2_cols[j]) for j in range(config.k)]
        step_df = work.with_columns(d2_exprs).with_columns(
            pl.concat_list(d2_cols).list.arg_min().cast(pl.Int64).alias("_cluster"),
            pl.min_horizontal(d2_cols).alias("_min_d2"),
        )
        curr_assign = step_df["_cluster"]
        if prev_assign is not None and curr_assign.equals(prev_assign):
            converged = True
            break
        prev_assign = curr_assign

        grouped_centers = step_df.group_by("_cluster").agg(*(pl.col(sc).mean().alias(sc) for sc in scaled_cols))
        present_clusters = [int(v) for v in grouped_centers["_cluster"].to_list()]
        center_map: dict[int, list[float]] = {}
        col_lists = {sc: [float(v) for v in grouped_centers[sc].to_list()] for sc in scaled_cols}
        for row_i, cid in enumerate(present_clusters):
            center_map[cid] = [col_lists[sc][row_i] for sc in scaled_cols]

        new_centroids: list[list[float]] = []
        farthest_order: list[int] | None = None
        farthest_ptr = 0
        for j in range(config.k):
            if j in center_map:
                new_centroids.append(center_map[j])
            else:
                if farthest_order is None:
                    farthest_order = step_df.with_row_index("_pos").sort("_min_d2", descending=True)["_pos"].to_list()
                pick_pos = int(farthest_order[min(farthest_ptr, n_valid - 1)])
                farthest_ptr += 1
                new_centroids.append(_point_at(pick_pos))
        centroids = new_centroids

    # 最终使用收敛质心计算精确归属与质心距离
    final_d2_cols = [f"_d2_{j}" for j in range(config.k)]
    final_valid = work.with_columns(
        [_sq_dist_expr(centroids[j]).alias(final_d2_cols[j]) for j in range(config.k)]
    ).with_columns(
        pl.concat_list(final_d2_cols).list.arg_min().cast(pl.Int64).alias(out_col),
        pl.min_horizontal(final_d2_cols).alias("_min_d2"),
    )
    final_valid = final_valid.with_columns(
        _sanitize_float(pl.col("_min_d2").clip(lower_bound=0.0).sqrt()).alias(dist_col)
    )

    inertia = float(final_valid["_min_d2"].sum())
    size_counts = final_valid.group_by(out_col).len()
    size_map = dict(
        zip(
            (int(v) for v in size_counts[out_col].to_list()),
            (int(v) for v in size_counts["len"].to_list()),
            strict=True,
        )
    )
    cluster_sizes = {str(c): size_map.get(c, 0) for c in range(config.k)}

    silhouette, sil_sampled = _compute_silhouette_score(final_valid, scaled_cols, out_col, seed=config.seed)

    notices = [base_notice]
    if n_valid < 30:
        notices.append(f"小样本警示（有效样本 n={n_valid} < 30），聚类中心与轮廓系数波动较大。")
    if n_total > n_valid:
        notices.append(f"存在 {n_total - n_valid} 行缺失或非有限特征值，已置空聚类结果且未参与拟合。")
    if sil_sampled:
        notices.append(f"轮廓系数基于固定种子抽样的 {_SILHOUETTE_MAX_SAMPLES} 条样本估计。")
    limitation_notice = " ".join(notices)

    out_frame = indexed.join(
        final_valid.select("_ml_row_idx", out_col, dist_col),
        on="_ml_row_idx",
        how="left",
        maintain_order="left",
    ).drop("_ml_row_idx")
    evaluation = {
        "operator": "ml_cluster",
        "k": config.k,
        "n_samples": n_valid,
        "dropped_null_rows": n_total - n_valid,
        "standardized": config.standardize,
        "iterations": iterations_done,
        "converged": converged,
        "inertia": round(inertia, 6),
        "silhouette_score": round(silhouette, 6) if silhouette is not None else None,
        "cluster_sizes": cluster_sizes,
        "limitation_notice": limitation_notice,
    }
    return MlOpOutput(
        view=_wrap_row_preserving_view(view, out_frame, dimensions=new_dims, measures=new_measures),
        grouped=grouped,
        notes=format_ml_evaluation_notes(evaluation),
        evaluation=evaluation,
    )


# ---------------------------------------------------------------------------
# 2. 受控回归与二分类（ml_supervised）
# ---------------------------------------------------------------------------


def _linear_predictor_expr(scaled_cols: list[str], weights: list[float]) -> pl.Expr:
    expr: pl.Expr = pl.lit(weights[0], dtype=pl.Float64)
    for j, col in enumerate(scaled_cols, start=1):
        expr = expr + pl.col(col) * weights[j]
    return expr


def _fit_ridge_ols(train_df: pl.DataFrame, scaled_cols: list[str], regularization: float) -> list[float]:
    """纯 Polars 计算正规方程 X^T X 与 X^T y，再用列主元高斯消元求解岭回归/OLS。"""
    p = len(scaled_cols)
    d = p + 1
    exprs: list[pl.Expr] = [pl.len().cast(pl.Float64).alias("a_0_0"), pl.col("_y").sum().alias("b_0")]
    for j in range(1, d):
        cj = pl.col(scaled_cols[j - 1])
        exprs.append(cj.sum().alias(f"a_0_{j}"))
        exprs.append((cj * pl.col("_y")).sum().alias(f"b_{j}"))
    for i in range(1, d):
        ci = pl.col(scaled_cols[i - 1])
        for j in range(i, d):
            cj = pl.col(scaled_cols[j - 1])
            exprs.append((ci * cj).sum().alias(f"a_{i}_{j}"))

    agg = train_df.select(exprs)
    matrix = [[0.0] * d for _ in range(d)]
    rhs = [float(agg[f"b_{i}"].item()) for i in range(d)]
    matrix[0][0] = float(agg["a_0_0"].item())
    for j in range(1, d):
        v = float(agg[f"a_0_{j}"].item())
        matrix[0][j] = v
        matrix[j][0] = v
    for i in range(1, d):
        for j in range(i, d):
            v = float(agg[f"a_{i}_{j}"].item())
            matrix[i][j] = v
            matrix[j][i] = v
        matrix[i][i] += regularization
    return _solve_linear_system(matrix, rhs)


def _logistic_loss(df: pl.DataFrame, scaled_cols: list[str], weights: list[float], regularization: float) -> float:
    z = _linear_predictor_expr(scaled_cols, weights).clip(-30.0, 30.0)
    # 数值稳定 softplus(z) = log1p(exp(-|z|)) + max(z, 0)
    softplus = ((-z.abs()).exp().log1p()) + pl.when(z > 0.0).then(z).otherwise(0.0)
    nll = float(df.select((softplus - pl.col("_y") * z).sum().alias("loss"))["loss"].item())
    penalty = 0.5 * regularization * sum(w * w for w in weights[1:])
    return nll + penalty


def _fit_l2_logistic(
    train_df: pl.DataFrame,
    scaled_cols: list[str],
    regularization: float,
    *,
    max_iter: int = 50,
) -> list[float]:
    """基于 Polars 向量化梯度/Hessian 与回溯线搜索的 IRLS / Newton-Raphson L2 逻辑回归。"""
    p = len(scaled_cols)
    d = p + 1
    y_mean = float(train_df.select(pl.col("_y").mean().alias("m"))["m"].item())
    y_clamped = min(max(y_mean, 1e-4), 1.0 - 1e-4)
    weights = [math.log(y_clamped / (1.0 - y_clamped)), *([0.0] * p)]
    hess_jitter = max(regularization, 1e-8)

    current_loss = _logistic_loss(train_df, scaled_cols, weights, regularization)
    for _ in range(max_iter):
        z_expr = _linear_predictor_expr(scaled_cols, weights).clip(-30.0, 30.0)
        p_expr = 1.0 / (1.0 + (-z_expr).exp())
        w_expr = (p_expr * (1.0 - p_expr)).clip(lower_bound=1e-9)
        r_expr = p_expr - pl.col("_y")

        work = train_df.with_columns(r_expr.alias("_r"), w_expr.alias("_wt"))
        exprs: list[pl.Expr] = [
            pl.col("_r").sum().alias("g_0"),
            pl.col("_wt").sum().alias("h_0_0"),
        ]
        for j in range(1, d):
            cj = pl.col(scaled_cols[j - 1])
            exprs.append((pl.col("_r") * cj).sum().alias(f"g_{j}"))
            exprs.append((pl.col("_wt") * cj).sum().alias(f"h_0_{j}"))
        for i in range(1, d):
            ci = pl.col(scaled_cols[i - 1])
            for j in range(i, d):
                cj = pl.col(scaled_cols[j - 1])
                exprs.append((pl.col("_wt") * ci * cj).sum().alias(f"h_{i}_{j}"))

        agg = work.select(exprs)
        grad = [float(agg[f"g_{i}"].item()) for i in range(d)]
        for j in range(1, d):
            grad[j] += regularization * weights[j]

        hess = [[0.0] * d for _ in range(d)]
        hess[0][0] = float(agg["h_0_0"].item()) + 1e-10
        for j in range(1, d):
            v = float(agg[f"h_0_{j}"].item())
            hess[0][j] = v
            hess[j][0] = v
        for i in range(1, d):
            for j in range(i, d):
                v = float(agg[f"h_{i}_{j}"].item())
                hess[i][j] = v
                hess[j][i] = v
            hess[i][i] += hess_jitter

        delta = _solve_linear_system(hess, grad)

        step_size = 1.0
        accepted = False
        for _ls in range(20):
            cand = [weights[i] - step_size * delta[i] for i in range(d)]
            cand_loss = _logistic_loss(train_df, scaled_cols, cand, regularization)
            if math.isfinite(cand_loss) and cand_loss <= current_loss + 1e-12:
                max_change = max(abs(cand[i] - weights[i]) for i in range(d))
                weights = cand
                current_loss = cand_loss
                accepted = True
                if max_change < 1e-7:
                    return weights
                break
            step_size *= 0.5
        if not accepted:
            break
    return weights


def _stratified_or_shuffled_split(
    y_values: list[float],
    *,
    task_kind: Literal["regression", "binary_classification"],
    test_ratio: float,
    seed: int,
) -> tuple[list[int], list[int]]:
    n = len(y_values)
    n_test = max(1, min(n - 2, round(n * test_ratio)))
    rng = random.Random(seed)
    if task_kind == "binary_classification":
        idx_0 = [i for i, v in enumerate(y_values) if v < 0.5]
        idx_1 = [i for i, v in enumerate(y_values) if v >= 0.5]
        if not idx_0 or not idx_1:
            raise ValueError("二分类样本必须同时包含正负两类（0 与 1）")
        rng.shuffle(idx_0)
        rng.shuffle(idx_1)
        if len(idx_0) >= 2 and len(idx_1) >= 2 and n_test >= 2:
            t0 = max(1, min(len(idx_0) - 1, round(len(idx_0) * test_ratio)))
            t1 = max(1, min(len(idx_1) - 1, n_test - t0))
            test_idx = sorted(idx_0[:t0] + idx_1[:t1])
            train_idx = sorted(idx_0[t0:] + idx_1[t1:])
            return train_idx, test_idx
        # 极不平衡小样本：保证训练集两类至少各留 1 条
        train_seed = [idx_0[0], idx_1[0]]
        pool = idx_0[1:] + idx_1[1:]
        rng.shuffle(pool)
        actual_test = min(n_test, len(pool))
        test_idx = sorted(pool[:actual_test])
        train_idx = sorted(train_seed + pool[actual_test:])
        return train_idx, test_idx

    indices = list(range(n))
    rng.shuffle(indices)
    test_idx = sorted(indices[:n_test])
    train_idx = sorted(indices[n_test:])
    return train_idx, test_idx


def _compute_permutation_importance(
    eval_df: pl.DataFrame,
    features: list[str],
    scaled_cols: list[str],
    weights: list[float],
    *,
    task_kind: Literal["regression", "binary_classification"],
    seed: int,
    n_repeats: int = 5,
) -> dict[str, float]:
    n = eval_df.height
    if n < 2:
        return dict.fromkeys(features, 0.0)

    def _eval_loss(df: pl.DataFrame) -> float:
        if task_kind == "regression":
            pred = _linear_predictor_expr(scaled_cols, weights)
            mse = float(df.select((pl.col("_y") - pred).pow(2).mean().alias("m"))["m"].item())
            return math.sqrt(max(0.0, mse))
        z = _linear_predictor_expr(scaled_cols, weights).clip(-30.0, 30.0)
        softplus = ((-z.abs()).exp().log1p()) + pl.when(z > 0.0).then(z).otherwise(0.0)
        return float(df.select((softplus - pl.col("_y") * z).mean().alias("l"))["l"].item())

    base_loss = _eval_loss(eval_df)
    rng = random.Random(seed + 10007)
    raw_imp: dict[str, float] = {}
    for feat, scol in zip(features, scaled_cols, strict=True):
        deltas: list[float] = []
        base_order = list(range(n))
        for _ in range(n_repeats):
            perm = list(base_order)
            if n == 2:
                perm = [1, 0]
            else:
                rng.shuffle(perm)
                if perm == base_order:
                    perm = [*perm[1:], perm[0]]
            shuffled_col = eval_df[scol].gather(perm)
            permuted_df = eval_df.with_columns(shuffled_col.alias(scol))
            deltas.append(_eval_loss(permuted_df) - base_loss)
        raw_imp[feat] = round(sum(deltas) / len(deltas), 6)

    return dict(sorted(raw_imp.items(), key=lambda kv: (-kv[1], kv[0])))


def _apply_ml_supervised(
    config: MlSupervisedConfig,
    view: View,
    *,
    grouped: bool,
    schema_only: bool,
) -> MlOpOutput:
    frame = view.frame
    features = list(config.feature_columns)
    for col in features:
        if col not in view.measures or not frame.schema[col].is_numeric():
            raise ValueError(f"特征列必须为获批数值度量：{col}")

    target_col = config.target_column
    allowed_cols = set(view.dimensions) | view.measures
    if target_col not in allowed_cols:
        raise ValueError(f"目标列不在可用列范围内：{target_col}")
    target_dtype = frame.schema[target_col]
    if config.task_kind == "regression":
        if target_col not in view.measures or not target_dtype.is_numeric():
            raise ValueError(f"回归目标列必须为获批数值度量：{target_col}")
    elif not (target_dtype.is_numeric() or target_dtype == pl.Boolean):
        raise ValueError(f"二分类目标列必须为 0/1 数值列或布尔列：{target_col}")

    pred_col = config.prediction_column
    if config.task_kind == "regression":
        aux_col = "residual" if pred_col == "predicted_value" else f"{pred_col}_residual"
        pred_dtype: pl.DataType = pl.Float64()
    else:
        aux_col = "predicted_probability" if pred_col == "predicted_value" else f"{pred_col}_probability"
        pred_dtype = pl.Int64()

    public_width = len(view.dimensions) + len(view.measures)
    _ensure_new_columns(set(frame.columns), [pred_col, aux_col], public_width=public_width)
    new_measures = view.measures | {pred_col, aux_col}

    base_notice = (
        "模型局限提示：受控线性/逻辑回归模型假设特征与目标呈线性可加关系，"
        "预测相关性不代表因果关系；对训练分布之外的外推预测与样本偏差敏感，请结合业务复核。"
    )

    if schema_only:
        out_frame = frame.clear().with_columns(
            pl.lit(None, dtype=pred_dtype).alias(pred_col),
            pl.lit(None, dtype=pl.Float64).alias(aux_col),
        )
        evaluation: dict[str, Any] = {
            "operator": "ml_supervised",
            "task_kind": config.task_kind,
            "n_samples": 0,
            "train_size": 0,
            "test_size": 0,
            "dropped_null_rows": 0,
            "regularization": config.regularization,
            "feature_importance": dict.fromkeys(features, 0.0),
            "limitation_notice": base_notice,
        }
        if config.task_kind == "regression":
            evaluation.update({"r2": 0.0, "rmse": 0.0, "mae": 0.0})
        else:
            evaluation.update({"accuracy": 0.0, "precision": 0.0, "recall": 0.0, "f1": 0.0})
        return MlOpOutput(
            view=_wrap_row_preserving_view(view, out_frame, dimensions=view.dimensions, measures=new_measures),
            grouped=grouped,
            notes=format_ml_evaluation_notes(evaluation),
            evaluation=evaluation,
        )

    indexed = frame.with_row_index("_ml_row_idx")
    y_cast = pl.col(target_col).cast(pl.Float64)
    feat_valid = [pl.col(c).cast(pl.Float64).is_not_null() & pl.col(c).cast(pl.Float64).is_finite() for c in features]
    y_valid = y_cast.is_not_null() & y_cast.is_finite()
    valid_raw = indexed.filter(pl.all_horizontal(*feat_valid, y_valid)).select(
        "_ml_row_idx",
        *(pl.col(c).cast(pl.Float64) for c in features),
        y_cast.alias("_y"),
    )
    n_total = frame.height
    n_valid = valid_raw.height
    if n_valid < 5:
        raise ValueError(f"有效样本数不足（当前 {n_valid} 条，至少需要 5 条以划分训练集与留出集）")

    if config.task_kind == "binary_classification":
        has_invalid_label = valid_raw.select((~pl.col("_y").is_in([0.0, 1.0])).any()).item()
        if has_invalid_label:
            raise ValueError("二分类目标列仅允许取 0 / 1 或布尔值")

    y_list = [float(v) for v in valid_raw["_y"].to_list()]
    train_idx, test_idx = _stratified_or_shuffled_split(
        y_list,
        task_kind=config.task_kind,
        test_ratio=config.test_ratio,
        seed=config.seed,
    )
    if config.task_kind == "regression" and config.regularization == 0.0 and len(train_idx) < len(features) + 1:
        raise ValueError("无正则化线性回归要求训练样本数不少于特征数加 1")

    train_raw = valid_raw.gather(train_idx)
    test_raw = valid_raw.gather(test_idx)

    # 仅使用训练集统计量做标准化，杜绝测试集信息泄漏
    train_stats = train_raw.select(
        *(pl.col(c).mean().alias(f"m_{i}") for i, c in enumerate(features)),
        *(pl.col(c).std(ddof=0).alias(f"s_{i}") for i, c in enumerate(features)),
    )
    means = [float(train_stats[f"m_{i}"].item()) for i in range(len(features))]
    stds = [float(train_stats[f"s_{i}"].item()) for i in range(len(features))]
    scaled_cols = [f"_s_{i}" for i in range(len(features))]

    def _standardize_exprs() -> list[pl.Expr]:
        exprs: list[pl.Expr] = []
        for i, col in enumerate(features):
            if stds[i] > 0.0 and math.isfinite(stds[i]):
                exprs.append(((pl.col(col).cast(pl.Float64) - means[i]) / stds[i]).alias(scaled_cols[i]))
            else:
                exprs.append(pl.lit(0.0, dtype=pl.Float64).alias(scaled_cols[i]))
        return exprs

    train_df = train_raw.select("_ml_row_idx", "_y", *_standardize_exprs())
    test_df = test_raw.select("_ml_row_idx", "_y", *_standardize_exprs())
    valid_feat_mask = pl.all_horizontal(feat_valid)

    notices = [base_notice]
    if n_valid < 30 or len(test_idx) < 10:
        notices.append(f"小样本警示（总有效样本 n={n_valid}，留出集 {len(test_idx)} 条），留出评估指标波动较大。")
    if n_total > n_valid:
        notices.append(f"存在 {n_total - n_valid} 行缺失或非有限特征/目标值，未参与训练与留出评估。")

    if config.task_kind == "regression":
        weights = _fit_ridge_ols(train_df, scaled_cols, config.regularization)
        pred_expr_test = _linear_predictor_expr(scaled_cols, weights)
        eval_agg = test_df.select(
            (pl.col("_y") - pred_expr_test).abs().mean().alias("mae"),
            (pl.col("_y") - pred_expr_test).pow(2).mean().alias("mse"),
            (pl.col("_y") - pred_expr_test).pow(2).sum().alias("ss_res"),
            (pl.col("_y") - pl.col("_y").mean()).pow(2).sum().alias("ss_tot"),
        )
        mae = float(eval_agg["mae"].item())
        rmse = math.sqrt(max(0.0, float(eval_agg["mse"].item())))
        ss_res = float(eval_agg["ss_res"].item())
        ss_tot = float(eval_agg["ss_tot"].item())
        r2 = (1.0 - ss_res / ss_tot) if ss_tot > 0.0 else (1.0 if ss_res <= 1e-12 else 0.0)

        # 换算回原特征量纲的系数便于业务解读
        raw_coefs: dict[str, float] = {}
        raw_intercept = weights[0]
        for i, col in enumerate(features):
            if stds[i] > 0.0 and math.isfinite(stds[i]):
                coef = weights[i + 1] / stds[i]
                raw_coefs[col] = round(coef, 6)
                raw_intercept -= coef * means[i]
            else:
                raw_coefs[col] = 0.0

        eval_for_imp = test_df if test_df.height >= 2 else train_df
        if test_df.height < 2:
            notices.append("留出样本少于 2 条，置换特征重要性已退化为在训练集上估计。")
        feat_imp = _compute_permutation_importance(
            eval_for_imp,
            features,
            scaled_cols,
            weights,
            task_kind="regression",
            seed=config.seed,
        )

        # 全表预测与残差（特征完整即预测；目标非空则算残差）
        work_all = indexed.with_columns(*_standardize_exprs())
        pred_all = _sanitize_float(
            pl.when(valid_feat_mask)
            .then(_linear_predictor_expr(scaled_cols, weights))
            .otherwise(pl.lit(None, dtype=pl.Float64))
        )
        resid_all = _sanitize_float(
            pl.when(valid_feat_mask & y_valid)
            .then(y_cast - _linear_predictor_expr(scaled_cols, weights))
            .otherwise(pl.lit(None, dtype=pl.Float64))
        )
        out_frame = work_all.with_columns(pred_all.alias(pred_col), resid_all.alias(aux_col)).drop(
            "_ml_row_idx", *scaled_cols
        )
        evaluation = {
            "operator": "ml_supervised",
            "task_kind": "regression",
            "n_samples": n_valid,
            "train_size": len(train_idx),
            "test_size": len(test_idx),
            "dropped_null_rows": n_total - n_valid,
            "regularization": config.regularization,
            "r2": round(r2, 6),
            "rmse": round(rmse, 6),
            "mae": round(mae, 6),
            "intercept": round(raw_intercept, 6),
            "coefficients": raw_coefs,
            "feature_importance": feat_imp,
            "limitation_notice": " ".join(notices),
        }
    else:
        weights = _fit_l2_logistic(train_df, scaled_cols, config.regularization)
        z_test = _linear_predictor_expr(scaled_cols, weights).clip(-30.0, 30.0)
        p_test = 1.0 / (1.0 + (-z_test).exp())
        pred_cls = (p_test >= 0.5).cast(pl.Int64)
        y_cls = (pl.col("_y") >= 0.5).cast(pl.Int64)
        cm = test_df.select(
            ((pred_cls == 1) & (y_cls == 1)).sum().alias("tp"),
            ((pred_cls == 1) & (y_cls == 0)).sum().alias("fp"),
            ((pred_cls == 0) & (y_cls == 0)).sum().alias("tn"),
            ((pred_cls == 0) & (y_cls == 1)).sum().alias("fn"),
        )
        tp = int(cm["tp"].item())
        fp = int(cm["fp"].item())
        tn = int(cm["tn"].item())
        fn = int(cm["fn"].item())
        total_eval = tp + fp + tn + fn
        accuracy = (tp + tn) / total_eval if total_eval > 0 else 0.0
        precision = tp / (tp + fp) if (tp + fp) > 0 else 0.0
        recall = tp / (tp + fn) if (tp + fn) > 0 else 0.0
        f1 = (2.0 * precision * recall / (precision + recall)) if (precision + recall) > 0.0 else 0.0

        eval_for_imp = test_df if test_df.height >= 2 else train_df
        if test_df.height < 2:
            notices.append("留出样本少于 2 条，置换特征重要性已退化为在训练集上估计。")
        feat_imp = _compute_permutation_importance(
            eval_for_imp,
            features,
            scaled_cols,
            weights,
            task_kind="binary_classification",
            seed=config.seed,
        )

        work_all = indexed.with_columns(*_standardize_exprs())
        z_all = _linear_predictor_expr(scaled_cols, weights).clip(-30.0, 30.0)
        prob_expr = 1.0 / (1.0 + (-z_all).exp())
        prob_all = _sanitize_float(pl.when(valid_feat_mask).then(prob_expr).otherwise(pl.lit(None, dtype=pl.Float64)))
        cls_all = (
            pl.when(valid_feat_mask).then((prob_expr >= 0.5).cast(pl.Int64)).otherwise(pl.lit(None, dtype=pl.Int64))
        )
        out_frame = work_all.with_columns(cls_all.alias(pred_col), prob_all.alias(aux_col)).drop(
            "_ml_row_idx", *scaled_cols
        )
        evaluation = {
            "operator": "ml_supervised",
            "task_kind": "binary_classification",
            "n_samples": n_valid,
            "train_size": len(train_idx),
            "test_size": len(test_idx),
            "dropped_null_rows": n_total - n_valid,
            "regularization": config.regularization,
            "accuracy": round(accuracy, 6),
            "precision": round(precision, 6),
            "recall": round(recall, 6),
            "f1": round(f1, 6),
            "feature_importance": feat_imp,
            "limitation_notice": " ".join(notices),
        }

    return MlOpOutput(
        view=_wrap_row_preserving_view(view, out_frame, dimensions=view.dimensions, measures=new_measures),
        grouped=grouped,
        notes=format_ml_evaluation_notes(evaluation),
        evaluation=evaluation,
    )


# ---------------------------------------------------------------------------
# 3. 异常检测（anomaly_detect，100% 纯 Polars 向量化）
# ---------------------------------------------------------------------------


def _apply_anomaly_detect(
    config: AnomalyDetectConfig,
    view: View,
    *,
    grouped: bool,
    schema_only: bool,
) -> MlOpOutput:
    frame = view.frame
    val_col = config.value_column
    group_by = list(config.group_by)
    if val_col not in view.measures or not frame.schema[val_col].is_numeric():
        raise ValueError(f"异常检测数值列必须为获批数值度量：{val_col}")
    if not set(group_by) <= set(view.dimensions):
        raise ValueError("异常检测分组列必须为获批维度列")

    score_col = config.output_score_column
    flag_col = config.output_flag_column
    public_width = len(view.dimensions) + len(view.measures)
    _ensure_new_columns(set(frame.columns), [score_col, flag_col], public_width=public_width)

    new_dims = (*view.dimensions, flag_col)
    new_measures = view.measures | {score_col}
    base_notice = (
        f"模型局限提示：统计异常检测（{config.method}，阈值 {config.threshold:g}）仅识别分布极端值，"
        "不直接等同于业务错误或舞弊，处置前须结合业务背景核查。"
    )

    if schema_only:
        out_frame = frame.clear().with_columns(
            pl.lit(None, dtype=pl.Float64).alias(score_col),
            pl.lit(None, dtype=pl.Boolean).alias(flag_col),
        )
        evaluation: dict[str, Any] = {
            "operator": "anomaly_detect",
            "method": config.method,
            "threshold": config.threshold,
            "group_by": group_by,
            "total_rows": 0,
            "valid_rows": 0,
            "anomaly_count": 0,
            "anomaly_ratio": 0.0,
            "limitation_notice": base_notice,
        }
        return MlOpOutput(
            view=_wrap_row_preserving_view(view, out_frame, dimensions=new_dims, measures=new_measures),
            grouped=grouped,
            notes=format_ml_evaluation_notes(evaluation),
            evaluation=evaluation,
        )

    val = pl.col(val_col).cast(pl.Float64)
    clean = pl.when(val.is_not_null() & val.is_finite()).then(val).otherwise(pl.lit(None, dtype=pl.Float64))
    lf = frame.lazy().with_columns(clean.alias("_ad_val"))

    if config.method == "zscore":
        lf = lf.with_columns(
            _over(pl.col("_ad_val").mean(), group_by).alias("_ad_mean"),
            _over(pl.col("_ad_val").std(ddof=1), group_by).alias("_ad_std"),
        )
        score_expr = _sanitize_float(
            pl.when(pl.col("_ad_val").is_null())
            .then(pl.lit(None, dtype=pl.Float64))
            .when(pl.col("_ad_std").is_not_null() & (pl.col("_ad_std") > 0.0))
            .then((pl.col("_ad_val") - pl.col("_ad_mean")).abs() / pl.col("_ad_std"))
            .otherwise(pl.lit(0.0, dtype=pl.Float64))
        )
        tmp_cols = ["_ad_val", "_ad_mean", "_ad_std"]
    elif config.method == "mad_z":
        lf = lf.with_columns(_over(pl.col("_ad_val").median(), group_by).alias("_ad_med"))
        lf = lf.with_columns((pl.col("_ad_val") - pl.col("_ad_med")).abs().alias("_ad_dev"))
        lf = lf.with_columns(
            _over(pl.col("_ad_dev").median(), group_by).alias("_ad_mad"),
            _over(pl.col("_ad_dev").mean(), group_by).alias("_ad_mean_ad"),
        )
        score_expr = _sanitize_float(
            pl.when(pl.col("_ad_val").is_null())
            .then(pl.lit(None, dtype=pl.Float64))
            .when(pl.col("_ad_mad").is_not_null() & (pl.col("_ad_mad") > 0.0))
            .then((_MAD_SCALE * pl.col("_ad_dev")) / pl.col("_ad_mad"))
            .when(pl.col("_ad_mean_ad").is_not_null() & (pl.col("_ad_mean_ad") > 0.0))
            .then(pl.col("_ad_dev") / (_MEAN_AD_SCALE * pl.col("_ad_mean_ad")))
            .otherwise(pl.lit(0.0, dtype=pl.Float64))
        )
        tmp_cols = ["_ad_val", "_ad_med", "_ad_dev", "_ad_mad", "_ad_mean_ad"]
    else:  # iqr
        lf = lf.with_columns(
            _over(pl.col("_ad_val").quantile(0.25, interpolation="linear"), group_by).alias("_ad_q1"),
            _over(pl.col("_ad_val").quantile(0.75, interpolation="linear"), group_by).alias("_ad_q3"),
        )
        lf = lf.with_columns(
            (pl.col("_ad_q3") - pl.col("_ad_q1")).alias("_ad_iqr"),
            _over((pl.col("_ad_val") - pl.col("_ad_q1")).abs().mean(), group_by).alias("_ad_mean_ad"),
        )
        iqr_dist = pl.max_horizontal(
            pl.lit(0.0, dtype=pl.Float64),
            (pl.col("_ad_q1") - pl.col("_ad_val")) / pl.col("_ad_iqr"),
            (pl.col("_ad_val") - pl.col("_ad_q3")) / pl.col("_ad_iqr"),
        )
        score_expr = _sanitize_float(
            pl.when(pl.col("_ad_val").is_null())
            .then(pl.lit(None, dtype=pl.Float64))
            .when(pl.col("_ad_iqr").is_not_null() & (pl.col("_ad_iqr") > 0.0))
            .then(iqr_dist)
            .when(pl.col("_ad_val") == pl.col("_ad_q1"))
            .then(pl.lit(0.0, dtype=pl.Float64))
            .when(pl.col("_ad_mean_ad").is_not_null() & (pl.col("_ad_mean_ad") > 0.0))
            .then((pl.col("_ad_val") - pl.col("_ad_q1")).abs() / pl.col("_ad_mean_ad"))
            .otherwise(pl.lit(0.0, dtype=pl.Float64))
        )
        tmp_cols = ["_ad_val", "_ad_q1", "_ad_q3", "_ad_iqr", "_ad_mean_ad"]

    flag_expr = (
        pl.when(pl.col(score_col).is_not_null()).then(pl.col(score_col) > config.threshold).otherwise(pl.lit(False))
    )
    out_frame = (
        lf.with_columns(score_expr.alias(score_col)).with_columns(flag_expr.alias(flag_col)).drop(tmp_cols).collect()
    )

    stats = out_frame.select(
        pl.len().cast(pl.Int64).alias("total"),
        pl.col(score_col).is_not_null().sum().cast(pl.Int64).alias("valid"),
        pl.col(flag_col).sum().cast(pl.Int64).alias("anomalies"),
    )
    total_rows = int(stats["total"].item())
    valid_rows = int(stats["valid"].item())
    anomaly_count = int(stats["anomalies"].item())
    anomaly_ratio = (anomaly_count / valid_rows) if valid_rows > 0 else 0.0

    notices = [base_notice]
    if valid_rows < 30:
        notices.append(f"小样本警示（有效样本 n={valid_rows} < 30），统计分位数与离散度估计稳定性较低。")
    if total_rows > valid_rows:
        notices.append(f"存在 {total_rows - valid_rows} 行缺失或非有限值，已默认标记为非异常。")

    evaluation = {
        "operator": "anomaly_detect",
        "method": config.method,
        "threshold": config.threshold,
        "group_by": group_by,
        "total_rows": total_rows,
        "valid_rows": valid_rows,
        "anomaly_count": anomaly_count,
        "anomaly_ratio": round(anomaly_ratio, 6),
        "limitation_notice": " ".join(notices),
    }
    return MlOpOutput(
        view=_wrap_row_preserving_view(view, out_frame, dimensions=new_dims, measures=new_measures),
        grouped=grouped,
        notes=format_ml_evaluation_notes(evaluation),
        evaluation=evaluation,
    )


# ---------------------------------------------------------------------------
# 4. 时间序列预测（ts_forecast）
# ---------------------------------------------------------------------------


_TS_GRP_COL = "__ts_grp__"
_TS_RN_COL = "__ts_rn__"
_TS_H_COL = "__ts_h__"
_TS_TIME_COL = "__ts_time__"
_TS_VAL_COL = "__ts_val__"
_TS_IS_FC_COL = "__ts_is_fc__"
_TS_SEQ_COL = "__ts_seq__"


def _upper_median_positive_expr(diff_expr: pl.Expr, default_value: int | float | timedelta) -> pl.Expr:
    """按严格升序正差值取上中位数 diffs[len(diffs) // 2]（空集安全回退默认值），纯 Polars 向量化。"""
    pos = diff_expr.filter(diff_expr > 0).sort()
    return pos.slice(pos.len() // 2, 1).first().fill_null(default_value)


def _date_future_expr(last_col: str, step_days_col: str, is_monthly_col: str, h_col: str) -> pl.Expr:
    """在纯 Polars 表达式中生成 Date 未来时间点（按月自然日对齐月末，否则按固定步长天推进）。"""
    h = pl.col(h_col)
    monthly = pl.col(last_col).dt.offset_by(pl.format("{}mo", h))
    by_days = pl.col(last_col) + pl.duration(days=pl.col(step_days_col) * h)
    return pl.when(pl.col(is_monthly_col)).then(monthly).otherwise(by_days)


def _build_future_time_frame(
    indexed: pl.DataFrame,
    t_dtype: pl.DataType,
    horizon: int,
) -> pl.DataFrame:
    """按分组纯 Polars 向量化推演未来 1..horizon 期时间列（全程使用内部投影列名，零外部列名冲突）。"""
    horizons = pl.DataFrame({_TS_H_COL: list(range(1, horizon + 1))}, schema={_TS_H_COL: pl.Int64})

    if t_dtype == pl.Date:
        with_diff = indexed.with_columns(
            (pl.col(_TS_TIME_COL) - pl.col(_TS_TIME_COL).shift(1))
            .dt.total_days()
            .over(_TS_GRP_COL)
            .alias("__ts_diff_days__")
        )
        pos = pl.col("__ts_diff_days__").filter(pl.col("__ts_diff_days__") > 0)
        step_expr = _upper_median_positive_expr(pl.col("__ts_diff_days__"), 1).cast(pl.Int64).clip(lower_bound=1)
        meta = with_diff.group_by(_TS_GRP_COL, maintain_order=True).agg(
            pl.col(_TS_TIME_COL).last().alias("__ts_last_t__"),
            step_expr.alias("__ts_step_days__"),
            ((pos.len() > 0) & (pos.min() >= 28) & (pos.max() <= 31) & (step_expr >= 28) & (step_expr <= 31)).alias(
                "__ts_is_monthly__"
            ),
        )
        return meta.join(horizons, how="cross").select(
            _TS_GRP_COL,
            _TS_H_COL,
            _date_future_expr("__ts_last_t__", "__ts_step_days__", "__ts_is_monthly__", _TS_H_COL)
            .cast(pl.Date)
            .alias(_TS_TIME_COL),
        )

    if isinstance(t_dtype, pl.Datetime):
        default_us = 86_400_000_000
        with_diff = indexed.with_columns(
            (pl.col(_TS_TIME_COL) - pl.col(_TS_TIME_COL).shift(1))
            .dt.total_microseconds()
            .over(_TS_GRP_COL)
            .alias("__ts_diff_us__")
        )
        meta = with_diff.group_by(_TS_GRP_COL, maintain_order=True).agg(
            pl.col(_TS_TIME_COL).last().alias("__ts_last_t__"),
            _upper_median_positive_expr(pl.col("__ts_diff_us__"), default_us).cast(pl.Int64).alias("__ts_step_us__"),
        )
        return meta.join(horizons, how="cross").select(
            _TS_GRP_COL,
            _TS_H_COL,
            (
                pl.col("__ts_last_t__")
                + pl.duration(
                    microseconds=pl.when(pl.col("__ts_step_us__") > 0)
                    .then(pl.col("__ts_step_us__"))
                    .otherwise(pl.lit(default_us, dtype=pl.Int64))
                    * pl.col(_TS_H_COL)
                )
            )
            .cast(t_dtype)
            .alias(_TS_TIME_COL),
        )

    if t_dtype.is_integer():
        with_diff = indexed.with_columns(
            (pl.col(_TS_TIME_COL).cast(pl.Int64) - pl.col(_TS_TIME_COL).cast(pl.Int64).shift(1))
            .over(_TS_GRP_COL)
            .alias("__ts_diff_i__")
        )
        meta = with_diff.group_by(_TS_GRP_COL, maintain_order=True).agg(
            pl.col(_TS_TIME_COL).cast(pl.Int64).last().alias("__ts_last_t__"),
            _upper_median_positive_expr(pl.col("__ts_diff_i__"), 1)
            .cast(pl.Int64)
            .clip(lower_bound=1)
            .alias("__ts_step_i__"),
        )
        return meta.join(horizons, how="cross").select(
            _TS_GRP_COL,
            _TS_H_COL,
            (pl.col("__ts_last_t__") + pl.col("__ts_step_i__") * pl.col(_TS_H_COL)).cast(t_dtype).alias(_TS_TIME_COL),
        )

    if t_dtype.is_float():
        with_diff = indexed.with_columns(
            (pl.col(_TS_TIME_COL).cast(pl.Float64) - pl.col(_TS_TIME_COL).cast(pl.Float64).shift(1))
            .over(_TS_GRP_COL)
            .alias("__ts_diff_f__")
        )
        meta = with_diff.group_by(_TS_GRP_COL, maintain_order=True).agg(
            pl.col(_TS_TIME_COL).cast(pl.Float64).last().alias("__ts_last_t__"),
            _upper_median_positive_expr(pl.col("__ts_diff_f__"), 1.0).cast(pl.Float64).alias("__ts_step_f__"),
        )
        return meta.join(horizons, how="cross").select(
            _TS_GRP_COL,
            _TS_H_COL,
            (
                pl.col("__ts_last_t__")
                + pl.when(pl.col("__ts_step_f__") > 0.0).then(pl.col("__ts_step_f__")).otherwise(pl.lit(1.0))
                * pl.col(_TS_H_COL).cast(pl.Float64)
            )
            .cast(t_dtype)
            .alias(_TS_TIME_COL),
        )

    # 文本周期：向量化支持 YYYY-MM / YYYY-MM-DD / YYYY[-]?Q[1-4] / 通用标签
    str_col = pl.col(_TS_TIME_COL).cast(pl.String)
    parsed_ymd = (
        pl.when(str_col.str.contains(r"^\d{4}-\d{2}-\d{2}$"))
        .then(str_col.str.to_date("%Y-%m-%d", strict=False))
        .otherwise(pl.lit(None, dtype=pl.Date))
    )
    with_ymd = indexed.with_columns(
        str_col.alias("__ts_t_str__"),
        parsed_ymd.alias("__ts_ymd__"),
    ).with_columns(
        (pl.col("__ts_ymd__") - pl.col("__ts_ymd__").shift(1))
        .dt.total_days()
        .over(_TS_GRP_COL)
        .alias("__ts_ymd_diff_days__")
    )
    pos_ymd = pl.col("__ts_ymd_diff_days__").filter(pl.col("__ts_ymd_diff_days__") > 0)
    ymd_step = _upper_median_positive_expr(pl.col("__ts_ymd_diff_days__"), 1).cast(pl.Int64).clip(lower_bound=1)
    meta = with_ymd.group_by(_TS_GRP_COL, maintain_order=True).agg(
        pl.col("__ts_t_str__").last().alias("__ts_last_str__"),
        pl.col("__ts_ymd__").is_not_null().all().alias("__ts_all_ymd__"),
        pl.col("__ts_ymd__").last().alias("__ts_last_ymd__"),
        ymd_step.alias("__ts_ymd_step_days__"),
        (
            (pos_ymd.len() > 0) & (pos_ymd.min() >= 28) & (pos_ymd.max() <= 31) & (ymd_step >= 28) & (ymd_step <= 31)
        ).alias("__ts_ymd_is_monthly__"),
    )
    crossed = meta.join(horizons, how="cross")
    last_s = pl.col("__ts_last_str__")
    h = pl.col(_TS_H_COL)

    ym_y = last_s.str.extract(r"^(\d{4})-(\d{2})$", 1).cast(pl.Int64)
    ym_m = last_s.str.extract(r"^(\d{4})-(\d{2})$", 2).cast(pl.Int64)
    is_ym = ym_y.is_not_null() & ym_m.is_not_null() & (ym_m >= 1) & (ym_m <= 12)
    ym_total = ym_y * 12 + (ym_m - 1) + h
    ym_expr = pl.format(
        "{}-{}",
        (ym_total // 12).cast(pl.String).str.zfill(4),
        ((ym_total % 12) + 1).cast(pl.String).str.zfill(2),
    )

    ymd_expr = _date_future_expr(
        "__ts_last_ymd__", "__ts_ymd_step_days__", "__ts_ymd_is_monthly__", _TS_H_COL
    ).dt.strftime("%Y-%m-%d")

    q_y = last_s.str.extract(r"^(\d{4})(-?)Q([1-4])$", 1).cast(pl.Int64)
    q_sep = last_s.str.extract(r"^(\d{4})(-?)Q([1-4])$", 2)
    q_num = last_s.str.extract(r"^(\d{4})(-?)Q([1-4])$", 3).cast(pl.Int64)
    is_q = q_y.is_not_null() & q_num.is_not_null()
    q_total = q_y * 4 + (q_num - 1) + h
    q_expr = pl.format(
        "{}{}Q{}",
        (q_total // 4).cast(pl.String).str.zfill(4),
        q_sep.fill_null(""),
        ((q_total % 4) + 1).cast(pl.String),
    )

    fallback_expr = pl.format("{}+t{}", last_s, h)
    future_str = (
        pl.when(is_ym)
        .then(ym_expr)
        .when(pl.col("__ts_all_ymd__") & pl.col("__ts_last_ymd__").is_not_null())
        .then(ymd_expr)
        .when(is_q)
        .then(q_expr)
        .otherwise(fallback_expr)
    )
    return crossed.select(_TS_GRP_COL, _TS_H_COL, future_str.cast(t_dtype).alias(_TS_TIME_COL))


def _run_holt_linear_duckdb(
    indexed: pl.DataFrame,
    *,
    alpha: float,
    beta: float,
) -> tuple[pl.DataFrame, pl.DataFrame]:
    """使用 DuckDB 向量化 WITH RECURSIVE SQL 执行多分组 Holt 线性平滑与独立滚动回测（零 Python 逐行循环）。

    不变量：
    - 前 2 期（__ts_rn__=0, 1）仅用于初始化水平与趋势（level_1 = y_1, trend_1 = y_1 - y_0），绝不计入独立回测；
    - 从 __ts_rn__ >= 2 起产出一步独立预测残差 __ts_err__ 与实际值 __ts_actual_bt__；
    - 按 (__ts_rn__, __ts_grp__) 排序构建一次性哈希表，每步 O(1) 探测（全序列 O(N)），零磁盘落盘；
    - 在隔离工作进程 _restrict_io 下通过 ArrowStreamAdapter 零外部 I/O 安全运行。
    """
    if not (math.isfinite(alpha) and math.isfinite(beta)):
        raise ValueError("Holt 平滑系数无效")
    series_in = indexed.select(
        pl.col(_TS_GRP_COL).cast(pl.Int64),
        pl.col(_TS_RN_COL).cast(pl.Int64),
        pl.col(_TS_VAL_COL).cast(pl.Float64),
    )
    a_lit = repr(float(alpha))
    one_minus_a = repr(float(1.0 - alpha))
    b_lit = repr(float(beta))
    one_minus_b = repr(float(1.0 - beta))

    with duckdb.connect(
        ":memory:",
        config={
            "enable_external_access": False,
            "threads": 1,
            "async_threads": 1,
            "max_temp_directory_size": "0B",
        },
    ) as con:
        con.register("series_in", ArrowStreamAdapter(series_in))
        con.execute(
            f"CREATE TEMP TABLE _holt_src AS "
            f"SELECT {_TS_GRP_COL}, {_TS_RN_COL}, {_TS_VAL_COL} "
            f"FROM series_in ORDER BY {_TS_RN_COL}, {_TS_GRP_COL}"
        )
        con.execute(
            f"""
            CREATE TEMP TABLE _holt_rec AS
            WITH RECURSIVE rec AS (
                SELECT
                    s1.{_TS_GRP_COL},
                    s1.{_TS_RN_COL},
                    s1.{_TS_VAL_COL} AS __ts_level__,
                    (s1.{_TS_VAL_COL} - s0.{_TS_VAL_COL}) AS __ts_trend__,
                    CAST(NULL AS DOUBLE) AS __ts_err__,
                    CAST(NULL AS DOUBLE) AS __ts_actual_bt__
                FROM _holt_src s1
                JOIN _holt_src s0 ON s0.{_TS_GRP_COL} = s1.{_TS_GRP_COL} AND s0.{_TS_RN_COL} = 0
                WHERE s1.{_TS_RN_COL} = 1
                UNION ALL
                SELECT
                    s.{_TS_GRP_COL},
                    s.{_TS_RN_COL},
                    ({a_lit} * s.{_TS_VAL_COL} + {one_minus_a} * (r.__ts_level__ + r.__ts_trend__)) AS __ts_level__,
                    (
                        {b_lit} * (
                            ({a_lit} * s.{_TS_VAL_COL} + {one_minus_a} * (r.__ts_level__ + r.__ts_trend__))
                            - r.__ts_level__
                        )
                        + {one_minus_b} * r.__ts_trend__
                    ) AS __ts_trend__,
                    (s.{_TS_VAL_COL} - (r.__ts_level__ + r.__ts_trend__)) AS __ts_err__,
                    s.{_TS_VAL_COL} AS __ts_actual_bt__
                FROM rec r
                JOIN _holt_src s ON s.{_TS_GRP_COL} = r.{_TS_GRP_COL} AND s.{_TS_RN_COL} = r.{_TS_RN_COL} + 1
            )
            SELECT {_TS_GRP_COL}, {_TS_RN_COL}, __ts_level__, __ts_trend__, __ts_err__, __ts_actual_bt__ FROM rec
            """
        )
        bt_df = pl.DataFrame(
            con.sql(f"SELECT {_TS_GRP_COL}, __ts_err__, __ts_actual_bt__ FROM _holt_rec WHERE {_TS_RN_COL} >= 2")
        )
        final_df = pl.DataFrame(
            con.sql(
                f"""
                SELECT r.{_TS_GRP_COL}, r.__ts_level__, r.__ts_trend__
                FROM _holt_rec r
                JOIN (
                    SELECT {_TS_GRP_COL}, MAX({_TS_RN_COL}) AS max_rn
                    FROM _holt_src
                    GROUP BY {_TS_GRP_COL}
                ) m
                  ON r.{_TS_GRP_COL} = m.{_TS_GRP_COL} AND r.{_TS_RN_COL} = m.max_rn
                """
            )
        )
    return bt_df, final_df


def _apply_ts_forecast(
    config: TsForecastConfig,
    view: View,
    *,
    schema_only: bool,
) -> MlOpOutput:
    frame = view.frame
    t_col = config.time_column
    v_col = config.value_column
    group_by = list(config.group_by)

    allowed = set(view.dimensions) | view.measures
    if t_col not in allowed:
        raise ValueError(f"时间列不在可用列范围内：{t_col}")
    if v_col not in view.measures or not frame.schema[v_col].is_numeric():
        raise ValueError(f"预测数值列必须为获批数值度量：{v_col}")
    if not set(group_by) <= set(view.dimensions):
        raise ValueError("时间序列分组列必须为获批维度列")

    reserved_out = {"record_kind", "forecast_lower", "forecast_upper"}
    if set(group_by) & reserved_out or t_col in reserved_out or v_col in reserved_out:
        raise ValueError("输入列名与预测保留输出列冲突")

    t_dtype = frame.schema[t_col]
    group_schema = {g: frame.schema[g] for g in group_by}
    out_schema = pl.Schema(
        {
            **group_schema,
            t_col: t_dtype,
            v_col: pl.Float64,
            "record_kind": pl.String,
            "forecast_lower": pl.Float64,
            "forecast_upper": pl.Float64,
        }
    )
    dims = (*group_by, t_col, "record_kind")
    measures = frozenset({v_col, "forecast_lower", "forecast_upper"})
    level_pct = round(config.confidence_level * 100.0, 1)
    base_notice = (
        f"预测局限提示：时间序列预测（{config.method}，未来 {config.horizon} 期，{level_pct:g}% 预测区间）"
        "基于历史水平与线性趋势外推，无法预知突发外生冲击、节假日/季节性突变或政策调整，"
        "预测步长越远不确定性越大，仅供参考且不代表确定承诺。"
    )

    if schema_only:
        out_frame = pl.DataFrame(schema=out_schema)
        evaluation: dict[str, Any] = {
            "operator": "ts_forecast",
            "method": config.method,
            "horizon": config.horizon,
            "confidence_level": config.confidence_level,
            "group_count": 0,
            "history_points": 0,
            "backtest_points": 0,
            "backtest_mae": None,
            "backtest_mape": None,
            "backtest_rmse": None,
            "interval_available": False,
            "limitation_notice": base_notice,
        }
        derived = View(
            "dataset",
            out_frame,
            measures,
            dims,
            None,
            combine_allowed=False,
            cross_source_combine=False,
            code_allowed=view.code_allowed,
            restricted=view.restricted,
        )
        return MlOpOutput(
            view=derived,
            grouped=True,
            notes=format_ml_evaluation_notes(evaluation),
            evaluation=evaluation,
        )

    # 将全部分组列、时间列与数值列先投影为严格隔离的内部合成列名，彻底杜绝与任意外部列名冲突
    internal_group_cols = [f"__ts_g{idx}__" for idx in range(len(group_by))]
    v_cast = pl.col(v_col).cast(pl.Float64)
    cleaned = (
        frame.lazy()
        .filter(pl.col(t_col).is_not_null() & v_cast.is_not_null() & v_cast.is_finite())
        .select(
            *(pl.col(g).alias(ig) for g, ig in zip(group_by, internal_group_cols, strict=True)),
            pl.col(t_col).alias(_TS_TIME_COL),
            v_cast.alias(_TS_VAL_COL),
        )
        .sort([*internal_group_cols, _TS_TIME_COL], nulls_last=True, maintain_order=True)
        .collect()
    )
    min_required = 3 if config.method == "holt_linear" else 2
    if cleaned.height < min_required:
        if config.method == "holt_linear":
            raise ValueError(
                "时间序列有效历史观测点不足（Holt 线性平滑预测至少需要 3 期以保留独立回测点），无法执行预测"
            )
        raise ValueError("时间序列有效历史观测点不足（至少需要 2 期），无法执行预测")

    grp_id_expr = (
        pl.struct(internal_group_cols).rle_id().cast(pl.Int64).alias(_TS_GRP_COL)
        if internal_group_cols
        else pl.lit(0, dtype=pl.Int64).alias(_TS_GRP_COL)
    )
    indexed = cleaned.with_columns(grp_id_expr).with_columns(
        pl.int_range(0, pl.len(), dtype=pl.Int64).over(_TS_GRP_COL).alias(_TS_RN_COL)
    )
    group_meta = indexed.group_by(_TS_GRP_COL, maintain_order=True).agg(
        *(pl.col(ig).first() for ig in internal_group_cols),
        pl.len().cast(pl.Int64).alias("__ts_n__"),
    )
    min_group_len = int(group_meta.select(pl.col("__ts_n__").min()).item())
    if min_group_len < min_required:
        if config.method == "holt_linear":
            raise ValueError(
                "时间序列有效历史观测点不足（Holt 线性平滑预测每组至少需要 3 期以保留独立回测点），无法执行预测"
            )
        raise ValueError("时间序列有效历史观测点不足（移动平均预测每组至少需要 2 期），无法执行预测")

    group_count = group_meta.height
    total_history = cleaned.height
    horizons = pl.DataFrame({_TS_H_COL: list(range(1, config.horizon + 1))}, schema={_TS_H_COL: pl.Int64})

    if config.method == "moving_avg":
        bt_df = (
            indexed.lazy()
            .with_columns(
                pl.col(_TS_VAL_COL)
                .shift(1)
                .rolling_mean(window_size=config.window, min_samples=1)
                .over(_TS_GRP_COL)
                .alias("__ts_pred__")
            )
            .filter(pl.col(_TS_RN_COL) >= 1)
            .select(
                pl.col(_TS_GRP_COL),
                (pl.col(_TS_VAL_COL) - pl.col("__ts_pred__")).alias("__ts_err__"),
                pl.col(_TS_VAL_COL).alias("__ts_actual_bt__"),
            )
            .collect()
        )
        fc_values_df = (
            indexed.group_by(_TS_GRP_COL, maintain_order=True)
            .agg(pl.col(_TS_VAL_COL).tail(config.window).mean().cast(pl.Float64).alias(_TS_VAL_COL))
            .join(horizons, how="cross")
            .select(_TS_GRP_COL, _TS_H_COL, _TS_VAL_COL)
        )
    else:  # holt_linear
        bt_df, final_state_df = _run_holt_linear_duckdb(
            indexed,
            alpha=config.alpha,
            beta=config.beta,
        )
        fc_values_df = final_state_df.join(horizons, how="cross").select(
            _TS_GRP_COL,
            _TS_H_COL,
            (pl.col("__ts_level__") + pl.col(_TS_H_COL).cast(pl.Float64) * pl.col("__ts_trend__"))
            .cast(pl.Float64)
            .alias(_TS_VAL_COL),
        )

    # 每组独立回测点数 m < 2 时残差自由度不足，预测区间必须置空，绝不伪造零宽区间
    grp_bt_stats = (
        bt_df.group_by(_TS_GRP_COL)
        .agg(
            pl.len().cast(pl.Int64).alias("__ts_m__"),
            (pl.col("__ts_err__") * pl.col("__ts_err__")).sum().cast(pl.Float64).alias("__ts_ss__"),
        )
        .with_columns(
            pl.when(pl.col("__ts_m__") >= 2)
            .then((pl.col("__ts_ss__") / (pl.col("__ts_m__") - 1).cast(pl.Float64)).sqrt())
            .otherwise(pl.lit(None, dtype=pl.Float64))
            .alias("__ts_sigma__")
        )
    )
    unavailable_interval_groups = int(grp_bt_stats.filter(pl.col("__ts_m__") < 2).height)
    all_intervals_available = unavailable_interval_groups == 0

    z_crit = NormalDist().inv_cdf(0.5 + config.confidence_level / 2.0)
    future_times_df = _build_future_time_frame(indexed, t_dtype, config.horizon)

    actual_block = indexed.select(
        _TS_GRP_COL,
        pl.lit(0, dtype=pl.Int8).alias(_TS_IS_FC_COL),
        pl.col(_TS_RN_COL).alias(_TS_SEQ_COL),
        *(pl.col(ig) for ig in internal_group_cols),
        pl.col(_TS_TIME_COL),
        pl.col(_TS_VAL_COL).cast(pl.Float64),
        pl.lit("actual", dtype=pl.String).alias("__ts_record_kind__"),
        pl.lit(None, dtype=pl.Float64).alias("__ts_lower__"),
        pl.lit(None, dtype=pl.Float64).alias("__ts_upper__"),
    )
    half_width = pl.lit(z_crit, dtype=pl.Float64) * pl.col("__ts_sigma__") * pl.col(_TS_H_COL).cast(pl.Float64).sqrt()
    fc_block = (
        fc_values_df.join(future_times_df, on=[_TS_GRP_COL, _TS_H_COL], how="inner")
        .join(group_meta.select(_TS_GRP_COL, *(pl.col(ig) for ig in internal_group_cols)), on=_TS_GRP_COL, how="inner")
        .join(grp_bt_stats.select(_TS_GRP_COL, "__ts_sigma__"), on=_TS_GRP_COL, how="left")
        .select(
            _TS_GRP_COL,
            pl.lit(1, dtype=pl.Int8).alias(_TS_IS_FC_COL),
            pl.col(_TS_H_COL).alias(_TS_SEQ_COL),
            *(pl.col(ig) for ig in internal_group_cols),
            pl.col(_TS_TIME_COL),
            pl.col(_TS_VAL_COL).cast(pl.Float64),
            pl.lit("forecast", dtype=pl.String).alias("__ts_record_kind__"),
            pl.when(pl.col("__ts_sigma__").is_not_null())
            .then(pl.col(_TS_VAL_COL) - half_width)
            .otherwise(pl.lit(None, dtype=pl.Float64))
            .alias("__ts_lower__"),
            pl.when(pl.col("__ts_sigma__").is_not_null())
            .then(pl.col(_TS_VAL_COL) + half_width)
            .otherwise(pl.lit(None, dtype=pl.Float64))
            .alias("__ts_upper__"),
        )
    )
    # 最终投影时统一还原外部原始列名
    out_frame = (
        pl.concat([actual_block, fc_block], how="vertical")
        .sort([_TS_GRP_COL, _TS_IS_FC_COL, _TS_SEQ_COL])
        .select(
            *(pl.col(ig).alias(g) for g, ig in zip(group_by, internal_group_cols, strict=True)),
            pl.col(_TS_TIME_COL).alias(t_col),
            pl.col(_TS_VAL_COL).alias(v_col),
            pl.col("__ts_record_kind__").alias("record_kind"),
            pl.col("__ts_lower__").alias("forecast_lower"),
            pl.col("__ts_upper__").alias("forecast_upper"),
        )
    )

    bt_n = bt_df.height
    metrics_row = bt_df.select(
        pl.col("__ts_err__").abs().mean().alias("mae"),
        (pl.col("__ts_err__") * pl.col("__ts_err__")).mean().sqrt().alias("rmse"),
    ).row(0)
    mae = float(metrics_row[0])
    rmse = float(metrics_row[1])
    nonzero_bt = bt_df.filter(pl.col("__ts_actual_bt__").abs() > 1e-12)
    mape = (
        float(nonzero_bt.select((pl.col("__ts_err__").abs() / pl.col("__ts_actual_bt__").abs()).mean()).item())
        if nonzero_bt.height > 0
        else None
    )

    notices = [base_notice]
    if min_group_len < 12:
        notices.append(f"短序列警示（最短分组仅 {min_group_len} 期 < 12 期），趋势与预测区间误差可能偏大。")
    if unavailable_interval_groups > 0:
        notices.append(
            "独立回测点不足 2 期（残差自由度不足），无法可靠估计预测区间，"
            "对应分组的 forecast_lower / forecast_upper 已置空。"
        )
    if mape is None:
        notices.append("历史回测基期存在全零值，MAPE 未定义（已返回空值）。")

    evaluation = {
        "operator": "ts_forecast",
        "method": config.method,
        "horizon": config.horizon,
        "confidence_level": config.confidence_level,
        "group_count": group_count,
        "history_points": total_history,
        "backtest_points": bt_n,
        "backtest_mae": round(mae, 6),
        "backtest_mape": round(mape, 6) if mape is not None else None,
        "backtest_rmse": round(rmse, 6),
        "interval_available": all_intervals_available,
        "limitation_notice": " ".join(notices),
    }
    derived = View(
        "dataset",
        out_frame,
        measures,
        dims,
        None,
        combine_allowed=False,
        cross_source_combine=False,
        code_allowed=view.code_allowed,
        restricted=view.restricted,
    )
    return MlOpOutput(view=derived, grouped=True, notes=format_ml_evaluation_notes(evaluation), evaluation=evaluation)


# ---------------------------------------------------------------------------
# 5. 关联规则挖掘（association_rules，Apriori）
# ---------------------------------------------------------------------------


def _apply_association_rules(
    config: AssociationRulesConfig,
    view: View,
    *,
    schema_only: bool,
) -> MlOpOutput:
    frame = view.frame
    tx_col = config.transaction_column
    item_col = config.item_column
    allowed = set(view.dimensions) | view.measures
    if tx_col not in allowed:
        raise ValueError(f"事务标识列不在可用列范围内：{tx_col}")
    if item_col not in allowed:
        raise ValueError(f"项标识列不在可用列范围内：{item_col}")

    out_schema = pl.Schema(
        {
            "antecedent": pl.String,
            "consequent": pl.String,
            "support": pl.Float64,
            "confidence": pl.Float64,
            "lift": pl.Float64,
            "pair_count": pl.Int64,
        }
    )
    dims = ("antecedent", "consequent")
    measures = frozenset({"support", "confidence", "lift", "pair_count"})
    base_notice = (
        "模型局限提示：关联规则仅反映历史事务中的统计共现频率，统计关联不代表因果关系；"
        "结果受最小支持度、置信度与样本覆盖范围影响，用于营销或业务决策前请结合业务核验。"
    )

    if schema_only:
        out_frame = pl.DataFrame(schema=out_schema)
        evaluation: dict[str, Any] = {
            "operator": "association_rules",
            "transaction_count": 0,
            "frequent_item_count": 0,
            "frequent_pair_count": 0,
            "rule_count": 0,
            "min_support": config.min_support,
            "min_confidence": config.min_confidence,
            "min_lift": config.min_lift,
            "limitation_notice": base_notice,
        }
        derived = View(
            "dataset",
            out_frame,
            measures,
            dims,
            None,
            combine_allowed=False,
            cross_source_combine=False,
            code_allowed=view.code_allowed,
            restricted=view.restricted,
        )
        return MlOpOutput(
            view=derived,
            grouped=True,
            notes=format_ml_evaluation_notes(evaluation),
            evaluation=evaluation,
        )

    tx_str = pl.col(tx_col).cast(pl.String).str.strip_chars()
    item_str = pl.col(item_col).cast(pl.String).str.strip_chars()
    grouped_tx = (
        frame.lazy()
        .select(tx_str.alias("_tx"), item_str.alias("_item"))
        .filter(
            pl.col("_tx").is_not_null()
            & (pl.col("_tx") != "")
            & pl.col("_item").is_not_null()
            & (pl.col("_item") != "")
        )
        .unique(subset=["_tx", "_item"])
        .group_by("_tx")
        .agg(pl.col("_item").sort().alias("_items"))
        .collect()
    )
    transactions: list[list[str]] = grouped_tx["_items"].to_list()
    n_tx = len(transactions)

    notices = [base_notice]
    if n_tx == 0:
        notices.append("有效事务数为 0，未挖掘出任何关联规则。")
        evaluation = {
            "operator": "association_rules",
            "transaction_count": 0,
            "frequent_item_count": 0,
            "frequent_pair_count": 0,
            "rule_count": 0,
            "min_support": config.min_support,
            "min_confidence": config.min_confidence,
            "min_lift": config.min_lift,
            "limitation_notice": " ".join(notices),
        }
        derived = View(
            "dataset",
            pl.DataFrame(schema=out_schema),
            measures,
            dims,
            None,
            combine_allowed=False,
            cross_source_combine=False,
            code_allowed=view.code_allowed,
            restricted=view.restricted,
        )
        return MlOpOutput(
            view=derived,
            grouped=True,
            notes=format_ml_evaluation_notes(evaluation),
            evaluation=evaluation,
        )

    eps = 1e-12
    # Level 1: 频繁 1-项集
    c1: Counter[str] = Counter()
    for basket in transactions:
        c1.update(basket)
    l1_pairs = [(item, cnt) for item, cnt in c1.items() if (cnt / n_tx) >= config.min_support - eps]
    l1_pairs.sort(key=lambda kv: (-kv[1], kv[0]))
    if len(l1_pairs) > _APRIORI_MAX_FREQUENT_ITEMS:
        notices.append(
            f"高频项超过 {_APRIORI_MAX_FREQUENT_ITEMS} 个，"
            f"已按支持度截断至前 {_APRIORI_MAX_FREQUENT_ITEMS} 项以保证可控耗时。"
        )
        l1_pairs = l1_pairs[:_APRIORI_MAX_FREQUENT_ITEMS]
    l1_counts: dict[tuple[str, ...], int] = {(item,): cnt for item, cnt in l1_pairs}
    l1_set: set[str] = {item for item, _ in l1_pairs}

    # 裁剪事务至频繁 1-项集并保持字典序
    pruned_baskets: list[tuple[str, ...]] = []
    for basket in transactions:
        filtered = tuple(item for item in basket if item in l1_set)
        if len(filtered) >= 2:
            pruned_baskets.append(filtered)

    # Level 2: 频繁 2-项集
    c2: Counter[tuple[str, str]] = Counter()
    for basket in pruned_baskets:
        for pair in itertools.combinations(basket, 2):
            c2[pair] += 1
    l2_counts: dict[tuple[str, str], int] = {
        pair: cnt for pair, cnt in c2.items() if (cnt / n_tx) >= config.min_support - eps
    }

    # Level 3: Apriori 向下封闭剪枝生成候选 3-项集
    l3_counts: dict[tuple[str, str, str], int] = {}
    if 3 <= len(l2_counts) <= _APRIORI_MAX_L2_FOR_L3:
        by_prefix: dict[str, list[str]] = {}
        for a, b in sorted(l2_counts):
            by_prefix.setdefault(a, []).append(b)
        cand_l3: set[tuple[str, str, str]] = set()
        for a, seconds in by_prefix.items():
            if len(seconds) < 2:
                continue
            for b, c in itertools.combinations(seconds, 2):
                if (b, c) in l2_counts:
                    cand_l3.add((a, b, c))
        if cand_l3:
            c3: Counter[tuple[str, str, str]] = Counter()
            for basket in pruned_baskets:
                if len(basket) < 3:
                    continue
                for triple in itertools.combinations(basket, 3):
                    if triple in cand_l3:
                        c3[triple] += 1
            l3_counts = {triple: cnt for triple, cnt in c3.items() if (cnt / n_tx) >= config.min_support - eps}

    support_counts: dict[tuple[str, ...], int] = {**l1_counts, **l2_counts, **l3_counts}
    rules: list[tuple[str, str, float, float, float, int]] = []

    def _maybe_add_rule(ante: tuple[str, ...], cons: str, pair_cnt: int) -> None:
        ante_cnt = support_counts.get(ante, 0)
        cons_cnt = support_counts.get((cons,), 0)
        if ante_cnt <= 0 or cons_cnt <= 0:
            return
        support = pair_cnt / n_tx
        confidence = pair_cnt / ante_cnt
        cons_support = cons_cnt / n_tx
        lift = confidence / cons_support
        if (
            support >= config.min_support - eps
            and confidence >= config.min_confidence - eps
            and lift >= config.min_lift - eps
        ):
            rules.append((", ".join(ante), cons, support, confidence, lift, pair_cnt))

    for (a, b), cnt in l2_counts.items():
        _maybe_add_rule((a,), b, cnt)
        _maybe_add_rule((b,), a, cnt)
    for (a, b, c), cnt in l3_counts.items():
        _maybe_add_rule((a, b), c, cnt)
        _maybe_add_rule((a, c), b, cnt)
        _maybe_add_rule((b, c), a, cnt)

    rules.sort(key=lambda r: (-round(r[4], 9), -round(r[3], 9), -round(r[2], 9), -r[5], r[0], r[1]))
    rules = rules[: config.max_rules]

    if n_tx < 30:
        notices.append(f"小样本警示（事务数 n={n_tx} < 30），支持度与提升度易受偶然共现影响。")

    if rules:
        out_frame = pl.DataFrame(
            {
                "antecedent": [r[0] for r in rules],
                "consequent": [r[1] for r in rules],
                "support": [r[2] for r in rules],
                "confidence": [r[3] for r in rules],
                "lift": [r[4] for r in rules],
                "pair_count": [r[5] for r in rules],
            },
            schema=out_schema,
        )
    else:
        out_frame = pl.DataFrame(schema=out_schema)

    evaluation = {
        "operator": "association_rules",
        "transaction_count": n_tx,
        "frequent_item_count": len(l1_counts),
        "frequent_pair_count": len(l2_counts),
        "rule_count": len(rules),
        "min_support": config.min_support,
        "min_confidence": config.min_confidence,
        "min_lift": config.min_lift,
        "limitation_notice": " ".join(notices),
    }
    derived = View(
        "dataset",
        out_frame,
        measures,
        dims,
        None,
        combine_allowed=False,
        cross_source_combine=False,
        code_allowed=view.code_allowed,
        restricted=view.restricted,
    )
    return MlOpOutput(view=derived, grouped=True, notes=format_ml_evaluation_notes(evaluation), evaluation=evaluation)


# ---------------------------------------------------------------------------
# 统一执行入口
# ---------------------------------------------------------------------------


def apply_ml_op(
    node: MlNode,
    view: View,
    *,
    person_aggregate: bool = False,
    grouped: bool = False,
    schema_only: bool = False,
) -> MlOpOutput:
    """统一执行第三阶段高级分析算子，强制校验涉人红线与输出评估报告。"""
    if view.person_key is not None or view.lookup is not None:
        raise ValueError("未汇总涉人明细禁止直接执行高级分析、建模、预测或关联规则挖掘")
    if person_aggregate:
        raise ValueError("已保护涉人汇总不支持再次聚类、建模、异常标记、预测或关联规则挖掘")

    if isinstance(node, MlClusterNode):
        out = _apply_ml_cluster(node.config, view, grouped=grouped, schema_only=schema_only)
    elif isinstance(node, MlSupervisedNode):
        out = _apply_ml_supervised(node.config, view, grouped=grouped, schema_only=schema_only)
    elif isinstance(node, AnomalyDetectNode):
        out = _apply_anomaly_detect(node.config, view, grouped=grouped, schema_only=schema_only)
    elif isinstance(node, TsForecastNode):
        out = _apply_ts_forecast(node.config, view, schema_only=schema_only)
    elif isinstance(node, AssociationRulesNode):
        out = _apply_association_rules(node.config, view, schema_only=schema_only)
    else:
        raise ValueError("未知高级分析算子类型")

    # 二次核验每个算子必含有效 limitation_notice
    build_ml_evaluation_report(node.type, out.evaluation)
    return out
