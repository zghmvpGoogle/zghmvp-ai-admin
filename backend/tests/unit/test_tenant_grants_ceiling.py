"""TenantGrants 引擎外实时套餐封顶等价性属性测试与 GrantsCache 纪元/校准状态机单元测试（INV-13 / §4.5）。"""

import itertools
import operator
import random
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.sql import ColumnElement
from sqlalchemy.sql.elements import BindParameter

from app.auth.authorization import TenantGrants
from app.auth.field_policy import FIELD_EMPLOYEE_PHONE, FieldPolicyLevel
from app.auth.permission_engine import (
    AuthorizationInput,
    DataScopeType,
    DenyRuleType,
    DepartmentClosure,
    EmployeeDenyRule,
    RoleAssignment,
    RoleDefinition,
    evaluate_effective_grants,
)
from app.auth.policy_cache import GrantsCache

_EMPLOYEES_TABLE = sa.table(
    "employees",
    sa.column("id", sa.String),
    sa.column("primary_department_id", sa.String),
)
_PERM_UNIVERSE: tuple[str, ...] = (
    "org:department:read",
    "org:department:create",
    "user:employee:read",
    "user:employee:edit",
    "user:employee:export",
    "role:role:read",
)


def _eval_sql_bool_expr(expr: ColumnElement[bool], *, dom: str, owner: str) -> bool:
    """在不触发数据库的纯内存环境下求值 scope_filter / scope_filter_all 生成的布尔表达式。"""
    clause_name = expr.__visit_name__
    if clause_name == "true":
        return True
    if clause_name == "false":
        return False
    if clause_name == "grouping":
        inner = getattr(expr, "element", None)
        assert isinstance(inner, ColumnElement)
        return _eval_sql_bool_expr(inner, dom=dom, owner=owner)
    if clause_name in {"clauselist", "expression_clauselist"}:
        op = getattr(expr, "operator", None)
        clauses = list(getattr(expr, "clauses", ()))
        if op is operator.or_:
            return any(_eval_sql_bool_expr(c, dom=dom, owner=owner) for c in clauses)
        if op is operator.and_:
            return all(_eval_sql_bool_expr(c, dom=dom, owner=owner) for c in clauses)
        raise AssertionError(f"未预期的逻辑组合算子：{op}")
    if clause_name == "binary":
        left = getattr(expr, "left", None)
        right = getattr(expr, "right", None)
        op_name = getattr(expr.operator, "__name__", "")
        col_name = getattr(left, "name", None)
        row_val = dom if col_name == "primary_department_id" else owner
        if op_name == "eq":
            assert isinstance(right, BindParameter)
            return row_val == right.value
        if op_name == "in_op":
            assert isinstance(right, BindParameter)
            assert isinstance(right.value, (list, tuple, set, frozenset))
            return row_val in right.value
        raise AssertionError(f"未预期的二元算子：{op_name}")
    raise AssertionError(f"未预期的 SQL 节点类型：{clause_name}")


