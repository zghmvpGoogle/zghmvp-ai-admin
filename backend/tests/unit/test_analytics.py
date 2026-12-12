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
        "dept",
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
