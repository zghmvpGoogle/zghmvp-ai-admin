"""PostgreSQL 18 物理备份、逐库转储、冷备清单、单事务平台升级与库交换薄封装（#129 / #131）。

安全红线：
- 所有 DDL、pg_dump、pg_restore、pg_basebackup 均只通过迁移账号连接串执行；
- 口令仅通过子进程环境变量 PGPASSWORD 传递，严禁出现在命令行参数、标准输出或异常信息中；
- 本模块位于 app.tenancy 底座层，严禁导入 app.modules。
"""

import contextlib
import hashlib
import json
import os
import re
import shutil
import subprocess
from collections.abc import AsyncGenerator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final, Literal
from uuid import UUID, uuid4

from alembic import command
from alembic.script import ScriptDirectory
from sqlalchemy import Connection, text
from sqlalchemy.engine import URL, make_url

from app.db.audit_partitioning import restore_and_verify_audit_ownership_and_acls
from app.tenancy.database import format_safe_database_error
from app.tenancy.migration_engine import create_migration_async_engine, create_migration_sync_engine
from app.tenancy.migrator import _ALEMBIC_GLOBAL_EXECUTION_LOCK
from app.tenancy.naming import build_tenant_database_url, parse_platform_database_url, tenant_identity_marker
from app.tenancy.schema_version import (
    DEFAULT_ALEMBIC_INI,
    PLATFORM_ALEMBIC_SECTION,
    TENANT_ALEMBIC_SECTION,
    get_migration_head,
    load_alembic_config,
)

PG_MAJOR_VERSION_RE: Final[re.Pattern[str]] = re.compile(r"\b(\d{1,3})\.\d+")
PG_WAL_SEGMENT_BYTES: Final[int] = 16 * 1024 * 1024
PG_OPS_LOCK_KEY: Final[int] = int.from_bytes(
    hashlib.blake2b(b"zghmvp:ops:maintenance_restore", digest_size=8).digest(),
    "big",
    signed=True,
)
_PG18_FALLBACK_BIN_DIRS: Final[tuple[Path, ...]] = (
    Path("/usr/lib/postgresql/18/bin"),
    Path("/opt/homebrew/opt/postgresql@18/bin"),
    Path("/usr/local/opt/postgresql@18/bin"),
)
_ADMIN_DB_NAME: Final[str] = "postgres"
_SHA256_CHUNK_SIZE: Final[int] = 1024 * 1024


class BackupToolError(RuntimeError):
    """PostgreSQL 客户端工具缺失、主版本不匹配或备份/恢复执行失败时抛出的安全异常（不含口令）。"""


@dataclass(frozen=True, slots=True)
class DumpManifest:
    """冷备、每日逐库导出与单租户恢复共用的转储清单契约（*.manifest.json）。"""

    database_name: str
    tenant_id: str | None
    tenant_code: str | None
    schema_revision: str | None
    snapshot_at: str
    sha256: str
    size_bytes: int
    pg_major_version: int
    dump_filename: str

    def to_dict(self) -> dict[str, str | int | None]:
        return {
            "database_name": self.database_name,
            "tenant_id": self.tenant_id,
            "tenant_code": self.tenant_code,
            "schema_revision": self.schema_revision,
            "snapshot_at": self.snapshot_at,
            "sha256": self.sha256,
            "size_bytes": self.size_bytes,
            "pg_major_version": self.pg_major_version,
            "dump_filename": self.dump_filename,
        }

    @classmethod
    def from_dict(cls, raw: object) -> DumpManifest:
        if not isinstance(raw, dict):
            raise BackupToolError("转储清单格式无效：根节点必须为 JSON 对象")
        database_name = raw.get("database_name")
        snapshot_at = raw.get("snapshot_at")
        sha256 = raw.get("sha256")
        size_bytes = raw.get("size_bytes")
        pg_major = raw.get("pg_major_version")
        dump_filename = raw.get("dump_filename")
        if (
            not isinstance(database_name, str)
            or not database_name.strip()
            or not isinstance(snapshot_at, str)
            or not snapshot_at.strip()
            or not isinstance(sha256, str)
            or len(sha256) != 64
            or isinstance(size_bytes, bool)
            or not isinstance(size_bytes, int)
            or size_bytes < 0
            or isinstance(pg_major, bool)
            or not isinstance(pg_major, int)
            or not isinstance(dump_filename, str)
            or not dump_filename.strip()
        ):
            raise BackupToolError("转储清单缺少必填字段或字段类型无效")
        tenant_id = raw.get("tenant_id")
        tenant_code = raw.get("tenant_code")
        schema_revision = raw.get("schema_revision")
        return cls(
            database_name=database_name.strip(),
            tenant_id=str(tenant_id) if tenant_id is not None else None,
            tenant_code=str(tenant_code) if tenant_code is not None else None,
            schema_revision=str(schema_revision) if schema_revision is not None else None,
            snapshot_at=snapshot_at.strip(),
            sha256=sha256.lower(),
            size_bytes=size_bytes,
            pg_major_version=pg_major,
            dump_filename=dump_filename.strip(),
        )


