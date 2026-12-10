"""审计表分区、独立属主角色（zghmvp_audit_owner / zghmvp_app_runtime）与维护函数共用辅助模块。

供 platform 与 tenant 两套迁移树及 env.py 共同调用：
- 集群级角色幂等创建（跨库并发安全：吸收并发 CREATE ROLE / GRANT 的重复冲突后复核）；
- audit_owner_context() 临时授予 → 转移属主 → 立即撤销；
- Asia/Shanghai 自然月边界计算与分区名判定；
- SECURITY DEFINER 分区维护函数 DDL（硬编码 180 天与自然 6 个月双下限）。
"""

import re
from collections.abc import Generator
from contextlib import contextmanager
from datetime import datetime
from typing import Final
from zoneinfo import ZoneInfo

from sqlalchemy import Connection, text

AUDIT_OWNER_ROLE: Final[str] = "zghmvp_audit_owner"
APP_RUNTIME_ROLE: Final[str] = "zghmvp_app_runtime"
AUDIT_TIMEZONE: Final[str] = "Asia/Shanghai"
SHANGHAI_TZ: Final[ZoneInfo] = ZoneInfo(AUDIT_TIMEZONE)

PLATFORM_AUDIT_PARENT: Final[str] = "platform_audit_logs"
TENANT_AUDIT_ROOT: Final[str] = "tenant_audit_events"
TENANT_AUDIT_OPS_PARENT: Final[str] = "tenant_audit_events_ops"
TENANT_AUDIT_ACCESS_PARENT: Final[str] = "tenant_audit_events_access"

_MONTHLY_PARTITION_SUFFIX_RE: Final[re.Pattern[str]] = re.compile(r"_p\d{6}$")
_TENANT_AUDIT_SUBPARENTS: Final[frozenset[str]] = frozenset({TENANT_AUDIT_OPS_PARENT, TENANT_AUDIT_ACCESS_PARENT})


def is_audit_partition_table_name(table_name: str | None) -> bool:
    """判定表名是否为审计月分区表或租户审计留存类子父表（供 Alembic env.py 过滤反射对象）。"""
    if not table_name:
        return False
    if table_name in _TENANT_AUDIT_SUBPARENTS:
        return True
    if not _MONTHLY_PARTITION_SUFFIX_RE.search(table_name):
        return False
    return (
        table_name.startswith(f"{PLATFORM_AUDIT_PARENT}_p")
        or table_name.startswith(f"{TENANT_AUDIT_OPS_PARENT}_p")
        or table_name.startswith(f"{TENANT_AUDIT_ACCESS_PARENT}_p")
    )


def _member_of_sql(role: str) -> str:
    """生成“当前用户是否为指定角色直接成员”的 SQL 条件（pg_auth_members 为集群共享目录）。"""
    return f"""EXISTS (
                    SELECT 1
                    FROM pg_auth_members m
                    JOIN pg_roles r ON r.oid = m.roleid
                    JOIN pg_roles u ON u.oid = m.member
                    WHERE r.rolname = '{role}' AND u.rolname = current_user
                )"""


def ensure_audit_cluster_roles(conn: Connection) -> None:
    """幂等创建 zghmvp_audit_owner 与 zghmvp_app_runtime，并将当前迁移用户加入运行组（跨库并发安全）。

    角色与成员关系是集群级共享目录，而咨询锁按数据库隔离，不同库上并发执行的迁移无法靠库内锁互斥（#223）。
    因此每一步都按“先查 → 执行 → 吸收并发重复冲突（duplicate_object / unique_violation）→ 复核”处理：
    另一迁移事务抢先创建同名角色或同一成员关系时，本事务等待其提交后得到重复冲突，复核确认目标状态已存在即视为成功；
    复核仍不存在（对方回滚）时重新抛出原错误，不掩盖真实失败。
    """
    conn.execute(
        text(
            f"""
            DO $$
            BEGIN
                BEGIN
                    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{AUDIT_OWNER_ROLE}') THEN
                        CREATE ROLE {AUDIT_OWNER_ROLE} NOLOGIN;
                    END IF;
                EXCEPTION WHEN duplicate_object OR unique_violation THEN
                    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{AUDIT_OWNER_ROLE}') THEN
                        RAISE;
                    END IF;
                END;
                BEGIN
                    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{APP_RUNTIME_ROLE}') THEN
                        CREATE ROLE {APP_RUNTIME_ROLE} NOLOGIN;
                    END IF;
                EXCEPTION WHEN duplicate_object OR unique_violation THEN
                    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{APP_RUNTIME_ROLE}') THEN
                        RAISE;
                    END IF;
                END;
                BEGIN
                    IF NOT {_member_of_sql(APP_RUNTIME_ROLE)} THEN
                        EXECUTE format('GRANT {APP_RUNTIME_ROLE} TO %I', current_user);
                    END IF;
                EXCEPTION WHEN unique_violation THEN
                    IF NOT {_member_of_sql(APP_RUNTIME_ROLE)} THEN
                        RAISE;
                    END IF;
                END;
            END
            $$;
            """
        )
    )


