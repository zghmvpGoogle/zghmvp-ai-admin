"""平台任务契约集中登记处（仅登记任务名、参数版本映射与队列，不含具体任务执行体）。"""

from typing import Final

from app.modules.access_reviews.schemas import (
    ACCESS_REVIEW_QUARTERLY_SWEEP_TASK_NAME,
    INACTIVE_MEMBER_SWEEP_TASK_NAME,
    PeriodicAccessReviewPayload,
)
from app.modules.ai.schemas import (
    AI_RELEASE_STALE_RESERVATIONS_TASK_NAME,
    AiReleaseStaleReservationsPayload,
)
from app.modules.announcements.schemas import (
    ANNOUNCEMENT_PUBLISH_TASK_NAME,
    PLATFORM_ANNOUNCEMENT_PUBLISH_TASK_NAME,
    AnnouncementPublishPayload,
    PlatformAnnouncementPublishPayload,
)
from app.modules.assessments.schemas import (
    ASSESSMENT_EXTRACT_FORMULA_TASK_NAME,
    ASSESSMENT_RUN_EXECUTE_TASK_NAME,
    AssessmentExtractFormulaPayload,
    AssessmentRunExecutePayload,
)
from app.modules.audit.schemas import (
    AUDIT_PLATFORM_RETENTION_TASK_NAME,
    RETENTION_TENANT_FANOUT_TASK_NAME,
    RETENTION_TENANT_SWEEP_TASK_NAME,
    PeriodicRetentionPayload,
    TenantRetentionSweepPayload,
)
from app.modules.exports.schemas import EXPORT_GENERATE_TASK_NAME, ExportGeneratePayload
from app.modules.ops.schemas import (
    OPS_DAILY_BACKUP_TASK_NAME,
    OPS_HEALTH_SWEEP_TASK_NAME,
    PeriodicOpsPayload,
)
from app.modules.tenants.schemas import (
    TENANT_DROP_DATABASE_TASK_NAME,
    TENANT_PROVISION_TASK_NAME,
    TenantDropDatabasePayload,
    TenantProvisionPayload,
)
from app.tasks.registry import DEFAULT_QUEUE, DEFAULT_TASK_REGISTRY, TaskContract

# 租户 6 步开通任务契约（S2-T8 登记名与 v1 参数模型，S2-T9 挂载 6 步执行体）
TENANT_PROVISION_CONTRACT: Final[TaskContract] = DEFAULT_TASK_REGISTRY.register_contract(
    name=TENANT_PROVISION_TASK_NAME,
    payload_models={1: TenantProvisionPayload},
    queue=DEFAULT_QUEUE,
)

# 已删租户物理数据库清理系统任务契约（由具备迁移账号凭据的 worker 执行 DDL）
TENANT_DROP_DATABASE_CONTRACT: Final[TaskContract] = DEFAULT_TASK_REGISTRY.register_contract(
    name=TENANT_DROP_DATABASE_TASK_NAME,
    payload_models={1: TenantDropDatabasePayload},
    queue=DEFAULT_QUEUE,
)

# 正式导出异步生成任务契约（S3A-M5 / #56）
EXPORT_GENERATE_CONTRACT: Final[TaskContract] = DEFAULT_TASK_REGISTRY.register_contract(
    name=EXPORT_GENERATE_TASK_NAME,
    payload_models={1: ExportGeneratePayload},
    queue=DEFAULT_QUEUE,
)

# 平台审计分区周期留存清理契约（S5A-P3 / #103）
AUDIT_PLATFORM_RETENTION_CONTRACT: Final[TaskContract] = DEFAULT_TASK_REGISTRY.register_contract(
    name=AUDIT_PLATFORM_RETENTION_TASK_NAME,
    payload_models={1: PeriodicRetentionPayload},
    queue=DEFAULT_QUEUE,
)

# 全平台租户留存清理每日扇出契约（S5A-P3 / #103）
RETENTION_TENANT_FANOUT_CONTRACT: Final[TaskContract] = DEFAULT_TASK_REGISTRY.register_contract(
    name=RETENTION_TENANT_FANOUT_TASK_NAME,
    payload_models={1: PeriodicRetentionPayload},
    queue=DEFAULT_QUEUE,
)

# 单租户审计分区与文件留存清理契约（S5A-P3 / #103）
RETENTION_TENANT_SWEEP_CONTRACT: Final[TaskContract] = DEFAULT_TASK_REGISTRY.register_contract(
    name=RETENTION_TENANT_SWEEP_TASK_NAME,
    payload_models={1: TenantRetentionSweepPayload},
    queue=DEFAULT_QUEUE,
)

# 租户公告收件快照与激活任务契约（S5B-P2 / #116）
ANNOUNCEMENT_PUBLISH_CONTRACT: Final[TaskContract] = DEFAULT_TASK_REGISTRY.register_contract(
    name=ANNOUNCEMENT_PUBLISH_TASK_NAME,
    payload_models={1: AnnouncementPublishPayload},
    queue=DEFAULT_QUEUE,
)

# 平台公告跨租户收件快照与激活任务契约（S5B-P2 / #116）
PLATFORM_ANNOUNCEMENT_PUBLISH_CONTRACT: Final[TaskContract] = DEFAULT_TASK_REGISTRY.register_contract(
    name=PLATFORM_ANNOUNCEMENT_PUBLISH_TASK_NAME,
    payload_models={1: PlatformAnnouncementPublishPayload},
    queue=DEFAULT_QUEUE,
)

