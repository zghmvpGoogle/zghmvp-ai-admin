"""按租户分片咨询锁领取作业，限制重型租户异步任务（正式导出与分析调度）的套餐并发上限。"""

import hashlib
import logging
from collections.abc import Iterable
from uuid import UUID

from procrastinate import PsycopgConnector
from procrastinate.exceptions import UniqueViolation as ProcrastinateUniqueViolation
from procrastinate.jobs import Job
from procrastinate.manager import LOCK_CONSTRAINT, JobManager

from app.modules.exports.schemas import EXPORT_GENERATE_TASK_NAME
from app.tasks.analysis_schedules import ANALYSIS_SCHEDULE_TASK_NAME

logger = logging.getLogger(__name__)

WORKER_STALE_SECONDS = 120

# 计入套餐 max_concurrent_tasks 的重型租户异步任务名单（轻量公告发件与系统维护任务不计入，避免阻塞运维）。
TENANT_CONCURRENCY_LIMITED_TASKS: tuple[str, ...] = (
    EXPORT_GENERATE_TASK_NAME,
    ANALYSIS_SCHEDULE_TASK_NAME,
)

# 与 Procrastinate 的 fetch_job_v2 保持相同的优先级、到期时间和 ordered/mutex 互斥语义。
_LOCK_ELIGIBLE_CLAUSE = """
(j.lock IS NULL OR NOT EXISTS (
    SELECT 1 FROM procrastinate_jobs other
    WHERE other.lock = j.lock AND (other.status = 'doing' OR (
        other.status = 'todo'
        AND (other.lock_mode = 'ordered' OR other.scheduled_at IS NULL OR other.scheduled_at <= now())
        AND (other.priority > j.priority OR (other.priority = j.priority AND other.id < j.id))
    ))
))
"""

# 轻量化候选探查：不扫描全库 doing 表、不持全局锁，直接按优先级索引挑出下一条可执行作业。
_PEEK_CANDIDATE = f"""
SELECT j.id, j.task_name, j.lock, j.args->>'tenant_id' AS tenant_id
FROM procrastinate_jobs j
WHERE j.status = 'todo'
  AND (%(queues)s::varchar[] IS NULL OR j.queue_name = ANY(%(queues)s))
  AND (j.scheduled_at IS NULL OR j.scheduled_at <= now())
  AND NOT (j.id = ANY(%(skip_ids)s::bigint[]))
  AND (j.lock IS NULL OR NOT (j.lock = ANY(%(skip_locks)s::varchar[])))
  AND NOT (
      j.task_name = ANY(%(limited)s::varchar[])
      AND j.args->>'tenant_id' IS NOT NULL
      AND j.args->>'tenant_id' = ANY(%(skip_tenants)s::varchar[])
  )
  AND {_LOCK_ELIGIBLE_CLAUSE}
ORDER BY j.priority DESC, j.id ASC
LIMIT 1
"""

# 非限额任务（系统维护/轻量租户任务）直通领取，全程零咨询锁、与租户限额队列零争用。
_CLAIM_UNLIMITED_BY_ID = f"""
WITH target AS (
    SELECT j.id
    FROM procrastinate_jobs j
    WHERE j.id = %(job_id)s
      AND j.status = 'todo'
      AND (j.scheduled_at IS NULL OR j.scheduled_at <= now())
      AND {_LOCK_ELIGIBLE_CLAUSE}
    FOR NO KEY UPDATE OF j SKIP LOCKED
)
UPDATE procrastinate_jobs j
SET status = 'doing', worker_id = %(worker_id)s
FROM target
WHERE target.id = j.id
RETURNING j.*
"""

# 仅计数目标单租户当前活跃心跳下的在执行限额作业，避免全表扫描其他租户的 doing 行。
_TENANT_ACTIVE_QUOTA = """
SELECT
    p.max_concurrent_tasks AS max_concurrent_tasks,
    (
        SELECT count(*)
        FROM procrastinate_jobs j
        JOIN procrastinate_workers w ON w.id = j.worker_id
        WHERE j.status = 'doing'
          AND j.task_name = ANY(%(limited)s::varchar[])
          AND j.args->>'tenant_id' = %(tenant_id)s
          AND w.last_heartbeat >= now() - make_interval(secs => %(stale)s)
    ) AS active_count
FROM tenants t
JOIN plans p ON p.id = t.plan_id
WHERE t.id = %(tenant_uuid)s
"""

