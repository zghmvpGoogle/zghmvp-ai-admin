"""纯计算引擎包：公式定义、Polars 算子、沙箱 DuckDB 数据源提取与单计划考核执行器。

本包为纯计算层，严禁依赖 FastAPI、ORM、鉴权、多租户上下文、任务队列或通知底座。
"""

from app.engine.runner import (
    AssessmentRunResult,
    EmployeeAssessmentRecord,
    MetricTraceResult,
    build_assessment_plan,
    run_assessment,
)

__all__ = [
    "AssessmentRunResult",
    "EmployeeAssessmentRecord",
    "MetricTraceResult",
    "build_assessment_plan",
    "run_assessment",
]
