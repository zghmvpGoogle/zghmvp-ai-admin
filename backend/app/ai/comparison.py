"""只在服务端识别汇总列并展示比较结果，不将标签和用户输入用作模型消息或计算表达式。"""

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from app.engine.analytics.facts import compare_groups, format_value

if TYPE_CHECKING:
    from app.ai.analysis import Facts

_GROUP = r"(?:部门|组|品类|类别|分类|地区|区域|分组)"
_FIELD = r"(?:[a-zA-Z_][a-zA-Z0-9_.]{0,63}|[\u4e00-\u9fff]{1,24}?)"
_COLUMN = rf"(?:指标[1-9][0-9]?|{_FIELD}|\[{_FIELD}\]|【{_FIELD}】|`{_FIELD}`)"
_RATIO = rf"(?P<numerator>{_COLUMN})/(?P<denominator>{_COLUMN})"
_METRIC = rf"(?:{_COLUMN}\({_RATIO}\)|(?P<metric>{_COLUMN})(?:/(?P<divisor>{_COLUMN}))?)"
_EXTREME = r"最高|最低|最多|最少|最大|最小"
_LIMIT = r"[1-9][0-9]?|几|[一二两三四五六七八九十]"
_ORDER = rf"(?P<order>{_EXTREME}|(?:排名|排行)?(?:前|后|倒数)(?P<count>{_LIMIT})|排名|排行)"
_PREFIX = rf"(?:本次|当前)?(?:汇总|统计)?(?:结果中,?)?(?:(?:哪个|哪一|哪些|各)(?:个)?{_GROUP}的?)?(?:按|指标|字段)?"
_SUFFIX = (
    rf"(?:名|位)?的?(?:是|有)?(?:哪(?:一|几|些)?个?)?{_GROUP}?"
    r"(?:是哪个|有哪些|是什么|如何)?(?:[?,。]?(?:是|有)?多少(?:人)?)?"
)
_COMPARISON = re.compile(rf"{_PREFIX}{_METRIC}(?:的)?{_ORDER}{_SUFFIX}")
_RATIO_ONLY = re.compile(rf"{_PREFIX}{_METRIC}(?:是多少|如何|有多少)?")


@dataclass(frozen=True, slots=True)
class Comparison:
    numerator: str
    denominator: str | None
    descending: bool | None
    limit: int | None

    def render(self, facts: Facts, aliases: tuple[str, ...], groups: tuple[str, ...]) -> str:
        def resolve(name: str) -> int | None:
            # 列名和 M 代号只能指向本节点配置的度量。冲突时拒绝猜测。
            matches = {i for i, alias in enumerate(aliases, 1) if name in (alias, f"M{i}", f"指标{i}")}
            if not matches and name in ("人数", "部门人数", "去重人数", "headcount"):
                matches = {f.metric for f in facts.items if f.operation == "distinct_person"}
            return next(iter(matches)) if len(matches) == 1 else None

        numerator = resolve(self.numerator)
        denominator = resolve(self.denominator) if self.denominator else None
        if numerator is None or (self.denominator and denominator in (None, numerator)):
            return "未能匹配本节点的汇总指标。请使用汇总列名或指标代号（如 M1、M2）提问。"
        values = {(item.group, item.metric): item.value for item in facts.items}
        indices = range(1, len(groups) + 1)
        ranked = compare_groups(
            [values.get((i, numerator)) for i in indices],
            [values.get((i, denominator)) for i in indices] if denominator else None,
            descending=self.descending,
            limit=self.limit,
        )
        metric = aliases[numerator - 1]
        if denominator:
            metric = f"比率（{metric} / {aliases[denominator - 1]}）"
        if not ranked:
            return "没有可比较的数值。" + ("分母为零或缺少数值时无法计算比率。" if denominator else "")
        lines = []
        for index, value, rank in ranked:
            label = groups[index] or f"第 {index + 1} 组"
            number = format_value(value) + ("%" if denominator else "")
            if self.limit == 1:
                relation = "最高" if self.descending else "最低"
                lines.append(f"{label}的{metric}{relation}，为 {number}。")
            else:
                prefix = ""
                if self.descending is not None:
                    prefix = f"第 {rank} 名，" if self.descending else f"倒数第 {rank} 名，"
                lines.append(f"{prefix}{label}的{metric}为 {number}。")
        return "\n".join(lines)


def parse_comparison(text: str) -> Comparison | None:
    match = _COMPARISON.fullmatch(text)
    if match is None and ("/" not in text or not (match := _RATIO_ONLY.fullmatch(text))):
        return None
    fields = match.groupdict()
    order = fields.get("order")
    count = fields.get("count")
    limit = None
    if count:
        if count == "几":
            limit = 3
        elif count.isdecimal():
            limit = int(count)
        else:
            limit = "一二三四五六七八九十".index(count.replace("两", "二")) + 1
    elif order and order.startswith("最"):
        limit = 1
    denominator = fields["denominator"] or fields["divisor"]
    return Comparison(
        numerator=(fields["numerator"] or fields["metric"]).strip("[]【】`"),
        denominator=denominator.strip("[]【】`") if denominator else None,
        descending=not re.search("低|少|小|后|倒数", order) if order else None,
        limit=limit,
    )
