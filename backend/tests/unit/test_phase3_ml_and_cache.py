"""第三阶段可控 ML/异常/预测/关联算子与增量节点缓存闭环测试（P3-02 / #349）。

覆盖范围：
1. 全部 5 个第三阶段高级分析算子：
   - ml_cluster（确定性 K-Means++ 聚类、惯性、轮廓系数、簇规模与局限提示）
   - ml_supervised（Ridge/OLS 回归与 L2 逻辑回归二分类、留出集评估指标、置换特征重要性与局限提示）
   - anomaly_detect（纯 Polars 全局/分组 MAD Z-Score / Z-Score / IQR 异常检测、占比摘要与局限提示）
   - ts_forecast（Holt 线性趋势与移动平均预测、actual/forecast 标记、置信区间、回测误差与预测局限提示）
   - association_rules（Apriori 关联规则、支持度/置信度/提升度/共现次数与“统计关联不代表因果”提示）
2. 涉人红线与 Q32 空间禁令：
   - 全部 5 个算子拒绝未汇总涉人明细（view.person_key is not None）与已保护涉人汇总再次建模；
   - 确认全注册表零地理空间/地图/坐标/经纬度/距离能力；
3. 节点级增量缓存完整闭环（含真实 PG18 数据库与租户托管文件存储）：
   - 缓存键严格覆盖全部 11 项隔离维度；
   - 缓存命中结果 SHA-256 与全量重算结果 SHA-256 逐字节一致；
   - 跨租户、跨调用者、改实时权限范围签名、改上游数据集/规则/子流程版本或最小分组阈值均不命中；
   - 含临时 ExcelNode 的画布/分支禁止写缓存与命中；
   - 未汇总涉人明细（person_key is not None）禁止写缓存与命中；
   - TTL 过期自动失效，且批量清理同步回收托管文件与配额；
   - 单画布手动清除写入 TenantAuditAction.ANALYSIS_CACHE_PURGE 审计并同步回收托管文件。
"""

from __future__ import annotations

import asyncio
import json
import math
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import polars as pl
import pytest
import sqlalchemy as sa
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.auth import TenantAuditAction, TenantContext
from app.auth.authorization import TenantGrants
from app.auth.permission_engine import (
    AuthorizationInput,
    DataScopeType,
    DepartmentClosure,
    RoleAssignment,
    RoleDefinition,
    evaluate_effective_grants,
)
from app.auth.permissions import (
    ANALYSIS_CANVAS_EXECUTE,
    ANALYSIS_CANVAS_MANAGE,
    ANALYSIS_CANVAS_READ,
)
from app.core.config_store import ConfigStore, bind_config_store
from app.core.errors import AppError, ErrorCode
from app.core.secret_box import SecretBox, generate_encryption_key
from app.db.platform.accounts import PlatformAccount, PlatformAccountStatus
from app.db.platform.plans import Plan as BillingPlan
from app.db.platform.plans import PlanStatus
from app.db.platform.tenants import Tenant, TenantLifecycleStatus, TenantMigrationStatus
from app.db.tenant.analysis import AnalysisCanvas, AnalysisNodeCache
from app.db.tenant.audit import TenantAuditEvent
from app.db.tenant.departments import Department
from app.db.tenant.employees import Employee, EmployeeType
from app.db.tenant.files import FileStatus, StoredFile, TenantStorageUsage
from app.engine.analytics.execution import Execution, node_upstream_plan_sha256
from app.engine.analytics.graph import PlanGraph, PortState, operation_issue
from app.engine.analytics.isolated_plan import run as run_isolated
from app.engine.analytics.isolation import Job
from app.engine.analytics.ml_ops import (
    ML_NODE_TYPES,
    AnomalyDetectConfig,
    AnomalyDetectNode,
    AssociationRulesConfig,
    AssociationRulesNode,
    MlClusterConfig,
    MlClusterNode,
    MlSupervisedConfig,
    MlSupervisedNode,
    TsForecastConfig,
    TsForecastNode,
    build_ml_evaluation_report,
)
from app.engine.analytics.nodes import registry
from app.engine.analytics.plan import Plan, State, step
from app.engine.analytics.sandbox import ROW_DEPARTMENT, ScopeKind, View
from app.modules.analysis import cache_service
from app.modules.analysis.node_evidence import EvidenceContext, build_node_evidence, build_source_version_ref
from tests.conftest import temporary_platform_database, temporary_tenant_database
from tests.unit.test_analysis_plan import AGG, DOMAIN, LIMITS, source

_ALL_ANALYSIS_PERMS = frozenset(
    {
        ANALYSIS_CANVAS_READ,
        ANALYSIS_CANVAS_EXECUTE,
        ANALYSIS_CANVAS_MANAGE,
    }
)


def _biz_view(
    data: dict[str, list[Any]],
    *,
    measures: set[str],
    dimensions: tuple[str, ...],
    scope_tag: str = "scope:market",
    scope_kind: ScopeKind = "business_scope",
) -> View:
    n = len(next(iter(data.values()))) if data else 0
    frame = pl.DataFrame({**data, ROW_DEPARTMENT: [scope_tag] * n})
    return View(
        name="dataset",
        frame=frame,
        measures=frozenset(measures),
        dimensions=dimensions,
        person_key=None,
        department_domain=DOMAIN,
        department_identity=ROW_DEPARTMENT,
        authorized_departments=frozenset({scope_tag}),
        scope_kind=scope_kind,
        combine_allowed=True,
        cross_source_combine=True,
        code_allowed=True,
        restricted=False,
    )


def _edge(src: str, dst: str) -> dict[str, Any]:
    return {
        "id": f"e_{src}_{dst}",
        "source": src,
        "source_port": "output",
        "target": dst,
        "target_port": "main",
        "ordinal": 0,
    }


def _make_tenant_context(
    *,
    tenant_id: UUID,
    account_id: UUID,
    employee_id: UUID,
    department_id: UUID,
    permissions: frozenset[str] = _ALL_ANALYSIS_PERMS,
) -> TenantContext:
    role = RoleDefinition(
        role_id="r_analyst",
        code="analyst",
        permission_codes=permissions,
        data_scope_type=DataScopeType.ALL,
    )
    assignment = RoleAssignment(
        employee_id=employee_id,
        role_id="r_analyst",
        department_id=department_id,
    )
    raw_grants = evaluate_effective_grants(
        AuthorizationInput(
            employee_id=employee_id,
            departments=DepartmentClosure.from_pairs((department_id,), ((department_id, department_id),)),
            roles=(role,),
            assignments=(assignment,),
            deny_rules=(),
            plan_permissions=permissions,
        )
    )
    grants = TenantGrants(raw=raw_grants, plan_permissions=permissions, policy_version=1)
    return TenantContext(
        tenant_id=tenant_id,
        tenant_code="t_cache",
        tenant_name="缓存测试租户",
        account_id=account_id,
        employee_id=employee_id,
        session_id=uuid4(),
        session_version=1,
        plan_permissions=permissions,
        request_id="req-p3-cache",
        grants=grants,
    )


# =====================================================================
# 1. 五个第三阶段 ML / 异常 / 预测 / 关联分析算子单元测试
# =====================================================================


