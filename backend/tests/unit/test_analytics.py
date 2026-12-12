"""分析沙箱与互补抑制。"""

import polars as pl
import pytest

from app.engine.analytics.sandbox import Limits, View, aggregate

LIMITS = Limits(5, 128, 1, 5, 100)


def view(n: int) -> View:
    return View(
        "results",
        pl.DataFrame(
            {"person": list(range(n + 5)) * 2, "dept": (["a"] * n + ["b"] * 5) * 2, "score": [20] * (n + 5) * 2}
        ),
        frozenset({"score"}),
        ("dept",),
        "person",
    )


@pytest.mark.parametrize("sql", ["select dept,avg(score) from results group by dept", "select count(*) from results"])
def test_protection(sql: str) -> None:
    assert aggregate(sql, view(4), LIMITS).to_dict(as_series=False)["metric_0"] == [None]
    assert not aggregate(sql, view(5), LIMITS)["suppressed"].any()


@pytest.mark.parametrize(
    "sql",
    [
        "select person from results",
        "select count(*) from duckdb_settings()",
        "select count(*) from read_csv('x')",
        "select count(*) from glob('*')",
        "select count(*) from pragma_version()",
        "select count(*) from other",
        "select count(*) from results where person>1",
        "select count(*) from results having count(*)>1",
        "select count(*) from (select * from results)",
        "select count(*) from results;select 1",
        "select avg(person) from results",
        "select count(*) filter(person>1) from results",
        "select count(*) from results union all select count(*) from results",
    ],
)
def test_reject(sql: str) -> None:
    with pytest.raises(ValueError, match="分析"):
        aggregate(sql, view(5), LIMITS)


def test_distinct_count_limits_and_non_person_union() -> None:
    from dataclasses import replace

    sql = "select count(*) from results"
    assert aggregate(sql, view(5), LIMITS)["metric_0"].item() == 10
    assert aggregate(sql, view(5), replace(LIMITS, threshold=6))["suppressed"].item()
    with pytest.raises(ValueError, match="行数上限"):
        aggregate("select dept,count(*) from results group by dept", view(5), replace(LIMITS, max_rows=1))
    with pytest.raises(TimeoutError, match="超时"):
        aggregate(sql, view(5), replace(LIMITS, timeout_seconds=1e-9))
    public = View("departments", pl.DataFrame({"dept": ["甲", "乙"]}), frozenset(), ("dept",), None)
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
