"""分析沙箱与互补抑制。"""

import polars as pl
import pytest

from app.engine.analytics.sandbox import Limits, View, aggregate

LIMITS = Limits(5, 128, 1, 5, 100)


def view(n: int) -> View:
    return View(
        "external",
        pl.DataFrame(
            {
                "person": list(range(n + 5)) * 2,
                "department_name": (["a"] * n + ["b"] * 5) * 2,
                "score": [20] * (n + 5) * 2,
            }
        ),
        frozenset({"score"}),
        ("department_name",),
        "person",
    )


@pytest.mark.parametrize("sql", ["select department_name,avg(score) from external group by department_name"])
def test_protection(sql: str) -> None:
    assert aggregate(sql, view(4), LIMITS).to_dict(as_series=False)["metric_0"] == [None]
    assert not aggregate(sql, view(5), LIMITS)["suppressed"].any()


@pytest.mark.parametrize(
    "sql",
    [
        "select person from external",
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
        aggregate(sql, view(5), LIMITS)


def test_distinct_count_limits_and_non_person_union() -> None:
    from dataclasses import replace

    sql = "select department_name,count(*) from employees group by department_name"
    employees = replace(view(5), name="employees", frame=view(5).frame.drop("score"), measures=frozenset())
    assert aggregate(sql, employees, LIMITS)["metric_0"].to_list() == [5, 5]
    assert aggregate(sql, employees, replace(LIMITS, threshold=6))["suppressed"].item()
    with pytest.raises(ValueError, match="行数上限"):
        aggregate(
            "select department_name,count(*) from external group by department_name",
            view(5),
            replace(LIMITS, max_rows=1),
        )
    with pytest.raises(TimeoutError, match="超时"):
        aggregate(sql, employees, replace(LIMITS, timeout_seconds=1e-9))
    public = View(
        "departments", pl.DataFrame({"department_name": ["甲", "乙"]}), frozenset(), ("department_name",), None
    )
    branch = "select count(*) from departments"
    assert aggregate(f"{branch} union all {branch}", public, LIMITS)["metric_0"].to_list() == [2, 2]


def test_tenant_can_only_raise_threshold() -> None:
    from app.core.config_registry import ANALYSIS_MIN_GROUP_SIZE_KEY, get_config_declaration
    from app.core.config_store import is_stricter_or_equal

    declaration = get_config_declaration(ANALYSIS_MIN_GROUP_SIZE_KEY)
    assert declaration.default == declaration.minimum == 5
    assert declaration.allow_tenant_override
    assert not is_stricter_or_equal(declaration.stricter_direction, platform_value=8, override_value=5)
    assert is_stricter_or_equal(declaration.stricter_direction, platform_value=8, override_value=9)