def test_ml_cluster_kmeans_plus_plus_determinism_accuracy_and_evaluation() -> None:
    """验证 K-Means++ 聚类的确定性、数值分簇准确性、质心距离、评估指标与局限提示。"""
    # 构造 3 个明显分离的二维簇 + 1 行含空特征值的记录
    x1 = [0.0, 0.2, -0.2, 0.1, -0.1, 10.0, 10.2, 9.8, 10.1, 9.9, 20.0, 20.2, 19.8, 20.1, 19.9, None]
    x2 = [0.0, 0.1, -0.1, -0.2, 0.2, 10.0, 9.9, 10.1, 10.2, 9.8, 0.0, 0.2, -0.2, 0.1, -0.1, 5.0]
    row_id = [f"r{i}" for i in range(len(x1))]
    view = _biz_view({"row_id": row_id, "x1": x1, "x2": x2}, measures={"x1", "x2"}, dimensions=("row_id",))

    node = MlClusterNode(
        id="n_cluster",
        type="ml_cluster",
        config_version=1,
        config=MlClusterConfig(feature_columns=["x1", "x2"], k=3, standardize=True, max_iter=50, seed=42),
    )
    st1 = step(node, State(view), {}, LIMITS)
    st2 = step(node, State(view), {}, LIMITS)

    df1 = st1.visible(False)
    df2 = st2.visible(False)
    assert cache_service.compute_frame_sha256(df1) == cache_service.compute_frame_sha256(df2)
    assert st1.evaluation == st2.evaluation
    assert df1.height == len(x1)
    assert "cluster_id" in df1.columns
    assert "centroid_distance" in df1.columns
    assert "cluster_id" in st1.view.dimensions
    assert "centroid_distance" in st1.view.measures

    # 三个真实簇内部编号一致，跨簇编号互异；缺失特征行输出空值
    cids = df1["cluster_id"].to_list()
    assert len(set(cids[0:5])) == 1
    assert len(set(cids[5:10])) == 1
    assert len(set(cids[10:15])) == 1
    assert len({cids[0], cids[5], cids[10]}) == 3
    assert cids[15] is None
    assert df1["centroid_distance"].to_list()[15] is None
    assert all(d is not None and d >= 0.0 for d in df1["centroid_distance"].to_list()[:15])

    ev = build_ml_evaluation_report(node.type, st1.evaluation)
    assert ev is not None
    assert ev["k"] == 3
    assert ev["n_samples"] == 15
    assert ev["dropped_null_rows"] == 1
    assert ev["inertia"] >= 0.0
    assert ev["silhouette_score"] is not None
    assert ev["silhouette_score"] > 0.85
    assert sum(ev["cluster_sizes"].values()) == 15
    assert sorted(ev["cluster_sizes"].values()) == [5, 5, 5]
    assert "模型局限提示" in ev["limitation_notice"]
    assert "小样本警示" in ev["limitation_notice"]
    assert any("轮廓系数" in note for note in st1.notes)

    # 非标准化模式同样稳定运行
    node_raw = MlClusterNode(
        id="n_cluster_raw",
        type="ml_cluster",
        config_version=1,
        config=MlClusterConfig(feature_columns=["x1", "x2"], k=3, standardize=False, seed=42, output_column="seg"),
    )
    st_raw = step(node_raw, State(view), {}, LIMITS)
    assert "seg" in st_raw.visible(False).columns
    assert "seg_centroid_distance" in st_raw.visible(False).columns

    # Fail-Fast：样本数不足 k、非法 k 值、重复特征列均拒绝
    tiny_view = _biz_view({"x1": [1.0, 2.0], "x2": [3.0, 4.0]}, measures={"x1", "x2"}, dimensions=())
    with pytest.raises(ValueError, match="少于聚类数"):
        step(node, State(tiny_view), {}, LIMITS)
    with pytest.raises(ValidationError):
        MlClusterConfig(feature_columns=["x1", "x2"], k=1)
    with pytest.raises(ValidationError):
        MlClusterConfig(feature_columns=["x1", "x2"], k=13)
    with pytest.raises(ValidationError):
        MlClusterConfig(feature_columns=["x1", "x1"], k=2)


def test_ml_supervised_ridge_ols_regression_accuracy_and_feature_importance() -> None:
    """验证 Ridge/OLS 回归精确拟合、留出集 R²/RMSE/MAE、置换特征重要性与共线性 Fail-Fast。"""
    n = 60
    x1 = [float(i) for i in range(n)]
    x2 = [float((i * 7) % 13) - 6.0 for i in range(n)]
    noise = [float(((i * 17 + 3) % 19) - 9.0) for i in range(n)]
    y = [3.0 * a - 2.0 * b + 5.0 for a, b in zip(x1, x2, strict=True)]
    view = _biz_view(
        {"x1": x1, "x2": x2, "noise": noise, "y": y},
        measures={"x1", "x2", "noise", "y"},
        dimensions=(),
    )

    node = MlSupervisedNode(
        id="n_reg",
        type="ml_supervised",
        config_version=1,
        config=MlSupervisedConfig(
            task_kind="regression",
            feature_columns=["x1", "x2", "noise"],
            target_column="y",
            regularization=1e-4,
            test_ratio=0.2,
            seed=42,
        ),
    )
    st = step(node, State(view), {}, LIMITS)
    df = st.visible(False)
    assert {"predicted_value", "residual"} <= set(df.columns)
    assert st.evaluation is not None
    assert st.evaluation["r2"] > 0.9999
    assert st.evaluation["rmse"] < 0.05
    assert st.evaluation["mae"] < 0.05
    assert st.evaluation["intercept"] == pytest.approx(5.0, abs=0.05)
    assert st.evaluation["coefficients"]["x1"] == pytest.approx(3.0, abs=0.02)
    assert st.evaluation["coefficients"]["x2"] == pytest.approx(-2.0, abs=0.02)
    assert abs(st.evaluation["coefficients"]["noise"]) < 0.02

    # 置换特征重要性：有效特征显著高于噪声特征
    imp = st.evaluation["feature_importance"]
    assert set(imp) == {"x1", "x2", "noise"}
    assert imp["x1"] > imp["noise"] + 1.0
    assert imp["x2"] > imp["noise"] + 0.5
    assert "模型局限提示" in st.evaluation["limitation_notice"]

    # 残差列严格等于 y - predicted_value
    diffs = df.select((pl.col("y") - pl.col("predicted_value") - pl.col("residual")).abs().max()).item()
    assert float(diffs) < 1e-9

    # 完全共线性 + regularization=0 必须 Fail-Fast，开启 Ridge 正则化则可稳定求解
    collinear_view = _biz_view(
        {"x1": x1, "x2": [2.0 * v for v in x1], "y": y},
        measures={"x1", "x2", "y"},
        dimensions=(),
    )
    ols_zero = MlSupervisedNode(
        id="n_ols0",
        type="ml_supervised",
        config_version=1,
        config=MlSupervisedConfig(
            task_kind="regression",
            feature_columns=["x1", "x2"],
            target_column="y",
            regularization=0.0,
        ),
    )
    with pytest.raises(ValueError, match="共线性"):
        step(ols_zero, State(collinear_view), {}, LIMITS)

    ridge = MlSupervisedNode(
        id="n_ridge",
        type="ml_supervised",
        config_version=1,
        config=MlSupervisedConfig(
            task_kind="regression",
            feature_columns=["x1", "x2"],
            target_column="y",
            regularization=1.0,
        ),
    )
    st_ridge = step(ridge, State(collinear_view), {}, LIMITS)
    assert st_ridge.evaluation is not None
    assert st_ridge.evaluation["r2"] > 0.8


