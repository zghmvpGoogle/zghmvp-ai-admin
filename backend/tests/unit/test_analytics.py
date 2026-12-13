"""分析沙箱与互补抑制。"""

from dataclasses import replace

import polars as pl
import pytest

from app.engine.analytics.sandbox import Limits, View, aggregate_with_protection

LIMITS = Limits(5, 128, 1, 5, 100)


def view(n: int) -> View:
    return View(
        "external",
        pl.DataFrame(
            {
                "person": list(range(n + 5)) * 2,
                "department_name": (["a"] * n + ["b"] * 5) * 2,
                "department_key": (["id_a"] * n + ["id_b"] * 5) * 2,
                "score": [20] * (n + 5) * 2,
            }
        ),
        frozenset({"score"}),
        ("department_name",),
        "person",
    )


@pytest.mark.parametrize("sql", ["select department_name,avg(score) from external group by department_name"])
def test_protection(sql: str) -> None:
    hidden, small = aggregate_with_protection(sql, view(4), LIMITS)
    assert hidden.to_dict(as_series=False)["metric_0"] == [None]
    assert small == 1
    visible, small = aggregate_with_protection(sql, view(5), LIMITS)
    assert not visible["suppressed"].any()
    assert small == 0


@pytest.mark.parametrize(
    "sql",
    [
        "select person from external",
        "select department_key,count(*) from external group by department_key",
        "select department_name,count(department_key) from external group by department_name",
        "select count(*) from external",
        "select department_name,count(*) from external where score > 0 group by department_name",
        "select count(*) from duckdb_settings()",
        "select count(*) from read_csv('x')",
        "select count(*) from glob('*')",
        "select count(*) from pragma_version()",
        "select count(*) from other",
        "select count(*) from external where person>1",
        "select count(*) from external having count(*)>1",
        "select count(*) from (select * from external)",
        "select count(*) from external;select 1",
        "select avg(person) from external",
        "select count(*) filter(person>1) from external",
        "select count(*) from external union all select count(*) from external",
    ],
)
def test_reject(sql: str) -> None:
    with pytest.raises(ValueError, match="分析"):
        aggregate_with_protection(sql, view(5), LIMITS)


def test_department_identity_required() -> None:
    v = view(5)
    for bad in [
        v.frame.drop("department_key"),
        *[v.frame.with_columns(pl.lit(value).alias("department_key")) for value in (None, " ", "same")],
    ]:
        with pytest.raises(ValueError, match="部门"):
            aggregate_with_protection(
                "select department_name,count(*) from external group by department_name", replace(v, frame=bad), LIMITS
            )


def test_empty_total_and_validation() -> None:
    public = View("departments", pl.DataFrame(schema={"name": pl.String}), frozenset(), ("name",), None)
    result, small = aggregate_with_protection("select count(*) from departments", public, LIMITS)
    assert result.is_empty()
    assert small == 0
    assert result.schema == {"metric_0": pl.Int64, "suppressed": pl.Boolean}
    with pytest.raises(ValueError, match="分析"):
        aggregate_with_protection("select count(secret) from departments", public, LIMITS)


def test_distinct_count_limits_and_non_person_union() -> None:

    sql = "select department_name,count(*) from employees group by department_name"
    employees = replace(view(5), name="employees", frame=view(5).frame.drop("score"), measures=frozenset())
    result, small = aggregate_with_protection(sql, employees, LIMITS)
    assert result["metric_0"].to_list() == [5, 5]
    assert small == 0
    hidden, small = aggregate_with_protection(sql, employees, replace(LIMITS, threshold=6))
    assert hidden["suppressed"].item()
    assert small == 2
    with pytest.raises(ValueError, match="行数上限"):
        aggregate_with_protection(
            "select department_name,count(*) from external group by department_name",
            view(5),
            replace(LIMITS, max_rows=1),
        )
    with pytest.raises(TimeoutError, match="超时"):
        aggregate_with_protection(sql, employees, replace(LIMITS, timeout_seconds=1e-9))
    public = View(
        "departments", pl.DataFrame({"department_name": ["甲", "乙"]}), frozenset(), ("department_name",), None
    )
    branch = "select count(*) from departments"
    result, small = aggregate_with_protection(f"{branch} union all {branch}", public, LIMITS)
    assert result["metric_0"].to_list() == [2, 2]
    assert small == 0


def test_tenant_can_only_raise_threshold() -> None:
    from app.core.config_registry import ANALYSIS_MIN_GROUP_SIZE_KEY, get_config_declaration
    from app.core.config_store import is_stricter_or_equal

    declaration = get_config_declaration(ANALYSIS_MIN_GROUP_SIZE_KEY)
    assert declaration.default == declaration.minimum == 5
    assert declaration.allow_tenant_override
    assert not is_stricter_or_equal(declaration.stricter_direction, platform_value=8, override_value=5)
    assert is_stricter_or_equal(declaration.stricter_direction, platform_value=8, override_value=9)
