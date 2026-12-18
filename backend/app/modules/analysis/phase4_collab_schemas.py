"""第四阶段画布实时协同在线状态、节点软锁、三方冲突合并与成果审核 DTO（P4-02 / #362，Q52）。

不注册为 AI 工具：本模块仅为实时协同、三方合并与成果审核接口的数据契约，供服务层与路由层共用。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal, Self
from uuid import UUID

from pydantic import Field, JsonValue, field_validator, model_validator

from app.db.tenant.analysis import (
    AnalysisDeliverableKind,
    AnalysisDeliverableReviewStatus,
)
from app.engine.analytics.registry import Strict

CanvasPresenceAction = Literal["heartbeat", "acquire_lock", "release_lock", "leave"]
MergeConflictKind = Literal[
    "node_both_modified",
    "node_delete_modify",
    "edge_both_modified",
    "edge_delete_modify",
    "parameter_both_modified",
    "parameter_delete_modify",
    "name_both_modified",
]
MergeEntityKind = Literal["node", "edge", "parameter", "canvas_meta"]
MergeConflictResolutionChoice = Literal["use_server", "use_local"]
DeliverableReviewDecision = Literal["approved", "changes_requested", "cancelled"]


# ---------------------------------------------------------------------------
# 1. 画布实时协同在线状态与节点软锁 DTO
# ---------------------------------------------------------------------------


class CanvasPresenceHeartbeatRequest(Strict):
    """画布实时协同心跳与节点软锁操作请求。"""

    base_version: int = Field(default=1, ge=1, description="客户端当前编辑所基于的画布版本号")
    focused_node_id: str | None = Field(default=None, max_length=64, description="当前选中或聚焦的画布节点标识")
    action: CanvasPresenceAction = Field(
        default="heartbeat",
        description="协同动作：heartbeat 续期心跳 / acquire_lock 申请节点软锁 / release_lock 释放软锁 / leave 离开画布",
    )
    lock_node_id: str | None = Field(default=None, max_length=64, description="申请或释放软锁的目标节点标识")

    @field_validator("focused_node_id", "lock_node_id")
    @classmethod
    def _clean_optional_node_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        clean = value.strip()
        return clean or None

    @model_validator(mode="after")
    def _validate_action_fields(self) -> Self:
        if self.action == "acquire_lock" and self.lock_node_id is None:
            raise ValueError("申请节点软锁时必须指定目标节点标识 lock_node_id")
        return self


class CanvasCollaboratorPresenceItem(Strict):
    """单个在线协作者的实时状态与节点软锁信息。"""

    employee_id: UUID = Field(description="在线协作者员工编号")
    display_name: str = Field(description="协作者展示姓名（超出员工通讯录范围时脱敏显示为「协作者」）")
    is_self: bool = Field(description="是否为当前登录员工本人")
    focused_node_id: str | None = Field(default=None, description="协作者当前聚焦的节点标识")
    locked_node_id: str | None = Field(default=None, description="协作者当前持有软锁的节点标识")
    lock_acquired_at: datetime | None = Field(default=None, description="当前节点软锁获取时间")
    base_version: int = Field(ge=1, description="协作者本地工作副本所基于的画布版本号")
    last_seen_at: datetime = Field(description="协作者最近一次心跳时间")
    expires_at: datetime = Field(description="在线状态与软锁自动过期时间")


class CanvasPresenceResponse(Strict):
    """画布当前在线协作者状态与节点软锁总览响应。"""

    canvas_id: UUID = Field(description="画布编号")
    server_version: int = Field(ge=1, description="服务端画布当前最新版本号")
    ttl_seconds: int = Field(ge=1, description="在线状态与节点软锁自动过期时间（秒）")
    items: list[CanvasCollaboratorPresenceItem] = Field(description="当前有效在线协作者列表")


class CanvasCollabWsTicketResponse(Strict):
    """画布实时 CRDT 协同 WebSocket 一次性握手票据响应（BL-032C / ADR 0026）。"""

    ticket: str = Field(
        min_length=16,
        max_length=128,
        description="一次性短效握手票据（仅通过子协议头提交，禁止放入 URL）",
    )
    protocol: Literal["zghmvp-crdt.v1"] = Field(default="zghmvp-crdt.v1", description="协商使用的 WebSocket 子协议名称")
    ws_path: str = Field(description="同源 WebSocket 握手路径（不含查询串与凭据）")
    expires_at: datetime = Field(description="票据过期时间（UTC，默认 30 秒内一次性消费）")
    base_version: int = Field(ge=1, description="签发票据时画布对应的正式基线版本号")
    server_epoch: int = Field(ge=1, description="当前画布协同文档代次（每次正式保存/回滚/合并递增）")
    can_edit: bool = Field(description="当前账号在本次连接中是否具备画布草稿协同编辑权（只读协作者为 false）")


# ---------------------------------------------------------------------------
# 2. 确定性三方冲突合并预览与应用 DTO
# ---------------------------------------------------------------------------


class MergeConflictItem(Strict):
    """单条画布三方合并冲突明细（需要人工选择保留服务端或本地版本）。"""

    conflict_key: str = Field(description="确定性冲突唯一键（用于提交合并决议映射）")
    entity_kind: MergeEntityKind = Field(description="冲突实体类别：node / edge / parameter / canvas_meta")
    entity_id: str = Field(description="冲突实体标识（节点 ID、连线 ID、参数名或画布属性名）")
    conflict_kind: MergeConflictKind = Field(description="冲突类型")
    summary: str = Field(description="面向用户的冲突中文说明")
    base_value: JsonValue = Field(description="共同历史基线版本中的值")
    server_value: JsonValue = Field(description="服务端最新版本中的值")
    local_value: JsonValue = Field(description="本地待合并版本中的值")


class CanvasThreeWayMergeSummary(Strict):
    """三方合并相对基线的结构变更与冲突统计摘要。"""

    added_nodes: int = Field(ge=0, description="相对基线新增的节点数量")
    updated_nodes: int = Field(ge=0, description="相对基线修改的节点数量")
    removed_nodes: int = Field(ge=0, description="相对基线删除的节点数量")
    added_edges: int = Field(ge=0, description="相对基线新增的连线数量")
    updated_edges: int = Field(ge=0, description="相对基线修改的连线数量")
    removed_edges: int = Field(ge=0, description="相对基线删除的连线数量")
    conflict_count: int = Field(ge=0, description="检测到的未解决冲突总数")


class CanvasThreeWayMergePreviewRequest(Strict):
    """画布三方冲突合并预览请求。"""

    base_version: int = Field(ge=1, description="本地编辑所基于的画布历史基线版本号")
    local_definition: dict[str, Any] = Field(description="本地待合并的画布定义 JSON")
    local_name: str | None = Field(default=None, max_length=80, description="可选：本地修改后的画布名称")
    local_parameters: list[dict[str, Any]] | None = Field(default=None, description="可选：本地修改后的配方参数列表")

    @field_validator("local_name")
    @classmethod
    def _clean_local_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        clean = value.strip()
        if not clean:
            raise ValueError("画布名称不能为空白字符串")
        return clean


class CanvasThreeWayMergePreviewResponse(Strict):
    """画布三方冲突合并预览结果。"""

    canvas_id: UUID = Field(description="画布编号")
    base_version: int = Field(ge=1, description="共同历史基线版本号")
    server_version: int = Field(ge=1, description="服务端当前最新版本号")
    can_auto_merge: bool = Field(description="是否零冲突且可直接自动合并")
    conflicts: list[MergeConflictItem] = Field(description="检测到的冲突列表")
    merged_name: str = Field(description="合并预览后的画布名称")
    merged_definition: dict[str, Any] = Field(description="合并预览后的画布定义")
    merged_parameters: list[dict[str, Any]] = Field(description="合并预览后的配方参数列表")
    summary: CanvasThreeWayMergeSummary = Field(description="结构变更与冲突统计摘要")


class CanvasThreeWayMergeApplyRequest(CanvasThreeWayMergePreviewRequest):
    """画布三方冲突合并正式落盘请求（带服务端版本乐观锁与逐项冲突裁决）。"""

    expected_server_version: int = Field(ge=1, description="期望的服务端当前版本号（乐观锁校验）")
    resolutions: dict[str, MergeConflictResolutionChoice] = Field(
        default_factory=dict,
        description="逐项冲突的人工裁决映射（conflict_key -> use_server / use_local）",
    )
    sql_confirmations: dict[str, str] = Field(
        default_factory=dict,
        description="AI 起草 SQL 节点的人工核对确认摘要映射（node_id -> sql_sha256）",
    )


class CanvasThreeWayMergeApplyResponse(Strict):
    """画布三方冲突合并正式落盘结果。"""

    canvas_id: UUID = Field(description="画布编号")
    base_version: int = Field(ge=1, description="共同历史基线版本号")
    previous_server_version: int = Field(ge=1, description="合并前的服务端版本号")
    merged_version: int = Field(ge=1, description="合并落盘后递增的新版本号")
    resolved_conflict_count: int = Field(ge=0, description="本次经人工裁决解决的冲突项数")
    python_confirmations_cleared: bool = Field(description="是否因 Python 节点代码或血缘变更清空了旧确认签章")
    merged_name: str = Field(description="合并落盘后的画布名称")
    merged_definition: dict[str, Any] = Field(description="合并落盘后的画布定义")
    merged_parameters: list[dict[str, Any]] = Field(description="合并落盘后的配方参数列表")


# ---------------------------------------------------------------------------
# 3. 成果审核流 DTO（画布 / 报告 / 仪表盘，双人防自审）
# ---------------------------------------------------------------------------


class CreateDeliverableReviewRequest(Strict):
    """提交分析成果（画布 / 报告 / 仪表盘）审核申请请求。"""

    target_kind: AnalysisDeliverableKind = Field(
        description="待审核成果类型：canvas 画布 / report 报告 / dashboard 仪表盘"
    )
    target_id: UUID = Field(description="待审核成果对象编号")
    summary: str | None = Field(default=None, max_length=1000, description="可选：提审说明与重点核查事项")
    reviewer_employee_id: UUID | None = Field(default=None, description="可选：指定复核人本租户员工编号（不得为本人）")

    @field_validator("summary")
    @classmethod
    def _clean_summary(cls, value: str | None) -> str | None:
        if value is None:
            return None
        clean = value.strip()
        return clean or None


class DecideDeliverableReviewRequest(Strict):
    """对分析成果审核工单作出裁决或撤回请求。"""

    decision: DeliverableReviewDecision = Field(
        description="审核决定：approved 审核通过 / changes_requested 退回修改 / cancelled 撤回申请"
    )
    decision_note: str | None = Field(default=None, max_length=1000, description="可选：审核批注或退回原因")
    expected_version: int = Field(ge=1, description="工单乐观锁版本号")

    @field_validator("decision_note")
    @classmethod
    def _clean_decision_note(cls, value: str | None) -> str | None:
        if value is None:
            return None
        clean = value.strip()
        return clean or None


class DeliverableReviewItem(Strict):
    """单条分析成果审核工单详情。"""

    id: UUID = Field(description="审核工单编号")
    project_id: UUID | None = Field(default=None, description="所属分析项目编号（独立成果为 null）")
    target_kind: AnalysisDeliverableKind = Field(description="成果类型：canvas / report / dashboard")
    target_id: UUID = Field(description="成果对象编号")
    target_version: int = Field(ge=1, description="提审时锁定的成果版本号")
    title: str = Field(description="提审时的成果标题")
    summary: str | None = Field(default=None, description="提审说明")
    status: AnalysisDeliverableReviewStatus = Field(description="审核工单状态")
    requester_employee_id: UUID = Field(description="提交审核人本租户员工编号")
    requester_name: str = Field(description="提交审核人展示姓名")
    reviewer_employee_id: UUID | None = Field(default=None, description="指定复核人本租户员工编号")
    reviewer_name: str | None = Field(default=None, description="指定复核人展示姓名")
    decision_note: str | None = Field(default=None, description="审核批注或退回原因")
    decided_by_employee_id: UUID | None = Field(default=None, description="实际裁决或撤回操作人本租户员工编号")
    decided_by_name: str | None = Field(default=None, description="实际裁决或撤回操作人展示姓名")
    decided_at: datetime | None = Field(default=None, description="裁决或撤回时间")
    version: int = Field(ge=1, description="工单乐观锁版本号")
    can_decide: bool = Field(description="当前登录员工是否有权对该工单执行通过/退回裁决")
    can_cancel: bool = Field(description="当前登录员工是否有权撤回该工单")
    created_at: datetime = Field(description="工单创建时间")
    updated_at: datetime = Field(description="工单最近更新时间")


class DeliverableReviewListResponse(Strict):
    """分析成果审核工单列表响应。"""

    items: list[DeliverableReviewItem] = Field(description="当前用户有权查看的成果审核工单列表")


__all__ = [
    "AnalysisDeliverableKind",
    "AnalysisDeliverableReviewStatus",
    "CanvasCollabWsTicketResponse",
    "CanvasCollaboratorPresenceItem",
    "CanvasPresenceAction",
    "CanvasPresenceHeartbeatRequest",
    "CanvasPresenceResponse",
    "CanvasThreeWayMergeApplyRequest",
    "CanvasThreeWayMergeApplyResponse",
    "CanvasThreeWayMergePreviewRequest",
    "CanvasThreeWayMergePreviewResponse",
    "CanvasThreeWayMergeSummary",
    "CreateDeliverableReviewRequest",
    "DecideDeliverableReviewRequest",
    "DeliverableReviewDecision",
    "DeliverableReviewItem",
    "DeliverableReviewListResponse",
    "MergeConflictItem",
    "MergeConflictKind",
    "MergeConflictResolutionChoice",
    "MergeEntityKind",
]