def test_inv13_property_external_plan_ceiling_matches_engine_internal_ceiling() -> None:
    """INV-13 属性测试：随机树/角色继承/分配/拒绝/目录与套餐子集下，引擎外与引擎内封顶严格等价。"""
    rng = random.Random(20261205)
    levels = (FieldPolicyLevel.HIDE, FieldPolicyLevel.MASK, FieldPolicyLevel.PLAIN)
    dom_col = _EMPLOYEES_TABLE.c.primary_department_id
    owner_col = _EMPLOYEES_TABLE.c.id
    sample_record = {"id": "rec-1", "phone": "13800138001", "name": "张三"}
    field_map = {"phone": FIELD_EMPLOYEE_PHONE}

    for case_idx in range(120):
        node_count = rng.randint(2, 9)
        dept_ids = [f"d{i}" for i in range(node_count)]
        parent_map: dict[str, str | None] = {"d0": None}
        for i in range(1, node_count):
            parent_map[f"d{i}"] = f"d{rng.randrange(0, i)}"
        closure = DepartmentClosure.from_parent_map(parent_map)

        roles: list[RoleDefinition] = []
        for r_idx in range(rng.randint(1, 6)):
            rid = f"r{r_idx}"
            parent_rid = f"r{rng.randrange(0, r_idx)}" if r_idx > 0 and rng.random() < 0.5 else None
            scope = rng.choice(tuple(DataScopeType))
            custom_depts = (
                frozenset(rng.sample(dept_ids, k=rng.randint(1, min(3, node_count))))
                if scope is DataScopeType.CUSTOM_DEPARTMENTS
                else frozenset()
            )
            roles.append(
                RoleDefinition(
                    role_id=rid,
                    code=rid,
                    permission_codes=frozenset(p for p in _PERM_UNIVERSE if rng.random() < 0.55),
                    parent_role_id=parent_rid,
                    data_scope_type=scope,
                    scope_department_ids=custom_depts,
                    field_policies={FIELD_EMPLOYEE_PHONE: rng.choice(levels)} if rng.random() < 0.8 else {},
                )
            )

        role_ids = [str(r.role_id) for r in roles]
        seen_pairs: set[tuple[str, str]] = set()
        assignments: list[RoleAssignment] = []
        for _ in range(rng.randint(0, 6)):
            pair = (rng.choice(role_ids), rng.choice(dept_ids))
            if pair not in seen_pairs:
                seen_pairs.add(pair)
                assignments.append(RoleAssignment("emp_subj", pair[0], pair[1]))

        deny_rules: list[EmployeeDenyRule] = []
        for _ in range(rng.randint(0, 5)):
            dep = None if rng.random() < 0.3 else rng.choice(dept_ids)
            if rng.random() < 0.65:
                deny_rules.append(
                    EmployeeDenyRule(
                        "emp_subj",
                        DenyRuleType.PERMISSION,
                        department_id=dep,
                        permission_code=rng.choice(_PERM_UNIVERSE),
                    )
                )
            else:
                deny_rules.append(
                    EmployeeDenyRule(
                        "emp_subj",
                        DenyRuleType.FIELD,
                        department_id=dep,
                        field_key=FIELD_EMPLOYEE_PHONE,
                        denied_level=rng.choice((FieldPolicyLevel.PLAIN, FieldPolicyLevel.MASK)),
                    )
                )

        # 活跃目录与实时套餐允许独立变化（套餐也可能含已废弃码，有效集合为 active_codes & plan_perms）
        active_codes = frozenset(p for p in _PERM_UNIVERSE if rng.random() < 0.8)
        plan_perms = frozenset(p for p in (*_PERM_UNIVERSE, "legacy:removed:code") if rng.random() < 0.65)

        raw = evaluate_effective_grants(
            AuthorizationInput(
                employee_id="emp_subj",
                departments=closure,
                roles=tuple(roles),
                assignments=tuple(assignments),
                deny_rules=tuple(deny_rules),
                plan_permissions=active_codes,
            )
        )
        view = TenantGrants(raw=raw, plan_permissions=plan_perms, policy_version=case_idx + 1)

        oracle = evaluate_effective_grants(
            AuthorizationInput(
                employee_id="emp_subj",
                departments=closure,
                roles=tuple(roles),
                assignments=tuple(assignments),
                deny_rules=tuple(deny_rules),
                plan_permissions=active_codes & plan_perms,
            )
        )

        probe_codes = (*_PERM_UNIVERSE, "legacy:removed:code", "unknown:never:declared")
        for code in probe_codes:
            assert view.has_permission_anywhere(code) is oracle.has_permission_anywhere(code), (
                f"case={case_idx} code={code} has_permission_anywhere 不一致"
            )

        expected_held = tuple(sorted(c for c in probe_codes if oracle.has_permission_anywhere(c)))
        assert view.held_permission_codes(probe_codes) == expected_held

        probe_domains = (*dept_ids, "d_outside_snapshot")
        owners = ("emp_subj", "emp_other")
        for dom in probe_domains:
            for owner in owners:
                assert view.field_level(FIELD_EMPLOYEE_PHONE, domain_id=dom, owner_employee_id=owner) is (
                    oracle.field_level(FIELD_EMPLOYEE_PHONE, domain_id=dom, owner_employee_id=owner)
                )
                assert view.apply_field_policy(
                    sample_record,
                    field_map,
                    domain_id=dom,
                    owner_employee_id=owner,
                ) == oracle.apply_field_policy(
                    sample_record,
                    field_map,
                    domain_id=dom,
                    owner_employee_id=owner,
                )
                for code in probe_codes:
                    assert view.authorize_record(code, domain_id=dom, owner_employee_id=owner) is (
                        oracle.authorize_record(code, domain_id=dom, owner_employee_id=owner)
                    )

        # 验证单权限码 scope_filter 与多权限码交集 scope_filter_all 在全部样本行上的布尔求值严格等价
        for code in _PERM_UNIVERSE:
            v_expr = view.scope_filter(code, domain_column=dom_col, owner_column=owner_col)
            o_expr = oracle.scope_filter(code, domain_column=dom_col, owner_column=owner_col)
            for dom in probe_domains:
                for owner in owners:
                    assert _eval_sql_bool_expr(v_expr, dom=dom, owner=owner) is (
                        _eval_sql_bool_expr(o_expr, dom=dom, owner=owner)
                    )

        for combo in itertools.combinations(_PERM_UNIVERSE[:4], 2):
            v_all = view.scope_filter_all(combo, domain_column=dom_col, owner_column=owner_col)
            o_all = oracle.scope_filter_all(combo, domain_column=dom_col, owner_column=owner_col)
            for dom in probe_domains:
                for owner in owners:
                    assert _eval_sql_bool_expr(v_all, dom=dom, owner=owner) is (
                        _eval_sql_bool_expr(o_all, dom=dom, owner=owner)
                    )