def test_ml_supervised_l2_logistic_binary_classification() -> None:
    """验证 L2 逻辑回归二分类预测概率、分类评估指标、置换特征重要性与目标校验。"""
    n = 80
    x1 = [float((i % 16) - 8) for i in range(n)]
    x2 = [float(((i * 5) % 11) - 5) for i in range(n)]
    noise = [float(((i * 13 + 7) % 17) - 8) for i in range(n)]
    label = [1 if (2.0 * a - b) > 0.0 else 0 for a, b in zip(x1, x2, strict=True)]
    view = _biz_view(
        {"x1": x1, "x2": x2, "noise": noise, "label": label},
        measures={"x1", "x2", "noise", "label"},
        dimensions=(),
    )

    node = MlSupervisedNode(
        id="n_clf",
        type="ml_supervised",
        config_version=1,
        config=MlSupervisedConfig(
            task_kind="binary_classification",
            feature_columns=["x1", "x2", "noise"],
            target_column="label",
            regularization=1e-2,
            test_ratio=0.25,
            seed=42,
        ),
    )
    st = step(node, State(view), {}, LIMITS)
    df = st.visible(False)
    assert {"predicted_value", "predicted_probability"} <= set(df.columns)
    probs = df["predicted_probability"].to_list()
    assert all(p is not None and 0.0 <= p <= 1.0 for p in probs)
    preds = df["predicted_value"].to_list()
    assert set(preds) <= {0, 1}

    ev = st.evaluation
    assert ev is not None
    assert ev["accuracy"] >= 0.9
    assert ev["precision"] >= 0.85
    assert ev["recall"] >= 0.85
    assert ev["f1"] >= 0.85
    assert ev["feature_importance"]["x1"] > ev["feature_importance"]["noise"]
    assert "模型局限提示" in ev["limitation_notice"]

    # 非法多分类标签必须 Fail-Fast
    bad_view = _biz_view(
        {"x1": x1[:10], "label": [0, 1, 2, 0, 1, 0, 1, 0, 1, 0]},
        measures={"x1", "label"},
        dimensions=(),
    )
    bad_node = MlSupervisedNode(
        id="n_bad_clf",
        type="ml_supervised",
        config_version=1,
        config=MlSupervisedConfig(
            task_kind="binary_classification",
            feature_columns=["x1"],
            target_column="label",
        ),
    )
    with pytest.raises(ValueError, match="仅允许取 0 / 1"):
        step(bad_node, State(bad_view), {}, LIMITS)


def test_anomaly_detect_all_methods_global_and_grouped() -> None:
    """验证 mad_z / zscore / iqr 三种异常检测算法在全局、分组及 MAD=0 场景下的准确性。"""
    # A 组基准 ~10 含极端值 100；B 组基准 ~100 含极端值 500（全局视角 100 正常，但 A 组视角 100 异常）
    view = _biz_view(
        {
            "grp": ["A"] * 10 + ["B"] * 10,
            "val": [
                10.0,
                10.0,
                10.0,
                10.0,
                10.0,
                10.0,
                11.0,
                9.0,
                10.0,
                100.0,
                100.0,
                102.0,
                98.0,
                101.0,
                99.0,
                100.0,
                103.0,
                97.0,
                100.0,
                500.0,
            ],
        },
        measures={"val"},
        dimensions=("grp",),
    )

    for method, threshold in (("mad_z", 3.0), ("zscore", 2.5), ("iqr", 1.5)):
        node = AnomalyDetectNode(
            id=f"ad_{method}",
            type="anomaly_detect",
            config_version=1,
            config=AnomalyDetectConfig(
                value_column="val",
                group_by=["grp"],
                method=method,
                threshold=threshold,
            ),
        )
        st = step(node, State(view), {}, LIMITS)
        df = st.visible(False)
        flags = df["is_anomaly"].to_list()
        # A 组第 10 行 (100.0) 和 B 组第 20 行 (500.0) 均应被检出异常
        assert flags[9] is True, f"{method} 未检出 A 组异常"
        assert flags[19] is True, f"{method} 未检出 B 组异常"
        assert flags[0] is False
        assert flags[10] is False
        assert st.evaluation is not None
        assert st.evaluation["anomaly_count"] == 2
        assert st.evaluation["anomaly_ratio"] == pytest.approx(0.1)
        assert "模型局限提示" in st.evaluation["limitation_notice"]

    # 全局检测（无 group_by）验证纯 Polars 路径
    global_node = AnomalyDetectNode(
        id="ad_global",
        type="anomaly_detect",
        config_version=1,
        config=AnomalyDetectConfig(value_column="val", method="zscore", threshold=2.5),
    )
    st_g = step(global_node, State(view), {}, LIMITS)
    assert st_g.visible(False)["is_anomaly"].to_list()[19] is True
    assert st_g.evaluation is not None
    assert st_g.evaluation["anomaly_count"] >= 1