@contextmanager
def audit_owner_context(conn: Connection) -> Generator[None]:
    """迁移辅助上下文：临时授予当前迁移账号 zghmvp_audit_owner（WITH SET TRUE），退出时撤销本次授予。

    授予步骤同样跨库并发安全：并发迁移已持有同一成员关系导致重复冲突时，复核成员关系已存在即视为已是成员，
    退出时不撤销他人授予的成员关系；复核不存在时重新抛出原错误。
    """
    ensure_audit_cluster_roles(conn)
    conn.execute(
        text(
            f"""
                DO $$
                BEGIN
                    IF {_member_of_sql(AUDIT_OWNER_ROLE)} THEN
                        PERFORM set_config('zghmvp.audit_owner_granted', 'false', true);
                        RETURN;
                    END IF;
                    BEGIN
                        EXECUTE format('GRANT {AUDIT_OWNER_ROLE} TO %I WITH SET TRUE', current_user);
                        PERFORM set_config('zghmvp.audit_owner_granted', 'true', true);
                    EXCEPTION WHEN unique_violation THEN
                        IF NOT {_member_of_sql(AUDIT_OWNER_ROLE)} THEN
                            RAISE;
                        END IF;
                        PERFORM set_config('zghmvp.audit_owner_granted', 'false', true);
                    END;
                END
                $$;
                """
        )
    )
    granted_here = bool(
        conn.execute(text("SELECT current_setting('zghmvp.audit_owner_granted') = 'true'")).scalar_one()
    )
    # 进入时记下被授予的用户，退出时核对：调用方须在上下文内 RESET ROLE，否则以明确错误中止而非撤销失败
    granted_role = str(conn.execute(text("SELECT current_user")).scalar_one())
    quoted_user = '"' + granted_role.replace('"', '""') + '"'
    conn.execute(
        text(
            f"""
            DO $$
            BEGIN
                IF NOT has_schema_privilege('{AUDIT_OWNER_ROLE}', 'public', 'CREATE') THEN
                    GRANT USAGE, CREATE ON SCHEMA public TO {AUDIT_OWNER_ROLE};
                END IF;
            END
            $$;
            """
        )
    )
    try:
        yield
    except BaseException:
        raise
    else:
        if granted_here:
            exit_role = str(conn.execute(text("SELECT current_user")).scalar_one())
            if exit_role != granted_role:
                raise RuntimeError(
                    f"audit_owner_context 退出时当前角色为 {exit_role!r}，与进入时的 {granted_role!r} 不一致："
                    "调用方须在上下文内 RESET ROLE 后再退出，才能撤销临时授予的审计属主成员关系"
                )
            conn.execute(text(f"REVOKE {AUDIT_OWNER_ROLE} FROM {quoted_user}"))


def shanghai_month_start(dt: datetime) -> tuple[int, int]:
    """返回指定时间在 Asia/Shanghai 时区下的 (year, month)。"""
    local = dt.astimezone(SHANGHAI_TZ)
    return local.year, local.month