def test_grants_cache_epoch_monotonic_calibration_and_failed_tenant_isolation() -> None:
    """验证 GrantsCache 跨校准纪元防回填、finish_calibration 单调 max 合并与失败租户持续隔离。"""
    closure = DepartmentClosure.from_parent_map({"root": None})
    sample_grants = evaluate_effective_grants(
        AuthorizationInput(
            employee_id="e1",
            departments=closure,
            roles=(),
            assignments=(),
            deny_rules=(),
            plan_permissions=frozenset(),
        )
    )

    cache = GrantsCache(max_entries=100)
    tid_ok = uuid4()
    tid_fail = uuid4()
    emp_id = uuid4()

    # 1. 初始未连接时：lookup_entry 计入 bypasses，store 拒绝写入
    kv0, hit0, ep0 = cache.lookup_entry(tid_ok, emp_id)
    assert (kv0, hit0) == (0, None)
    assert cache.stats.bypasses == 1
    assert cache.store(tid_ok, emp_id, 1, sample_grants, epoch=ep0) is False

    # 2. 完成首次校准并上线
    cache.begin_calibration()
    cache.finish_calibration(ready_versions={tid_ok: 3}, failed_tenants={tid_fail})
    cache.set_connected(True)
    assert cache.known(tid_ok) == 3
    assert cache.known(tid_fail) is None
    assert tid_fail in cache.failed_tenants

    # 3. 校准前或上轮 miss 携带的旧 epoch 在校准完成后尝试 store -> 必须因纪元不匹配被拒绝
    kv_miss, hit_miss, ep_before_recal = cache.lookup_entry(tid_ok, emp_id)
    assert (kv_miss, hit_miss) == (3, None)
    assert cache.stats.misses == 1

    cache.begin_calibration()
    # 校准进行中（_calibrating=True）任何读取均走旁路，且拒绝回填
    kv_cal, hit_cal, _ = cache.lookup_entry(tid_ok, emp_id)
    assert (kv_cal, hit_cal) == (0, None)
    assert cache.store(tid_ok, emp_id, 3, sample_grants, epoch=ep_before_recal) is False

    # 模拟周期校准期间并发本地提交/NOTIFY 已将 tid_ok 推进到版本 8，而数据库慢快照读到版本 7
    cache.observe_committed_version(tid_ok, 8)
    cache.finish_calibration(ready_versions={tid_ok: 7}, failed_tenants={tid_fail})
    # 单调 max 合并保证已知版本保持为 8，绝不回退到 7
    assert cache.known(tid_ok) == 8

    # 校准前的旧 epoch 回填继续被拒（即使传入版本号 8 也因 epoch 过期被拒）
    assert cache.store(tid_ok, emp_id, 8, sample_grants, epoch=ep_before_recal) is False
    assert cache.stats.stores == 0

    # 4. 失败租户即使收到 NOTIFY 也不得进入 _known，直至后续持久校准真正成功
    cache.observe_committed_version(tid_fail, 5)
    assert cache.known(tid_fail) is None
    kv_f, hit_f, _ = cache.lookup_entry(tid_fail, emp_id)
    assert (kv_f, hit_f) == (0, None)

    # 下一轮周期校准 tid_fail 恢复正常（版本 6）-> 移出 failed_tenants 并允许缓存命中
    cache.begin_calibration()
    cache.finish_calibration(ready_versions={tid_ok: 8, tid_fail: 6}, failed_tenants=())
    assert tid_fail not in cache.failed_tenants
    assert cache.known(tid_fail) == 6

    kv_f2, hit_f2, ep_f2 = cache.lookup_entry(tid_fail, emp_id)
    assert (kv_f2, hit_f2) == (6, None)
    assert cache.store(tid_fail, emp_id, 6, sample_grants, epoch=ep_f2) is True
    kv_f3, hit_f3, _ = cache.lookup_entry(tid_fail, emp_id)
    assert kv_f3 == 6
    assert hit_f3 is not None
    assert hit_f3.raw is sample_grants
    assert hit_f3.delegator_account_ids == {}

    # 5. 非法重叠集合直接报错
    with pytest.raises(ValueError, match="不得重叠"):
        cache.finish_calibration(ready_versions={tid_ok: 8}, failed_tenants={tid_ok})