# 持有单租户事务级咨询锁后，先精确锁定该租户优先级最高的可执行限额作业及其真实 lock 键，再按 ID 领取，
# 确保发生唯一锁冲突时跳过的始终是实际冲突行的 lock/id，绝不误用先前探查到的陈旧 candidate_lock。
_SELECT_LIMITED_CANDIDATE_FOR_TENANT = f"""
SELECT j.id, j.lock
FROM procrastinate_jobs j
WHERE j.status = 'todo'
  AND j.task_name = ANY(%(limited)s::varchar[])
  AND j.args->>'tenant_id' = %(tenant_id)s
  AND (%(queues)s::varchar[] IS NULL OR j.queue_name = ANY(%(queues)s))
  AND (j.scheduled_at IS NULL OR j.scheduled_at <= now())
  AND NOT (j.id = ANY(%(skip_ids)s::bigint[]))
  AND (j.lock IS NULL OR NOT (j.lock = ANY(%(skip_locks)s::varchar[])))
  AND {_LOCK_ELIGIBLE_CLAUSE}
ORDER BY j.priority DESC, j.id ASC
LIMIT 1
FOR NO KEY UPDATE OF j SKIP LOCKED
"""

_CLAIM_LIMITED_BY_ID = """
UPDATE procrastinate_jobs j
SET status = 'doing', worker_id = %(worker_id)s
WHERE j.id = %(job_id)s
  AND j.status = 'todo'
RETURNING j.*
"""


def tenant_claim_lock_key(tenant_id: str) -> int:
    """为单租户生成稳定的 64 位有符号 PostgreSQL 咨询锁键，避免全局领取锁串行化跨租户与系统队列。"""
    digest = hashlib.blake2b(f"tenant_task_claim:{tenant_id}".encode(), digest_size=8).digest()
    return int.from_bytes(digest, "big", signed=True)


def _parse_uuid_or_none(raw: object) -> UUID | None:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        return UUID(raw)
    except ValueError:
        return None


