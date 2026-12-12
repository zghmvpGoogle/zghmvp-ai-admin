"""Polars 与 DuckDB 间的 Arrow 流适配。"""

import polars as pl


class ArrowStreamAdapter:
    """将 Polars DataFrame 经 Arrow C Stream PyCapsule 零拷贝暴露给 DuckDB（无需 pyarrow）。"""

    __slots__ = ("_frame",)

    def __init__(self, frame: pl.DataFrame) -> None:
        self._frame = frame

    def __arrow_c_stream__(self, requested_schema: object | None = None) -> object:
        return self._frame.__arrow_c_stream__(requested_schema)
