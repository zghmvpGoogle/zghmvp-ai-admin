"""考核输入 Parquet 快照原子归档与 SHA-256 完整性防篡改扫描。"""

from __future__ import annotations

import hashlib
import hmac
import os
import re
from pathlib import Path
from typing import Final
from uuid import uuid4

import polars as pl
from pydantic import BaseModel, ConfigDict, Field

_SHA256_HEX_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")
_HASH_CHUNK_BYTES: Final[int] = 1024 * 1024


class SnapshotIntegrityError(ValueError):
    """输入快照文件缺失、校验值格式非法或 SHA-256 校验不匹配（文件被篡改）时抛出的异常。"""


class SnapshotArchiveResult(BaseModel):
    """Parquet 输入快照归档元信息。"""

    model_config = ConfigDict(extra="forbid")

    snapshot_path: str = Field(description="归档 Parquet 文件路径")
    sha256: str = Field(description="文件 SHA-256 十六进制摘要（64 位小写）")
    row_count: int = Field(ge=0, description="快照数据行数")
    size_bytes: int = Field(ge=0, description="快照文件字节大小")


def compute_file_sha256(file_path: Path) -> str:
    """分块流式计算文件 SHA-256 十六进制摘要（64 位小写）。"""
    hasher = hashlib.sha256()
    with file_path.open("rb") as fh:
        while chunk := fh.read(_HASH_CHUNK_BYTES):
            hasher.update(chunk)
    return hasher.hexdigest()


def write_parquet_snapshot(df: pl.DataFrame, target_path: Path) -> SnapshotArchiveResult:
    """原子写出 Parquet 输入快照并计算 SHA-256 摘要，保证历史结果可原样复算。"""
    resolved = target_path.resolve()
    resolved.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = resolved.parent / f".{resolved.name}.{uuid4().hex}.tmp"
    try:
        df.write_parquet(tmp_path)
        sha256_hex = compute_file_sha256(tmp_path)
        size_bytes = tmp_path.stat().st_size
        os.replace(tmp_path, resolved)
    except BaseException:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise

    return SnapshotArchiveResult(
        snapshot_path=str(resolved),
        sha256=sha256_hex,
        row_count=df.height,
        size_bytes=size_bytes,
    )


def verify_and_scan_parquet(snapshot_path: Path, *, expected_sha256: str) -> pl.LazyFrame:
    """先常时间核验 Parquet 文件 SHA-256 完整性，通过后返回 Polars LazyFrame 供单计划执行。"""
    clean_expected = expected_sha256.strip().lower()
    if _SHA256_HEX_RE.fullmatch(clean_expected) is None:
        raise SnapshotIntegrityError("预期快照 SHA-256 校验值格式无效（须为 64 位小写十六进制）")
    if not snapshot_path.is_file():
        raise SnapshotIntegrityError(f"输入快照文件不存在：{snapshot_path}")

    actual_sha256 = compute_file_sha256(snapshot_path)
    if not hmac.compare_digest(actual_sha256, clean_expected):
        raise SnapshotIntegrityError("输入快照文件 SHA-256 校验值不匹配，文件可能已被篡改")

    return pl.scan_parquet(snapshot_path)
