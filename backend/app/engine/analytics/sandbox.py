"""仅执行由受限语法树重新生成的聚合。调用方须先应用行域、字段策略及对象授权。"""

import json
import re
from dataclasses import InitVar, dataclass
from threading import Timer
from time import monotonic
from typing import Any, Literal
from uuid import UUID

import duckdb
import polars as pl

from app.engine.analytics.arrow import ArrowStreamAdapter
from app.engine.analytics.isolation import LimitExceeded
from app.engine.analytics.privacy import suppressed

# 前导下划线不属于画布公开列名，避免与任意已获批的非涉人外表列冲突。
ROW_DEPARTMENT = "_system_department"
# 跨来源非涉人业务表组合后使用统一业务范围标签，各源已在入箱前独立裁剪行列。
COMBINED_BUSINESS_SCOPE = "__business_combined__"
# 查维使用授权的部门原名，展示名可能带有用于区分同名部门的附加信息。
DEPARTMENT_MATCH = "_department_match"
DEPARTMENT_KEY = "department_key"
DEPARTMENT_NAME = "department_name"

type ScopeKind = Literal["department_domain", "business_scope", "local_excel"]


@dataclass(frozen=True)
class View:
    name: str
    frame: pl.DataFrame
    measures: frozenset[str]
    # 每个涉人视图仅有一个固定分区，禁止切换相邻分组套取差值。
    dimensions: tuple[str, ...]
    person_key: str | None
    # 在取数服务核验逐行映射后写入。授权部门范围独立于表内实际出现的部门。
    department_domain: UUID | None = None
    department_identity: str | None = None
    authorized_departments: frozenset[str] | None = None
    # 维表独立于人员明细。前两列是系统部门编号与授权原名，其余为可选标签。
    lookup: pl.DataFrame | None = None
    lookup_source: InitVar[View | None] = None
    # 来源范围类型与组合/受限传播标记（默认保持最严格的既有部门域语义）。
    scope_kind: ScopeKind = "department_domain"
    combine_allowed: bool = True
    cross_source_combine: bool = False
    code_allowed: bool = True
    restricted: bool = False

    @property
    def lookup_labels(self) -> tuple[str, ...]:
        return tuple(self.lookup.columns[2:]) if self.lookup is not None else ()

    def label_columns(self, names: list[str]) -> list[pl.Expr]:
        if self.lookup is None:
            return []
        return [pl.lit(None, dtype=self.lookup.schema[k]).alias(k) for k in self.lookup_labels if k in names]

    def attach_labels(self, frame: pl.DataFrame, groups: list[str], *, hidden: bool) -> pl.DataFrame:
        """仅对放行的部门结果匹配标签。隐藏和零行结构只补列类型。"""
        labels = [k for k in self.lookup_labels if k in groups]
        if self.lookup is None or not labels:
            return frame
        if hidden or frame.is_empty():
            return frame.with_columns(self.label_columns(labels))
        mapping = (
            self.frame.select(DEPARTMENT_KEY, DEPARTMENT_MATCH, DEPARTMENT_NAME)
            .unique()
            .join(
                self.lookup.select(DEPARTMENT_KEY, DEPARTMENT_MATCH, *labels),
                on=[DEPARTMENT_KEY, DEPARTMENT_MATCH],
                how="left",
                validate="1:1",
            )
        )
        return (
            frame.drop(labels)
            .join(
                mapping.select(DEPARTMENT_NAME, *labels),
                on=DEPARTMENT_NAME,
                how="left",
                validate="1:1",
                maintain_order="left",
            )
            .select(frame.columns)
        )

    def __post_init__(self, lookup_source: View | None) -> None:
        if self.person_key is None:
            return
        if (
            self.dimensions != (DEPARTMENT_NAME, *self.lookup_labels)
            or not set(self.lookup_labels).isdisjoint(
                {self.person_key, DEPARTMENT_KEY, DEPARTMENT_MATCH, DEPARTMENT_NAME} | self.measures
            )
            or self.person_key in (DEPARTMENT_KEY, DEPARTMENT_NAME)
            or self.measures.intersection({self.person_key, DEPARTMENT_KEY, DEPARTMENT_NAME})
        ):
            raise ValueError("涉人视图的部门分区与公开列冲突")
        if lookup_source is not None:
            # 只有同一个已验证的明细帧可复用分区证明。查维阶段不再扫描人员数据。
            if self.frame is not lookup_source.frame or self.person_key != lookup_source.person_key:
                raise ValueError("查维不得替换涉人明细")
            return
        for name in (DEPARTMENT_KEY, DEPARTMENT_NAME):
            if (
                self.frame.schema.get(name) != pl.String
                or self.frame[name].str.strip_chars().fill_null("").eq("").any()
            ):
                raise ValueError("部门编号和展示名称不能为空")
        if self.frame.is_empty():
            return
        # 编号与展示名一一对应，原名由编号唯一确定。附加标签不参与分区。
        match = [DEPARTMENT_MATCH] if DEPARTMENT_MATCH in self.frame.columns else []
        pairs = self.frame.select(DEPARTMENT_KEY, DEPARTMENT_NAME, *match).unique()
        if any(pairs[col].n_unique() != pairs.height for col in (DEPARTMENT_KEY, DEPARTMENT_NAME)):
            raise ValueError("部门编号与展示名称不一致")

    def partition(self, groups: list[str]) -> list[str]:
        _require(len(groups) == len(set(groups)) and set(groups) <= set(self.dimensions))
        if self.person_key:
            _require(groups and groups[0] == DEPARTMENT_NAME)
            return [DEPARTMENT_KEY]
        return groups


