"""分析提案的固定工具签名。只有代号、枚举和端口序号能跨模型边界。"""

from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

type Ref = Annotated[str, Field(pattern=r"^N[1-9][0-9]?$", max_length=3)]
type Column = Annotated[str, Field(pattern=r"^(?:(?:D[1-9][0-9]?\.)?F|M)[1-9][0-9]?$", max_length=7)]
type ValueRef = Annotated[str, Field(pattern=r"^V[1-9][0-9]?$", max_length=3)]
type ParamRef = Annotated[str, Field(pattern=r"^P[1-9][0-9]?$", max_length=3)]


class Closed(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Source(Closed):
    type: Literal["dataset"]
    dataset: Literal["D1"]


class Join(Closed):
    type: Literal["join"]
    left_key: Column
    right_key: Column
    how: Literal["inner", "left", "right", "full"]


class Deduplicate(Closed):
    type: Literal["deduplicate"]
    keys: list[Column] = Field(min_length=1, max_length=16)
    order_by: Column | None = None
    descending: bool = False


class OrgMatch(Closed):
    type: Literal["org_match"]
    mode: Literal["staff_code", "department"] = "staff_code"
    left_key: Column
    department_match_by: Literal["id", "code", "name"] = "id"
    include_primary_department: bool = False
    include_status: bool = False
    on_conflict: Literal["reject", "mark_pending"] = "reject"

    @model_validator(mode="after")
    def _validate_org_match(self) -> Self:
        if self.mode == "department" and (self.include_primary_department or self.include_status):
            raise ValueError("部门匹配模式不支持员工专属选项")
        if self.mode == "staff_code" and self.department_match_by != "id":
            raise ValueError("经办工号匹配模式不使用部门匹配依据")
        return self


class Lookup(Closed):
    type: Literal["lookup"]
    left_key: Column
    right_key: Column


class Union(Closed):
    type: Literal["union"]


class Summary(Closed):
    type: Literal["aggregate"]
    groups: list[Column] = Field(max_length=16)
    operation: Literal["distinct_person", "count", "sum", "avg"]
    column: Column | None = None
    second_operation: Literal["count", "sum", "avg"] | None = None
    second_column: Column | None = None
    display: Literal["table", "chart", "pivot"] = "table"

    @model_validator(mode="after")
    def _validate_second_measure(self) -> Self:
        if self.second_operation is None:
            if self.second_column is not None:
                raise ValueError("未指定第二汇总算子时禁止提供 second_column")
        elif self.second_operation == "count":
            if self.second_column is not None:
                raise ValueError("第二汇总算子为 count 时不应指定 second_column")
        elif self.second_column is None:
            raise ValueError("第二汇总算子为 sum/avg 时必须指定 second_column")
        return self


class Chart(Closed):
    type: Literal["chart"]
    chart_type: Literal["bar", "line", "pie", "table"]
    axis: Column | None = None
    measures: list[Column] = Field(min_length=1, max_length=16)


class Output(Closed):
    type: Literal["output"]
    display: Literal["table", "chart", "pivot"]


class Sort(Closed):
    type: Literal["sort"]
    column: Column
    descending: bool


class Select(Closed):
    type: Literal["select_rename"]
    columns: list[Column] = Field(min_length=1, max_length=64)


class Ratio(Closed):
    type: Literal["post_calc"]
    numerator: Column
    denominator: Column


class Condition(Closed):
    type: Literal["filter", "split"]
    column: Column
    op: Literal["eq", "ne", "gt", "ge", "lt", "le"]
    parameter: ParamRef | None = Field(default=None, description="已有配方参数代号")
    value_code: ValueRef | None = Field(
        default=None, description="本地筛选值批准代号（V1..V99，文本与数值常量均须用 V 代号）"
    )

    @model_validator(mode="after")
    def _validate_single_value_source(self) -> Self:
        if (self.parameter is None) == (self.value_code is None):
            raise ValueError("筛选条件必须在 parameter 与 value_code 中精确选择一项")
        return self


class Configure(Closed):
    op: Literal["add_node", "update_node"]
    node: Ref = Field(description="已有节点或本批新节点代号")
    config: Annotated[
        Source
        | Join
        | Lookup
        | Union
        | Deduplicate
        | OrgMatch
        | Summary
        | Chart
        | Output
        | Sort
        | Select
        | Ratio
        | Condition,
        Field(discriminator="type"),
    ]


class Remove(Closed):
    op: Literal["remove_node"]
    node: Ref


class Connect(Closed):
    op: Literal["add_edge"]
    source: Ref
    target: Ref
    source_port: Literal["output", "matched", "unmatched"] = "output"
    target_port: Literal["main", "left", "right"] = "main"
    ordinal: int = Field(default=0, ge=0, lt=128)


class Disconnect(Closed):
    op: Literal["remove_edge"]
    edge: str = Field(pattern=r"^E[1-9][0-9]{0,2}$", description="已有连线代号")


class ProposalBatch(Closed):
    operations: list[Annotated[Configure | Remove | Connect | Disconnect, Field(discriminator="op")]] = Field(
        min_length=1, max_length=20, description="一次提交全部改动，先声明节点，再连接端口"
    )


class DraftCode(Closed):
    code: str = Field(min_length=1, max_length=8192, description="节点候选正文，只能用输入端口的 F 代号引用列")


class Proposed(Closed):
    status: Literal["received"] = "received"
