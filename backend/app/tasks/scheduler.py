"""领取作业时按租户实时套餐限制导出和计算的合计并发。"""

from collections.abc import Iterable

from procrastinate import PsycopgConnector
from procrastinate.jobs import Job
from procrastinate.manager import JobManager

from app.modules.assessments.schemas import ASSESSMENT_RUN_EXECUTE_TASK_NAME
from app.modules.exports.schemas import EXPORT_GENERATE_TASK_NAME

WORKER_STALE_SECONDS = 120

# 与 Procrastinate 的 fetch_job_v2 保持相同的优先级、到期时间和 ordered/mutex 互斥语义。
# 只在候选集中过滤已满租户，避免领出后等待或退回队列消耗 worker 和重试次数。
_CLAIM_JOB = """
WITH saturated AS MATERIALIZED (
    SELECT t.id::text AS tenant_id
    FROM procrastinate_jobs j
    JOIN procrastinate_workers w ON w.id = j.worker_id
    JOIN tenants t ON t.id::text = j.args->>'tenant_id'
    JOIN plans p ON p.id = t.plan_id
    WHERE j.status = 'doing' AND j.task_name = ANY(%(limited)s)
      AND w.last_heartbeat >= now() - make_interval(secs => %(stale)s)
    GROUP BY t.id, p.max_concurrent_tasks
    HAVING count(*) >= p.max_concurrent_tasks
), candidate AS (
    SELECT j.id
    FROM procrastinate_jobs j
    WHERE j.status = 'todo'
      AND (%(queues)s::varchar[] IS NULL OR j.queue_name = ANY(%(queues)s))
      AND (j.scheduled_at IS NULL OR j.scheduled_at <= now())
      AND NOT (j.task_name = ANY(%(limited)s) AND EXISTS (
          SELECT 1 FROM saturated s WHERE s.tenant_id = j.args->>'tenant_id'
      ))
      AND (j.lock IS NULL OR NOT EXISTS (
          SELECT 1 FROM procrastinate_jobs other
          WHERE other.lock = j.lock AND (other.status = 'doing' OR (
              other.status = 'todo'
              AND (other.lock_mode = 'ordered' OR other.scheduled_at IS NULL OR other.scheduled_at <= now())
              AND (other.priority > j.priority OR (other.priority = j.priority AND other.id < j.id))
          ))
      ))
    ORDER BY j.priority DESC, j.id LIMIT 1 FOR NO KEY UPDATE OF j SKIP LOCKED
)
UPDATE procrastinate_jobs j SET status = 'doing', worker_id = %(worker_id)s
FROM candidate WHERE candidate.id = j.id RETURNING j.*
"""


class TenantJobManager(JobManager):
    """常驻 worker 与单轮消费共用，跨进程串行化短暂的检查与领取事务。"""

    async def fetch_job(self, queues: Iterable[str] | None, worker_id: int) -> Job | None:
        if not isinstance(self.connector, PsycopgConnector):
            raise TypeError("租户任务调度需要异步 PostgreSQL 连接器")
        async with self.connector.pool.connection() as connection, connection.transaction():
            # 必须分两条语句，等锁后再获取 READ COMMITTED 快照才能看到前一个 worker 的领取。
            await connection.execute("SELECT pg_advisory_xact_lock(hashtext('task_claim'), 1)")
            rows = await self.connector.execute_query_all_async_with_connection(
                connection,
                query=_CLAIM_JOB,
                queues=list(queues) if queues is not None else None,
                limited=[EXPORT_GENERATE_TASK_NAME, ASSESSMENT_RUN_EXECUTE_TASK_NAME],
                stale=WORKER_STALE_SECONDS,
                worker_id=worker_id,
            )
            return Job.from_row(rows[0]) if rows else None
