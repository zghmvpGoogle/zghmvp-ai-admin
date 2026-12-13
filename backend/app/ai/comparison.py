"""只在服务端识别汇总列并展示比较结果，不将标签和用户输入用作模型消息或计算表达式。"""

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from app.engine.analytics.facts import compare_groups, format_percentage, format_value, outlying_groups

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
_SHARE = re.compile(rf"{_PREFIX}(?P<metric>{_COLUMN})的?占比(?:{_ORDER})?{_SUFFIX}")
_ANOMALY = re.compile(
    rf"(?:诊断|检查|查找|找出)?{_PREFIX}(?P<metric>{_COLUMN})?"
    r"(?:有无|有没有|有什么|有|的)?异常(?:值|分组|吗|诊断)?"
)
_GENERIC_ANOMALY = re.compile(
    rf"(?:诊断|检查|查找|找出)?(?:本次|当前|这个)?(?:节点)?(?:汇总|运行)?(?:结果中?)?"
    rf"(?:有无|有没有|有什么|有|哪些{_GROUP}|哪个{_GROUP})?异常(?:值|分组|吗|诊断)?"
)
# 组名使用用户原文。不能用压缩空格或全半角转换后的相似名称命中另一组。
_LOOKUP = re.compile(
    r"(?:请问|请帮我|帮我|请|查看|查询)?[，, ]*"
    r"(?:「(?P<quoted>[^「」\n]{1,128})」|(?P<label>[\w· .-]{1,128}?))\s*"
    r"(?:有多少人|(?:的|(?<=部)(?=人数|去重人数))\s*"
    rf"(?P<metric>{_COLUMN})\s*的?(?P<share>占比|占总人数的比例)?(?:是多少|有多少|为多少|是多少人|有多少人)?)"
    r"[?？。!！]*"
)


@dataclass(frozen=True, slots=True)
class Comparison:
    numerator: str
    denominator: str | None
    descending: bool | None
    limit: int | None
    group: str | None = None
    share: bool = False
    anomaly: bool = False

    def render(self, facts: Facts, aliases: tuple[str, ...], groups: tuple[str, ...]) -> str:
        def resolve(name: str) -> int | None:
            # 列名和 M 代号只能指向本节点配置的度量。冲突时拒绝猜测。
            matches = {i for i, alias in enumerate(aliases, 1) if name in (alias, f"M{i}", f"指标{i}")}
            if not matches and name in ("人数", "部门人数", "去重人数", "headcount"):
                matches = {f.metric for f in facts.items if f.operation == "distinct_person"}
            if not matches and name in ("数量", "记录数", "计数"):
                matches = {f.metric for f in facts.items if f.operation == "count"}
            return next(iter(matches)) if len(matches) == 1 else None

        target = None
        if self.group is not None:
            if not self.group or groups.count(self.group) != 1:
                return "未按问题中的姓名或部门筛选。请核对本次结果中的完整分组名称，不能匹配缺失或重名的分组。"
            target = groups.index(self.group)
        numerator = resolve(self.numerator)
        denominator = resolve(self.denominator) if self.denominator else None
        if numerator is None or (self.denominator and denominator in (None, numerator)):
            return "未能匹配本节点的汇总指标。请使用汇总列名或指标代号（如 M1、M2）提问。"
        values = {(item.group, item.metric): item.value for item in facts.items}
        indices = range(1, len(groups) + 1)
        series = [values.get((i, numerator)) for i in indices]
        metric = aliases[numerator - 1]
        if self.anomaly:
            outliers = outlying_groups(series)
            if outliers is None:
                return "异常诊断需要至少四个分组且指标值完整有效。请核对汇总设置。"
            rule = f"按 {metric} 的四分位距检查，低于下四分位数或高于上四分位数超过 1.5 倍四分位距的组标为异常候选。"
            if not outliers:
                return rule + "本次未发现超出该范围的组。"
            lines = []
            for i in outliers:
                value = series[i]
                assert value is not None
                label = groups[i] or f"第 {i + 1} 组"
                lines.append(f"{label}的{metric}为 {format_value(value)}。")
            return "\n".join([rule, *lines, "可能与分组口径或来源差异有关，原因尚未核实。请检查上游连接和汇总方式。"])
        if self.share and any(f.metric == numerator and f.operation == "avg" for f in facts.items):
            return "平均值不能直接相加计算占比，请选择可加总的指标。"
        ranked = compare_groups(
            series,
            [values.get((i, denominator)) for i in indices] if denominator else None,
            descending=self.descending,
            limit=self.limit,
            share=self.share,
        )
        if self.share:
            if not ranked:
                return "无法计算占比。全部可见分组的指标值须完整、非负且合计为有限正数。"
            metric += "占比"
        if target is not None:
            ranked = [row for row in ranked if row[0] == target]
        if denominator:
            metric = f"比率（{metric} / {aliases[denominator - 1]}）"
        if not ranked:
            return "没有可比较的数值。" + ("分母为零或缺少数值时无法计算比率。" if denominator else "")
        lines = []
        for index, value, rank in ranked:
            label = groups[index] or f"第 {index + 1} 组"
            number = format_percentage(value) if denominator or self.share else format_value(value)
            if self.limit == 1:
                relation = "最高" if self.descending else "最低"
                lines.append(f"{label}的{metric}{relation}，为 {number}。")
            else:
                prefix = ""
                if self.descending is not None:
                    prefix = f"第 {rank} 名，" if self.descending else f"倒数第 {rank} 名，"
                lines.append(f"{prefix}{label}的{metric}为 {number}。")
        if self.share:
            lines.insert(0, f"分母为本次全部可见分组的{aliases[numerator - 1]}合计。")
        return "\n".join(lines)


def parse_comparison(text: str, question: str) -> Comparison | None:
    if _GENERIC_ANOMALY.fullmatch(text):
        return Comparison("M1", None, None, None, anomaly=True)
    if anomaly := _ANOMALY.fullmatch(text):
        return Comparison((anomaly["metric"] or "M1").strip("[]【】`"), None, None, None, anomaly=True)
    share = _SHARE.fullmatch(text)
    match = share or _COMPARISON.fullmatch(text)
    if (match is None or (share and re.search("的|部(?:去重)?人数", share["metric"]))) and (
        "/" not in text or "「" in text
    ):
        lookup = _LOOKUP.fullmatch(question.strip())
        if not lookup or lookup["metric"] in {"部门", "字段", "合计", "平均值", "总和", "汇总结果", "统计结果"}:
            return None
        if lookup["share"] == "占总人数的比例" and lookup["metric"] not in {"人数", "去重人数"}:
            return None
        return Comparison(
            (lookup["metric"] or "人数").strip("[]【】`"),
            None,
            None,
            None,
            group=lookup["quoted"] or lookup["label"],
            share=bool(lookup["share"]),
        )
    if not match and not (match := _RATIO_ONLY.fullmatch(text)):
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
    denominator = fields.get("denominator") or fields.get("divisor")
    return Comparison(
        numerator=(fields.get("numerator") or fields["metric"]).strip("[]【】`"),
        denominator=denominator.strip("[]【】`") if denominator else None,
        descending=not re.search("低|少|小|后|倒数", order) if order else None,
        limit=limit,
        share=share is not None,
    )