# AI 孤立额度预留释放与限流事件清理周期任务契约（S6-P1 / #122）
AI_RELEASE_STALE_RESERVATIONS_CONTRACT: Final[TaskContract] = DEFAULT_TASK_REGISTRY.register_contract(
    name=AI_RELEASE_STALE_RESERVATIONS_TASK_NAME,
    payload_models={1: AiReleaseStaleReservationsPayload},
    queue=DEFAULT_QUEUE,
)

# 平台运维健康巡检与告警对账周期任务契约（S7A-P1 / #130）
OPS_HEALTH_SWEEP_CONTRACT: Final[TaskContract] = DEFAULT_TASK_REGISTRY.register_contract(
    name=OPS_HEALTH_SWEEP_TASK_NAME,
    payload_models={1: PeriodicOpsPayload},
    queue=DEFAULT_QUEUE,
)

# 每日全实例物理基础备份、逐库导出与留存清理周期任务契约（S7A-P2 / #131）
OPS_DAILY_BACKUP_CONTRACT: Final[TaskContract] = DEFAULT_TASK_REGISTRY.register_contract(
    name=OPS_DAILY_BACKUP_TASK_NAME,
    payload_models={1: PeriodicOpsPayload},
    queue=DEFAULT_QUEUE,
)

# 季度权限复核批次自动生成周期任务契约（v2 S7B-2）
ACCESS_REVIEW_QUARTERLY_SWEEP_CONTRACT: Final[TaskContract] = DEFAULT_TASK_REGISTRY.register_contract(
    name=ACCESS_REVIEW_QUARTERLY_SWEEP_TASK_NAME,
    payload_models={1: PeriodicAccessReviewPayload},
    queue=DEFAULT_QUEUE,
)

# 长期未登录成员关系自动停用巡检周期任务契约（v2 S7B-2）
INACTIVE_MEMBER_SWEEP_CONTRACT: Final[TaskContract] = DEFAULT_TASK_REGISTRY.register_contract(
    name=INACTIVE_MEMBER_SWEEP_TASK_NAME,
    payload_models={1: PeriodicAccessReviewPayload},
    queue=DEFAULT_QUEUE,
)

# 考核方案 AI 结构化公式提取异步任务契约（v2 Pack 5）
ASSESSMENT_EXTRACT_FORMULA_CONTRACT: Final[TaskContract] = DEFAULT_TASK_REGISTRY.register_contract(
    name=ASSESSMENT_EXTRACT_FORMULA_TASK_NAME,
    payload_models={1: AssessmentExtractFormulaPayload},
    queue=DEFAULT_QUEUE,
)

# 月度考核正式计算异步任务契约（v2 #213）
ASSESSMENT_RUN_EXECUTE_CONTRACT: Final[TaskContract] = DEFAULT_TASK_REGISTRY.register_contract(
    name=ASSESSMENT_RUN_EXECUTE_TASK_NAME,
    payload_models={1: AssessmentRunExecutePayload},
    queue=DEFAULT_QUEUE,
)

__all__ = [
    "ACCESS_REVIEW_QUARTERLY_SWEEP_CONTRACT",
    "ACCESS_REVIEW_QUARTERLY_SWEEP_TASK_NAME",
    "AI_RELEASE_STALE_RESERVATIONS_CONTRACT",
    "AI_RELEASE_STALE_RESERVATIONS_TASK_NAME",
    "ANNOUNCEMENT_PUBLISH_CONTRACT",
    "ANNOUNCEMENT_PUBLISH_TASK_NAME",
    "ASSESSMENT_EXTRACT_FORMULA_CONTRACT",
    "ASSESSMENT_EXTRACT_FORMULA_TASK_NAME",
    "ASSESSMENT_RUN_EXECUTE_CONTRACT",
    "ASSESSMENT_RUN_EXECUTE_TASK_NAME",
    "AUDIT_PLATFORM_RETENTION_CONTRACT",
    "AUDIT_PLATFORM_RETENTION_TASK_NAME",
    "EXPORT_GENERATE_CONTRACT",
    "EXPORT_GENERATE_TASK_NAME",
    "INACTIVE_MEMBER_SWEEP_CONTRACT",
    "INACTIVE_MEMBER_SWEEP_TASK_NAME",
    "OPS_DAILY_BACKUP_CONTRACT",
    "OPS_DAILY_BACKUP_TASK_NAME",
    "OPS_HEALTH_SWEEP_CONTRACT",
    "OPS_HEALTH_SWEEP_TASK_NAME",
    "PLATFORM_ANNOUNCEMENT_PUBLISH_CONTRACT",
    "PLATFORM_ANNOUNCEMENT_PUBLISH_TASK_NAME",
    "RETENTION_TENANT_FANOUT_CONTRACT",
    "RETENTION_TENANT_FANOUT_TASK_NAME",
    "RETENTION_TENANT_SWEEP_CONTRACT",
    "RETENTION_TENANT_SWEEP_TASK_NAME",
    "TENANT_DROP_DATABASE_CONTRACT",
    "TENANT_DROP_DATABASE_TASK_NAME",
    "TENANT_PROVISION_CONTRACT",
    "TENANT_PROVISION_TASK_NAME",
    "AiReleaseStaleReservationsPayload",
    "AnnouncementPublishPayload",
    "AssessmentExtractFormulaPayload",
    "AssessmentRunExecutePayload",
    "ExportGeneratePayload",
    "PeriodicAccessReviewPayload",
    "PeriodicOpsPayload",
    "PeriodicRetentionPayload",
    "PlatformAnnouncementPublishPayload",
    "TenantDropDatabasePayload",
    "TenantProvisionPayload",
    "TenantRetentionSweepPayload",
]