def test_ts_forecast_holt_linear_and_moving_avg_with_groups_and_backtest() -> None:
    """验证 Holt 线性平滑与移动平均预测的数值、时间推演、区间宽度、回测误差及预测局限提示。"""
    # 1. 纯线性序列：Holt 线性平滑回测误差应接近 0，未来 3 期精准外推为 70/80/90
    linear_view = _biz_view(
        {
            "month": ["2026-01", "2026-02", "2026-03", "2026-04", "2026-05", "2026-06"],
            "sales": [10.0, 20.0, 30.0, 40.0, 50.0, 60.0],
        },
        measures={"sales"},
        dimensions=("month",),
    )
    holt_node = TsForecastNode(
        id="fc_holt",
        type="ts_forecast",
        config_version=1,
        config=TsForecastConfig(
            time_column="month",
            value_column="sales",
            method="holt_linear",
            horizon=3,
            alpha=0.5,
            beta=0.3,
            confidence_level=0.95,
        ),
    )
    st_holt = step(holt_node, State(linear_view), {}, LIMITS)
    df_holt = st_holt.visible(False)
    assert st_holt.grouped is True
    actual_rows = df_holt.filter(pl.col("record_kind") == "actual")
    fc_rows = df_holt.filter(pl.col("record_kind") == "forecast")
    assert actual_rows.height == 6
    assert fc_rows.height == 3
    assert actual_rows["forecast_lower"].null_count() == 6
    assert actual_rows["forecast_upper"].null_count() == 6
    assert fc_rows["month"].to_list() == ["2026-07", "2026-08", "2026-09"]
    assert fc_rows["sales"].to_list() == pytest.approx([70.0, 80.0, 90.0], abs=1e-6)
    assert st_holt.evaluation is not None
    assert st_holt.evaluation["backtest_mae"] == pytest.approx(0.0, abs=1e-6)
    assert st_holt.evaluation["backtest_rmse"] == pytest.approx(0.0, abs=1e-6)
    assert st_holt.evaluation["backtest_mape"] == pytest.approx(0.0, abs=1e-6)
    assert "预测局限提示" in st_holt.evaluation["limitation_notice"]

    # 2. 带分组和噪声的 Date 序列：预测区间随步长严格拓宽，回测指标 > 0
    noisy_view = _biz_view(
        {
            "channel": ["线上"] * 6 + ["门店"] * 6,
            "dt": [date(2026, m, 1) for m in range(1, 7)] * 2,
            "rev": [100.0, 118.0, 112.0, 135.0, 128.0, 150.0, 50.0, 56.0, 52.0, 62.0, 59.0, 68.0],
        },
        measures={"rev"},
        dimensions=("channel", "dt"),
    )
    grp_node = TsForecastNode(
        id="fc_grp",
        type="ts_forecast",
        config_version=1,
        config=TsForecastConfig(
            time_column="dt",
            value_column="rev",
            group_by=["channel"],
            method="holt_linear",
            horizon=3,
        ),
    )
    st_grp = step(grp_node, State(noisy_view), {}, LIMITS)
    online_fc = st_grp.visible(False).filter((pl.col("channel") == "线上") & (pl.col("record_kind") == "forecast"))
    assert online_fc["dt"].to_list() == [date(2026, 7, 1), date(2026, 8, 1), date(2026, 9, 1)]
    widths = [
        float(u) - float(lo)
        for lo, u in zip(online_fc["forecast_lower"].to_list(), online_fc["forecast_upper"].to_list(), strict=True)
    ]
    assert widths[0] > 0.0
    assert widths[1] > widths[0]
    assert widths[2] > widths[1]
    assert st_grp.evaluation is not None
    assert st_grp.evaluation["backtest_mae"] > 0.0
    assert st_grp.evaluation["backtest_rmse"] > 0.0
    assert st_grp.evaluation["backtest_mape"] is not None
    assert st_grp.evaluation["backtest_mape"] > 0.0

    # 3. 移动平均预测：未来两期等于最近 window=3 期均值 (40+50+60)/3 = 50.0
    ma_node = TsForecastNode(
        id="fc_ma",
        type="ts_forecast",
        config_version=1,
        config=TsForecastConfig(
            time_column="month",
            value_column="sales",
            method="moving_avg",
            window=3,
            horizon=2,
        ),
    )
    st_ma = step(ma_node, State(linear_view), {}, LIMITS)
    ma_fc = st_ma.visible(False).filter(pl.col("record_kind") == "forecast")["sales"].to_list()
    assert ma_fc == pytest.approx([50.0, 50.0])

    # 4. 少于 2 期观测点必须 Fail-Fast
    short_view = _biz_view({"month": ["2026-01"], "sales": [10.0]}, measures={"sales"}, dimensions=("month",))
    with pytest.raises(ValueError, match="不足"):
        step(holt_node, State(short_view), {}, LIMITS)


def test_ts_forecast_holt_excludes_init_point_and_forbids_fake_zero_error_and_interval() -> None:
    """验证 Holt 初始化点绝不计入独立回测，且样本不足时禁止输出伪零误差与伪预测区间。"""
    # 1. 仅 2 期数据：Holt 前 2 期仅够初始化，0 个独立回测点 -> 必须 Fail-Fast，不得伪造 0 误差或零宽区间
    two_pts = _biz_view(
        {"month": ["2026-01", "2026-02"], "sales": [10.0, 20.0]},
        measures={"sales"},
        dimensions=("month",),
    )
    holt_node = TsForecastNode(
        id="fc_holt_strict",
        type="ts_forecast",
        config_version=1,
        config=TsForecastConfig(
            time_column="month",
            value_column="sales",
            method="holt_linear",
            horizon=2,
            alpha=0.5,
            beta=0.3,
            confidence_level=0.95,
        ),
    )
    with pytest.raises(ValueError, match="至少需要 3 期"):
        step(holt_node, State(two_pts), {}, LIMITS)

    # 2. 3 期数据 [10, 20, 35]：独立回测仅含 t=2（误差 5.0），绝不含 t=1 的伪零误差；
    # 且仅 1 个回测点自由度为 0，不得伪造置信区间，forecast_lower/upper 必须为 None。
    three_pts = _biz_view(
        {"month": ["2026-01", "2026-02", "2026-03"], "sales": [10.0, 20.0, 35.0]},
        measures={"sales"},
        dimensions=("month",),
    )
    st3 = step(holt_node, State(three_pts), {}, LIMITS)
    assert st3.evaluation is not None
    assert st3.evaluation["backtest_points"] == 1
    assert st3.evaluation["backtest_mae"] == pytest.approx(5.0, abs=1e-6)
    assert st3.evaluation["backtest_rmse"] == pytest.approx(5.0, abs=1e-6)
    assert st3.evaluation["interval_available"] is False
    fc3 = st3.visible(False).filter(pl.col("record_kind") == "forecast")
    assert fc3["forecast_lower"].null_count() == 2
    assert fc3["forecast_upper"].null_count() == 2

    # 3. 4 期数据 [10, 20, 35, 40]：手工独立验算 t=2 (err=5.0), t=3 (err=-3.25)，仅 2 个独立回测点
    four_pts = _biz_view(
        {"month": ["2026-01", "2026-02", "2026-03", "2026-04"], "sales": [10.0, 20.0, 35.0, 40.0]},
        measures={"sales"},
        dimensions=("month",),
    )
    st4 = step(holt_node, State(four_pts), {}, LIMITS)
    assert st4.evaluation is not None
    assert st4.evaluation["backtest_points"] == 2
    assert st4.evaluation["backtest_mae"] == pytest.approx(4.125, abs=1e-6)
    assert st4.evaluation["backtest_rmse"] == pytest.approx(math.sqrt(17.78125), abs=1e-5)
    assert st4.evaluation["interval_available"] is True
    fc4 = st4.visible(False).filter(pl.col("record_kind") == "forecast")
    assert fc4["forecast_lower"].null_count() == 0
    assert fc4["forecast_upper"].null_count() == 0

    # 4. 移动平均仅 2 期数据：独立回测仅 1 点，不可估计残差标准差 -> 区间置空
    ma_node = TsForecastNode(
        id="fc_ma_short",
        type="ts_forecast",
        config_version=1,
        config=TsForecastConfig(
            time_column="month",
            value_column="sales",
            method="moving_avg",
            window=2,
            horizon=2,
        ),
    )
    st_ma2 = step(ma_node, State(two_pts), {}, LIMITS)
    assert st_ma2.evaluation is not None
    assert st_ma2.evaluation["backtest_points"] == 1
    assert st_ma2.evaluation["interval_available"] is False
    fc_ma2 = st_ma2.visible(False).filter(pl.col("record_kind") == "forecast")
    assert fc_ma2["forecast_lower"].null_count() == 2
    assert fc_ma2["forecast_upper"].null_count() == 2

    # 5. schema_only 模式不得输出伪 0.0 回测误差
    st_schema = step(holt_node, State(four_pts), {}, LIMITS, schema_only=True)
    assert st_schema.evaluation is not None
    assert st_schema.evaluation["backtest_mae"] is None
    assert st_schema.evaluation["backtest_rmse"] is None