def iter_months(start_ym: tuple[int, int], end_ym: tuple[int, int]) -> list[tuple[int, int]]:
    """按闭区间枚举从 start_ym 到 end_ym 的全部 (year, month)。"""
    y, m = start_ym
    end_y, end_m = end_ym
    result: list[tuple[int, int]] = []
    while (y, m) <= (end_y, end_m):
        result.append((y, m))
        if m == 12:
            y += 1
            m = 1
        else:
            m += 1
    return result


def add_months(ym: tuple[int, int], delta: int) -> tuple[int, int]:
    """对 (year, month) 增减月份。"""
    total = ym[0] * 12 + (ym[1] - 1) + delta
    return total // 12, (total % 12) + 1


def create_monthly_partition_sql(
    parent_table: str,
    year: int,
    month: int,
    *,
    truncate_trigger_fn: str,
) -> str:
    """生成单个 Asia/Shanghai 自然月分区及其语句级 BEFORE TRUNCATE 触发器与权限的 DDL。"""
    next_year, next_month = add_months((year, month), 1)
    part_name = f"{parent_table}_p{year:04d}{month:02d}"
    trig_name = f"trg_{part_name}_no_truncate"
    return f"""
    CREATE TABLE IF NOT EXISTS public.{part_name}
        PARTITION OF public.{parent_table}
        FOR VALUES FROM (make_timestamptz({year}, {month}, 1, 0, 0, 0, '{AUDIT_TIMEZONE}'))
        TO (make_timestamptz({next_year}, {next_month}, 1, 0, 0, 0, '{AUDIT_TIMEZONE}'));
    REVOKE ALL ON TABLE public.{part_name} FROM PUBLIC;
    GRANT SELECT, INSERT ON TABLE public.{part_name} TO {APP_RUNTIME_ROLE};
    DO $$
    BEGIN
        IF NOT EXISTS (
            SELECT 1
            FROM pg_trigger t
            JOIN pg_class c ON c.oid = t.tgrelid
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = 'public'
              AND c.relname = '{part_name}'
              AND t.tgname = '{trig_name}'
        ) THEN
            CREATE TRIGGER {trig_name}
            BEFORE TRUNCATE ON public.{part_name}
            FOR EACH STATEMENT
            EXECUTE FUNCTION public.{truncate_trigger_fn}();
        END IF;
    END
    $$;
    ALTER TABLE public.{part_name} OWNER TO {AUDIT_OWNER_ROLE};
    """


