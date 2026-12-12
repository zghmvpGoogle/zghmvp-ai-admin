"""所有统计入口使用相同的人员阈值和互补抑制判定。"""


def suppressed(persons: int, threshold: int, *, smallest_cell: int | None = None) -> bool:
    if threshold < 5 or persons < 0:
        raise ValueError("统计阈值至少为 5，人数不得为负")
    return persons < threshold or (smallest_cell is not None and smallest_cell < threshold)
