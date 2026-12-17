"""第三阶段节点级增量缓存引擎服务（P3-02 / #349，Q36）。

安全红线：
1. 缓存键严格覆盖租户、调用者、实时权限范围签名、画布、节点、端口、上游子图摘要、
   数据集版本、规则版本、子流程版本与最小保护分组阈值全部 11 项；
2. 严禁缓存任何含临时 Excel 输入（excel 节点）的画布或上游分支；
3. 严禁缓存任何未汇总涉人明细（person_key is not None 或查维未保护明细）；
4. 命中前强制重验调用者身份、实时权限范围签名与 TTL（expires_at > now），并校验
   租户托管文件读取完整性与 DataFrame 逐字节 SHA-256；
5. 删除/覆写/过期清理缓存条目时同步安全回收无引用的租户托管文件并释放配额；
   单画布手动清除写入 TenantAuditAction.ANALYSIS_CACHE_PURGE 审计日志。

不注册为 AI 工具：节点增量缓存读写与清理属于底层计算执行加速与受控运维边界，不向 AI 智能体直接开放。
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import re
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal
from uuid import UUID

import polars as pl
import sqlalchemy as sa
from sqlalchemy import event as sa_event
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session, SessionTransaction

from app.auth import TenantAuditAction, TenantContext, write_tenant_audit
from app.auth.guard import UtcClock, enter_tenant_write_guard, read_clock, utc_now
from app.auth.permissions import (
    ANALYSIS_CANVAS_EXECUTE,
    ANALYSIS_CANVAS_MANAGE,
    ANALYSIS_CANVAS_READ,
)
from app.auth.tenant_audit import TenantAuditActorType, TenantAuditOutcome
from app.core.config_registry import ANALYSIS_CACHE_MAX_MB_KEY, ANALYSIS_CACHE_TTL_SECONDS_KEY
from app.core.config_store import get_tenant_config_value
from app.core.errors import AppError, ErrorCode
from app.db.tenant.analysis import AnalysisCanvas, AnalysisNodeCache
from app.db.tenant.files import FileCategory
from app.engine.analytics.graph import PlanGraph
from app.engine.analytics.nodes import ExcelNode
from app.engine.analytics.plan import Plan, State
from app.modules.analysis.phase3_cache_schemas import (
    CanvasCacheListResponse,
    CanvasCachePurgeResponse,
    ExpiredCacheCleanupResponse,
    NodeCacheEntryItem,
)
from app.modules.analysis.validation import canvas_access, has_permission, require_permission
from app.modules.files import service as files_service

CACHE_BOUND_OBJECT_TYPE = "analysis_node_cache"
logger = logging.getLogger(__name__)
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_ID_RE = re.compile(r"^[a-z][a-z0-9_]{0,62}$")

type VersionMap = Mapping[UUID, int] | Mapping[str, int] | Mapping[UUID | str, int]


@dataclass(frozen=True, slots=True)
class CachedNodeResult:
    """命中且通过实时范围/TTL/SHA-256 校验的节点缓存结果。"""

    entry: NodeCacheEntryItem
    frame: pl.DataFrame
    result_sha256: str
    suppressed: bool
    metadata: dict[str, Any]


def _validate_hex64(value: str, label: str) -> str:
    if not isinstance(value, str) or not _HEX64_RE.fullmatch(value):
        raise ValueError(f"{label} 必须为 64 位小写十六进制 SHA-256 摘要")
    return value


def _validate_identifier(value: str, label: str) -> str:
    if not isinstance(value, str) or not _ID_RE.fullmatch(value):
        raise ValueError(f"{label} 格式无效")
    return value


def _canonical_version_map(versions: VersionMap | None, label: str) -> dict[str, int]:
    if not versions:
        return {}
    normalized: dict[str, int] = {}
    for raw_key, raw_ver in versions.items():
        key = str(raw_key).strip()
        if not key:
            raise ValueError(f"{label} 键不能为空")
        if type(raw_ver) is not int or raw_ver < 1:
            raise ValueError(f"{label} 版本号必须为正整数")
        normalized[key] = raw_ver
    return dict(sorted(normalized.items()))


def _get_tenant_cache_ttl_seconds(tenant_id: UUID) -> int:
    raw = get_tenant_config_value(ANALYSIS_CACHE_TTL_SECONDS_KEY, tenant_id)
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 60:
        raise RuntimeError(f"配置项 {ANALYSIS_CACHE_TTL_SECONDS_KEY} 必须为不小于 60 的整数")
    return raw


def _get_tenant_cache_max_bytes(tenant_id: UUID) -> int:
    raw = get_tenant_config_value(ANALYSIS_CACHE_MAX_MB_KEY, tenant_id)
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
        raise RuntimeError(f"配置项 {ANALYSIS_CACHE_MAX_MB_KEY} 必须为正整数（单位 MB）")
    return raw * 1024 * 1024


def _entry_to_schema(row: AnalysisNodeCache) -> NodeCacheEntryItem:
    return NodeCacheEntryItem(
        id=row.id,
        canvas_id=row.canvas_id,
        node_id=row.node_id,
        port=row.port,
        cache_key_sha256=row.cache_key_sha256,
        owner_employee_id=row.owner_employee_id,
        scope_signature_sha256=row.scope_signature_sha256,
        upstream_dataset_ids=list(row.upstream_dataset_ids),
        plan_sha256=row.plan_sha256,
        stored_file_id=row.stored_file_id,
        row_count=int(row.row_count),
        column_schema=dict(row.column_schema),
        suppressed=bool(row.suppressed),
        result_sha256=row.result_sha256,
        metadata_json=dict(row.metadata_json),
        hit_count=int(row.hit_count),
        expires_at=row.expires_at,
        created_at=row.created_at,
        last_hit_at=row.last_hit_at,
    )


def plan_has_temp_excel(plan: Plan, node_id: str | None = None) -> bool:
    """检查整张画布或目标节点上游分支是否包含临时 Excel 输入节点（excel）。"""
    if any(isinstance(node, ExcelNode) for node in plan.nodes):
        return True
    if node_id is not None:
        graph = PlanGraph(plan, node_id)
        if any(isinstance(node, ExcelNode) for node in graph.order):
            return True
    return False


# 不注册为 AI 工具：纯哈希计算辅助函数。
def compute_frame_sha256(df: pl.DataFrame) -> str:
    """计算 Polars DataFrame 的确定性规范内容 SHA-256（跨分块布局与 Parquet 读写往返逐字节一致）。"""
    buf = io.BytesIO()
    df.rechunk().write_parquet(buf, compression="uncompressed", statistics=False)
    return hashlib.sha256(buf.getvalue()).hexdigest()


# 不注册为 AI 工具：权限范围签名辅助函数。
def compute_scope_signature_sha256(scope_payload: Mapping[str, Any]) -> str:
    """将调用者实时策略版本、数据行/列授权范围与组织匹配范围编码为规范 SHA-256 签名。"""
    encoded = json.dumps(
        scope_payload,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


# 不注册为 AI 工具：节点增量缓存键构造函数。
def build_node_cache_key(
    *,
    tenant_id: UUID,
    owner_employee_id: UUID,
    scope_signature_sha256: str,
    canvas_id: UUID,
    node_id: str,
    port: str = "output",
    upstream_plan_sha256: str,
    dataset_versions: VersionMap,
    rule_versions: VersionMap | None = None,
    subflow_versions: VersionMap | None = None,
    min_group_size: int = 5,
) -> str:
    """构造严格覆盖 11 项隔离维度的节点缓存键 SHA-256。"""
    sig = _validate_hex64(scope_signature_sha256, "scope_signature_sha256")
    plan_sig = _validate_hex64(upstream_plan_sha256, "upstream_plan_sha256")
    clean_node = _validate_identifier(node_id, "node_id")
    clean_port = _validate_identifier(port, "port")
    if type(min_group_size) is not int or min_group_size < 5:
        raise ValueError("min_group_size 必须为不小于 5 的整数")

    payload = {
        "schema_version": 1,
        "tenant_id": str(tenant_id),
        "owner_employee_id": str(owner_employee_id),
        "scope_signature_sha256": sig,
        "canvas_id": str(canvas_id),
        "node_id": clean_node,
        "port": clean_port,
        "upstream_plan_sha256": plan_sig,
        "dataset_versions": _canonical_version_map(dataset_versions, "dataset_versions"),
        "rule_versions": _canonical_version_map(rule_versions, "rule_versions"),
        "subflow_versions": _canonical_version_map(subflow_versions, "subflow_versions"),
        "min_group_size": min_group_size,
    }
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


_JOURNAL_INFO_KEY = "_analysis_node_cache_disk_journal"
_CACHE_QUOTA_LOCK_SQL = sa.text("SELECT pg_advisory_xact_lock(hashtextextended('analysis_node_cache_quota', 0))")


def _unlink_paths_after_tx(paths: Sequence[Path], *, stage: Literal["post_commit", "post_rollback"]) -> None:
    """在事务提交或回滚后物理清理缓存文件：FileNotFoundError 视为幂等完成，其余 OSError 记录脱敏告警待孤儿巡检兜底。"""
    seen: set[Path] = set()
    for p in paths:
        if p in seen:
            continue
        seen.add(p)
        try:
            p.unlink()
        except FileNotFoundError:
            continue
        except OSError as exc:
            logger.warning(
                "节点缓存磁盘文件清理失败，将在后续孤儿文件巡检中回收",
                extra={"stage": stage, "error_type": type(exc).__name__},
            )


class _TxDiskJournal:
    """事务与嵌套保存点感知的节点缓存磁盘文件日志（BL-038）：

    - on_commit_unlink：仅在最外层事务真正提交后才物理删除旧/被淘汰/删画布的托管 Parquet 文件；
      若外层或内层 SAVEPOINT 回滚，原文件完好保留，绝不出现“DB 回滚但磁盘已删”；
    - on_rollback_unlink：记录同事务内新落盘的 Parquet 文件；若任一后续节点失败或外层/SAVEPOINT 回滚，
      立即清理全部已写入新文件，绝不残留孤儿文件。
    """

    def __init__(self, sync_session: Session) -> None:
        self._by_tx: dict[int, tuple[list[Path], list[Path]]] = {}
        self._last_outcome: Literal["commit", "rollback"] | None = None
        sa_event.listen(sync_session, "after_commit", self._on_commit)
        sa_event.listen(sync_session, "after_rollback", self._on_rollback)
        sa_event.listen(sync_session, "after_transaction_end", self._on_transaction_end)

    def _on_commit(self, _session: Session) -> None:
        self._last_outcome = "commit"

    def _on_rollback(self, _session: Session) -> None:
        self._last_outcome = "rollback"

    def _on_transaction_end(self, _session: Session, tx: SessionTransaction) -> None:
        outcome = self._last_outcome
        self._last_outcome = None
        entry = self._by_tx.pop(id(tx), None)
        if entry is None:
            return
        on_commit, on_rollback = entry
        if outcome == "commit":
            if tx.nested and tx.parent is not None:
                parent_commit, parent_rollback = self._by_tx.setdefault(id(tx.parent), ([], []))
                parent_commit.extend(on_commit)
                parent_rollback.extend(on_rollback)
            else:
                _unlink_paths_after_tx(on_commit, stage="post_commit")
        else:
            _unlink_paths_after_tx(on_rollback, stage="post_rollback")

    def register(
        self,
        sync_session: Session,
        *,
        on_commit: Path | None = None,
        on_rollback: Path | None = None,
    ) -> None:
        tx = sync_session.get_nested_transaction() or sync_session.get_transaction()
        if tx is None:
            if on_commit is not None:
                _unlink_paths_after_tx([on_commit], stage="post_commit")
            return
        commit_list, rollback_list = self._by_tx.setdefault(id(tx), ([], []))
        if on_commit is not None:
            commit_list.append(on_commit)
        if on_rollback is not None:
            rollback_list.append(on_rollback)


def _get_tx_disk_journal(db: AsyncSession) -> _TxDiskJournal:
    sync_session = db.sync_session
    journal = sync_session.info.get(_JOURNAL_INFO_KEY)
    if not isinstance(journal, _TxDiskJournal):
        journal = _TxDiskJournal(sync_session)
        sync_session.info[_JOURNAL_INFO_KEY] = journal
    return journal


async def _recycle_unreferenced_cache_files(
    db: AsyncSession,
    *,
    tenant_id: UUID,
    file_canvas_pairs: Sequence[tuple[UUID, UUID]],
    storage_root: Path | None,
    now: datetime,
) -> int:
    """事务安全回收不再被任何缓存行引用的托管文件：

    - 传 storage_root 时，在事务内按 StoredFile.id 升序加锁标记 purged 并回减配额，
      物理 unlink 严格延后至最外层事务提交后执行（回滚时不丢失原文件；若提交后崩溃可由留存孤儿巡检兜底）；
    - 未传 storage_root 时，经既有托管释放接口 release_specific_files 标记为 deleted 交留存任务回收。
    """
    if not file_canvas_pairs:
        return 0
    unique_pairs: dict[UUID, UUID] = {}
    for file_id, canvas_id in file_canvas_pairs:
        unique_pairs.setdefault(file_id, canvas_id)
    candidate_ids = sorted(unique_pairs)

    still_used = set(
        (
            await db.execute(
                sa.select(AnalysisNodeCache.stored_file_id).where(AnalysisNodeCache.stored_file_id.in_(candidate_ids))
            )
        )
        .scalars()
        .all()
    )
    orphan_ids = sorted(fid for fid in candidate_ids if fid not in still_used)
    if not orphan_ids:
        return 0

    if storage_root is not None:
        records = await files_service.get_stored_files_by_ids(db, orphan_ids, for_update=True)
        journal = _get_tx_disk_journal(db)
        purged = 0
        for fid in orphan_ids:
            record = records.get(fid)
            if record is None:
                continue
            changed, deferred_path = await files_service.purge_file_defer_unlink(
                db,
                file_record=record,
                tenant_id=tenant_id,
                storage_root=storage_root,
                now=now,
            )
            if changed:
                purged += 1
                if deferred_path is not None:
                    journal.register(db.sync_session, on_commit=deferred_path)
        return purged

    by_canvas: dict[UUID, list[UUID]] = defaultdict(list)
    for fid in orphan_ids:
        by_canvas[unique_pairs[fid]].append(fid)
    released = 0
    for cid in sorted(by_canvas):
        released += await files_service.release_specific_files(
            db,
            file_ids=by_canvas[cid],
            tenant_id=tenant_id,
            object_type=CACHE_BOUND_OBJECT_TYPE,
            object_id=str(cid),
            now=now,
        )
    return released


# 不注册为 AI 工具：仅在执行验证实际采纳缓存帧后递增命中计数与最近命中时间（BL-038）。
async def record_node_cache_hits(
    db: AsyncSession,
    *,
    entry_ids: Sequence[UUID],
    now: datetime,
) -> int:
    """为本轮已通过校验并被执行引擎实际采纳的缓存条目批量递增 hit_count 并刷新 last_hit_at。"""
    unique_ids = list(dict.fromkeys(entry_ids))
    if not unique_ids:
        return 0
    result = await db.execute(
        sa.update(AnalysisNodeCache)
        .where(AnalysisNodeCache.id.in_(unique_ids))
        .values(hit_count=AnalysisNodeCache.hit_count + 1, last_hit_at=now)
        .returning(AnalysisNodeCache.id)
    )
    updated = len(result.scalars().all())
    await db.flush()
    return updated


# 不注册为 AI 工具：删除画布事务内显式清除全部成员的关联节点缓存行并返回待回收托管文件列表（BL-038）。
async def detach_canvas_cache_for_delete(
    db: AsyncSession,
    *,
    canvas_id: UUID,
) -> list[tuple[UUID, UUID]]:
    """在已持 AnalysisCanvas FOR UPDATE 锁后按统一锁序获取缓存配额锁，清除该画布全部缓存行。"""
    await db.execute(_CACHE_QUOTA_LOCK_SQL)
    rows = list(
        (
            await db.execute(
                sa.select(AnalysisNodeCache)
                .where(AnalysisNodeCache.canvas_id == canvas_id)
                .order_by(AnalysisNodeCache.id.asc())
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )
    if not rows:
        return []
    pairs = [(row.stored_file_id, row.canvas_id) for row in rows]
    await db.execute(sa.delete(AnalysisNodeCache).where(AnalysisNodeCache.id.in_([row.id for row in rows])))
    await db.flush()
    return pairs


# 不注册为 AI 工具：在画布删除外键校验 flush 成功后回收已解绑的节点缓存托管 Parquet 文件（BL-038）。
async def recycle_detached_cache_files(
    db: AsyncSession,
    *,
    tenant_id: UUID,
    file_canvas_pairs: Sequence[tuple[UUID, UUID]],
    storage_root: Path | None,
    now: datetime,
) -> int:
    """回收已从 analysis_node_cache 解绑且不再被引用的托管 Parquet 文件，防止孤儿文件与配额泄漏。"""
    return await _recycle_unreferenced_cache_files(
        db,
        tenant_id=tenant_id,
        file_canvas_pairs=file_canvas_pairs,
        storage_root=storage_root,
        now=now,
    )


async def _evict_cache_entries_for_capacity(
    db: AsyncSession,
    *,
    tenant_id: UUID,
    incoming_bytes: int,
    max_cache_bytes: int,
    exclude_entry_id: UUID | None,
    storage_root: Path,
    now: datetime,
) -> int:
    """在租户缓存容量咨询锁内按 TTL 优先 + LRU 顺序淘汰超限缓存并同步回收无引用托管文件（BL-038）。"""
    evicted_pairs: list[tuple[UUID, UUID]] = []
    evicted_ids: list[UUID] = []

    # 1. 优先清理已过期（expires_at <= now）的缓存条目
    expired_stmt = (
        sa.select(AnalysisNodeCache)
        .where(AnalysisNodeCache.expires_at <= now)
        .order_by(AnalysisNodeCache.expires_at.asc(), AnalysisNodeCache.id.asc())
        .with_for_update()
    )
    if exclude_entry_id is not None:
        expired_stmt = expired_stmt.where(AnalysisNodeCache.id != exclude_entry_id)
    expired_rows = list((await db.execute(expired_stmt)).scalars().all())
    for row in expired_rows:
        evicted_ids.append(row.id)
        evicted_pairs.append((row.stored_file_id, row.canvas_id))

    if evicted_ids:
        await db.execute(sa.delete(AnalysisNodeCache).where(AnalysisNodeCache.id.in_(evicted_ids)))
        await db.flush()

    # 2. 按最近最少使用（COALESCE(last_hit_at, created_at) ASC, created_at ASC, id ASC）淘汰至满足总容量上限
    active_stmt = (
        sa.select(AnalysisNodeCache)
        .where(AnalysisNodeCache.expires_at > now)
        .order_by(
            sa.func.coalesce(AnalysisNodeCache.last_hit_at, AnalysisNodeCache.created_at).asc(),
            AnalysisNodeCache.created_at.asc(),
            AnalysisNodeCache.id.asc(),
        )
        .with_for_update()
    )
    if exclude_entry_id is not None:
        active_stmt = active_stmt.where(AnalysisNodeCache.id != exclude_entry_id)
    active_rows = list((await db.execute(active_stmt)).scalars().all())

    if active_rows:
        file_map = await files_service.get_stored_files_by_ids(db, [row.stored_file_id for row in active_rows])
        ref_counts: dict[UUID, int] = defaultdict(int)
        for row in active_rows:
            ref_counts[row.stored_file_id] += 1
        active_bytes = sum(int(file_map[fid].size_bytes) for fid in ref_counts if fid in file_map)

        lru_delete_ids: list[UUID] = []
        for row in active_rows:
            if active_bytes + incoming_bytes <= max_cache_bytes:
                break
            lru_delete_ids.append(row.id)
            evicted_pairs.append((row.stored_file_id, row.canvas_id))
            ref_counts[row.stored_file_id] -= 1
            if ref_counts[row.stored_file_id] <= 0:
                f_rec = file_map.get(row.stored_file_id)
                if f_rec is not None:
                    active_bytes = max(0, active_bytes - int(f_rec.size_bytes))

        if lru_delete_ids:
            await db.execute(sa.delete(AnalysisNodeCache).where(AnalysisNodeCache.id.in_(lru_delete_ids)))
            await db.flush()
            evicted_ids.extend(lru_delete_ids)

    if evicted_pairs:
        await _recycle_unreferenced_cache_files(
            db,
            tenant_id=tenant_id,
            file_canvas_pairs=evicted_pairs,
            storage_root=storage_root,
            now=now,
        )
    return len(evicted_ids)


# 不注册为 AI 工具：增量缓存查询仅供受控执行引擎在权限重验后读取。
async def lookup_node_cache(
    ctx: TenantContext,
    db: AsyncSession,
    *,
    canvas_id: UUID,
    node_id: str,
    port: str = "output",
    scope_signature_sha256: str,
    upstream_plan_sha256: str,
    dataset_versions: VersionMap,
    rule_versions: VersionMap | None = None,
    subflow_versions: VersionMap | None = None,
    min_group_size: int = 5,
    storage_root: Path,
    plan: Plan | None = None,
    has_temp_excel: bool = False,
    person_key: str | None = None,
    clock: UtcClock = utc_now,
    record_hit: bool = True,
) -> CachedNodeResult | None:
    """按实时权限范围签名与 TTL 检索节点缓存；任一红线触发、版本漂移、过期或校验失败均返回未命中。"""
    if ctx.is_support_session or ctx.is_service_account:
        return None
    if has_temp_excel or (plan is not None and plan_has_temp_excel(plan, node_id)):
        return None
    if person_key is not None:
        return None

    cache_key = build_node_cache_key(
        tenant_id=ctx.tenant_id,
        owner_employee_id=ctx.employee_id,
        scope_signature_sha256=scope_signature_sha256,
        canvas_id=canvas_id,
        node_id=node_id,
        port=port,
        upstream_plan_sha256=upstream_plan_sha256,
        dataset_versions=dataset_versions,
        rule_versions=rule_versions,
        subflow_versions=subflow_versions,
        min_group_size=min_group_size,
    )

    now = read_clock(clock)
    row = await db.scalar(
        sa.select(AnalysisNodeCache)
        .where(
            AnalysisNodeCache.cache_key_sha256 == cache_key,
            AnalysisNodeCache.canvas_id == canvas_id,
            AnalysisNodeCache.node_id == node_id,
            AnalysisNodeCache.port == port,
            AnalysisNodeCache.owner_employee_id == ctx.employee_id,
            AnalysisNodeCache.scope_signature_sha256 == scope_signature_sha256,
            AnalysisNodeCache.plan_sha256 == upstream_plan_sha256,
        )
        .limit(1)
    )
    if row is None:
        return None
    if row.expires_at <= now:
        return None

    # 纵深防御：核对元数据中的租户与调用者归属，防止任意跨租户/跨人串命中
    meta_tenant = row.metadata_json.get("tenant_id")
    if meta_tenant is not None and str(meta_tenant) != str(ctx.tenant_id):
        return None

    try:
        raw_parquet = await files_service.read_bound_file_bytes(
            db,
            tenant_id=ctx.tenant_id,
            file_id=row.stored_file_id,
            object_type=CACHE_BOUND_OBJECT_TYPE,
            object_id=str(canvas_id),
            storage_root=storage_root,
        )
        frame = pl.read_parquet(io.BytesIO(raw_parquet))
    except AppError, pl.exceptions.PolarsError, pl.exceptions.PanicException:
        return None

    actual_sha = compute_frame_sha256(frame)
    if actual_sha != row.result_sha256 or frame.height != row.row_count:
        return None

    if record_hit:
        row.hit_count = int(row.hit_count) + 1
        row.last_hit_at = now
        await db.flush()

    return CachedNodeResult(
        entry=_entry_to_schema(row),
        frame=frame,
        result_sha256=actual_sha,
        suppressed=bool(row.suppressed),
        metadata=dict(row.metadata_json),
    )


# 不注册为 AI 工具：节点增量缓存写入仅供受控执行引擎调用。
async def store_node_cache(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    canvas_id: UUID,
    node_id: str,
    port: str = "output",
    scope_signature_sha256: str,
    upstream_plan_sha256: str,
    dataset_versions: VersionMap,
    rule_versions: VersionMap | None = None,
    subflow_versions: VersionMap | None = None,
    min_group_size: int = 5,
    storage_root: Path,
    frame: pl.DataFrame | None = None,
    state: State | None = None,
    person_key: str | None = None,
    suppressed: bool | None = None,
    plan: Plan | None = None,
    has_temp_excel: bool = False,
    metadata: Mapping[str, Any] | None = None,
    ttl_seconds: int | None = None,
    clock: UtcClock = utc_now,
    commit: bool = False,
) -> NodeCacheEntryItem:
    """将合规节点结果写入租户托管 Parquet 缓存；严禁临时 Excel 与未汇总涉人明细入缓存。"""
    if ctx.is_support_session or ctx.is_service_account:
        raise AppError(ErrorCode.PERMISSION_DENIED, "节点增量缓存仅供本租户员工会话使用")
    actor_account_id = ctx.require_human_account_id("节点增量缓存仅供员工账号写入")

    # 安全红线 1：严禁含临时 Excel 输入的画布或分支进入缓存
    if has_temp_excel or (plan is not None and plan_has_temp_excel(plan, node_id)):
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "含临时 Excel 输入的画布或上游分支禁止写入节点增量缓存",
            detail={"reason": "temp_excel_not_cacheable"},
        )

    # 安全红线 2：严禁未汇总涉人明细（person_key is not None 或未保护查维明细）进入缓存
    if person_key is not None or (
        state is not None and (state.view.person_key is not None or state.view.lookup is not None)
    ):
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            "未汇总涉人明细禁止写入节点增量缓存，请先经过保护汇总",
            detail={"reason": "person_detail_not_cacheable"},
        )

    if state is not None and frame is not None:
        raise ValueError("frame 与 state 只能二选一传入")
    if state is not None:
        target_frame = state.visible(False)
        effective_suppressed = bool(state.hidden) if suppressed is None else bool(suppressed)
        state_meta: dict[str, Any] = {}
        if state.notes:
            state_meta["notes"] = list(state.notes)
        if state.evaluation is not None:
            state_meta["evaluation"] = state.evaluation
    elif frame is not None:
        target_frame = frame
        effective_suppressed = bool(suppressed) if suppressed is not None else False
        state_meta = {}
    else:
        raise ValueError("必须提供 frame 或 state 以写入节点增量缓存")

    # 触发小样本抑制的占位表绝不允许携带任何非空业务数值
    if (
        effective_suppressed
        and target_frame.height > 0
        and any(col.null_count() != target_frame.height for col in target_frame)
    ):
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            "已抑制的小样本结果不允许携带非空数据进入缓存",
            detail={"reason": "suppressed_frame_not_empty"},
        )

    # 统一死锁免疫锁序：先按 FOR KEY SHARE 锁定目标画布，再取租户缓存配额咨询锁，
    # 随后按 id 升序锁定待淘汰缓存与托管文件，避免与删画布（Canvas FOR UPDATE -> 配额锁 -> 缓存行）锁序反转。
    canvas = await db.scalar(
        sa.select(AnalysisCanvas).where(AnalysisCanvas.id == canvas_id).with_for_update(key_share=True)
    )
    if canvas is None:
        raise AppError(ErrorCode.NOT_FOUND, "画布不存在，无法写入节点增量缓存")

    cache_key = build_node_cache_key(
        tenant_id=ctx.tenant_id,
        owner_employee_id=ctx.employee_id,
        scope_signature_sha256=scope_signature_sha256,
        canvas_id=canvas_id,
        node_id=node_id,
        port=port,
        upstream_plan_sha256=upstream_plan_sha256,
        dataset_versions=dataset_versions,
        rule_versions=rule_versions,
        subflow_versions=subflow_versions,
        min_group_size=min_group_size,
    )

    now = read_clock(clock)
    tenant_max_ttl = _get_tenant_cache_ttl_seconds(ctx.tenant_id)
    if ttl_seconds is None:
        effective_ttl = tenant_max_ttl
    else:
        if type(ttl_seconds) is not int or ttl_seconds < 1:
            raise ValueError("ttl_seconds 必须为正整数")
        effective_ttl = min(ttl_seconds, tenant_max_ttl)
    expires_at = now + timedelta(seconds=effective_ttl)

    canonical_datasets = _canonical_version_map(dataset_versions, "dataset_versions")
    canonical_rules = _canonical_version_map(rule_versions, "rule_versions")
    canonical_subflows = _canonical_version_map(subflow_versions, "subflow_versions")

    result_sha256 = compute_frame_sha256(target_frame)
    parquet_buf = io.BytesIO()
    target_frame.rechunk().write_parquet(parquet_buf)
    parquet_bytes = parquet_buf.getvalue()

    max_cache_bytes = _get_tenant_cache_max_bytes(ctx.tenant_id)
    if len(parquet_bytes) > max_cache_bytes:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "单条节点缓存体积超过租户节点缓存总容量上限，已跳过写入",
            detail={
                "reason": "cache_entry_exceeds_capacity",
                "entry_bytes": len(parquet_bytes),
                "max_bytes": max_cache_bytes,
            },
        )

    column_schema = {col: str(dtype) for col, dtype in target_frame.schema.items()}
    merged_metadata: dict[str, Any] = {
        **state_meta,
        **dict(metadata or {}),
        "tenant_id": str(ctx.tenant_id),
        "dataset_versions": canonical_datasets,
        "rule_versions": canonical_rules,
        "subflow_versions": canonical_subflows,
        "min_group_size": min_group_size,
    }

    # 租户库内按缓存配额咨询锁串行化容量淘汰与写入，防止并发写入越过 analysis.cache_max_mb 上限
    await db.execute(_CACHE_QUOTA_LOCK_SQL)
    existing = await db.scalar(
        sa.select(AnalysisNodeCache).where(AnalysisNodeCache.cache_key_sha256 == cache_key).with_for_update().limit(1)
    )
    await _evict_cache_entries_for_capacity(
        db,
        tenant_id=ctx.tenant_id,
        incoming_bytes=len(parquet_bytes),
        max_cache_bytes=max_cache_bytes,
        exclude_entry_id=existing.id if existing is not None else None,
        storage_root=storage_root,
        now=now,
    )

    final_path: Path | None = None
    registered_rollback = False
    try:
        stored_file, final_path = await files_service.store_generated(
            db,
            platform,
            tenant_id=ctx.tenant_id,
            category=FileCategory.BUSINESS_ATTACHMENT,
            owner_account_id=actor_account_id,
            owner_employee_id=ctx.employee_id,
            filename=f"node_cache_{canvas_id.hex[:8]}_{node_id}_{port}.parquet",
            mime_type="application/vnd.apache.parquet",
            data=parquet_bytes,
            storage_root=storage_root,
            bound_object_type=CACHE_BOUND_OBJECT_TYPE,
            bound_object_id=str(canvas_id),
            now=now,
        )
        # 立即登记到当前事务/保存点磁盘日志：若同事务后续写入失败或外层回滚，自动清理新写文件（BL-038）
        _get_tx_disk_journal(db).register(db.sync_session, on_rollback=final_path)
        registered_rollback = True

        old_file_pair: tuple[UUID, UUID] | None = None
        if existing is not None:
            old_file_pair = (existing.stored_file_id, existing.canvas_id)
            existing.stored_file_id = stored_file.id
            existing.upstream_dataset_ids = list(canonical_datasets)
            existing.plan_sha256 = upstream_plan_sha256
            existing.scope_signature_sha256 = scope_signature_sha256
            existing.row_count = target_frame.height
            existing.column_schema = column_schema
            existing.suppressed = effective_suppressed
            existing.result_sha256 = result_sha256
            existing.metadata_json = merged_metadata
            existing.expires_at = expires_at
            entry = existing
        else:
            entry = AnalysisNodeCache(
                canvas_id=canvas_id,
                node_id=node_id,
                port=port,
                cache_key_sha256=cache_key,
                owner_employee_id=ctx.employee_id,
                scope_signature_sha256=scope_signature_sha256,
                upstream_dataset_ids=list(canonical_datasets),
                plan_sha256=upstream_plan_sha256,
                stored_file_id=stored_file.id,
                row_count=target_frame.height,
                column_schema=column_schema,
                suppressed=effective_suppressed,
                result_sha256=result_sha256,
                metadata_json=merged_metadata,
                hit_count=0,
                expires_at=expires_at,
                created_at=now,
                last_hit_at=None,
            )
            db.add(entry)
        await db.flush()

        if old_file_pair is not None and old_file_pair[0] != stored_file.id:
            await _recycle_unreferenced_cache_files(
                db,
                tenant_id=ctx.tenant_id,
                file_canvas_pairs=[old_file_pair],
                storage_root=storage_root,
                now=now,
            )

        if commit:
            await db.commit()
        return _entry_to_schema(entry)
    except BaseException:
        if final_path is not None and not registered_rollback:
            _unlink_paths_after_tx([final_path], stage="post_rollback")
        raise


# 不注册为 AI 工具：缓存条目查询属于底层执行运维元数据。
async def list_canvas_cache_entries(
    ctx: TenantContext,
    db: AsyncSession,
    *,
    canvas_id: UUID,
    all_owners: bool = False,
    include_expired: bool = False,
    verify_access: bool = True,
    clock: UtcClock = utc_now,
) -> CanvasCacheListResponse:
    """列出单画布节点增量缓存条目（默认仅返回调用者本人且未过期的条目）。"""
    if ctx.is_support_session or ctx.is_service_account:
        raise AppError(ErrorCode.PERMISSION_DENIED, "无权查看节点增量缓存")
    require_permission(ctx, ANALYSIS_CANVAS_READ)

    canvas = await db.get(AnalysisCanvas, canvas_id)
    if canvas is None:
        raise AppError(ErrorCode.NOT_FOUND, "画布不可用")
    if verify_access:
        access = await canvas_access(ctx, db, canvas)
        if not access.can_view:
            raise AppError(ErrorCode.NOT_FOUND, "画布不可用")
        if all_owners and not access.can_edit:
            raise AppError(ErrorCode.PERMISSION_DENIED, "无权查看其他成员的节点增量缓存")

    stmt = sa.select(AnalysisNodeCache).where(AnalysisNodeCache.canvas_id == canvas_id)
    if not all_owners:
        stmt = stmt.where(AnalysisNodeCache.owner_employee_id == ctx.employee_id)
    if not include_expired:
        now = read_clock(clock)
        stmt = stmt.where(AnalysisNodeCache.expires_at > now)
    stmt = stmt.order_by(AnalysisNodeCache.created_at.desc(), AnalysisNodeCache.id.desc())

    rows = list((await db.execute(stmt)).scalars().all())
    items = [_entry_to_schema(row) for row in rows]
    return CanvasCacheListResponse(canvas_id=canvas_id, total=len(items), items=items)


# 不注册为 AI 工具：手动清除画布缓存涉及存储清理与审计落账，仅由受控管理接口调用。
async def purge_canvas_cache(
    ctx: TenantContext,
    db: AsyncSession,
    *,
    canvas_id: UUID,
    platform: AsyncSession | None = None,
    storage_root: Path | None = None,
    owner_only: bool = False,
    verify_access: bool = True,
    clock: UtcClock = utc_now,
    commit: bool = False,
) -> CanvasCachePurgeResponse:
    """手动清除指定画布的增量节点缓存，同步回收无引用托管文件并写入 ANALYSIS_CACHE_PURGE 审计。"""
    if ctx.is_support_session or ctx.is_service_account:
        raise AppError(ErrorCode.PERMISSION_DENIED, "无权清理画布节点增量缓存")
    actor_account_id = ctx.require_human_account_id("画布增量缓存清理仅供员工账号执行")

    required_perm = (
        ANALYSIS_CANVAS_EXECUTE
        if owner_only and has_permission(ctx, ANALYSIS_CANVAS_EXECUTE)
        else ANALYSIS_CANVAS_MANAGE
    )
    if platform is not None:
        ctx = (
            await enter_tenant_write_guard(
                ctx,
                platform,
                db,
                required_permission=required_perm,
                clock=clock,
            )
        ).ctx
    else:
        require_permission(ctx, ANALYSIS_CANVAS_READ)
        if not (has_permission(ctx, ANALYSIS_CANVAS_MANAGE) or has_permission(ctx, ANALYSIS_CANVAS_EXECUTE)):
            raise AppError(ErrorCode.PERMISSION_DENIED, "缺少清理画布增量缓存所需权限")

    canvas = await db.scalar(
        sa.select(AnalysisCanvas).where(AnalysisCanvas.id == canvas_id).with_for_update(key_share=True)
    )
    if canvas is None:
        raise AppError(ErrorCode.NOT_FOUND, "画布不可用")
    if verify_access:
        access = await canvas_access(ctx, db, canvas)
        if not access.can_view:
            raise AppError(ErrorCode.NOT_FOUND, "画布不可用")
        if not owner_only and not access.can_edit:
            raise AppError(ErrorCode.PERMISSION_DENIED, "仅画布编辑者或项目分析编辑者可清除整张画布的节点缓存")

    await db.execute(_CACHE_QUOTA_LOCK_SQL)
    now = read_clock(clock)
    stmt = sa.select(AnalysisNodeCache).where(AnalysisNodeCache.canvas_id == canvas_id)
    if owner_only:
        stmt = stmt.where(AnalysisNodeCache.owner_employee_id == ctx.employee_id)
    stmt = stmt.order_by(AnalysisNodeCache.id.asc()).with_for_update()

    rows = list((await db.execute(stmt)).scalars().all())
    file_canvas_pairs = [(row.stored_file_id, row.canvas_id) for row in rows]
    purged_count = len(rows)

    if rows:
        row_ids = [row.id for row in rows]
        await db.execute(sa.delete(AnalysisNodeCache).where(AnalysisNodeCache.id.in_(row_ids)))
        await db.flush()

    released_count = await _recycle_unreferenced_cache_files(
        db,
        tenant_id=ctx.tenant_id,
        file_canvas_pairs=file_canvas_pairs,
        storage_root=storage_root,
        now=now,
    )

    await write_tenant_audit(
        db,
        action=TenantAuditAction.ANALYSIS_CACHE_PURGE,
        actor_type=TenantAuditActorType.ACCOUNT,
        outcome=TenantAuditOutcome.ALLOWED,
        target_type="analysis_canvas",
        target_id=str(canvas_id),
        actor_account_id=actor_account_id,
        actor_employee_id=ctx.employee_id,
        detail={
            "canvas_id": str(canvas_id),
            "purged_count": purged_count,
        },
    )

    if commit:
        await db.commit()
    return CanvasCachePurgeResponse(
        canvas_id=canvas_id,
        purged_count=purged_count,
        released_file_count=released_count,
    )


# 不注册为 AI 工具：过期缓存回收由后台定时清理任务或运维流程调用。
async def cleanup_expired_cache(
    db: AsyncSession,
    *,
    tenant_id: UUID,
    storage_root: Path | None = None,
    clock: UtcClock = utc_now,
    limit: int = 500,
    commit: bool = False,
) -> ExpiredCacheCleanupResponse:
    """批量清理已过期（expires_at <= now）的节点增量缓存行，并同步回收对应的无引用托管文件。"""
    if type(limit) is not int or limit < 1:
        raise ValueError("limit 必须为正整数")
    now = read_clock(clock)
    rows = list(
        (
            await db.execute(
                sa.select(AnalysisNodeCache)
                .where(AnalysisNodeCache.expires_at <= now)
                .order_by(AnalysisNodeCache.expires_at.asc(), AnalysisNodeCache.id.asc())
                .limit(limit)
                .with_for_update(skip_locked=True)
            )
        )
        .scalars()
        .all()
    )
    if not rows:
        return ExpiredCacheCleanupResponse(purged_count=0, released_file_count=0)

    file_canvas_pairs = [(row.stored_file_id, row.canvas_id) for row in rows]
    purged_count = len(rows)
    if rows:
        row_ids = [row.id for row in rows]
        await db.execute(sa.delete(AnalysisNodeCache).where(AnalysisNodeCache.id.in_(row_ids)))
        await db.flush()

    released_count = await _recycle_unreferenced_cache_files(
        db,
        tenant_id=tenant_id,
        file_canvas_pairs=file_canvas_pairs,
        storage_root=storage_root,
        now=now,
    )
    if commit:
        await db.commit()
    return ExpiredCacheCleanupResponse(purged_count=purged_count, released_file_count=released_count)


# 不注册为 AI 工具：租户级过期缓存清理属于受控管理接口。
async def cleanup_expired_cache_for_tenant(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    storage_root: Path | None = None,
    clock: UtcClock = utc_now,
    limit: int = 500,
) -> ExpiredCacheCleanupResponse:
    """经租户写守卫核验后批量清理本租户过期节点缓存并提交事务。"""
    if ctx.is_support_session or ctx.is_service_account:
        raise AppError(ErrorCode.PERMISSION_DENIED, "无权清理节点增量缓存")
    ctx.require_human_account_id("节点增量缓存清理仅供员工账号执行")
    fresh_ctx = (
        await enter_tenant_write_guard(
            ctx,
            platform,
            db,
            required_permission=ANALYSIS_CANVAS_MANAGE,
            clock=clock,
        )
    ).ctx
    return await cleanup_expired_cache(
        db,
        tenant_id=fresh_ctx.tenant_id,
        storage_root=storage_root,
        clock=clock,
        limit=limit,
        commit=True,
    )


__all__ = [
    "CACHE_BOUND_OBJECT_TYPE",
    "CachedNodeResult",
    "build_node_cache_key",
    "cleanup_expired_cache",
    "cleanup_expired_cache_for_tenant",
    "compute_frame_sha256",
    "compute_scope_signature_sha256",
    "detach_canvas_cache_for_delete",
    "list_canvas_cache_entries",
    "lookup_node_cache",
    "plan_has_temp_excel",
    "purge_canvas_cache",
    "record_node_cache_hits",
    "recycle_detached_cache_files",
    "store_node_cache",
]