def test_association_rules_apriori_metrics_and_non_causal_notice() -> None:
    """验证 Apriori 关联规则的支持度、置信度、提升度、共现次数精确值及非因果局限提示。"""
    # 10 笔订单：6 笔 {啤酒, 纸尿裤}，2 笔 {啤酒, 花生}，2 笔 {牛奶, 面包}
    rows_tx: list[str] = []
    rows_item: list[str] = []
    for i in range(6):
        rows_tx.extend([f"t{i}", f"t{i}"])
        rows_item.extend(["啤酒", "纸尿裤"])
    for i in range(6, 8):
        rows_tx.extend([f"t{i}", f"t{i}"])
        rows_item.extend(["啤酒", "花生"])
    for i in range(8, 10):
        rows_tx.extend([f"t{i}", f"t{i}"])
        rows_item.extend(["牛奶", "面包"])

    view = _biz_view(
        {"order_id": rows_tx, "sku": rows_item},
        measures=set(),
        dimensions=("order_id", "sku"),
    )
    node = AssociationRulesNode(
        id="n_assoc",
        type="association_rules",
        config_version=1,
        config=AssociationRulesConfig(
            transaction_column="order_id",
            item_column="sku",
            min_support=0.2,
            min_confidence=0.5,
            min_lift=1.0,
            max_rules=20,
        ),
    )
    st = step(node, State(view), {}, LIMITS)
    df = st.visible(False)
    assert st.grouped is True
    assert df.columns == ["antecedent", "consequent", "support", "confidence", "lift", "pair_count"]
    rules_by_pair = {(r["antecedent"], r["consequent"]): r for r in df.to_dicts()}

    r_bd = rules_by_pair[("啤酒", "纸尿裤")]
    assert r_bd["pair_count"] == 6
    assert r_bd["support"] == pytest.approx(0.6)
    assert r_bd["confidence"] == pytest.approx(6 / 8)
    assert r_bd["lift"] == pytest.approx((6 / 8) / 0.6)

    r_db = rules_by_pair[("纸尿裤", "啤酒")]
    assert r_db["pair_count"] == 6
    assert r_db["support"] == pytest.approx(0.6)
    assert r_db["confidence"] == pytest.approx(1.0)
    assert r_db["lift"] == pytest.approx(1.0 / 0.8)

    r_mm = rules_by_pair[("牛奶", "面包")]
    assert r_mm["pair_count"] == 2
    assert r_mm["support"] == pytest.approx(0.2)
    assert r_mm["confidence"] == pytest.approx(1.0)
    assert r_mm["lift"] == pytest.approx(5.0)

    assert st.evaluation is not None
    assert st.evaluation["transaction_count"] == 10
    assert st.evaluation["rule_count"] == df.height
    assert "统计关联不代表因果" in st.evaluation["limitation_notice"]
    assert any("统计关联不代表因果" in note for note in st.notes)


def test_all_ml_nodes_reject_person_detail_and_forbid_geospatial() -> None:
    """验证全部 5 个 ML 算子严拒未汇总涉人明细与已保护涉人汇总，并确认 Q32 无地理空间能力。"""
    assert (
        frozenset({"ml_cluster", "ml_supervised", "anomaly_detect", "ts_forecast", "association_rules"})
        == ML_NODE_TYPES
    )

    person_state = source(6)
    person_port = PortState.source(uuid4(), person_state.view)
    agg_state = step(AGG, person_state, {}, LIMITS)
    agg_port = person_port.advance(agg_state)

    nodes_raw = [
        MlClusterNode(
            id="c1", type="ml_cluster", config_version=1, config=MlClusterConfig(feature_columns=["score"], k=2)
        ),
        MlSupervisedNode(
            id="s1",
            type="ml_supervised",
            config_version=1,
            config=MlSupervisedConfig(task_kind="regression", feature_columns=["score"], target_column="score_2"),
        ),
        AnomalyDetectNode(
            id="a1", type="anomaly_detect", config_version=1, config=AnomalyDetectConfig(value_column="score")
        ),
        TsForecastNode(
            id="t1",
            type="ts_forecast",
            config_version=1,
            config=TsForecastConfig(time_column="department_name", value_column="score"),
        ),
        AssociationRulesNode(
            id="r1",
            type="association_rules",
            config_version=1,
            config=AssociationRulesConfig(transaction_column="department_name", item_column="score"),
        ),
    ]
    assert {n.type for n in nodes_raw} == ML_NODE_TYPES

    for node in nodes_raw:
        # 静态图校验必须拦截未汇总涉人明细与已保护涉人汇总
        assert operation_issue(node, person_port) == ("person_needs_aggregate", None)
        assert operation_issue(node, agg_port) == ("regroup_forbidden", None)
        # 运行时 step 纵深防御同样必须拒绝
        with pytest.raises(ValueError, match="涉人"):
            step(node, person_state, {}, LIMITS)
        with pytest.raises(ValueError, match="涉人"):
            step(node, agg_state, {}, LIMITS)

    # Q32 红线：全目录及新增 5 节点规格不含任何地理空间/地图/坐标/距离能力
    all_specs = registry.specs(manage=True, author=True)
    spec_text = json.dumps([s.model_dump(mode="json") for s in all_specs], ensure_ascii=False).lower()
    for forbidden in (
        "geospatial",
        "geojson",
        "latitude",
        "longitude",
        "choropleth",
        "spatial_join",
        "haversine",
        "经纬度",
        "坐标",
    ):
        assert forbidden not in spec_text
    ml_specs = [s for s in all_specs if s.type in ML_NODE_TYPES]
    ml_spec_text = json.dumps([s.model_dump(mode="json") for s in ml_specs], ensure_ascii=False).lower()
    for forbidden_ml in ("地理", "地图", "空间", "经纬度", "坐标", "geo", "spatial", "map"):
        assert forbidden_ml not in ml_spec_text

    # 验证 NodeEvidence 携带 ML 评估与局限提示，且不含原始行
    ds_id = uuid4()
    v = _biz_view({"val": [10.0, 11.0, 10.5, 10.2, 9.8, 100.0]}, measures={"val"}, dimensions=())
    plan = Plan.model_validate(
        {
            "schema_version": 2,
            "nodes": [
                {"type": "dataset", "id": "src", "config_version": 1, "config": {"dataset_id": str(ds_id)}},
                {
                    "type": "anomaly_detect",
                    "id": "ad",
                    "config_version": 1,
                    "config": {"value_column": "val", "method": "mad_z", "threshold": 3.0},
                },
            ],
            "edges": [_edge("src", "ad")],
        }
    )
    graph = PlanGraph(plan)
    graph.validate({ds_id: v}, [], {}, LIMITS)
    assert not graph.issues
    execution = Execution(
        tenant=uuid4(),
        account=uuid4(),
        employee=uuid4(),
        policy=1,
        config=(1, 1),
        dataset_versions={ds_id: 1},
        views={ds_id: v},
        values={},
        threshold=LIMITS.threshold,
        mode="run",
    )
    outputs = run_isolated(Job(LIMITS), graph, {ds_id: v}, execution.scope, None, lambda *_: None)
    ad_state = outputs["ad", "output"]
    ev_ctx = EvidenceContext(
        run_id=str(uuid4()),
        execution_mode="full",
        source_refs={
            ds_id: build_source_version_ref(dataset_id=ds_id, name="销售表", kind="file", version=1, input_version=1)
        },
    )
    ev = build_node_evidence(
        graph=graph,
        node=next(n for n in graph.order if n.id == "ad"),
        port="output",
        state=ad_state,
        output_columns=ad_state.visible(False).columns,
        display_row_count=ad_state.visible(False).height,
        limits=LIMITS,
        upstream_counts={("src", "output"): 6},
        context=ev_ctx,
    )
    assert any("异常检测" in line for line in ev.formula_or_metric_summary)
    assert any("模型局限提示" in line for line in ev.formula_or_metric_summary)