def install_audit_maintenance_functions(
    conn: Connection,
    *,
    allowed_parents: tuple[str, ...],
    truncate_trigger_fn: str,
) -> None:
    """在当前库安装由 zghmvp_audit_owner 拥有的 SECURITY DEFINER 分区维护函数并仅授权给运行组角色。"""
    parent_literals = ", ".join(f"'{p}'" for p in allowed_parents)

    conn.execute(
        text(
            f"""
            CREATE OR REPLACE FUNCTION public.audit_ensure_partitions(
                p_parent text,
                p_months_ahead integer DEFAULT 3
            )
            RETURNS TABLE (
                partition_name text,
                month_start timestamptz,
                month_end timestamptz,
                created boolean
            )
            LANGUAGE plpgsql
            SECURITY DEFINER
            SET search_path = pg_catalog, public
            AS $$
            DECLARE
                v_base_month timestamp;
                v_start_local timestamp;
                v_end_local timestamp;
                v_start_tz timestamptz;
                v_end_tz timestamptz;
                v_part_name text;
                v_trig_name text;
                v_created boolean;
                i integer;
            BEGIN
                IF p_parent IS NULL OR p_parent NOT IN ({parent_literals}) THEN
                    RAISE EXCEPTION '不允许维护非白名单审计父表：%', COALESCE(p_parent, '<null>')
                        USING ERRCODE = 'insufficient_privilege';
                END IF;
                IF p_months_ahead IS NULL OR p_months_ahead < 0 OR p_months_ahead > 24 THEN
                    RAISE EXCEPTION '预建月数 months_ahead 必须在 0 至 24 之间'
                        USING ERRCODE = 'invalid_parameter_value';
                END IF;

                v_base_month := date_trunc('month', now() AT TIME ZONE '{AUDIT_TIMEZONE}');
                FOR i IN 0 .. p_months_ahead LOOP
                    v_start_local := v_base_month + make_interval(months => i);
                    v_end_local := v_base_month + make_interval(months => i + 1);
                    v_start_tz := v_start_local AT TIME ZONE '{AUDIT_TIMEZONE}';
                    v_end_tz := v_end_local AT TIME ZONE '{AUDIT_TIMEZONE}';
                    v_part_name := p_parent || '_p' || to_char(v_start_local, 'YYYYMM');
                    v_trig_name := 'trg_' || v_part_name || '_no_truncate';

                    PERFORM pg_advisory_xact_lock(hashtext('audit_part:' || v_part_name));
                    v_created := to_regclass(format('public.%I', v_part_name)) IS NULL;

                    IF v_created THEN
                        EXECUTE format(
                            'CREATE TABLE public.%I PARTITION OF public.%I FOR VALUES FROM (%L) TO (%L)',
                            v_part_name, p_parent, v_start_tz, v_end_tz
                        );
                    END IF;

                    EXECUTE format('REVOKE ALL ON TABLE public.%I FROM PUBLIC', v_part_name);
                    EXECUTE format(
                        'REVOKE UPDATE, DELETE, TRUNCATE ON TABLE public.%I FROM {APP_RUNTIME_ROLE}',
                        v_part_name
                    );
                    EXECUTE format('GRANT SELECT, INSERT ON TABLE public.%I TO {APP_RUNTIME_ROLE}', v_part_name);

                    IF NOT EXISTS (
                        SELECT 1
                        FROM pg_catalog.pg_trigger t
                        JOIN pg_catalog.pg_class c ON c.oid = t.tgrelid
                        JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                        WHERE n.nspname = 'public'
                          AND c.relname = v_part_name
                          AND t.tgname = v_trig_name
                    ) THEN
                        EXECUTE format(
                            'CREATE TRIGGER %I BEFORE TRUNCATE ON public.%I '
                            'FOR EACH STATEMENT EXECUTE FUNCTION public.%I()',
                            v_trig_name, v_part_name, '{truncate_trigger_fn}'
                        );
                    END IF;

                    partition_name := v_part_name;
                    month_start := v_start_tz;
                    month_end := v_end_tz;
                    created := v_created;
                    RETURN NEXT;
                END LOOP;
            END;
            $$;
            """
        )
    )

    conn.execute(
        text(
            f"""
            CREATE OR REPLACE FUNCTION public.audit_drop_partitions_before(
                p_parent text,
                p_cutoff timestamptz
            )
            RETURNS TABLE (
                partition_name text,
                partition_month text,
                row_count bigint
            )
            LANGUAGE plpgsql
            SECURITY DEFINER
            SET search_path = pg_catalog, public
            AS $$
            DECLARE
                v_six_months_ago timestamptz;
                v_180_days_ago timestamptz;
                v_effective_cutoff timestamptz;
                v_rec record;
                v_bound_expr text;
                v_upper_text text;
                v_upper_tz timestamptz;
                v_month_tag text;
                v_rows bigint;
            BEGIN
                IF p_parent IS NULL OR p_parent NOT IN ({parent_literals}) THEN
                    RAISE EXCEPTION '不允许清理非白名单审计父表：%', COALESCE(p_parent, '<null>')
                        USING ERRCODE = 'insufficient_privilege';
                END IF;
                IF p_cutoff IS NULL THEN
                    RAISE EXCEPTION '清理截止时间 cutoff 不能为空'
                        USING ERRCODE = 'invalid_parameter_value';
                END IF;

                -- 数据库层硬编码双下限：自然 6 个月（按 Asia/Shanghai 日历）与 180 天
                v_six_months_ago := ((now() AT TIME ZONE '{AUDIT_TIMEZONE}') - interval '6 months')
                    AT TIME ZONE '{AUDIT_TIMEZONE}';
                v_180_days_ago := now() - interval '180 days';
                v_effective_cutoff := LEAST(p_cutoff, v_six_months_ago, v_180_days_ago);

                FOR v_rec IN
                    SELECT c.oid, c.relname
                    FROM pg_catalog.pg_inherits i
                    JOIN pg_catalog.pg_class parent_c ON parent_c.oid = i.inhparent
                    JOIN pg_catalog.pg_namespace parent_n ON parent_n.oid = parent_c.relnamespace
                    JOIN pg_catalog.pg_class c ON c.oid = i.inhrelid
                    JOIN pg_catalog.pg_namespace child_n ON child_n.oid = c.relnamespace
                    WHERE parent_n.nspname = 'public'
                      AND parent_c.relname = p_parent
                      AND child_n.nspname = 'public'
                      AND c.relkind = 'r'
                    ORDER BY c.relname ASC
                LOOP
                    v_bound_expr := pg_catalog.pg_get_expr(
                        (SELECT relpartbound FROM pg_catalog.pg_class WHERE oid = v_rec.oid),
                        v_rec.oid
                    );
                    v_upper_text := substring(v_bound_expr FROM 'TO \\(''([^'']+)''\\)');
                    IF v_upper_text IS NULL THEN
                        CONTINUE;
                    END IF;
                    v_upper_tz := v_upper_text::timestamptz;
                    IF v_upper_tz <= v_effective_cutoff THEN
                        v_month_tag := COALESCE(
                            substring(v_rec.relname FROM '_p([0-9]{{6}})$'),
                            to_char(v_upper_tz AT TIME ZONE '{AUDIT_TIMEZONE}', 'YYYYMM')
                        );
                        EXECUTE format('SELECT count(*)::bigint FROM public.%I', v_rec.relname) INTO v_rows;
                        EXECUTE format('DROP TABLE public.%I', v_rec.relname);

                        partition_name := v_rec.relname;
                        partition_month := v_month_tag;
                        row_count := v_rows;
                        RETURN NEXT;
                    END IF;
                END LOOP;
            END;
            $$;
            """
        )
    )

    conn.execute(text("REVOKE ALL ON FUNCTION public.audit_ensure_partitions(text, integer) FROM PUBLIC"))
    conn.execute(text("REVOKE ALL ON FUNCTION public.audit_drop_partitions_before(text, timestamptz) FROM PUBLIC"))
    conn.execute(text(f"GRANT EXECUTE ON FUNCTION public.audit_ensure_partitions(text, integer) TO {APP_RUNTIME_ROLE}"))
    conn.execute(
        text(f"GRANT EXECUTE ON FUNCTION public.audit_drop_partitions_before(text, timestamptz) TO {APP_RUNTIME_ROLE}")
    )
    conn.execute(text(f"ALTER FUNCTION public.audit_ensure_partitions(text, integer) OWNER TO {AUDIT_OWNER_ROLE}"))
    conn.execute(
        text(f"ALTER FUNCTION public.audit_drop_partitions_before(text, timestamptz) OWNER TO {AUDIT_OWNER_ROLE}")
    )


