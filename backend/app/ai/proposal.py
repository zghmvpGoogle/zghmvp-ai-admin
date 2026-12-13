"""分析提案的固定工具签名。只有代号、枚举和端口序号能跨模型边界。"""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

type Ref = Annotated[str, Field(pattern=r"^N[1-9][0-9]?$", max_length=3)]
type Column = Annotated[str, Field(pattern=r"^(?:(?:D[1-9][0-9]?\.)?F|M)[1-9][0-9]?$", max_length=7)]


class Closed(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Source(Closed):
    type: Literal["dataset"]
    dataset: Literal["D1"]


class Join(Closed):
    type: Literal["join"]
    left_key: Column
    right_key: Column
    how: Literal["inner", "left"]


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
    display: Literal["table", "chart", "pivot"] = "table"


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
    parameter: str = Field(pattern=r"^P[1-9][0-9]?$", description="已有配方参数代号")


class Configure(Closed):
    op: Literal["add_node", "update_node"]
    node: Ref = Field(description="已有节点或本批新节点代号")
    config: Annotated[
        Source | Join | Lookup | Union | Summary | Chart | Output | Sort | Select | Ratio | Condition,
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
        min_length=1, max_length=12, description="一次提交全部改动，先声明节点，再连接端口"
    )


class DraftCode(Closed):
    code: str = Field(min_length=1, max_length=8192, description="节点候选正文，只能用输入端口的 F 代号引用列")


class Proposed(Closed):
    status: Literal["received"] = "received"