# =====================================================================
# 2. 增量节点缓存键规范性与完整 PG18 数据库闭环测试（Q36）
# =====================================================================


def test_node_cache_key_covers_all_11_isolation_dimensions() -> None:
    """验证缓存键对全部 11 项隔离维度中任意一项变更均产生不同 SHA-256。"""
    base_kwargs: dict[str, Any] = {
        "tenant_id": uuid4(),
        "owner_employee_id": uuid4(),
        "scope_signature_sha256": cache_service.compute_scope_signature_sha256({"scope": "east"}),
        "canvas_id": uuid4(),
        "node_id": "n_cluster",
        "port": "output",
        "upstream_plan_sha256": cache_service.compute_scope_signature_sha256({"plan": "v1"}),
        "dataset_versions": {"ds_1": 1},
        "rule_versions": {"rule_1": 1},
        "subflow_versions": {"sf_1": 1},
        "min_group_size": 5,
    }
    base_key = cache_service.build_node_cache_key(**base_kwargs)
    assert len(base_key) == 64
    assert base_key == cache_service.build_node_cache_key(**base_kwargs)

    mutations: list[dict[str, Any]] = [
        {"tenant_id": uuid4()},
        {"owner_employee_id": uuid4()},
        {"scope_signature_sha256": cache_service.compute_scope_signature_sha256({"scope": "west"})},
        {"canvas_id": uuid4()},
        {"node_id": "n_other"},
        {"port": "matched"},
        {"upstream_plan_sha256": cache_service.compute_scope_signature_sha256({"plan": "v2"})},
        {"dataset_versions": {"ds_1": 2}},
        {"rule_versions": {"rule_1": 2}},
        {"subflow_versions": {"sf_1": 2}},
        {"min_group_size": 10},
    ]
    for patch in mutations:
        mutated_key = cache_service.build_node_cache_key(**{**base_kwargs, **patch})
        assert mutated_key != base_key, f"修改 {patch} 后缓存键未变化"