@dataclass(frozen=True)
class Limits:
    threshold: int
    memory_mb: int
    threads: int
    timeout_seconds: float
    max_rows: int
    source_max_rows: int = 100000
    per_user: int = 2
    per_tenant: int = 6
    spill_max_mb: int = 2048
    out_of_core_threshold_rows: int = 50_000

    @property
    def input_bytes(self) -> int:
        return self.memory_mb * 1024**2 // 3

    @property
    def output_bytes(self) -> int:
        return self.memory_mb * 1024**2 // 4


def _require(valid: object) -> None:
    if not valid:
        raise ValueError("分析仅支持授权视图上的固定分组聚合")


def _quote(name: str) -> str:
    _require(re.fullmatch(r"[A-Za-z_\u4e00-\u9fff][A-Za-z_0-9\u4e00-\u9fff]{0,62}", name))
    return f'"{name}"'


def _column(node: dict[str, Any]) -> str:
    _require(node["class"] == "COLUMN_REF" and len(node["column_names"]) == 1 and not node["alias"])
    return node["column_names"][0]


def _compile(node: dict[str, Any], view: View) -> str:
    _require(not node["modifiers"] and not node["cte_map"]["map"])
    if node["type"] == "SET_OPERATION_NODE":
        _require(view.person_key is None and node["setop_type"] == "UNION" and node["setop_all"])
        return " UNION ALL ".join(_compile(child, view) for child in node["children"])
    _require(node["type"] == "SELECT_NODE")
    table = node["from_table"]
    _require(
        table["type"] == "BASE_TABLE"
        and table["table_name"] == view.name
        and not any(
            table[k] for k in ("schema_name", "catalog_name", "alias", "sample", "at_clause", "column_name_alias")
        )
    )
    _require(not any(node[k] for k in ("where_clause", "having", "sample", "qualify")))
    groups = [_column(item) for item in node["group_expressions"]]
    _require(
        node["aggregate_handling"] == "STANDARD_HANDLING"
        and node["group_sets"] == ([list(range(len(groups)))] if groups else [])
    )
    partition = view.partition(groups)
    items = node["select_list"]
    _require([_column(x) for x in items[: len(groups)]] == groups and len(items) > len(groups))
    # 先按编号分区，只投影已验证唯一的标签。
    parts = [
        f"NULL AS {_quote(g)}"
        if g in view.lookup_labels
        else f"first({_quote(g)}) AS {_quote(g)}"
        if view.person_key
        else _quote(g)
        for g in groups
    ]
    for index, item in enumerate(items[len(groups) :]):
        _require(
            item["class"] == "FUNCTION"
            and not item["order_bys"]["orders"]
            and not any(
                item[k] for k in ("filter", "distinct", "alias", "schema", "catalog", "export_state", "is_operator")
            )
        )
        fn = item["function_name"]
        args = item["arguments"]
        if fn == "count" and len(args) == 1:
            col = _column(args[0]["expression"])
            _require(col in view.measures and (not view.person_key or not view.frame[col].null_count()))
            expression = f"count({_quote(col)})"
        elif fn == "count_star" and not args:
            expression = f"count(distinct {_quote(view.person_key)})" if view.person_key else "count(*)"
        else:
            _require(fn in ("sum", "avg") and len(args) == 1)
            col = _column(args[0]["expression"])
            _require(
                col in view.measures
                and (not view.person_key or view.frame[col].null_count() == 0)
                and view.frame.schema[col].is_numeric()
            )
            expression = f"{fn}({_quote(col)})"
        if view.lookup is not None:
            _require(f"metric_{index}" not in groups and "persons" not in groups)
        parts.append(f"{expression} AS metric_{index}")
    if view.person_key:
        parts.append(f"count(distinct {_quote(view.person_key)}) AS persons")
    return (
        "SELECT "
        + ",".join(parts)
        + " FROM approved_data"
        + (" GROUP BY " + ",".join(_quote(g) for g in partition) if partition else "")
    )


