"""第四阶段商业套餐分析配额与多租户公平并发调度数据契约（P4-04 / #364，Q54 / Q55）。"""

from __future__ import annotations

from typing import Final

from pydantic import Field

from app.engine.analytics.registry import Strict

QUOTA_KEY_PROJECTS: Final[str] = "analysis_projects"
QUOTA_KEY_CONCURRENT_RUNS: Final[str] = "analysis_concurrent_runs"
QUOTA_KEY_SCHEDULES: Final[str] = "analysis_schedules"
QUOTA_KEY_SHARE_LINKS: Final[str] = "analysis_share_links"


class AnalysisQuotaUsageItem(Strict):
    """单项可计数分析资源配额的实时使用情况。"""

    key: str = Field(
        description=(
            "配额项稳定键名（analysis_projects / analysis_concurrent_runs / analysis_schedules / analysis_share_links）"
        )
    )
    label: str = Field(description="配额项中文展示名称")
    used: int = Field(ge=0, description="当前已占用数量")
    limit: int = Field(ge=0, description="当前生效额度上限")
    remaining: int = Field(ge=0, description="当前剩余可用额度")
    unit: str = Field(description="计量单位（个 / 条）")
    exceeded: bool = Field(description="当前用量是否已达到或超出上限（含上限为 0 的禁用项）")


class FairnessSchedulerSnapshot(Strict):
    """进程级多租户公平并发调度器当前实时观测快照（Q54）。"""

    global_max_concurrent: int = Field(ge=1, description="全局并发运行槽位上限")
    active_total: int = Field(ge=0, description="进程内全局当前活跃运行数")
    queued_total: int = Field(ge=0, description="进程内全局当前排队等待数")
    tenant_active: int = Field(ge=0, description="当前租户进程内活跃运行数")
    tenant_queued: int = Field(ge=0, description="当前租户进程内排队等待数")
    effective_tenant_limit: int = Field(ge=1, description="当前租户实际生效的并发运行上限")


class AnalysisQuotasSummaryResponse(Strict):
    """租户当前商业套餐分析配额、实时用量、外链开关与公平调度器快照汇总（Q54 / Q55）。"""

    plan_code: str = Field(description="租户当前绑定功能套餐编码")
    plan_name: str = Field(description="租户当前绑定功能套餐名称")
    max_analysis_projects: int = Field(ge=1, description="套餐允许的活跃分析项目上限")
    max_analysis_concurrent_runs: int = Field(ge=1, description="套餐允许的单租户最大并发分析运行数")
    effective_concurrent_runs_limit: int = Field(
        ge=1,
        description="单租户实际生效并发分析运行上限（取套餐上限与 analysis.concurrent_per_tenant 配置的较小值）",
    )
    max_analysis_schedules: int = Field(ge=0, description="套餐允许的启用中后台调度上限")
    max_analysis_share_links: int = Field(ge=0, description="套餐允许的有效外部只读分享链接上限")
    analysis_history_retention_days: int = Field(ge=7, description="套餐配置的分析历史版本留存天数")
    external_sharing_enabled: bool = Field(description="当前租户是否已开启外部只读分享链接能力")
    external_embed_enabled: bool = Field(description="当前租户是否已开启受控 iframe 嵌入能力")
    items: list[AnalysisQuotaUsageItem] = Field(
        description="4 项可计数配额实时用量明细（分析项目、并发运行、后台调度、有效外链）",
    )
    fairness: FairnessSchedulerSnapshot = Field(description="多租户公平并发调度器当前实时快照")


__all__ = [
    "QUOTA_KEY_CONCURRENT_RUNS",
    "QUOTA_KEY_PROJECTS",
    "QUOTA_KEY_SCHEDULES",
    "QUOTA_KEY_SHARE_LINKS",
    "AnalysisQuotaUsageItem",
    "AnalysisQuotasSummaryResponse",
    "FairnessSchedulerSnapshot",
]