_AUDIT_PROTECTED_FUNCTIONS: Final[tuple[tuple[str, str, bool], ...]] = (
    ("audit_ensure_partitions", "public.audit_ensure_partitions(text, integer)", True),
    ("audit_drop_partitions_before", "public.audit_drop_partitions_before(text, timestamptz)", True),
    ("prevent_platform_audit_logs_mutation", "public.prevent_platform_audit_logs_mutation()", False),
    ("prevent_tenant_audit_events_mutation", "public.prevent_tenant_audit_events_mutation()", False),
)


def restore_and_verify_audit_ownership_and_acls(conn: Connection) -> None:
    """在 pg_restore --no-owner 及恢复后迁移收尾时，幂等修复并强校验审计表/分区/函数属主与最小权限 ACL。"""
    with audit_owner_context(conn):
        # 1. 恢复数据库级 CONNECT、public 模式最小权限与非审计业务对象的运行组权限基线
        conn.execute(
            text(
                f"""
                DO $$
                DECLARE
                    v_tbl record;
                    v_seq record;
                    v_fn record;
                BEGIN
                    EXECUTE format('GRANT CONNECT ON DATABASE %I TO {APP_RUNTIME_ROLE}', current_database());
                    GRANT USAGE ON SCHEMA public TO {APP_RUNTIME_ROLE};
                    REVOKE CREATE ON SCHEMA public FROM PUBLIC;
                    REVOKE CREATE ON SCHEMA public FROM {APP_RUNTIME_ROLE};

                    IF to_regclass('public.alembic_version') IS NOT NULL THEN
                        REVOKE ALL ON TABLE public.alembic_version FROM PUBLIC;
                        REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON TABLE public.alembic_version FROM {APP_RUNTIME_ROLE};
                        GRANT SELECT ON TABLE public.alembic_version TO {APP_RUNTIME_ROLE};
                    END IF;

                    FOR v_tbl IN
                        WITH RECURSIVE audit_tree AS (
                            SELECT c.oid
                            FROM pg_catalog.pg_class c
                            JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                            WHERE n.nspname = 'public'
                              AND c.relname IN (
                                  '{PLATFORM_AUDIT_PARENT}',
                                  '{TENANT_AUDIT_ROOT}',
                                  '{TENANT_AUDIT_OPS_PARENT}',
                                  '{TENANT_AUDIT_ACCESS_PARENT}'
                              )
                            UNION
                            SELECT i.inhrelid
                            FROM pg_catalog.pg_inherits i
                            JOIN audit_tree at ON at.oid = i.inhparent
                        )
                        SELECT c.relname
                        FROM pg_catalog.pg_class c
                        JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                        WHERE n.nspname = 'public'
                          AND c.relkind IN ('r', 'p')
                          AND c.relname <> 'alembic_version'
                          AND c.oid NOT IN (SELECT oid FROM audit_tree)
                          AND NOT starts_with(c.relname, '{PLATFORM_AUDIT_PARENT}_p')
                          AND NOT starts_with(c.relname, '{TENANT_AUDIT_OPS_PARENT}_p')
                          AND NOT starts_with(c.relname, '{TENANT_AUDIT_ACCESS_PARENT}_p')
                    LOOP
                        EXECUTE format(
                            'GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.%I TO {APP_RUNTIME_ROLE}',
                            v_tbl.relname
                        );
                    END LOOP;

                    FOR v_seq IN
                        SELECT c.relname
                        FROM pg_catalog.pg_class c
                        JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                        WHERE n.nspname = 'public'
                          AND c.relkind = 'S'
                    LOOP
                        EXECUTE format(
                            'GRANT USAGE, SELECT ON SEQUENCE public.%I TO {APP_RUNTIME_ROLE}',
                            v_seq.relname
                        );
                    END LOOP;

                    FOR v_fn IN
                        SELECT p.oid::regprocedure AS sig, p.proname
                        FROM pg_catalog.pg_proc p
                        JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace
                        WHERE n.nspname = 'public'
                          AND p.prokind = 'f'
                          AND p.proname NOT IN (
                              'prevent_platform_audit_logs_mutation',
                              'prevent_tenant_audit_events_mutation'
                          )
                    LOOP
                        EXECUTE format('GRANT EXECUTE ON FUNCTION %s TO {APP_RUNTIME_ROLE}', v_fn.sig);
                    END LOOP;
                END
                $$;
                """
            )
        )

        # 2. 将审计根表、留存类子父表与全部历史子分区属主统一归还 zghmvp_audit_owner，并收紧只追加 ACL
        conn.execute(
            text(
                f"""
                DO $$
                DECLARE
                    v_audit record;
                BEGIN
                    FOR v_audit IN
                        WITH RECURSIVE audit_tree AS (
                            SELECT c.oid
                            FROM pg_catalog.pg_class c
                            JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                            WHERE n.nspname = 'public'
                              AND c.relname IN (
                                  '{PLATFORM_AUDIT_PARENT}',
                                  '{TENANT_AUDIT_ROOT}',
                                  '{TENANT_AUDIT_OPS_PARENT}',
                                  '{TENANT_AUDIT_ACCESS_PARENT}'
                              )
                            UNION
                            SELECT i.inhrelid
                            FROM pg_catalog.pg_inherits i
                            JOIN audit_tree at ON at.oid = i.inhparent
                        )
                        SELECT c.relname
                        FROM pg_catalog.pg_class c
                        JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                        WHERE n.nspname = 'public'
                          AND c.relkind IN ('r', 'p')
                          AND (
                              c.oid IN (SELECT oid FROM audit_tree)
                              OR starts_with(c.relname, '{PLATFORM_AUDIT_PARENT}_p')
                              OR starts_with(c.relname, '{TENANT_AUDIT_OPS_PARENT}_p')
                              OR starts_with(c.relname, '{TENANT_AUDIT_ACCESS_PARENT}_p')
                          )
                        ORDER BY c.relname ASC
                    LOOP
                        EXECUTE format('ALTER TABLE public.%I OWNER TO {AUDIT_OWNER_ROLE}', v_audit.relname);
                    END LOOP;

                    SET LOCAL ROLE {AUDIT_OWNER_ROLE};
                    FOR v_audit IN
                        WITH RECURSIVE audit_tree AS (
                            SELECT c.oid
                            FROM pg_catalog.pg_class c
                            JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                            WHERE n.nspname = 'public'
                              AND c.relname IN (
                                  '{PLATFORM_AUDIT_PARENT}',
                                  '{TENANT_AUDIT_ROOT}',
                                  '{TENANT_AUDIT_OPS_PARENT}',
                                  '{TENANT_AUDIT_ACCESS_PARENT}'
                              )
                            UNION
                            SELECT i.inhrelid
                            FROM pg_catalog.pg_inherits i
                            JOIN audit_tree at ON at.oid = i.inhparent
                        )
                        SELECT c.relname
                        FROM pg_catalog.pg_class c
                        JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                        WHERE n.nspname = 'public'
                          AND c.relkind IN ('r', 'p')
                          AND (
                              c.oid IN (SELECT oid FROM audit_tree)
                              OR starts_with(c.relname, '{PLATFORM_AUDIT_PARENT}_p')
                              OR starts_with(c.relname, '{TENANT_AUDIT_OPS_PARENT}_p')
                              OR starts_with(c.relname, '{TENANT_AUDIT_ACCESS_PARENT}_p')
                          )
                        ORDER BY c.relname ASC
                    LOOP
                        EXECUTE format('REVOKE ALL ON TABLE public.%I FROM PUBLIC', v_audit.relname);
                        EXECUTE format(
                            'REVOKE UPDATE, DELETE, TRUNCATE ON TABLE public.%I FROM {APP_RUNTIME_ROLE}',
                            v_audit.relname
                        );
                        EXECUTE format(
                            'GRANT SELECT, INSERT ON TABLE public.%I TO {APP_RUNTIME_ROLE}',
                            v_audit.relname
                        );
                    END LOOP;
                    RESET ROLE;
                END
                $$;
                """
            )
        )

        # 3. 将审计分区维护 SECURITY DEFINER 函数与防篡改触发器函数属主归还 zghmvp_audit_owner
        for _fn_name, fn_sig, grant_runtime_exec in _AUDIT_PROTECTED_FUNCTIONS:
            exists = conn.execute(
                text("SELECT to_regprocedure(:sig) IS NOT NULL"),
                {"sig": fn_sig},
            ).scalar_one()
            if not exists:
                continue
            conn.execute(text(f"REVOKE ALL ON FUNCTION {fn_sig} FROM PUBLIC"))
            if grant_runtime_exec:
                conn.execute(text(f"GRANT EXECUTE ON FUNCTION {fn_sig} TO {APP_RUNTIME_ROLE}"))
            else:
                conn.execute(text(f"REVOKE EXECUTE ON FUNCTION {fn_sig} FROM {APP_RUNTIME_ROLE}"))
            conn.execute(text(f"ALTER FUNCTION {fn_sig} OWNER TO {AUDIT_OWNER_ROLE}"))

    # 4. 退出临时授权上下文后强校验全部审计表/分区与审计函数的属主及只追加 ACL，任一违例立即阻断切流
    audit_table_rows = conn.execute(
        text(
            f"""
            WITH RECURSIVE audit_tree AS (
                SELECT c.oid
                FROM pg_catalog.pg_class c
                JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname = 'public'
                  AND c.relname IN (
                      '{PLATFORM_AUDIT_PARENT}',
                      '{TENANT_AUDIT_ROOT}',
                      '{TENANT_AUDIT_OPS_PARENT}',
                      '{TENANT_AUDIT_ACCESS_PARENT}'
                  )
                UNION
                SELECT i.inhrelid
                FROM pg_catalog.pg_inherits i
                JOIN audit_tree at ON at.oid = i.inhparent
            )
            SELECT
                c.relname AS relname,
                pg_catalog.pg_get_userbyid(c.relowner) AS owner_name,
                has_table_privilege('{APP_RUNTIME_ROLE}', c.oid, 'SELECT') AS rt_select,
                has_table_privilege('{APP_RUNTIME_ROLE}', c.oid, 'INSERT') AS rt_insert,
                has_table_privilege('{APP_RUNTIME_ROLE}', c.oid, 'UPDATE') AS rt_update,
                has_table_privilege('{APP_RUNTIME_ROLE}', c.oid, 'DELETE') AS rt_delete,
                has_table_privilege('{APP_RUNTIME_ROLE}', c.oid, 'TRUNCATE') AS rt_truncate,
                EXISTS (
                    SELECT 1
                    FROM aclexplode(COALESCE(c.relacl, acldefault('r', c.relowner))) a
                    WHERE a.grantee = 0
                      AND a.privilege_type IN ('INSERT', 'UPDATE', 'DELETE', 'TRUNCATE')
                ) AS public_mutable
            FROM pg_catalog.pg_class c
            JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = 'public'
              AND c.relkind IN ('r', 'p')
              AND (
                  c.oid IN (SELECT oid FROM audit_tree)
                  OR starts_with(c.relname, '{PLATFORM_AUDIT_PARENT}_p')
                  OR starts_with(c.relname, '{TENANT_AUDIT_OPS_PARENT}_p')
                  OR starts_with(c.relname, '{TENANT_AUDIT_ACCESS_PARENT}_p')
              )
            ORDER BY c.relname ASC
            """
        )
    ).all()

    for row in audit_table_rows:
        if row.owner_name != AUDIT_OWNER_ROLE:
            raise RuntimeError(
                f"恢复后审计表 {row.relname} 属主校验失败：实际为 {row.owner_name}，期望为 {AUDIT_OWNER_ROLE}"
            )
        if not row.rt_select or not row.rt_insert:
            raise RuntimeError(f"恢复后审计表 {row.relname} 缺少 {APP_RUNTIME_ROLE} 的 SELECT/INSERT 权限")
        if row.rt_update or row.rt_delete or row.rt_truncate or row.public_mutable:
            raise RuntimeError(f"恢复后审计表 {row.relname} 仍残留可篡改权限（UPDATE/DELETE/TRUNCATE）")

    for _fn_name, fn_sig, _grant_exec in _AUDIT_PROTECTED_FUNCTIONS:
        fn_owner = conn.execute(
            text(
                """
                SELECT pg_catalog.pg_get_userbyid(p.proowner)
                FROM pg_catalog.pg_proc p
                WHERE p.oid = to_regprocedure(:sig)
                """
            ),
            {"sig": fn_sig},
        ).scalar_one_or_none()
        if fn_owner is not None and fn_owner != AUDIT_OWNER_ROLE:
            raise RuntimeError(f"恢复后审计函数 {fn_sig} 属主校验失败：实际为 {fn_owner}，期望为 {AUDIT_OWNER_ROLE}")


__all__ = [
    "APP_RUNTIME_ROLE",
    "AUDIT_OWNER_ROLE",
    "AUDIT_TIMEZONE",
    "PLATFORM_AUDIT_PARENT",
    "SHANGHAI_TZ",
    "TENANT_AUDIT_ACCESS_PARENT",
    "TENANT_AUDIT_OPS_PARENT",
    "TENANT_AUDIT_ROOT",
    "add_months",
    "audit_owner_context",
    "create_monthly_partition_sql",
    "ensure_audit_cluster_roles",
    "install_audit_maintenance_functions",
    "is_audit_partition_table_name",
    "iter_months",
    "restore_and_verify_audit_ownership_and_acls",
    "shanghai_month_start",
]