class TenantJobManager(JobManager):
    """常驻 worker 与单轮消费共用：非限额任务无锁直通，限额任务按租户分片咨询锁串行核验并发上限。"""

    async def fetch_job(self, queues: Iterable[str] | None, worker_id: int) -> Job | None:
        if not isinstance(self.connector, PsycopgConnector):
            raise TypeError("租户任务调度需要异步 PostgreSQL 连接器")

        queue_list = list(queues) if queues is not None else None
        limited = list(TENANT_CONCURRENCY_LIMITED_TASKS)
        limited_set = frozenset(limited)
        skip_tenants: list[str] = []
        # 争用中的租户先在非阻塞轮跳过，确保同队列其他租户与系统维护任务零等待；仅当无其他可领作业时再阻塞复核。
        contended_tenants: list[str] = []
        blocking_pass = False
        skip_locks: list[str] = []
        skip_ids: list[int] = []

        async with self.connector.pool.connection() as connection:
            while True:
                effective_skip_tenants = skip_tenants if blocking_pass else [*skip_tenants, *contended_tenants]
                # 独立短事务内探查候选行，避免在非 autocommit 连接上残留隐式事务导致后续咨询锁降级为保存点。
                async with connection.transaction():
                    candidates = await self.connector.execute_query_all_async_with_connection(
                        connection,
                        query=_PEEK_CANDIDATE,
                        queues=queue_list,
                        limited=limited,
                        skip_tenants=effective_skip_tenants,
                        skip_locks=skip_locks,
                        skip_ids=skip_ids,
                    )
                if not candidates:
                    if not blocking_pass and contended_tenants:
                        blocking_pass = True
                        contended_tenants.clear()
                        continue
                    return None

                candidate = candidates[0]
                job_id = int(candidate["id"])
                task_name = str(candidate["task_name"])
                candidate_lock = candidate["lock"]
                tenant_id_raw = candidate["tenant_id"]
                is_limited_task = task_name in limited_set
                tenant_uuid = _parse_uuid_or_none(tenant_id_raw) if is_limited_task else None
                if is_limited_task and tenant_uuid is None:
                    logger.warning(
                        "限额任务缺少合法 tenant_id，跳过租户并发配额校验",
                        extra={"job_id": job_id, "task_name": task_name},
                    )

                if tenant_uuid is None:
                    try:
                        async with connection.transaction():
                            rows = await self.connector.execute_query_all_async_with_connection(
                                connection,
                                query=_CLAIM_UNLIMITED_BY_ID,
                                job_id=job_id,
                                worker_id=worker_id,
                            )
                    except ProcrastinateUniqueViolation as exc:
                        if exc.constraint_name != LOCK_CONSTRAINT:
                            raise
                        if isinstance(candidate_lock, str) and candidate_lock and candidate_lock not in skip_locks:
                            skip_locks.append(candidate_lock)
                        else:
                            skip_ids.append(job_id)
                        continue
                    if rows:
                        return Job.from_row(rows[0])
                    skip_ids.append(job_id)
                    continue

                tenant_id_str = str(tenant_id_raw)
                lock_key = tenant_claim_lock_key(tenant_id_str)
                selected_job_id: int | None = None
                selected_lock: object = None
                try:
                    async with connection.transaction():
                        # 严格先取单租户咨询锁，再由下一条语句在 READ COMMITTED 下读取该租户最新并发计数。
                        if blocking_pass:
                            await connection.execute("SELECT pg_advisory_xact_lock(%s)", (lock_key,))
                        else:
                            cur = await connection.execute("SELECT pg_try_advisory_xact_lock(%s)", (lock_key,))
                            lock_row = await cur.fetchone()
                            if not lock_row or not lock_row[0]:
                                contended_tenants.append(tenant_id_str)
                                continue
                        quota_rows = await self.connector.execute_query_all_async_with_connection(
                            connection,
                            query=_TENANT_ACTIVE_QUOTA,
                            limited=limited,
                            tenant_id=tenant_id_str,
                            tenant_uuid=tenant_uuid,
                            stale=WORKER_STALE_SECONDS,
                        )
                        if quota_rows:
                            quota = quota_rows[0]
                            if int(quota["active_count"]) >= int(quota["max_concurrent_tasks"]):
                                skip_tenants.append(tenant_id_str)
                                continue
                        else:
                            logger.warning(
                                "限额任务未找到对应租户或套餐配额记录，按无配额上限继续领取",
                                extra={"job_id": job_id, "task_name": task_name, "tenant_id": tenant_id_str},
                            )
                        selected_rows = await self.connector.execute_query_all_async_with_connection(
                            connection,
                            query=_SELECT_LIMITED_CANDIDATE_FOR_TENANT,
                            queues=queue_list,
                            limited=limited,
                            tenant_id=tenant_id_str,
                            skip_locks=skip_locks,
                            skip_ids=skip_ids,
                        )
                        if not selected_rows:
                            rows = []
                        else:
                            selected_job_id = int(selected_rows[0]["id"])
                            selected_lock = selected_rows[0]["lock"]
                            rows = await self.connector.execute_query_all_async_with_connection(
                                connection,
                                query=_CLAIM_LIMITED_BY_ID,
                                job_id=selected_job_id,
                                worker_id=worker_id,
                            )
                except ProcrastinateUniqueViolation as exc:
                    if exc.constraint_name != LOCK_CONSTRAINT:
                        raise
                    if isinstance(selected_lock, str) and selected_lock and selected_lock not in skip_locks:
                        skip_locks.append(selected_lock)
                    elif selected_job_id is not None and selected_job_id not in skip_ids:
                        skip_ids.append(selected_job_id)
                    else:
                        skip_tenants.append(tenant_id_str)
                    continue
                if rows:
                    return Job.from_row(rows[0])
                skip_tenants.append(tenant_id_str)


__all__ = [
    "TENANT_CONCURRENCY_LIMITED_TASKS",
    "WORKER_STALE_SECONDS",
    "TenantJobManager",
    "tenant_claim_lock_key",
]