def _partition_counts(con: duckdb.DuckDBPyConnection, view: View, threshold: int) -> tuple[int, int]:
    if not view.person_key or view.frame.is_empty():
        raise ValueError("仅可对非空涉人输入计算分区")
    partition = view.partition(list(view.dimensions))
    cell = con.execute(
        f"SELECT min(n), count(*) FILTER (WHERE n < {threshold}) "
        f"FROM (SELECT count(distinct {_quote(view.person_key)}) n "
        f"FROM approved_data GROUP BY {','.join(_quote(d) for d in partition)})"
    ).fetchall()[0]
    return cell[0], cell[1]


def aggregate_with_protection(sql: str, view: View, limits: Limits) -> tuple[pl.DataFrame, int]:
    """任一固定分区不足阈值时隐藏全部组，仅附带低于阈值的分区总数。"""
    _require(0 < len(sql) <= 8192 and 1 <= limits.max_rows <= 10000 and 1 <= limits.threads <= 8)
    _require(64 <= limits.memory_mb <= 1024 and 0 < limits.timeout_seconds <= 300 and limits.threshold >= 5)
    _quote(view.name)
    names = view.frame.columns
    _require(len({n.lower() for n in names}) == len(names))
    _require(set(view.dimensions) - set(view.lookup_labels) <= set(names) - view.measures)
    _require(view.measures.issubset(names))
    if view.person_key is not None:
        _require(view.person_key in names)
        _quote(view.person_key)
        _require(view.person_key not in view.measures and view.person_key not in view.dimensions)
        key = view.frame[view.person_key]
        _require(not key.null_count() and not key.cast(pl.String).str.strip_chars().eq("").any())
    with duckdb.connect(
        ":memory:",
        config={
            "enable_external_access": False,
            "threads": limits.threads,
            # DuckDB 2 的异步池独立于查询线程，默认会额外预留 32 个线程栈。
            "async_threads": limits.threads,
            "memory_limit": f"{limits.memory_mb}MiB",
            "max_temp_directory_size": "0B",
        },
    ) as con:
        deadline = monotonic() + limits.timeout_seconds
        timer = Timer(limits.timeout_seconds, con.interrupt)
        timer.start()
        try:
            parsed = con.execute("SELECT json_serialize_sql(?)", [sql]).fetchall()[0]
            tree = json.loads(parsed[0])
            _require(not tree["error"] and len(tree["statements"]) == 1)
            statement = tree["statements"][0]["node"]
            query = _compile(statement, view)
            if monotonic() >= deadline:
                raise TimeoutError("分析查询超时")
            con.register("approved_data", ArrowStreamAdapter(view.frame))
            smallest = None
            small_groups = 0
            if view.person_key and not view.frame.is_empty():
                smallest, small_groups = _partition_counts(con, view, limits.threshold)
            if monotonic() >= deadline:
                raise TimeoutError("分析查询超时")
            # 完整分区已决定隐藏时只取类型，不能通过行数上限错误探测分区数。
            hide = smallest is not None and suppressed(smallest, limits.threshold)
            _require(hide == bool(small_groups))
            limit = 0 if view.frame.is_empty() or hide else limits.max_rows + 1
            result = pl.DataFrame(con.sql(f"SELECT * FROM ({query}) LIMIT {limit}"))
            if monotonic() > deadline:
                raise TimeoutError("分析查询超时")
            if result.height > limits.max_rows:
                raise LimitExceeded("分析结果超过行数上限")
            if view.person_key:
                if not result.is_empty():
                    persons = result.select(pl.col("persons").min()).item()
                    hide = suppressed(persons, limits.threshold, smallest_cell=smallest)
                    _require(hide == bool(small_groups))
                result = result.drop("persons")
            if hide:
                result = result.clear(1)
            if view.lookup is not None:
                groups = [_column(item) for item in statement["group_expressions"]]
                result = view.attach_labels(result, groups, hidden=hide)
            return result.with_columns(pl.lit(hide).alias("suppressed")), small_groups
        except duckdb.InterruptException:
            raise TimeoutError("分析查询超时") from None
        except duckdb.OutOfMemoryException:
            raise MemoryError("分析查询超过内存预算") from None
        except duckdb.Error, KeyError, RecursionError, TypeError:
            raise ValueError("无法执行受限分析查询") from None
        finally:
            timer.cancel()
            timer.join()