def parse_pg_major_version(version_output: str) -> int:
    """从 pg_dump --version 等输出中提取 PostgreSQL 主版本号。"""
    match = PG_MAJOR_VERSION_RE.search(version_output)
    if match is None:
        raise BackupToolError("无法解析 PostgreSQL 客户端版本号")
    return int(match.group(1))


def _probe_binary_major(binary_path: str) -> int | None:
    try:
        proc = subprocess.run(
            [binary_path, "--version"],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
    except OSError:
        return None
    if proc.returncode != 0:
        return None
    try:
        return parse_pg_major_version(proc.stdout or proc.stderr)
    except BackupToolError:
        return None


def find_pg_tool(tool_name: str, *, expected_major: int | None = 18) -> str:
    """定位 PostgreSQL 客户端工具；优先 PATH，若版本不符则回查标准 PG 18 安装目录。"""
    candidates: list[str] = []
    from_path = shutil.which(tool_name)
    if from_path:
        candidates.append(from_path)
    for directory in _PG18_FALLBACK_BIN_DIRS:
        candidate = directory / tool_name
        if candidate.is_file() and os.access(candidate, os.X_OK):
            resolved = str(candidate)
            if resolved not in candidates:
                candidates.append(resolved)

    if not candidates:
        raise BackupToolError(f"未找到 PostgreSQL 客户端工具 {tool_name}，请确认已安装 PostgreSQL 18 客户端")

    if expected_major is None:
        return candidates[0]

    for candidate in candidates:
        if _probe_binary_major(candidate) == expected_major:
            return candidate
    return candidates[0]


def get_pg_client_major_version(tool_name: str = "pg_dump", *, expected_major: int | None = 18) -> int:
    """读取本地 PostgreSQL 客户端工具的主版本号。"""
    binary = find_pg_tool(tool_name, expected_major=expected_major)
    major = _probe_binary_major(binary)
    if major is None:
        raise BackupToolError(f"执行 {tool_name} --version 失败，无法确定客户端主版本")
    return major


def get_pg_server_major_version(migration_database_url: str) -> int:
    """连接平台库读取 PostgreSQL 服务端主版本号（如 180006 -> 18）。"""
    engine = create_migration_sync_engine(migration_database_url)
    try:
        with engine.connect() as conn:
            raw_num = conn.execute(text("SHOW server_version_num")).scalar_one()
        return int(str(raw_num).strip()) // 10000
    except Exception as exc:
        raise BackupToolError(f"无法读取 PostgreSQL 服务端版本（{type(exc).__name__}）") from None
    finally:
        engine.dispose()


def verify_pg_major_version_match(migration_database_url: str) -> tuple[int, int]:
    """校验本地客户端主版本与服务端主版本一致（均为 PG 18）。"""
    server_major = get_pg_server_major_version(migration_database_url)
    for tool_name in ("pg_dump", "pg_restore"):
        client_major = get_pg_client_major_version(tool_name, expected_major=server_major)
        if client_major != server_major:
            raise BackupToolError(
                f"PostgreSQL 客户端工具 {tool_name} 主版本（{client_major}）与服务端主版本（{server_major}）不一致"
            )
    return server_major, server_major


def _build_pg_env_and_conn_args(
    database_url: str, *, database_name: str | None = None
) -> tuple[dict[str, str], list[str], str]:
    parsed: URL = make_url(database_url)
    target_db = database_name or parsed.database
    if not target_db:
        raise BackupToolError("数据库连接地址缺少数据库名")

    env = dict(os.environ)
    env.pop("PGPASSWORD", None)
    if parsed.password is not None:
        env["PGPASSWORD"] = parsed.password

    args: list[str] = []
    if parsed.host:
        args.extend(["-h", parsed.host])
    if parsed.port is not None:
        args.extend(["-p", str(parsed.port)])
    if parsed.username:
        args.extend(["-U", parsed.username])
    return env, args, target_db


def _safe_stderr_summary(stderr: str) -> str:
    """提取不含口令/连接串的简短错误摘要（最多 240 字符）。"""
    cleaned = " ".join(line.strip() for line in stderr.splitlines() if line.strip())
    if not cleaned:
        return "子进程返回非零退出码"
    # 防御性抹去任何潜在连接串凭据
    cleaned = re.sub(r"([a-zA-Z][a-zA-Z0-9+.-]*://)[^/\s@]+@", r"\1[凭据]@", cleaned)
    return cleaned[:240]


def _run_subprocess_checked(cmd: list[str], *, env: dict[str, str], action_label: str, timeout: int = 1800) -> str:
    try:
        proc = subprocess.run(
            cmd,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        raise BackupToolError(f"{action_label}超时（>{timeout} 秒）") from None
    except OSError as exc:
        raise BackupToolError(f"{action_label}启动失败（{type(exc).__name__}）") from None

    if proc.returncode != 0:
        raise BackupToolError(f"{action_label}失败（退出码 {proc.returncode}）：{_safe_stderr_summary(proc.stderr)}")
    return proc.stdout


def compute_file_sha256(file_path: Path) -> str:
    """流式计算文件 SHA-256 十六进制校验值。"""
    digest = hashlib.sha256()
    with file_path.open("rb") as fh:
        while True:
            chunk = fh.read(_SHA256_CHUNK_SIZE)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def tenant_dump_filename(tenant_code: str) -> str:
    """按租户编码生成标准单租户逻辑转储文件名（集中收口于 app/tenancy）。"""
    return f"tenant_{tenant_code.strip()}.dump"


def manifest_path_for_dump(dump_path: Path) -> Path:
    """返回转储文件对应的同目录清单路径（<stem>.manifest.json）。"""
    if dump_path.name.endswith(".dump"):
        return dump_path.with_name(f"{dump_path.name[:-5]}.manifest.json")
    return dump_path.with_suffix(".manifest.json")


def write_dump_manifest(dump_path: Path, manifest: DumpManifest) -> Path:
    target = manifest_path_for_dump(dump_path)
    target.write_text(json.dumps(manifest.to_dict(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return target


def verify_dump_archive(dump_path: Path, *, expected_major: int | None = 18) -> None:
    """运行 pg_restore --list 验证自定义格式转储归档完整性。"""
    pg_restore = find_pg_tool("pg_restore", expected_major=expected_major)
    _run_subprocess_checked(
        [pg_restore, "--list", str(dump_path)],
        env=dict(os.environ),
        action_label=f"校验转储归档 {dump_path.name}",
        timeout=300,
    )


def load_and_verify_dump_manifest(dump_path: Path, *, expected_major: int | None = 18) -> DumpManifest:
    """加载并强校验转储文件及其 .manifest.json（文件存在、体积、SHA-256、pg_restore --list）。"""
    if not dump_path.is_file():
        raise BackupToolError(f"转储文件不存在：{dump_path}")
    manifest_file = manifest_path_for_dump(dump_path)
    if not manifest_file.is_file():
        raise BackupToolError(f"转储清单文件不存在：{manifest_file}")
    try:
        raw = json.loads(manifest_file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise BackupToolError(f"读取转储清单失败（{type(exc).__name__}）") from None

    manifest = DumpManifest.from_dict(raw)
    actual_size = dump_path.stat().st_size
    if actual_size != manifest.size_bytes:
        raise BackupToolError(f"转储文件体积与清单不一致（实际 {actual_size} 字节，清单 {manifest.size_bytes} 字节）")
    actual_sha = compute_file_sha256(dump_path)
    if actual_sha != manifest.sha256:
        raise BackupToolError("转储文件 SHA-256 校验失败，文件可能已损坏或被篡改")
    verify_dump_archive(dump_path, expected_major=expected_major)
    return manifest


def read_database_alembic_revision(migration_database_url: str, *, database_name: str) -> str | None:
    """经迁移账号读取指定数据库当前 alembic_version（无表或空表返回 None）。"""
    parsed = make_url(migration_database_url).set(database=database_name)
    engine = create_migration_sync_engine(parsed.render_as_string(hide_password=False))
    try:
        with engine.connect() as conn:
            reg = conn.execute(text("SELECT to_regclass('alembic_version')")).scalar_one_or_none()
            if reg is None:
                return None
            rows = conn.execute(text("SELECT version_num FROM alembic_version")).all()
            return str(rows[0][0]) if len(rows) == 1 else None
    finally:
        engine.dispose()


def dump_database(
    migration_database_url: str,
    *,
    database_name: str,
    output_path: Path,
    tenant_id: UUID | None = None,
    tenant_code: str | None = None,
    schema_revision: str | None = None,
    snapshot_at: datetime | None = None,
) -> DumpManifest:
    """使用 pg_dump -Fc 导出单个数据库，校验 pg_restore --list 并写入 *.manifest.json。"""
    server_major, _ = verify_pg_major_version_match(migration_database_url)
    pg_dump = find_pg_tool("pg_dump", expected_major=server_major)
    env, conn_args, target_db = _build_pg_env_and_conn_args(migration_database_url, database_name=database_name)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    effective_rev = (
        schema_revision
        if schema_revision is not None
        else read_database_alembic_revision(migration_database_url, database_name=target_db)
    )
    effective_time = datetime.now(UTC) if snapshot_at is None else snapshot_at

    cmd = [pg_dump, *conn_args, "-Fc", "-f", str(output_path), target_db]
    _run_subprocess_checked(cmd, env=env, action_label=f"导出数据库 {target_db}")
    verify_dump_archive(output_path, expected_major=server_major)

    manifest = DumpManifest(
        database_name=target_db,
        tenant_id=str(tenant_id) if tenant_id is not None else None,
        tenant_code=tenant_code,
        schema_revision=effective_rev,
        snapshot_at=effective_time.astimezone(UTC).isoformat(),
        sha256=compute_file_sha256(output_path),
        size_bytes=output_path.stat().st_size,
        pg_major_version=server_major,
        dump_filename=output_path.name,
    )
    write_dump_manifest(output_path, manifest)
    return manifest


def _atomic_publish_directory(staging_dir: Path, target_dir: Path) -> None:
    """将已校验通过的同父目录暂存目录原子替换为正式目标目录，失败时自动恢复原正式目录。"""
    target_dir.parent.mkdir(parents=True, exist_ok=True)
    prev_dir: Path | None = None
    if target_dir.exists():
        prev_dir = target_dir.parent / f".prev_{target_dir.name}_{uuid4().hex[:8]}"
        if prev_dir.exists():
            shutil.rmtree(prev_dir)
        target_dir.rename(prev_dir)
    try:
        staging_dir.rename(target_dir)
    except BaseException:
        if prev_dir is not None and prev_dir.exists() and not target_dir.exists():
            with contextlib.suppress(OSError):
                prev_dir.rename(target_dir)
        raise
    else:
        if prev_dir is not None and prev_dir.exists():
            shutil.rmtree(prev_dir, ignore_errors=True)


def run_pg_basebackup(migration_database_url: str, *, target_dir: Path) -> Path:
    """在同级暂存目录执行 pg_basebackup + pg_verifybackup 校验，全部通过后再原子发布到 target_dir。"""
    server_major, _ = verify_pg_major_version_match(migration_database_url)
    pg_basebackup = find_pg_tool("pg_basebackup", expected_major=server_major)
    pg_verifybackup = find_pg_tool("pg_verifybackup", expected_major=server_major)
    env, conn_args, _ = _build_pg_env_and_conn_args(migration_database_url)

    target_dir.parent.mkdir(parents=True, exist_ok=True)
    staging_dir = target_dir.parent / f".staging_{target_dir.name}_{uuid4().hex[:8]}"
    if staging_dir.exists():
        shutil.rmtree(staging_dir)
    staging_dir.mkdir(parents=True, exist_ok=True)

    try:
        cmd = [
            pg_basebackup,
            *conn_args,
            "-D",
            str(staging_dir),
            "-Ft",
            "-z",
            "-X",
            "none",
            "--checkpoint=fast",
            "--manifest-checksums=SHA256",
        ]
        _run_subprocess_checked(cmd, env=env, action_label="执行全实例物理基础备份 pg_basebackup", timeout=3600)

        verify_cmd = [pg_verifybackup, "-F", "t", "-n", str(staging_dir)]
        _run_subprocess_checked(
            verify_cmd, env=dict(os.environ), action_label="校验物理基础备份 pg_verifybackup", timeout=1800
        )
        _atomic_publish_directory(staging_dir, target_dir)
    except BaseException:
        if staging_dir.exists():
            shutil.rmtree(staging_dir, ignore_errors=True)
        raise
    return target_dir


def compute_wal_segment_from_backup_manifest(backup_dir: Path) -> str | None:
    """解析 pg_basebackup backup_manifest 中的最早 WAL Start-LSN 并计算对应 24 位 WAL 段名。"""
    manifest_file = backup_dir / "backup_manifest"
    if not manifest_file.is_file():
        return None
    try:
        parsed = json.loads(manifest_file.read_text(encoding="utf-8"))
        wal_ranges = parsed.get("WAL-Ranges")
        if not isinstance(wal_ranges, list) or not wal_ranges:
            return None
        first = wal_ranges[0]
        timeline = int(first["Timeline"])
        start_lsn = str(first["Start-LSN"])
        hi_hex, lo_hex = start_lsn.split("/", 1)
        lsn_int = (int(hi_hex, 16) << 32) | int(lo_hex, 16)
        segno = lsn_int // PG_WAL_SEGMENT_BYTES
        log_id = segno // 0x100
        seg_id = segno % 0x100
        return f"{timeline:08X}{log_id:08X}{seg_id:08X}"
    except OSError, ValueError, KeyError, TypeError:
        return None


def run_pg_archivecleanup(wal_dir: Path, *, oldest_kept_wal_segment: str, expected_major: int | None = 18) -> bool:
    """调用 pg_archivecleanup 清理早于 oldest_kept_wal_segment 的归档 WAL 文件。"""
    if not wal_dir.is_dir():
        return False
    pg_archivecleanup = find_pg_tool("pg_archivecleanup", expected_major=expected_major)
    _run_subprocess_checked(
        [pg_archivecleanup, str(wal_dir), oldest_kept_wal_segment],
        env=dict(os.environ),
        action_label="清理过期 WAL 归档",
        timeout=300,
    )
    return True


def _quote_pg_identifier(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def _quote_pg_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _platform_database_name(migration_database_url: str) -> str:
    parsed = parse_platform_database_url(migration_database_url)
    if not parsed.database:
        raise BackupToolError("平台库连接地址缺少数据库名")
    return parsed.database


def _admin_url_from_migration_url(migration_database_url: str) -> str:
    parsed = make_url(migration_database_url)
    return parsed.set(database=_ADMIN_DB_NAME).render_as_string(hide_password=False)


def _database_exists(conn: Connection, database_name: str) -> bool:
    result = conn.execute(
        text("SELECT 1 FROM pg_database WHERE datname = :db_name"),
        {"db_name": database_name},
    ).scalar_one_or_none()
    return result is not None


def _terminate_database_backends(conn: Connection, database_name: str) -> None:
    conn.execute(
        text(
            """
            SELECT pg_terminate_backend(pid)
            FROM pg_stat_activity
            WHERE datname = :db_name
              AND pid <> pg_backend_pid()
            """
        ),
        {"db_name": database_name},
    )


def _lookup_database_oid_and_comment(conn: Connection, database_name: str) -> tuple[int | None, str | None]:
    row = conn.execute(
        text(
            """
            SELECT oid::bigint, shobj_description(oid, 'pg_database')
            FROM pg_database
            WHERE datname = :db_name
            """
        ),
        {"db_name": database_name},
    ).one_or_none()
    if row is None:
        return None, None
    oid_val = int(row[0]) if row[0] is not None else None
    comment_val = str(row[1]) if isinstance(row[1], str) else None
    return oid_val, comment_val


def _verify_database_identity_and_oid(
    conn: Connection,
    *,
    database_name: str,
    expected_comment: str,
    expected_oid: int | None = None,
    action_label: str,
) -> int:
    actual_oid, actual_comment = _lookup_database_oid_and_comment(conn, database_name)
    if actual_oid is None:
        raise BackupToolError(f"拒绝{action_label}数据库 {database_name}：数据库不存在")
    if actual_comment != expected_comment:
        raise BackupToolError(
            f"拒绝{action_label}数据库 {database_name}：库身份标记不匹配"
            f"（期望 {expected_comment!r}，实际 {actual_comment!r}）"
        )
    if expected_oid is not None and actual_oid != expected_oid:
        raise BackupToolError(
            f"拒绝{action_label}数据库 {database_name}：数据库 OID 发生变更（期望 {expected_oid}，实际 {actual_oid}）"
        )
    return actual_oid


def restore_dump_into_new_database(
    migration_database_url: str,
    *,
    target_database_name: str,
    dump_path: Path,
    identity_comment: str | None = None,
    expected_existing_comment: str | None = None,
    recreate_if_exists: bool = True,
) -> None:
    """在迁移账号下新建目标库、立即写入并核验库身份标记，随后执行 pg_restore 恢复数据。"""
    server_major, _ = verify_pg_major_version_match(migration_database_url)
    pg_restore = find_pg_tool("pg_restore", expected_major=server_major)
    parsed = make_url(migration_database_url)
    admin_engine = create_migration_sync_engine(_admin_url_from_migration_url(migration_database_url))
    quoted_target = _quote_pg_identifier(target_database_name)

    try:
        with admin_engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            if _database_exists(conn, target_database_name):
                if not recreate_if_exists:
                    raise BackupToolError(f"目标恢复库 {target_database_name} 已存在")
                required_comment = (
                    expected_existing_comment if expected_existing_comment is not None else identity_comment
                )
                if not required_comment:
                    raise BackupToolError(f"拒绝重建已存在的数据库 {target_database_name}：缺少权威库身份标记校验参数")
                existing_oid = _verify_database_identity_and_oid(
                    conn,
                    database_name=target_database_name,
                    expected_comment=required_comment,
                    action_label="删除重建",
                )
                _terminate_database_backends(conn, target_database_name)
                _verify_database_identity_and_oid(
                    conn,
                    database_name=target_database_name,
                    expected_comment=required_comment,
                    expected_oid=existing_oid,
                    action_label="删除重建",
                )
                conn.execute(text(f"DROP DATABASE {quoted_target}"))
            conn.execute(text(f"CREATE DATABASE {quoted_target} ENCODING 'UTF8'"))
            if identity_comment is not None:
                conn.execute(text(f"COMMENT ON DATABASE {quoted_target} IS {_quote_pg_literal(identity_comment)}"))
                _verify_database_identity_and_oid(
                    conn,
                    database_name=target_database_name,
                    expected_comment=identity_comment,
                    action_label="创建核验",
                )
    finally:
        admin_engine.dispose()

    env, conn_args, target_db = _build_pg_env_and_conn_args(
        migration_database_url,
        database_name=target_database_name,
    )
    cmd = [pg_restore, *conn_args, "--no-owner", "--exit-on-error", "-d", target_db]
    if parsed.username:
        cmd.extend(["--role", parsed.username])
    cmd.append(str(dump_path))
    _run_subprocess_checked(cmd, env=env, action_label=f"恢复转储到数据库 {target_db}", timeout=3600)
    reconcile_restored_database_security(migration_database_url, database_name=target_database_name)


def reconcile_restored_database_security(migration_database_url: str, *, database_name: str) -> None:
    """在恢复库上线前幂等归还审计表/分区/函数属主（zghmvp_audit_owner）并强校验最小权限 ACL。"""
    target_url = make_url(migration_database_url).set(database=database_name).render_as_string(hide_password=False)
    db_engine = create_migration_sync_engine(target_url)
    try:
        with db_engine.begin() as conn:
            restore_and_verify_audit_ownership_and_acls(conn)
    except BackupToolError:
        raise
    except Exception as exc:
        safe_msg = format_safe_database_error(
            exc,
            prefix=f"恢复数据库 {database_name} 审计属主与最小权限校验失败",
        )
        raise BackupToolError(safe_msg) from None
    finally:
        db_engine.dispose()


def terminate_and_swap_databases(
    migration_database_url: str,
    *,
    active_database_name: str,
    staged_database_name: str,
    preserved_database_name: str,
    expected_active_comment: str | None = None,
    expected_staged_comment: str | None = None,
    final_active_comment: str | None = None,
    final_preserved_comment: str | None = None,
) -> bool:
    """核验库身份标记与 OID 后幂等改名交换数据库：active -> preserved，staged -> active；已完成交换返回 False。"""
    admin_engine = create_migration_sync_engine(_admin_url_from_migration_url(migration_database_url))
    q_active = _quote_pg_identifier(active_database_name)
    q_staged = _quote_pg_identifier(staged_database_name)
    q_preserved = _quote_pg_identifier(preserved_database_name)

    try:
        with admin_engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            active_exists = _database_exists(conn, active_database_name)
            staged_exists = _database_exists(conn, staged_database_name)
            preserved_exists = _database_exists(conn, preserved_database_name)

            if preserved_exists and active_exists and not staged_exists:
                if final_active_comment is not None:
                    _, cur_active_comment = _lookup_database_oid_and_comment(conn, active_database_name)
                    if cur_active_comment == expected_staged_comment:
                        conn.execute(
                            text(f"COMMENT ON DATABASE {q_active} IS {_quote_pg_literal(final_active_comment)}")
                        )
                    _verify_database_identity_and_oid(
                        conn,
                        database_name=active_database_name,
                        expected_comment=final_active_comment,
                        action_label="幂等复核已上线库",
                    )
                if final_preserved_comment is not None:
                    _, cur_pres_comment = _lookup_database_oid_and_comment(conn, preserved_database_name)
                    if expected_active_comment is not None and cur_pres_comment == expected_active_comment:
                        conn.execute(
                            text(f"COMMENT ON DATABASE {q_preserved} IS {_quote_pg_literal(final_preserved_comment)}")
                        )
                    _verify_database_identity_and_oid(
                        conn,
                        database_name=preserved_database_name,
                        expected_comment=final_preserved_comment,
                        action_label="幂等复核保留库",
                    )
                return False

            if not staged_exists:
                raise BackupToolError(f"待切换恢复库 {staged_database_name} 不存在，无法执行库交换")

            staged_oid: int | None = None
            if expected_staged_comment is not None:
                staged_oid = _verify_database_identity_and_oid(
                    conn,
                    database_name=staged_database_name,
                    expected_comment=expected_staged_comment,
                    action_label="交换暂存库",
                )

            if active_exists:
                if preserved_exists:
                    raise BackupToolError(f"保留旧库名 {preserved_database_name} 已被占用")
                active_oid: int | None = None
                if expected_active_comment is not None:
                    active_oid = _verify_database_identity_and_oid(
                        conn,
                        database_name=active_database_name,
                        expected_comment=expected_active_comment,
                        action_label="交换原业务库",
                    )
                _terminate_database_backends(conn, active_database_name)
                if expected_active_comment is not None:
                    _verify_database_identity_and_oid(
                        conn,
                        database_name=active_database_name,
                        expected_comment=expected_active_comment,
                        expected_oid=active_oid,
                        action_label="改名归档原业务库",
                    )
                conn.execute(text(f"ALTER DATABASE {q_active} RENAME TO {q_preserved}"))
                if final_preserved_comment is not None:
                    conn.execute(
                        text(f"COMMENT ON DATABASE {q_preserved} IS {_quote_pg_literal(final_preserved_comment)}")
                    )

            _terminate_database_backends(conn, staged_database_name)
            if expected_staged_comment is not None:
                _verify_database_identity_and_oid(
                    conn,
                    database_name=staged_database_name,
                    expected_comment=expected_staged_comment,
                    expected_oid=staged_oid,
                    action_label="改名上线暂存库",
                )
            conn.execute(text(f"ALTER DATABASE {q_staged} RENAME TO {q_active}"))
            if final_active_comment is not None:
                conn.execute(text(f"COMMENT ON DATABASE {q_active} IS {_quote_pg_literal(final_active_comment)}"))
            return True
    finally:
        admin_engine.dispose()


def drop_preserved_database_checked(
    migration_database_url: str,
    *,
    database_name: str,
    expected_comment: str,
) -> bool:
    """核对数据库身份标记 COMMENT 与 OID 一致后删除恢复保留旧库；若库已不存在返回 False，不匹配直接拒删。"""
    admin_engine = create_migration_sync_engine(_admin_url_from_migration_url(migration_database_url))
    quoted_db = _quote_pg_identifier(database_name)
    try:
        with admin_engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            if not _database_exists(conn, database_name):
                return False
            preserved_oid = _verify_database_identity_and_oid(
                conn,
                database_name=database_name,
                expected_comment=expected_comment,
                action_label="清理删除",
            )
            _terminate_database_backends(conn, database_name)
            _verify_database_identity_and_oid(
                conn,
                database_name=database_name,
                expected_comment=expected_comment,
                expected_oid=preserved_oid,
                action_label="清理删除",
            )
            conn.execute(text(f"DROP DATABASE {quoted_db}"))
            return True
    finally:
        admin_engine.dispose()


def measure_databases_total_bytes(migration_database_url: str, database_names: Sequence[str]) -> int:
    """统计指定数据库列表在当前 PostgreSQL 实例上的总磁盘占用（字节）。"""
    clean_names = sorted({name.strip() for name in database_names if name.strip()})
    if not clean_names:
        return 0
    engine = create_migration_sync_engine(migration_database_url)
    try:
        with engine.connect() as conn:
            total = conn.execute(
                text(
                    "SELECT COALESCE(SUM(pg_database_size(datname)), 0)::bigint "
                    "FROM pg_database WHERE datname = ANY(:names)"
                ),
                {"names": clean_names},
            ).scalar_one()
        return int(total or 0)
    finally:
        engine.dispose()


def get_pending_revisions(
    section: Literal["platform", "tenant"],
    current_revision: str | None,
    *,
    alembic_ini: Path | None = None,
) -> list[str]:
    """计算指定迁移树从 current_revision 到 head 尚待执行的修订编号列表（按执行顺序）。"""
    ini_path = DEFAULT_ALEMBIC_INI if alembic_ini is None else alembic_ini
    cfg = load_alembic_config(ini_path, ini_section=section)
    script = ScriptDirectory.from_config(cfg)
    head = get_migration_head(section, alembic_ini=ini_path)
    if current_revision == head:
        return []
    revs = list(script.iterate_revisions(head, current_revision))
    return [rev.revision for rev in reversed(revs)]


def is_revision_ancestor_or_equal(
    section: Literal["platform", "tenant"],
    candidate_revision: str,
    *,
    alembic_ini: Path | None = None,
) -> bool:
    """判断 candidate_revision 是否为当前迁移树 head 或其祖先（转储版本不得高于当前代码 head）。"""
    ini_path = DEFAULT_ALEMBIC_INI if alembic_ini is None else alembic_ini
    cfg = load_alembic_config(ini_path, ini_section=section)
    script = ScriptDirectory.from_config(cfg)
    head = get_migration_head(section, alembic_ini=ini_path)
    return any(rev.revision == candidate_revision for rev in script.iterate_revisions(head, "base"))


def run_platform_alembic_upgrade(
    migration_database_url: str,
    *,
    lock_timeout_seconds: int = 5,
    alembic_ini: Path | None = None,
) -> str:
    """经迁移账号在单一事务内升级平台库至 head（设置 lock_timeout，失败整体回滚）。"""
    ini_path = DEFAULT_ALEMBIC_INI if alembic_ini is None else alembic_ini
    expected_head = get_migration_head(PLATFORM_ALEMBIC_SECTION, alembic_ini=ini_path)
    engine = create_migration_sync_engine(migration_database_url)
    try:
        with _ALEMBIC_GLOBAL_EXECUTION_LOCK, engine.connect() as conn, conn.begin():
            conn.execute(text(f"SET LOCAL lock_timeout = '{int(lock_timeout_seconds)}s'"))
            cfg = load_alembic_config(ini_path, ini_section=PLATFORM_ALEMBIC_SECTION)
            cfg.set_main_option("sqlalchemy.url", migration_database_url.replace("%", "%%"))
            cfg.attributes["connection"] = conn
            cfg.attributes["transaction_per_migration"] = False
            command.upgrade(cfg, "head")
        actual = read_database_alembic_revision(
            migration_database_url,
            database_name=_platform_database_name(migration_database_url),
        )
        if actual != expected_head:
            raise BackupToolError(f"平台库升级后版本校验失败（实际 {actual}，期望 {expected_head}）")
        return actual
    finally:
        engine.dispose()


def run_tenant_alembic_upgrade(
    migration_database_url: str,
    *,
    database_name: str,
    tenant_id: UUID,
    alembic_ini: Path | None = None,
) -> str:
    """经迁移账号核对租户库身份标记并将单个租户库升级至 tenant head（不改动平台生命周期状态）。"""
    ini_path = DEFAULT_ALEMBIC_INI if alembic_ini is None else alembic_ini
    expected_head = get_migration_head(TENANT_ALEMBIC_SECTION, alembic_ini=ini_path)
    expected_marker = tenant_identity_marker(tenant_id)
    tenant_url = build_tenant_database_url(migration_database_url, database_name)
    engine = create_migration_sync_engine(tenant_url)
    try:
        with _ALEMBIC_GLOBAL_EXECUTION_LOCK, engine.connect() as conn:
            actual_marker = conn.execute(
                text(
                    """
                    SELECT shobj_description(oid, 'pg_database')
                    FROM pg_database
                    WHERE datname = current_database()
                    """
                )
            ).scalar_one_or_none()
            if actual_marker != expected_marker:
                raise BackupToolError(
                    f"租户库 {database_name} 身份标记校验失败（期望 {expected_marker!r}，实际 {actual_marker!r}）"
                )
            cfg = load_alembic_config(ini_path, ini_section=TENANT_ALEMBIC_SECTION)
            cfg.set_main_option("sqlalchemy.url", tenant_url.render_as_string(hide_password=False).replace("%", "%%"))
            cfg.attributes["connection"] = conn
            command.upgrade(cfg, "head")
        actual_rev = read_database_alembic_revision(migration_database_url, database_name=database_name)
        if actual_rev != expected_head:
            raise BackupToolError(
                f"租户库 {database_name} 升级后版本校验失败（实际 {actual_rev}，期望 {expected_head}）"
            )
        return actual_rev
    finally:
        engine.dispose()


@contextlib.asynccontextmanager
async def acquire_platform_ops_lock(migration_database_url: str) -> AsyncGenerator[None]:
    """在管理库（postgres）连接上获取跨进程平台维护/恢复互斥咨询锁，避免回滚平台库时自断锁连接。"""
    engine = create_migration_async_engine(_admin_url_from_migration_url(migration_database_url))
    try:
        async with engine.connect() as conn:
            acquired = bool(
                await conn.scalar(
                    text("SELECT pg_try_advisory_lock(:lock_key)"),
                    {"lock_key": PG_OPS_LOCK_KEY},
                )
            )
            if not acquired:
                raise BackupToolError("已有其他维护窗口升级或单租户恢复任务正在运行（平台运维互斥锁被占用）")
            try:
                yield
            finally:
                with contextlib.suppress(Exception):
                    await conn.execute(
                        text("SELECT pg_advisory_unlock(:lock_key)"),
                        {"lock_key": PG_OPS_LOCK_KEY},
                    )
    finally:
        await engine.dispose()


async def is_platform_ops_lock_free(migration_database_url: str) -> bool:
    """只读预检平台运维互斥咨询锁当前是否空闲（尝试后立即释放）。"""
    engine = create_migration_async_engine(_admin_url_from_migration_url(migration_database_url))
    try:
        async with engine.connect() as conn:
            acquired = bool(
                await conn.scalar(
                    text("SELECT pg_try_advisory_lock(:lock_key)"),
                    {"lock_key": PG_OPS_LOCK_KEY},
                )
            )
            if acquired:
                await conn.execute(
                    text("SELECT pg_advisory_unlock(:lock_key)"),
                    {"lock_key": PG_OPS_LOCK_KEY},
                )
            return acquired
    finally:
        await engine.dispose()


__all__ = [
    "PG_OPS_LOCK_KEY",
    "PG_WAL_SEGMENT_BYTES",
    "BackupToolError",
    "DumpManifest",
    "acquire_platform_ops_lock",
    "compute_file_sha256",
    "compute_wal_segment_from_backup_manifest",
    "drop_preserved_database_checked",
    "dump_database",
    "find_pg_tool",
    "get_pending_revisions",
    "get_pg_client_major_version",
    "get_pg_server_major_version",
    "is_platform_ops_lock_free",
    "is_revision_ancestor_or_equal",
    "load_and_verify_dump_manifest",
    "manifest_path_for_dump",
    "measure_databases_total_bytes",
    "parse_pg_major_version",
    "read_database_alembic_revision",
    "reconcile_restored_database_security",
    "restore_dump_into_new_database",
    "run_pg_archivecleanup",
    "run_pg_basebackup",
    "run_platform_alembic_upgrade",
    "run_tenant_alembic_upgrade",
    "tenant_dump_filename",
    "terminate_and_swap_databases",
    "verify_dump_archive",
    "verify_pg_major_version_match",
    "write_dump_manifest",
]