def test_incremental_node_cache_full_lifecycle_on_real_pg18(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """在真实 PostgreSQL 18 上验证增量节点缓存全链路：
    1. 命中结果 SHA-256 与全量重算结果逐字节一致，且递增 hit_count 与 last_hit_at；
    2. 跨租户、跨调用者、改权限范围签名、改上游数据集/规则/子流程版本、改最小分组阈值均不命中；
    3. 临时 Excel 画布/分支禁止写缓存与命中；
    4. 未汇总涉人明细（person_key is not None）禁止写缓存与命中；
    5. 过期条目自动失效且 cleanup_expired_cache 同步物理回收文件与配额；
    6. 手动清除单画布缓存写入 TenantAuditAction.ANALYSIS_CACHE_PURGE 审计并回收托管文件。
    """
    storage_root = tmp_path / "tenant_storage"
    storage_root.mkdir(parents=True, exist_ok=True)

    with (
        temporary_platform_database(platform_admin_url) as (_p_db, p_url),
        temporary_tenant_database(platform_admin_url) as (_t_db, t_url),
    ):

        async def _scenario() -> None:
            p_engine = create_async_engine(p_url)
            t_engine = create_async_engine(t_url)
            p_factory = async_sessionmaker(p_engine, expire_on_commit=False)
            t_factory = async_sessionmaker(t_engine, expire_on_commit=False)

            try:
                tenant_id = uuid4()
                other_tenant_id = uuid4()
                acct_a = uuid4()
                acct_b = uuid4()
                dept_id = uuid4()
                emp_a = uuid4()
                emp_b = uuid4()
                ds_id = uuid4()
                canvas_id = uuid4()
                t0 = datetime(2026, 12, 15, 10, 0, 0, tzinfo=UTC)

                # 1. 初始化真实平台库套餐与租户记录（供 files_service.store_generated 读取配额）
                async with p_factory() as p_session:
                    init_acct = PlatformAccount(
                        id=acct_a,
                        username="analyst_a",
                        display_name="分析师甲",
                        email="analyst_a@example.com",
                        password_hash="hashed_pw_placeholder",
                        status=PlatformAccountStatus.ACTIVE,
                    )
                    plan_row = BillingPlan(
                        code="p3_cache_plan",
                        name="缓存测试套餐",
                        status=PlanStatus.ENABLED,
                        permission_codes=sorted(_ALL_ANALYSIS_PERMS),
                        storage_quota_gb=10,
                    )
                    p_session.add_all([init_acct, plan_row])
                    await p_session.flush()
                    tenant_row = Tenant(
                        id=tenant_id,
                        code="p3_cache_t1",
                        name="缓存测试租户",
                        plan_id=plan_row.id,
                        lifecycle_status=TenantLifecycleStatus.READY,
                        database_name="tenant_p3_cache_t1",
                        migration_status=TenantMigrationStatus.COMPLETED,
                        initiated_by_account_id=acct_a,
                    )
                    p_session.add(tenant_row)
                    await p_session.commit()

                # 2. 初始化真实租户库部门、双员工与正式画布
                plan_obj = Plan.model_validate(
                    {
                        "schema_version": 2,
                        "nodes": [
                            {"type": "dataset", "id": "src", "config_version": 1, "config": {"dataset_id": str(ds_id)}},
                            {
                                "type": "anomaly_detect",
                                "id": "ad",
                                "config_version": 1,
                                "config": {"value_column": "amount", "method": "mad_z", "threshold": 3.0},
                            },
                        ],
                        "edges": [_edge("src", "ad")],
                    }
                )
                excel_plan = Plan.model_validate(
                    {
                        "schema_version": 2,
                        "nodes": [
                            {
                                "type": "excel",
                                "id": "x_src",
                                "config_version": 1,
                                "config": {"columns": {"amount": "measure"}},
                            },
                            {
                                "type": "anomaly_detect",
                                "id": "ad",
                                "config_version": 1,
                                "config": {"value_column": "amount", "method": "mad_z", "threshold": 3.0},
                            },
                        ],
                        "edges": [_edge("x_src", "ad")],
                    }
                )

                async with t_factory() as t_session:
                    dept = Department(id=dept_id, name="市场分析部", sort_order=0)
                    employee_a = Employee(
                        id=emp_a,
                        account_id=acct_a,
                        employee_type=EmployeeType.MEMBER.value,
                        employee_no="E001",
                        display_name="分析师甲",
                        primary_department_id=dept_id,
                    )
                    employee_b = Employee(
                        id=emp_b,
                        account_id=acct_b,
                        employee_type=EmployeeType.MEMBER.value,
                        employee_no="E002",
                        display_name="分析师乙",
                        primary_department_id=dept_id,
                    )
                    canvas = AnalysisCanvas(
                        id=canvas_id,
                        name="异常检测画布",
                        created_by=emp_a,
                        project_id=None,
                        definition=plan_obj.model_dump(mode="json"),
                        is_recipe=False,
                        parameters=[],
                        confirmations={},
                        python_provenance={},
                        version=1,
                    )
                    t_session.add(dept)
                    await t_session.flush()
                    t_session.add_all([employee_a, employee_b])
                    await t_session.flush()
                    t_session.add(canvas)
                    await t_session.commit()

                ctx_a = _make_tenant_context(
                    tenant_id=tenant_id, account_id=acct_a, employee_id=emp_a, department_id=dept_id
                )
                ctx_b = _make_tenant_context(
                    tenant_id=tenant_id, account_id=acct_b, employee_id=emp_b, department_id=dept_id
                )
                ctx_other_tenant = _make_tenant_context(
                    tenant_id=other_tenant_id, account_id=acct_a, employee_id=emp_a, department_id=dept_id
                )

                # 执行一次真实算子得到源计算结果，并与全量重算结果对比 SHA-256
                biz_v = _biz_view(
                    {"region": ["华东"] * 5 + ["华南"], "amount": [100.0, 102.0, 99.0, 101.0, 98.0, 900.0]},
                    measures={"amount"},
                    dimensions=("region",),
                )
                ad_node = next(n for n in plan_obj.nodes if n.id == "ad")
                computed_state = step(ad_node, State(biz_v), {}, LIMITS)
                recomputed_state = step(ad_node, State(biz_v), {}, LIMITS)
                recomputed_sha = cache_service.compute_frame_sha256(recomputed_state.visible(False))

                upstream_sha = node_upstream_plan_sha256(plan_obj, [], "ad", "output")
                scope_east = cache_service.compute_scope_signature_sha256({"policy_v": 1, "regions": ["华东", "华南"]})
                scope_narrowed = cache_service.compute_scope_signature_sha256({"policy_v": 2, "regions": ["华东"]})
                ds_vers = {str(ds_id): 1}
                rule_vers = {"rule_a": 1}
                sf_vers = {"sf_a": 1}

                async with p_factory() as p_session, t_factory() as t_session:
                    # 3. 红线校验：临时 Excel 画布禁止写缓存
                    with pytest.raises(AppError) as exc_excel:
                        await cache_service.store_node_cache(
                            ctx_a,
                            t_session,
                            p_session,
                            canvas_id=canvas_id,
                            node_id="ad",
                            scope_signature_sha256=scope_east,
                            upstream_plan_sha256=upstream_sha,
                            dataset_versions=ds_vers,
                            storage_root=storage_root,
                            state=computed_state,
                            plan=excel_plan,
                            clock=lambda: t0,
                        )
                    assert exc_excel.value.code is ErrorCode.VALIDATION_FAILED
                    assert exc_excel.value.detail == {"reason": "temp_excel_not_cacheable"}

                    # 4. 红线校验：未汇总涉人明细禁止写缓存
                    raw_person_state = source(6)
                    with pytest.raises(AppError) as exc_person:
                        await cache_service.store_node_cache(
                            ctx_a,
                            t_session,
                            p_session,
                            canvas_id=canvas_id,
                            node_id="ad",
                            scope_signature_sha256=scope_east,
                            upstream_plan_sha256=upstream_sha,
                            dataset_versions=ds_vers,
                            storage_root=storage_root,
                            state=raw_person_state,
                            plan=plan_obj,
                            clock=lambda: t0,
                        )
                    assert exc_person.value.code is ErrorCode.PERMISSION_DENIED
                    assert exc_person.value.detail == {"reason": "person_detail_not_cacheable"}

                    # 5. 正常写入增量缓存并验证命中逐字节 SHA-256 一致
                    stored = await cache_service.store_node_cache(
                        ctx_a,
                        t_session,
                        p_session,
                        canvas_id=canvas_id,
                        node_id="ad",
                        port="output",
                        scope_signature_sha256=scope_east,
                        upstream_plan_sha256=upstream_sha,
                        dataset_versions=ds_vers,
                        rule_versions=rule_vers,
                        subflow_versions=sf_vers,
                        min_group_size=5,
                        storage_root=storage_root,
                        state=computed_state,
                        plan=plan_obj,
                        ttl_seconds=600,
                        clock=lambda: t0,
                        commit=True,
                    )
                    assert stored.result_sha256 == recomputed_sha
                    assert stored.row_count == 6
                    assert stored.hit_count == 0
                    stored_file_id_1 = stored.stored_file_id

                    # 命中校验：同人 + 同范围 + 同版本 + 未过期
                    hit = await cache_service.lookup_node_cache(
                        ctx_a,
                        t_session,
                        canvas_id=canvas_id,
                        node_id="ad",
                        port="output",
                        scope_signature_sha256=scope_east,
                        upstream_plan_sha256=upstream_sha,
                        dataset_versions=ds_vers,
                        rule_versions=rule_vers,
                        subflow_versions=sf_vers,
                        min_group_size=5,
                        storage_root=storage_root,
                        plan=plan_obj,
                        clock=lambda: t0 + timedelta(seconds=60),
                    )
                    assert hit is not None
                    assert hit.result_sha256 == recomputed_sha
                    assert cache_service.compute_frame_sha256(hit.frame) == recomputed_sha
                    assert hit.frame.equals(recomputed_state.visible(False))
                    assert hit.entry.hit_count == 1
                    assert hit.entry.last_hit_at == t0 + timedelta(seconds=60)
                    await t_session.commit()

                    # 6. 严格隔离测试：跨人/跨租户/改范围/改上游版本/改阈值/临时 Excel/涉人明细均不命中
                    async def _lookup(
                        actor_ctx: TenantContext = ctx_a,
                        *,
                        scope_sig: str = scope_east,
                        ds_v: dict[str, int] = ds_vers,
                        rule_v: dict[str, int] = rule_vers,
                        sf_v: dict[str, int] = sf_vers,
                        min_grp: int = 5,
                        lookup_plan: Plan = plan_obj,
                        p_key: str | None = None,
                        at: datetime = t0 + timedelta(seconds=120),
                    ) -> cache_service.CachedNodeResult | None:
                        return await cache_service.lookup_node_cache(
                            actor_ctx,
                            t_session,
                            canvas_id=canvas_id,
                            node_id="ad",
                            port="output",
                            scope_signature_sha256=scope_sig,
                            upstream_plan_sha256=upstream_sha,
                            dataset_versions=ds_v,
                            rule_versions=rule_v,
                            subflow_versions=sf_v,
                            min_group_size=min_grp,
                            storage_root=storage_root,
                            plan=lookup_plan,
                            person_key=p_key,
                            clock=lambda: at,
                        )

                    # 跨调用者不命中
                    assert await _lookup(ctx_b) is None
                    # 跨租户不命中
                    assert await _lookup(ctx_other_tenant) is None
                    # 权限范围收窄后实时签名变化不命中
                    assert await _lookup(scope_sig=scope_narrowed) is None
                    # 上游数据集版本升级不命中
                    assert await _lookup(ds_v={str(ds_id): 2}) is None
                    # 规则版本升级不命中
                    assert await _lookup(rule_v={"rule_a": 2}) is None
                    # 子流程版本升级不命中
                    assert await _lookup(sf_v={"sf_a": 2}) is None
                    # 小样本阈值变更不命中
                    assert await _lookup(min_grp=10) is None
                    # 临时 Excel 计划强制未命中
                    assert await _lookup(lookup_plan=excel_plan) is None
                    # 未汇总涉人明细强制未命中
                    assert await _lookup(p_key="person_id") is None

                    # 7. TTL 过期失效 + cleanup_expired_cache 回收物理文件与配额
                    assert await _lookup(at=t0 + timedelta(seconds=601)) is None
                    listed_active = await cache_service.list_canvas_cache_entries(
                        ctx_a,
                        t_session,
                        canvas_id=canvas_id,
                        clock=lambda: t0 + timedelta(seconds=601),
                    )
                    assert listed_active.total == 0

                    cleanup_res = await cache_service.cleanup_expired_cache(
                        t_session,
                        tenant_id=tenant_id,
                        storage_root=storage_root,
                        clock=lambda: t0 + timedelta(seconds=601),
                        commit=True,
                    )
                    assert cleanup_res.purged_count == 1
                    assert cleanup_res.released_file_count == 1
                    sf_1 = await t_session.get(StoredFile, stored_file_id_1)
                    assert sf_1 is not None
                    assert sf_1.status == FileStatus.PURGED.value
                    usage_after_expire = await t_session.get(TenantStorageUsage, 1)
                    assert usage_after_expire is not None
                    assert usage_after_expire.used_bytes == 0
                    assert usage_after_expire.file_count == 0

                    # 8. 重新写入缓存，验证同键覆写同步回收旧文件、无权用户不可清除、以及手动清除落审计并回收文件
                    t1 = t0 + timedelta(minutes=20)
                    stored_2 = await cache_service.store_node_cache(
                        ctx_a,
                        t_session,
                        p_session,
                        canvas_id=canvas_id,
                        node_id="ad",
                        port="output",
                        scope_signature_sha256=scope_east,
                        upstream_plan_sha256=upstream_sha,
                        dataset_versions=ds_vers,
                        rule_versions=rule_vers,
                        subflow_versions=sf_vers,
                        min_group_size=5,
                        storage_root=storage_root,
                        state=computed_state,
                        plan=plan_obj,
                        ttl_seconds=1800,
                        clock=lambda: t1,
                        commit=True,
                    )
                    stored_file_id_2 = stored_2.stored_file_id
                    # 同缓存键覆写必须回收被替换的旧托管文件，避免孤儿文件残留
                    stored_2_updated = await cache_service.store_node_cache(
                        ctx_a,
                        t_session,
                        p_session,
                        canvas_id=canvas_id,
                        node_id="ad",
                        port="output",
                        scope_signature_sha256=scope_east,
                        upstream_plan_sha256=upstream_sha,
                        dataset_versions=ds_vers,
                        rule_versions=rule_vers,
                        subflow_versions=sf_vers,
                        min_group_size=5,
                        storage_root=storage_root,
                        state=computed_state,
                        plan=plan_obj,
                        ttl_seconds=1800,
                        clock=lambda: t1 + timedelta(seconds=5),
                        commit=True,
                    )
                    assert stored_2_updated.stored_file_id != stored_file_id_2
                    sf_2_replaced = await t_session.get(StoredFile, stored_file_id_2)
                    assert sf_2_replaced is not None
                    assert sf_2_replaced.status == FileStatus.PURGED.value
                    stored_file_id_2 = stored_2_updated.stored_file_id

                    # 无画布管理权的其他员工禁止越权清理他人画布缓存
                    ctx_b_viewer = _make_tenant_context(
                        tenant_id=tenant_id,
                        account_id=acct_b,
                        employee_id=emp_b,
                        department_id=dept_id,
                        permissions=frozenset({ANALYSIS_CANVAS_READ, ANALYSIS_CANVAS_EXECUTE}),
                    )
                    with pytest.raises(AppError) as exc_denied:
                        await cache_service.purge_canvas_cache(
                            ctx_b_viewer,
                            t_session,
                            canvas_id=canvas_id,
                            storage_root=storage_root,
                            clock=lambda: t1 + timedelta(seconds=10),
                        )
                    assert exc_denied.value.code is ErrorCode.NOT_FOUND

                    listed_before_purge = await cache_service.list_canvas_cache_entries(
                        ctx_a,
                        t_session,
                        canvas_id=canvas_id,
                        clock=lambda: t1 + timedelta(seconds=10),
                    )
                    assert listed_before_purge.total == 1

                    purge_res = await cache_service.purge_canvas_cache(
                        ctx_a,
                        t_session,
                        canvas_id=canvas_id,
                        storage_root=storage_root,
                        clock=lambda: t1 + timedelta(seconds=30),
                        commit=True,
                    )
                    assert purge_res.canvas_id == canvas_id
                    assert purge_res.purged_count == 1
                    assert purge_res.released_file_count == 1

                    # 验证数据库缓存行已清空、托管文件已物理回收、配额归零、审计已落库
                    remaining_rows = list(
                        (
                            await t_session.execute(
                                sa.select(AnalysisNodeCache).where(AnalysisNodeCache.canvas_id == canvas_id)
                            )
                        )
                        .scalars()
                        .all()
                    )
                    assert remaining_rows == []

                    sf_2 = await t_session.get(StoredFile, stored_file_id_2)
                    assert sf_2 is not None
                    assert sf_2.status == FileStatus.PURGED.value

                    usage_after_purge = await t_session.get(TenantStorageUsage, 1)
                    assert usage_after_purge is not None
                    assert usage_after_purge.used_bytes == 0
                    assert usage_after_purge.file_count == 0

                    audits = list(
                        (
                            await t_session.execute(
                                sa.select(TenantAuditEvent).where(
                                    TenantAuditEvent.action == TenantAuditAction.ANALYSIS_CACHE_PURGE.value
                                )
                            )
                        )
                        .scalars()
                        .all()
                    )
                    assert len(audits) == 1
                    assert audits[0].actor_employee_id == emp_a
                    assert audits[0].target_id == str(canvas_id)
                    assert audits[0].detail == {"canvas_id": str(canvas_id), "purged_count": 1}
            finally:
                await t_engine.dispose()
                await p_engine.dispose()

        with bind_config_store(ConfigStore.create_defaults_store(secret_box=SecretBox(generate_encryption_key()))):
            asyncio.run(_scenario())
