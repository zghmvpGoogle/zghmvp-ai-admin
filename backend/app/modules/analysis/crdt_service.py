"""画布多人无锁多光标 CRDT 实时同步编辑服务（BL-032C / ADR 0026）。

不注册为 AI 工具：本模块为前端多端实时协同编辑与 WebSocket 广播底座，严禁开放给 AI 智能体调用。

核心安全与一致性红线：
1. 服务端洁净室重编码：客户端发来的不透明 Yjs 二进制帧仅在临时沙箱 pycrdt.Doc 中应用，服务端只读取白名单
   根对象（nodes / positions / edges / groups / parameters / meta），经 DraftPlan / NodeSpec / 禁入业务行 /
   数据集与 Python 权限严格校验后，仅将洁净字段差异写入权威 pycrdt.Doc(client_id=0xFFFFFFFF) 并导出服务端
   洁净增量帧落库与广播——任何隐藏根、已删历史夹带内容、未满足依赖帧或伪造基线均零字节持久化、零字节转发；
2. 服务端绑定 Awareness 身份：客户端仅允许提交受限坐标与选中/拖拽节点 ID，account_id / employee_id /
   display_name（按接收者员工通讯录权限范围脱敏）/ 配色 / can_edit 一律由服务端注入；
3. 只读订阅绝不扩大可见范围：票据签发、握手、周期校准及增量添加新数据集时均按与 GET /canvases/{id} 相同
   口径复核 canvas_access.can_view 与 authorized_dependencies（同时覆盖正式画布与当前 CRDT 草稿依赖）；
4. 一次性短效票据（30 秒、仅存 SHA-256、经 Sec-WebSocket-Protocol 传递、原子消费防重放）与秒级撤权断链；
5. 正式保存/回滚/合并同事务推进 base_version 与 epoch，拒绝落后基线写帧覆盖新版本并补发最新基线快照。
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import math
import re
import secrets
import struct
import time
from collections import deque
from collections.abc import AsyncGenerator, Awaitable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Literal
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import pycrdt
import sqlalchemy as sa
from fastapi import WebSocket, WebSocketDisconnect
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.auth.authorization import TenantContext, load_tenant_grants, scope_filter_all
from app.auth.guard import UtcClock, enter_tenant_write_guard, read_clock, utc_now
from app.auth.permissions import (
    ANALYSIS_CANVAS_MANAGE,
    ANALYSIS_CANVAS_READ,
    ANALYSIS_PYTHON_AUTHOR,
    USER_EMPLOYEE_READ,
)
from app.auth.policy_cache import GrantsCache
from app.auth.policy_version import AUTH_POLICY_CHANNEL, parse_policy_changed_notify
from app.auth.sessions import SESSION_CHANGED_CHANNEL
from app.auth.workspace_access import verify_tenant_workspace_access
from app.core.config_store import ConfigStore, bind_config_store, ensure_tenant_config_loaded
from app.core.errors import AppError, ErrorCode
from app.core.platform_listener import ChannelHandler, PlatformNotifyListener
from app.core.request_id import get_request_id
from app.db.platform.accounts import PlatformAccount, PlatformAccountStatus
from app.db.platform.auth_sessions import ServerSession, SessionStatus, SessionType
from app.db.platform.session import create_platform_session_factory
from app.db.tenant.analysis import (
    AnalysisCanvas,
    AnalysisCanvasCrdtDoc,
    AnalysisCanvasCrdtUpdate,
    AnalysisCanvasWsTicket,
    AnalysisRuleSet,
)
from app.db.tenant.employees import Employee, EmployeeType
from app.engine.analytics.nodes import registry
from app.engine.analytics.plan import Edge, NodeGroup, Parameter, Position, digest
from app.modules.analysis import phase4_collab_schemas as p4c
from app.modules.analysis import schemas as dto
from app.modules.analysis.schemas_common import Name
from app.modules.analysis.validation import (
    authorized_dependencies,
    canvas_access,
    check_constants,
    collect_verified_asset_ref_ids,
    has_permission,
)
from app.tenancy import (
    TenantEnginePool,
    bind_migration_database_url,
    open_tenant_session,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 协议常量与资源边界
# ---------------------------------------------------------------------------

WS_SUBPROTOCOL: Final[Literal["zghmvp-crdt.v1"]] = "zghmvp-crdt.v1"
WS_DIFF_SYNC_SUBPROTOCOL: Final[str] = "zghmvp-crdt.diff.v1"
WS_TICKET_PREFIX: Final[str] = "ticket."
CANVAS_CRDT_CHANNEL: Final[str] = "canvas_crdt_event"

# 权威服务端单写者 client_id（始终高于客户端 < 0xFFFFFF00，保障同键并发写入按服务端序列化结果确定收敛）
SERVER_CRDT_CLIENT_ID: Final[int] = 0xFFFFFFFF

WS_TICKET_TTL_SECONDS: Final[int] = 30
CRDT_UPDATE_RETENTION_WINDOW: Final[int] = 64
MAX_WS_UPDATE_BYTES: Final[int] = 262_144
MAX_WS_SNAPSHOT_BYTES: Final[int] = 4_194_304
MAX_WS_STATE_VECTOR_BYTES: Final[int] = 65_536
MAX_WS_TEXT_FRAME_BYTES: Final[int] = 32_768
MAX_NOTIFY_PAYLOAD_BYTES: Final[int] = 2048

MAX_WS_CONNECTIONS_PER_ACCOUNT: Final[int] = 12
MAX_WS_CONNECTIONS_PER_CANVAS: Final[int] = 32
MAX_WS_UPDATES_PER_SECOND: Final[int] = 30
MAX_WS_AWARENESS_PER_SECOND: Final[int] = 25
CALIBRATION_INTERVAL_SECONDS: Final[float] = 5.0
WS_IDLE_PING_SECONDS: Final[float] = 25.0
WS_SYNC_VECTOR_WAIT_SECONDS: Final[float] = 3.0

FRAME_SNAPSHOT: Final[int] = 0x01
FRAME_CLIENT_UPDATE: Final[int] = 0x02
FRAME_SERVER_UPDATE: Final[int] = 0x03
FRAME_CLIENT_SYNC_VECTOR: Final[int] = 0x04
FRAME_SYNC_DIFF: Final[int] = 0x05

_SNAPSHOT_HEADER_STRUCT: Final[struct.Struct] = struct.Struct("!BIIQ")
_CLIENT_UPDATE_HEADER_STRUCT: Final[struct.Struct] = struct.Struct("!BIII")
_SERVER_UPDATE_HEADER_STRUCT: Final[struct.Struct] = struct.Struct("!BIIQIB")
_SYNC_VECTOR_HEADER_STRUCT: Final[struct.Struct] = struct.Struct("!BIIQ")
_SYNC_DIFF_HEADER_STRUCT: Final[struct.Struct] = struct.Struct("!BIIQ")

ALLOWED_CRDT_ROOTS: Final[tuple[str, ...]] = (
    "nodes",
    "positions",
    "edges",
    "groups",
    "parameters",
    "meta",
)
ALLOWED_META_KEYS: Final[frozenset[str]] = frozenset({"schema_version", "name"})
ALLOWED_NODE_TYPES: Final[frozenset[str]] = frozenset(spec.type for spec in registry.specs(manage=True, author=True))

# 禁止混入临时 Excel 节点配置中的业务样本数据或票据字段（双保险，配合 ExcelConfig extra="forbid"）
_FORBIDDEN_EXCEL_DATA_KEYS: Final[frozenset[str]] = frozenset(
    {
        "rows",
        "records",
        "sample_rows",
        "samples",
        "preview",
        "preview_rows",
        "data",
        "raw_bytes",
        "file_token",
        "excel_token",
        "csv_text",
        "content",
    }
)

_TICKET_TOKEN_RE: Final[re.Pattern[str]] = re.compile(r"^([0-9a-f]{32})\.([A-Za-z0-9_-]{24,96})$")
_NODE_ID_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
_NAME_ADAPTER: Final[TypeAdapter[Name]] = TypeAdapter(Name)

# 8 种高对比度协同光标颜色（亮/暗主题均清晰可辨）
_PEER_COLORS: Final[tuple[str, ...]] = (
    "#2563EB",
    "#059669",
    "#D97706",
    "#DC2626",
    "#7C3AED",
    "#0891B2",
    "#DB2777",
    "#4F46E5",
)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _peer_color(employee_id: UUID) -> str:
    digest_bytes = hashlib.sha256(employee_id.bytes).digest()
    return _PEER_COLORS[digest_bytes[0] % len(_PEER_COLORS)]


def _hash_ticket_secret(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def _canonical_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


# ---------------------------------------------------------------------------
# 二进制帧编解码工具
# ---------------------------------------------------------------------------


def encode_snapshot_frame(*, epoch: int, base_version: int, seq: int, snapshot_bytes: bytes) -> bytes:
    """编码服务端权威快照二进制帧：[0x01][epoch:u32][base_version:u32][seq:u64][snapshot_bytes]。"""
    return _SNAPSHOT_HEADER_STRUCT.pack(FRAME_SNAPSHOT, epoch, base_version, seq) + snapshot_bytes


def encode_server_update_frame(
    *,
    epoch: int,
    base_version: int,
    seq: int,
    client_tx_id: int,
    is_self_origin: bool,
    clean_update: bytes,
) -> bytes:
    """编码服务端洁净增量二进制帧：[0x03][epoch:u32][base_version:u32][seq:u64][client_tx_id:u32][is_self:u8][bytes]。"""
    return (
        _SERVER_UPDATE_HEADER_STRUCT.pack(
            FRAME_SERVER_UPDATE,
            epoch,
            base_version,
            seq,
            client_tx_id & 0xFFFFFFFF,
            1 if is_self_origin else 0,
        )
        + clean_update
    )


def decode_client_update_frame(raw_frame: bytes) -> tuple[int, int, int, bytes]:
    """解析客户端提交的增量帧：[0x02][epoch:u32][base_version:u32][client_tx_id:u32][raw_yjs_update]。"""
    if len(raw_frame) <= _CLIENT_UPDATE_HEADER_STRUCT.size:
        raise CrdtValidationError("invalid_frame", "协同二进制帧长度无效")
    if len(raw_frame) > _CLIENT_UPDATE_HEADER_STRUCT.size + MAX_WS_UPDATE_BYTES:
        raise CrdtValidationError("payload_too_large", "单次协同增量帧超出 256 KiB 上限")
    tag, epoch, base_version, client_tx_id = _CLIENT_UPDATE_HEADER_STRUCT.unpack_from(raw_frame, 0)
    if tag != FRAME_CLIENT_UPDATE:
        raise CrdtValidationError("invalid_frame", "未知的协同二进制帧类型")
    if epoch < 1 or base_version < 1:
        raise CrdtValidationError("invalid_frame", "协同帧代次或基线版本无效")
    return epoch, base_version, client_tx_id, raw_frame[_CLIENT_UPDATE_HEADER_STRUCT.size :]


def encode_sync_diff_frame(*, epoch: int, base_version: int, seq: int, diff_bytes: bytes) -> bytes:
    """编码服务端同 epoch State Vector 差分同步帧：[0x05][epoch:u32][base_version:u32][seq:u64][diff_bytes]。"""
    return _SYNC_DIFF_HEADER_STRUCT.pack(FRAME_SYNC_DIFF, epoch, base_version, seq) + diff_bytes


def decode_client_sync_vector_frame(raw_frame: bytes) -> tuple[int, int, int, bytes]:
    """解析客户端重连 State Vector 帧：[0x04][epoch:u32][base_version:u32][seq:u64][state_vector_bytes]。"""
    if len(raw_frame) <= _SYNC_VECTOR_HEADER_STRUCT.size:
        raise CrdtValidationError("invalid_state_vector", "状态向量帧长度无效")
    sv_bytes = raw_frame[_SYNC_VECTOR_HEADER_STRUCT.size :]
    if len(sv_bytes) > MAX_WS_STATE_VECTOR_BYTES:
        raise CrdtValidationError("invalid_state_vector", "状态向量超出 64 KiB 安全上限")
    tag, epoch, base_version, seq = _SYNC_VECTOR_HEADER_STRUCT.unpack_from(raw_frame, 0)
    if tag != FRAME_CLIENT_SYNC_VECTOR:
        raise CrdtValidationError("invalid_state_vector", "非预期的状态向量帧类型")
    if epoch < 1 or base_version < 1:
        raise CrdtValidationError("invalid_state_vector", "状态向量代次或基线版本无效")
    return epoch, base_version, int(seq), sv_bytes


def _parse_single_writer_state_vector(state_vector: bytes) -> int | None:
    """严格解析单写者（0xFFFFFFFF）Yjs State Vector，返回权威时钟；若含外部 client_id 或尾随脏字节返回 None。"""
    if not state_vector or len(state_vector) > MAX_WS_STATE_VECTOR_BYTES:
        return None
    try:
        dec = pycrdt.Decoder(state_vector)
        num_clients = dec.read_var_uint()
        if num_clients == 0:
            return 0 if dec.length == 0 and dec.i0 == len(state_vector) else None
        if num_clients != 1:
            return None
        cid = dec.read_var_uint()
        clock = dec.read_var_uint()
        if dec.length != 0 or dec.i0 != len(state_vector) or cid != SERVER_CRDT_CLIENT_ID or clock < 0:
            return None
        return int(clock)
    except Exception:
        return None


def compute_state_vector_diff_from_snapshot(
    *,
    current_snapshot: bytes,
    doc_epoch: int,
    doc_base_version: int,
    doc_seq: int,
    client_epoch: int,
    client_base_version: int,
    client_seq: int,
    client_state_vector: bytes,
    window_update_count: int,
    window_min_seq: int | None,
) -> tuple[bytes | None, str | None]:
    """在同 epoch 且压实窗口连续有效时，直接基于已鉴权的当前洁净文档快照计算 State Vector 差分。

    安全与收敛保证：
    - 绝不回放历史 AnalysisCanvasCrdtUpdate 表中的旧帧，仅从当前已鉴权且经 GC 的洁净 auth_doc 导出差分；
    - 跨正式基线/跨 epoch、超出保留窗口、历史因删源/压实出现断层、或状态向量非法/时钟不符时，
      统一返回 (None, fallback_reason)，交由调用方回退下发 0x01 全量洁净快照。
    """
    if client_epoch != doc_epoch or client_base_version != doc_base_version:
        return None, "epoch_or_baseline_mismatch"
    if client_seq < 0 or client_seq > doc_seq:
        return None, "vector_mismatch"
    missing_steps = doc_seq - client_seq
    if missing_steps > CRDT_UPDATE_RETENTION_WINDOW:
        return None, "out_of_compaction_window"
    if missing_steps > 0 and (window_update_count != missing_steps or window_min_seq != client_seq + 1):
        return None, "history_gap_or_purged"

    client_clock = _parse_single_writer_state_vector(client_state_vector)
    if client_clock is None:
        return None, "invalid_state_vector"

    auth_doc = create_crdt_doc(client_id=SERVER_CRDT_CLIENT_ID)
    try:
        auth_doc.apply_update(current_snapshot)
        server_clock = _parse_single_writer_state_vector(auth_doc.get_state())
    except Exception:
        return None, "corrupted_snapshot"
    if server_clock is None or client_clock > server_clock:
        return None, "vector_mismatch"
    if missing_steps == 0 and client_clock != server_clock:
        return None, "vector_mismatch"
    if missing_steps > 0 and client_clock == server_clock:
        return None, "vector_mismatch"

    try:
        diff_bytes = b"" if missing_steps == 0 else auth_doc.get_update(client_state_vector)
    except Exception:
        return None, "invalid_state_vector"
    return diff_bytes, None


# ---------------------------------------------------------------------------
# 客户端 Awareness 校验模型（绝不信任客户端传入的身份/权限/名称/颜色）
# ---------------------------------------------------------------------------


class _ClientCursorPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    x: float
    y: float

    def clean(self) -> dict[str, float]:
        if not (math.isfinite(self.x) and math.isfinite(self.y)):
            raise ValueError("光标坐标必须为有限数值")
        if abs(self.x) > 200_000.0 or abs(self.y) > 200_000.0:
            raise ValueError("光标坐标超出画布允许边界")
        return {"x": round(float(self.x), 2), "y": round(float(self.y), 2)}


class _ClientAwarenessMessage(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["awareness"]
    cursor: _ClientCursorPayload | None = None
    selected_node_id: str | None = Field(default=None, max_length=64)
    dragging_node_id: str | None = Field(default=None, max_length=64)

    def validated_node_id(self, raw: str | None) -> str | None:
        if raw is None:
            return None
        clean = raw.strip()
        if not clean:
            return None
        if not _NODE_ID_RE.match(clean):
            raise ValueError("节点标识格式无效")
        return clean


# ---------------------------------------------------------------------------
# 服务端洁净室 CRDT 引擎（纯逻辑，零 DB 依赖，便于单测验证全部安全与合并边界）
# ---------------------------------------------------------------------------


class CrdtValidationError(Exception):
    """洁净室校验失败异常（携带稳定机器错误码与面向用户的中文提示）。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True, slots=True)
class CanonicalCanvasDraft:
    """经洁净室严格校验与归一化后的画布草稿六大白名单根映射。"""

    nodes: dict[str, str]
    positions: dict[str, str]
    edges: dict[str, str]
    groups: dict[str, str]
    parameters: dict[str, str]
    meta: dict[str, str]
    dataset_ids: frozenset[UUID]
    rule_set_ids: frozenset[UUID]
    python_node_digests: dict[str, str]

    def root_maps(self) -> dict[str, dict[str, str]]:
        return {
            "nodes": self.nodes,
            "positions": self.positions,
            "edges": self.edges,
            "groups": self.groups,
            "parameters": self.parameters,
            "meta": self.meta,
        }

    def to_definition_and_parameters(self) -> tuple[str, dict[str, Any], list[dict[str, Any]]]:
        """还原为标准可保存/可渲染的 (name, definition_dict, parameters_list)。"""
        nodes_list = [json.loads(self.nodes[nid]) for nid in sorted(self.nodes)]
        parsed_edges = [json.loads(self.edges[eid]) for eid in sorted(self.edges)]
        parsed_edges.sort(key=lambda e: (str(e["target"]), str(e["target_port"]), int(e["ordinal"]), str(e["id"])))
        positions_map = {nid: json.loads(self.positions[nid]) for nid in sorted(self.positions)}
        groups_list = [json.loads(self.groups[gid]) for gid in sorted(self.groups)]
        params_list = [json.loads(self.parameters[pname]) for pname in sorted(self.parameters)]
        definition = {
            "schema_version": 2,
            "nodes": nodes_list,
            "edges": parsed_edges,
            "positions": positions_map,
            "groups": groups_list,
        }
        return self.meta["name"], definition, params_list


@dataclass(frozen=True, slots=True)
class CleanRoomApplyResult:
    """洁净室应用单个客户端增量帧后的权威结果。"""

    changed: bool
    clean_update: bytes
    new_snapshot: bytes
    new_state_vector: bytes
    before_draft: CanonicalCanvasDraft
    after_draft: CanonicalCanvasDraft
    added_dataset_ids: frozenset[UUID]


def create_crdt_doc(*, client_id: int = SERVER_CRDT_CLIENT_ID) -> pycrdt.Doc:
    """创建仅注册 6 个白名单根 Map 的 pycrdt.Doc。"""
    doc = pycrdt.Doc(client_id=client_id)
    for root_name in ALLOWED_CRDT_ROOTS:
        doc[root_name] = pycrdt.Map()
    return doc


def _subflow_has_embedded_python(raw_config: Mapping[str, Any]) -> bool:
    steps = raw_config.get("steps")
    if not isinstance(steps, list):
        return False
    stack: list[object] = list(steps)
    while stack:
        item = stack.pop()
        if not isinstance(item, Mapping):
            continue
        if item.get("type") == "python":
            return True
        nested = item.get("config")
        if isinstance(nested, Mapping) and isinstance(nested.get("steps"), list):
            stack.extend(nested["steps"])
    return False


_MAX_SUBFLOW_RULE_DEPTH: Final[int] = 16


def _extract_rule_set_ids_from_nodes(nodes: Sequence[Any], *, depth: int = 0) -> set[UUID]:
    """递归提取节点（含嵌套子流程 steps / definition.nodes）引用的全部标准化规则集编号。"""
    if depth > _MAX_SUBFLOW_RULE_DEPTH:
        raise CrdtValidationError("validation_failed", f"子流程嵌套层级超过上限（最多 {_MAX_SUBFLOW_RULE_DEPTH} 层）")
    collected: set[UUID] = set()
    for node in nodes:
        if not isinstance(node, Mapping):
            continue
        node_type = node.get("type")
        cfg = node.get("config")
        if not isinstance(cfg, Mapping):
            continue
        if node_type == "standardize":
            raw_id = cfg.get("rule_set_id")
            if raw_id not in (None, ""):
                try:
                    collected.add(UUID(str(raw_id)))
                except ValueError as exc:
                    raise CrdtValidationError("validation_failed", "标准化节点的 rule_set_id 格式无效") from exc
        elif node_type == "subflow":
            steps = cfg.get("steps")
            if isinstance(steps, Sequence) and not isinstance(steps, (str, bytes)):
                collected.update(_extract_rule_set_ids_from_nodes(steps, depth=depth + 1))
            sub_def = cfg.get("definition")
            if isinstance(sub_def, Mapping):
                sub_nodes = sub_def.get("nodes")
                if isinstance(sub_nodes, Sequence) and not isinstance(sub_nodes, (str, bytes)):
                    collected.update(_extract_rule_set_ids_from_nodes(sub_nodes, depth=depth + 1))
    return collected


def _extract_rule_set_ids_from_definition(definition: Mapping[str, Any] | None) -> frozenset[UUID]:
    if not isinstance(definition, Mapping):
        return frozenset()
    raw_nodes = definition.get("nodes")
    if not isinstance(raw_nodes, Sequence) or isinstance(raw_nodes, (str, bytes)):
        return frozenset()
    return frozenset(_extract_rule_set_ids_from_nodes(raw_nodes))


def _canonicalize_from_raw_definition(
    *,
    definition: Mapping[str, Any],
    parameters: Sequence[Mapping[str, Any]],
    name: str,
) -> CanonicalCanvasDraft:
    """将画布正式定义或草稿结构归一化为六大白名单根映射并做全量严格校验。"""
    clean_name_raw = name.strip() if isinstance(name, str) else ""
    try:
        clean_name = _NAME_ADAPTER.validate_python(clean_name_raw)
    except ValidationError as exc:
        raise CrdtValidationError("validation_failed", "画布名称无效") from exc

    raw_nodes = definition.get("nodes")
    raw_edges = definition.get("edges")
    raw_positions = definition.get("positions")
    raw_groups = definition.get("groups")
    if not isinstance(raw_nodes, list):
        raise CrdtValidationError("validation_failed", "画布节点列表格式无效")
    if raw_edges is None:
        raw_edges = []
    if not isinstance(raw_edges, list):
        raise CrdtValidationError("validation_failed", "画布连线列表格式无效")
    if raw_positions is None:
        raw_positions = {}
    if not isinstance(raw_positions, Mapping):
        raise CrdtValidationError("validation_failed", "画布节点坐标映射格式无效")
    if raw_groups is None:
        raw_groups = []
    if not isinstance(raw_groups, list):
        raise CrdtValidationError("validation_failed", "画布节点分组列表格式无效")

    nodes_map: dict[str, dict[str, Any]] = {}
    for item in raw_nodes:
        if not isinstance(item, Mapping):
            raise CrdtValidationError("validation_failed", "画布节点结构无效")
        nid = item.get("id")
        if not isinstance(nid, str) or not nid:
            raise CrdtValidationError("validation_failed", "画布节点缺少有效编号")
        if nid in nodes_map:
            raise CrdtValidationError("validation_failed", f"画布节点编号重复：{nid}")
        nodes_map[nid] = dict(item)

    edges_map: dict[str, dict[str, Any]] = {}
    for item in raw_edges:
        if not isinstance(item, Mapping):
            raise CrdtValidationError("validation_failed", "画布连线结构无效")
        eid = item.get("id")
        if not isinstance(eid, str) or not eid:
            raise CrdtValidationError("validation_failed", "画布连线缺少有效编号")
        if eid in edges_map:
            raise CrdtValidationError("validation_failed", f"画布连线编号重复：{eid}")
        edges_map[eid] = dict(item)

    positions_map: dict[str, dict[str, Any]] = {}
    for nid, pos in raw_positions.items():
        if isinstance(nid, str) and isinstance(pos, Mapping):
            positions_map[nid] = dict(pos)

    groups_map: dict[str, dict[str, Any]] = {}
    for item in raw_groups:
        if not isinstance(item, Mapping):
            raise CrdtValidationError("validation_failed", "画布分组结构无效")
        gid = item.get("id")
        if not isinstance(gid, str) or not gid:
            raise CrdtValidationError("validation_failed", "画布分组缺少有效编号")
        groups_map[gid] = dict(item)

    params_map: dict[str, dict[str, Any]] = {}
    for item in parameters:
        if not isinstance(item, Mapping):
            raise CrdtValidationError("validation_failed", "配方参数结构无效")
        pname = item.get("name")
        if not isinstance(pname, str) or not pname:
            raise CrdtValidationError("validation_failed", "配方参数缺少有效名称")
        params_map[pname] = dict(item)

    return _validate_canonical_maps(
        raw_nodes=nodes_map,
        raw_positions=positions_map,
        raw_edges=edges_map,
        raw_groups=groups_map,
        raw_parameters=params_map,
        raw_meta={"schema_version": "2", "name": clean_name},
    )


def _validate_canonical_maps(
    *,
    raw_nodes: Mapping[str, Any],
    raw_positions: Mapping[str, Any],
    raw_edges: Mapping[str, Any],
    raw_groups: Mapping[str, Any],
    raw_parameters: Mapping[str, Any],
    raw_meta: Mapping[str, Any],
) -> CanonicalCanvasDraft:
    """对 6 个白名单根映射执行严格 DraftPlan / NodeSpec / 禁入样本行 / 依赖提取校验。"""
    if len(raw_nodes) > 64:
        raise CrdtValidationError("validation_failed", "画布节点数量不能超过 64 个")
    if len(raw_edges) > 128:
        raise CrdtValidationError("validation_failed", "画布连线数量不能超过 128 条")
    if len(raw_groups) > 32:
        raise CrdtValidationError("validation_failed", "画布分组数量不能超过 32 个")
    if len(raw_parameters) > 32:
        raise CrdtValidationError("validation_failed", "配方参数数量不能超过 32 个")

    # 1. meta 白名单校验（仅允许 schema_version 与 name）
    unknown_meta_keys = set(raw_meta) - ALLOWED_META_KEYS
    if unknown_meta_keys:
        raise CrdtValidationError("validation_failed", "画布元数据包含未允许字段")
    schema_ver = raw_meta.get("schema_version")
    if str(schema_ver) != "2":
        raise CrdtValidationError("validation_failed", "仅支持 schema_version=2 的画布结构")
    raw_name = raw_meta.get("name")
    if not isinstance(raw_name, str):
        raise CrdtValidationError("validation_failed", "画布名称必须为字符串")
    try:
        validated_name = _NAME_ADAPTER.validate_python(raw_name.strip())
    except ValidationError as exc:
        raise CrdtValidationError("validation_failed", "画布名称不符合长度或字符规范") from exc
    clean_meta = {"schema_version": "2", "name": validated_name}

    # 2. nodes 逐项校验
    validated_nodes_dicts: list[dict[str, Any]] = []
    clean_nodes: dict[str, str] = {}
    dataset_ids: set[UUID] = set()
    python_node_digests: dict[str, str] = {}

    for key in sorted(raw_nodes):
        val = raw_nodes[key]
        if not isinstance(val, Mapping):
            raise CrdtValidationError("validation_failed", f"节点 {key} 内容必须为 JSON 对象")
        try:
            node = dto.DraftNode.model_validate(val)
        except ValidationError as exc:
            raise CrdtValidationError("validation_failed", f"节点 {key} 结构或配置不符合画布草稿规范") from exc
        if node.id != key:
            raise CrdtValidationError("validation_failed", f"节点键 {key} 与节点内 id={node.id} 不一致")
        if node.type not in ALLOWED_NODE_TYPES:
            raise CrdtValidationError("validation_failed", f"节点 {key} 使用了未注册节点类型 {node.type}")
        if node.type == "excel":
            if any(k in _FORBIDDEN_EXCEL_DATA_KEYS for k in node.config):
                raise CrdtValidationError("validation_failed", "临时 Excel 节点严禁在协同草稿中携带业务样本或令牌")
        elif node.type == "subflow":
            if _subflow_has_embedded_python(node.config):
                raise CrdtValidationError("validation_failed", "子流程禁止内嵌 Python 节点")
        elif node.type == "dataset":
            raw_ds_id = node.config.get("dataset_id")
            if raw_ds_id not in (None, ""):
                try:
                    dataset_ids.add(UUID(str(raw_ds_id)))
                except ValueError as exc:
                    raise CrdtValidationError("validation_failed", f"数据集节点 {key} 的 dataset_id 格式无效") from exc
        elif node.type == "python":
            raw_code = node.config.get("code", "")
            if not isinstance(raw_code, str) or len(raw_code) > 12_000:
                raise CrdtValidationError("validation_failed", f"Python 节点 {key} 代码格式无效或超长")
            python_node_digests[node.id] = digest(raw_code)

        dumped = node.model_dump(mode="json")
        validated_nodes_dicts.append(dumped)
        clean_nodes[node.id] = _canonical_json(dumped)

    live_node_ids = set(clean_nodes)

    # 3. positions 校验（自动裁掉已并发删除节点的孤儿坐标，确保并发拖拽+删节点无冲突收敛）
    validated_positions_dicts: dict[str, dict[str, Any]] = {}
    clean_positions: dict[str, str] = {}
    for key in sorted(raw_positions):
        if key not in live_node_ids:
            continue
        val = raw_positions[key]
        if not isinstance(val, Mapping):
            raise CrdtValidationError("validation_failed", f"节点 {key} 坐标格式无效")
        try:
            pos = Position.model_validate(val)
        except ValidationError as exc:
            raise CrdtValidationError("validation_failed", f"节点 {key} 坐标超出允许边界或非整数") from exc
        dumped_pos = pos.model_dump(mode="json")
        validated_positions_dicts[key] = dumped_pos
        clean_positions[key] = _canonical_json(dumped_pos)

    # 4. edges 校验（自动裁掉端点已被并发删除的孤儿连线，保持拓扑合法与收敛）
    validated_edges_dicts: list[dict[str, Any]] = []
    clean_edges: dict[str, str] = {}
    for key in sorted(raw_edges):
        val = raw_edges[key]
        if not isinstance(val, Mapping):
            raise CrdtValidationError("validation_failed", f"连线 {key} 结构无效")
        try:
            edge = Edge.model_validate(val)
        except ValidationError as exc:
            raise CrdtValidationError("validation_failed", f"连线 {key} 字段不符合规范") from exc
        if edge.id != key:
            raise CrdtValidationError("validation_failed", f"连线键 {key} 与连线内 id={edge.id} 不一致")
        if edge.source not in live_node_ids or edge.target not in live_node_ids:
            continue
        dumped_edge = edge.model_dump(mode="json")
        validated_edges_dicts.append(dumped_edge)
        clean_edges[edge.id] = _canonical_json(dumped_edge)

    # 5. groups 校验（仅保留仍存在的节点引用）
    validated_groups_dicts: list[dict[str, Any]] = []
    clean_groups: dict[str, str] = {}
    for key in sorted(raw_groups):
        val = raw_groups[key]
        if not isinstance(val, Mapping):
            raise CrdtValidationError("validation_failed", f"分组 {key} 结构无效")
        try:
            group = NodeGroup.model_validate(val)
        except ValidationError as exc:
            raise CrdtValidationError("validation_failed", f"分组 {key} 字段不符合规范") from exc
        if group.id != key:
            raise CrdtValidationError("validation_failed", f"分组键 {key} 与分组内 id={group.id} 不一致")
        filtered_nids = [nid for nid in group.node_ids if nid in live_node_ids]
        clean_group = group.model_copy(update={"node_ids": filtered_nids})
        dumped_group = clean_group.model_dump(mode="json")
        validated_groups_dicts.append(dumped_group)
        clean_groups[clean_group.id] = _canonical_json(dumped_group)

    # 6. parameters 校验（含防 PII 常量与控制字符校验）
    clean_parameters: dict[str, str] = {}
    for key in sorted(raw_parameters):
        val = raw_parameters[key]
        if not isinstance(val, Mapping):
            raise CrdtValidationError("validation_failed", f"参数 {key} 结构无效")
        try:
            param = Parameter.model_validate(val)
        except ValidationError as exc:
            raise CrdtValidationError("validation_failed", f"参数 {key} 不符合配方参数安全规范") from exc
        if param.name != key:
            raise CrdtValidationError("validation_failed", f"参数键 {key} 与参数内 name={param.name} 不一致")
        clean_parameters[param.name] = _canonical_json(param.model_dump(mode="json"))

    # 7. 整图 DraftPlan 兜底校验（执行 GraphFields.limits 嵌套深度与单节点字节上限检查）
    full_def = {
        "schema_version": 2,
        "nodes": validated_nodes_dicts,
        "edges": validated_edges_dicts,
        "positions": validated_positions_dicts,
        "groups": validated_groups_dicts,
    }
    try:
        dto.DraftPlan.model_validate(full_def)
    except ValidationError as exc:
        raise CrdtValidationError("validation_failed", "画布草稿超出节点配置深度、字节或数量安全上限") from exc

    rule_set_ids = frozenset(_extract_rule_set_ids_from_nodes(validated_nodes_dicts))

    return CanonicalCanvasDraft(
        nodes=clean_nodes,
        positions=clean_positions,
        edges=clean_edges,
        groups=clean_groups,
        parameters=clean_parameters,
        meta=clean_meta,
        dataset_ids=frozenset(dataset_ids),
        rule_set_ids=rule_set_ids,
        python_node_digests=python_node_digests,
    )


def _read_json_map_from_doc(doc: pycrdt.Doc, root_name: str, *, expect_json_object: bool) -> dict[str, Any]:
    raw_root = doc[root_name]
    if not isinstance(raw_root, pycrdt.Map):
        raise CrdtValidationError("invalid_crdt_frame", f"白名单根对象 {root_name} 类型无效")
    result: dict[str, Any] = {}
    for raw_k, raw_v in dict(raw_root).items():
        if not isinstance(raw_k, str):
            raise CrdtValidationError("invalid_crdt_frame", f"根对象 {root_name} 存在非字符串键")
        if expect_json_object:
            if not isinstance(raw_v, str):
                raise CrdtValidationError("invalid_crdt_frame", f"根对象 {root_name}[{raw_k}] 必须为 JSON 字符串")
            try:
                parsed = json.loads(raw_v)
            except ValueError as exc:
                raise CrdtValidationError("invalid_crdt_frame", f"根对象 {root_name}[{raw_k}] JSON 解析失败") from exc
            if not isinstance(parsed, dict):
                raise CrdtValidationError("invalid_crdt_frame", f"根对象 {root_name}[{raw_k}] 必须为 JSON 对象")
            result[raw_k] = parsed
        else:
            if not isinstance(raw_v, str):
                raise CrdtValidationError("invalid_crdt_frame", f"元数据 {raw_k} 必须为字符串")
            result[raw_k] = raw_v
    return result


def extract_canonical_draft(doc: pycrdt.Doc) -> CanonicalCanvasDraft:
    """仅从 pycrdt.Doc 的 6 个白名单根对象读取当前存活态并执行严格校验（完全无视任何隐藏根与历史墓碑）。"""
    raw_nodes = _read_json_map_from_doc(doc, "nodes", expect_json_object=True)
    raw_positions = _read_json_map_from_doc(doc, "positions", expect_json_object=True)
    raw_edges = _read_json_map_from_doc(doc, "edges", expect_json_object=True)
    raw_groups = _read_json_map_from_doc(doc, "groups", expect_json_object=True)
    raw_parameters = _read_json_map_from_doc(doc, "parameters", expect_json_object=True)
    raw_meta = _read_json_map_from_doc(doc, "meta", expect_json_object=False)
    return _validate_canonical_maps(
        raw_nodes=raw_nodes,
        raw_positions=raw_positions,
        raw_edges=raw_edges,
        raw_groups=raw_groups,
        raw_parameters=raw_parameters,
        raw_meta=raw_meta,
    )


def build_authoritative_snapshot(
    *,
    definition: Mapping[str, Any],
    parameters: Sequence[Mapping[str, Any]],
    name: str,
) -> tuple[bytes, bytes, CanonicalCanvasDraft]:
    """根据正式画布定义构造洁净权威 pycrdt.Doc 快照与状态向量。"""
    canonical = _canonicalize_from_raw_definition(definition=definition, parameters=parameters, name=name)
    doc = create_crdt_doc(client_id=SERVER_CRDT_CLIENT_ID)
    with doc.transaction():
        for root_name, entries in canonical.root_maps().items():
            target_map = doc[root_name]
            for k, v in entries.items():
                target_map[k] = v
    snapshot_bytes = doc.get_update()
    state_vector = doc.get_state()
    if len(snapshot_bytes) > MAX_WS_SNAPSHOT_BYTES or len(state_vector) > MAX_WS_STATE_VECTOR_BYTES:
        raise CrdtValidationError("payload_too_large", "画布协同文档快照超出存储上限")
    return snapshot_bytes, state_vector, canonical


def extract_draft_from_snapshot(snapshot_bytes: bytes) -> CanonicalCanvasDraft:
    """从已持久化的权威快照字节反序列化经校验的画布草稿。"""
    doc = create_crdt_doc(client_id=SERVER_CRDT_CLIENT_ID)
    doc.apply_update(snapshot_bytes)
    return extract_canonical_draft(doc)


def apply_client_update_clean_room(
    *,
    current_snapshot: bytes,
    raw_client_update: bytes,
    can_author_python: bool,
    check_pii_constants: bool = True,
    verified_ref_ids: set[UUID] | None = None,
) -> CleanRoomApplyResult:
    """洁净室应用客户端增量帧：沙箱校验 -> 仅提取白名单字段差异 -> 权威服务端 Doc 重编码。

    安全保证：
    - 绝不将客户端原始二进制直接写入 auth_doc、数据库或广播给其他协作者；
    - 任何客户端夹带的隐藏根、历史删除墓碑、未满足依赖待定更新均留在丢弃的沙箱内，零字节流出。
    """
    if not raw_client_update or len(raw_client_update) > MAX_WS_UPDATE_BYTES:
        raise CrdtValidationError("payload_too_large", "协同增量帧为空或超出 256 KiB 上限")

    auth_doc = create_crdt_doc(client_id=SERVER_CRDT_CLIENT_ID)
    try:
        auth_doc.apply_update(current_snapshot)
    except Exception as exc:
        raise CrdtValidationError("corrupted_snapshot", "服务端协同快照损坏") from exc
    before_draft = extract_canonical_draft(auth_doc)

    # 一次性临时沙箱：应用完毕并核对无未满足前置依赖后提取白名单存活值并立即丢弃
    sandbox = create_crdt_doc(client_id=1)
    try:
        sandbox.apply_update(current_snapshot)
        sandbox.apply_update(raw_client_update)
        remaining_after = pycrdt.get_update(raw_client_update, sandbox.get_state())
        unapplied_clients = pycrdt.Decoder(remaining_after).read_var_uint()
    except Exception as exc:
        raise CrdtValidationError("invalid_crdt_frame", "客户端协同增量帧二进制格式无效") from exc

    if unapplied_clients > 0:
        raise CrdtValidationError(
            "unsatisfied_dependency",
            "协同增量帧缺少前置时钟依赖，请先同步最新权威快照后重试",
        )

    after_draft = extract_canonical_draft(sandbox)

    # 同步草稿沿用 check_constants 个人信息常量防护（含节点别名、画布名称、参数默认值与配置常量）
    if check_pii_constants:
        after_name, after_def, after_params_raw = after_draft.to_definition_and_parameters()
        try:
            check_constants(
                dto.DraftPlan.model_validate(after_def),
                [Parameter.model_validate(p) for p in after_params_raw],
                after_name,
                verified_ref_ids=verified_ref_ids,
            )
        except AppError as exc:
            raise CrdtValidationError("pii_constant_forbidden", exc.message) from exc

    # 校验 Python 节点修改权限（与 save_draft 保持严格一致）
    if after_draft.python_node_digests != before_draft.python_node_digests and not can_author_python:
        raise CrdtValidationError("python_author_required", "新增或修改 Python 节点需要 Python 编排权限")

    before_roots = before_draft.root_maps()
    after_roots = after_draft.root_maps()

    has_diff = False
    sv_before = auth_doc.get_state()
    with auth_doc.transaction():
        for root_name in ALLOWED_CRDT_ROOTS:
            old_map = before_roots[root_name]
            new_map = after_roots[root_name]
            target_map = auth_doc[root_name]
            for del_key in sorted(set(old_map) - set(new_map)):
                del target_map[del_key]
                has_diff = True
            for set_key in sorted(new_map):
                new_val = new_map[set_key]
                if old_map.get(set_key) != new_val:
                    target_map[set_key] = new_val
                    has_diff = True

    if not has_diff:
        return CleanRoomApplyResult(
            changed=False,
            clean_update=b"",
            new_snapshot=current_snapshot,
            new_state_vector=sv_before,
            before_draft=before_draft,
            after_draft=before_draft,
            added_dataset_ids=frozenset(),
        )

    clean_update = auth_doc.get_update(sv_before)
    new_snapshot = auth_doc.get_update()
    new_state_vector = auth_doc.get_state()

    if len(clean_update) > MAX_WS_UPDATE_BYTES:
        raise CrdtValidationError("payload_too_large", "重编码后的协同增量帧超出 256 KiB 上限")
    if len(new_snapshot) > MAX_WS_SNAPSHOT_BYTES or len(new_state_vector) > MAX_WS_STATE_VECTOR_BYTES:
        raise CrdtValidationError("payload_too_large", "画布协同文档快照超出存储上限")

    return CleanRoomApplyResult(
        changed=True,
        clean_update=clean_update,
        new_snapshot=new_snapshot,
        new_state_vector=new_state_vector,
        before_draft=before_draft,
        after_draft=after_draft,
        added_dataset_ids=after_draft.dataset_ids - before_draft.dataset_ids,
    )


# ---------------------------------------------------------------------------
# 数据库持久化、基线推进与跨实例 PG NOTIFY 辅助
# ---------------------------------------------------------------------------


def _require_collab_employee(ctx: TenantContext) -> tuple[UUID, UUID]:
    if ctx.is_support_session or ctx.is_service_account or ctx.employee_id is None:
        raise AppError(ErrorCode.PERMISSION_DENIED, "画布实时协同仅供本租户员工使用")
    account_id = ctx.require_human_account_id("画布实时协同仅供员工使用")
    return account_id, ctx.employee_id


async def ensure_crdt_doc_locked(
    db: AsyncSession,
    canvas: AnalysisCanvas,
    *,
    now: datetime,
) -> tuple[AnalysisCanvasCrdtDoc, CanonicalCanvasDraft]:
    """按并发安全模式（ON CONFLICT DO NOTHING + FOR UPDATE）加载或初始化画布 CRDT 文档行。"""
    init_snap, init_sv, init_draft = build_authoritative_snapshot(
        definition=canvas.definition,
        parameters=canvas.parameters or [],
        name=canvas.name,
    )
    await db.execute(
        pg_insert(AnalysisCanvasCrdtDoc)
        .values(
            canvas_id=canvas.id,
            base_version=int(canvas.version),
            epoch=1,
            snapshot_bytes=init_snap,
            state_vector=init_sv,
            last_seq=0,
            updated_at=now,
        )
        .on_conflict_do_nothing(index_elements=["canvas_id"])
    )
    doc_row = (
        await db.execute(
            sa.select(AnalysisCanvasCrdtDoc)
            .where(AnalysisCanvasCrdtDoc.canvas_id == canvas.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one()

    if int(doc_row.base_version) < int(canvas.version):
        # 正式版本已前进，重建洁净基线快照并推进代次
        doc_row.base_version = int(canvas.version)
        doc_row.epoch = int(doc_row.epoch) + 1
        doc_row.last_seq = int(doc_row.last_seq) + 1
        doc_row.snapshot_bytes = init_snap
        doc_row.state_vector = init_sv
        doc_row.updated_at = now
        await db.execute(sa.delete(AnalysisCanvasCrdtUpdate).where(AnalysisCanvasCrdtUpdate.canvas_id == canvas.id))
        await db.flush()
        return doc_row, init_draft

    return doc_row, extract_draft_from_snapshot(doc_row.snapshot_bytes)


async def has_unpublished_crdt_edits_locked(
    db: AsyncSession,
    canvas: AnalysisCanvas,
) -> bool:
    """在已锁画布事务内锁读协同文档，判断是否存在尚未发布至正式画布的在线协同草稿改动（BL-056 防丢草稿）。"""
    doc_row = (
        await db.execute(
            sa.select(AnalysisCanvasCrdtDoc)
            .where(AnalysisCanvasCrdtDoc.canvas_id == canvas.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if doc_row is None:
        return False
    try:
        live_draft = extract_draft_from_snapshot(doc_row.snapshot_bytes)
        _snap, _sv, formal_draft = build_authoritative_snapshot(
            definition=canvas.definition,
            parameters=canvas.parameters or [],
            name=canvas.name,
        )
    except Exception:
        # 协同文档状态不可解析时保守视为存在未发布改动，拒绝静默重置。
        return True
    if live_draft.root_maps() != formal_draft.root_maps():
        return True
    has_uncompacted_updates = (
        await db.scalar(
            sa.select(AnalysisCanvasCrdtUpdate.seq).where(AnalysisCanvasCrdtUpdate.canvas_id == canvas.id).limit(1)
        )
        is not None
    )
    return has_uncompacted_updates and int(doc_row.base_version) != int(canvas.version)


async def advance_canvas_crdt_baseline_in_tx(
    db: AsyncSession,
    canvas: AnalysisCanvas,
    *,
    now: datetime,
) -> tuple[int, int] | None:
    """在正式保存/回滚/三方合并/签章同一租户事务内推进画布 CRDT 基线与代次（若已初始化协同文档）。"""
    doc_row = (
        await db.execute(
            sa.select(AnalysisCanvasCrdtDoc)
            .where(AnalysisCanvasCrdtDoc.canvas_id == canvas.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if doc_row is None:
        return None
    snap, sv, _draft = build_authoritative_snapshot(
        definition=canvas.definition,
        parameters=canvas.parameters or [],
        name=canvas.name,
    )
    doc_row.base_version = int(canvas.version)
    doc_row.epoch = int(doc_row.epoch) + 1
    doc_row.last_seq = int(doc_row.last_seq) + 1
    doc_row.snapshot_bytes = snap
    doc_row.state_vector = sv
    doc_row.updated_at = now
    await db.execute(sa.delete(AnalysisCanvasCrdtUpdate).where(AnalysisCanvasCrdtUpdate.canvas_id == canvas.id))
    await db.flush()
    return int(doc_row.epoch), int(doc_row.base_version)


async def emit_canvas_crdt_notify(
    platform_target: AsyncEngine | AsyncSession | None,
    payload: Mapping[str, Any],
) -> None:
    """在业务事务提交后向平台库 canvas_crdt_event 频道发送轻量跨实例通知（<= 2048 字节，无业务数据）。"""
    if platform_target is None:
        return
    encoded = json.dumps(dict(payload), ensure_ascii=False, separators=(",", ":"))
    if len(encoded.encode("utf-8")) > MAX_NOTIFY_PAYLOAD_BYTES:
        raise ValueError(f"canvas_crdt_event NOTIFY 载荷超过 {MAX_NOTIFY_PAYLOAD_BYTES} 字节上限")
    try:
        if isinstance(platform_target, AsyncEngine):
            async with platform_target.begin() as conn:
                await conn.execute(
                    sa.text("SELECT pg_notify(:channel, :payload)"),
                    {"channel": CANVAS_CRDT_CHANNEL, "payload": encoded},
                )
            return

        bind = platform_target.bind
        if isinstance(bind, AsyncEngine):
            async with bind.begin() as conn:
                await conn.execute(
                    sa.text("SELECT pg_notify(:channel, :payload)"),
                    {"channel": CANVAS_CRDT_CHANNEL, "payload": encoded},
                )
        else:
            await platform_target.execute(
                sa.text("SELECT pg_notify(:channel, :payload)"),
                {"channel": CANVAS_CRDT_CHANNEL, "payload": encoded},
            )
            await platform_target.commit()
    except Exception as exc:
        logger.warning(
            "发送 canvas_crdt_event 跨实例通知失败（将由连接中心周期校准收敛）",
            extra={"event_kind": str(payload.get("k", "")), "error_type": type(exc).__name__},
        )


async def notify_canvas_crdt_baseline_changed(
    platform_target: AsyncEngine | AsyncSession | None,
    *,
    tenant_id: UUID,
    canvas_id: UUID,
    epoch: int,
    base_version: int,
    reason: Literal["saved", "rolled_back", "merged", "confirmed", "owner_transferred"],
) -> None:
    await emit_canvas_crdt_notify(
        platform_target,
        {
            "k": "base",
            "t": str(tenant_id),
            "c": str(canvas_id),
            "e": int(epoch),
            "v": int(base_version),
            "r": reason,
        },
    )


async def notify_canvas_crdt_deleted(
    platform_target: AsyncEngine | AsyncSession | None,
    *,
    tenant_id: UUID,
    canvas_id: UUID,
) -> None:
    await emit_canvas_crdt_notify(
        platform_target,
        {"k": "del", "t": str(tenant_id), "c": str(canvas_id)},
    )


async def notify_canvas_crdt_recheck(
    platform_target: AsyncEngine | AsyncSession | None,
    *,
    tenant_id: UUID,
    canvas_id: UUID | None = None,
) -> None:
    if canvas_id is not None:
        await emit_canvas_crdt_notify(
            platform_target,
            {"k": "rc", "t": str(tenant_id), "c": str(canvas_id)},
        )
    else:
        await emit_canvas_crdt_notify(
            platform_target,
            {"k": "rt", "t": str(tenant_id)},
        )


async def _evaluate_canvas_collab_access(
    ctx: TenantContext,
    db: AsyncSession,
    canvas: AnalysisCanvas,
    *,
    extra_dataset_ids: Collection[UUID] = (),
    extra_rule_set_ids: Collection[UUID] = (),
) -> tuple[bool, bool, bool]:
    """统一核验画布协同可见性、编辑权、数据集与规则集依赖授权（严格与 GET /canvases/{id} 同口径）。

    同时核查正式画布与当前 CRDT 草稿的全部数据集及规则集依赖，拒绝无权或不存在的依赖。
    返回：(can_view, can_edit, can_author_python)
    """
    if not has_permission(ctx, ANALYSIS_CANVAS_READ):
        return False, False, False
    access = await canvas_access(ctx, db, canvas)
    if not access.can_view:
        return False, False, False
    required_ds = set(canvas.dataset_ids) | set(extra_dataset_ids)
    if await authorized_dependencies(ctx, db, required_ds, project_id=canvas.project_id) is None:
        return False, False, False
    try:
        formal_rules = _extract_rule_set_ids_from_definition(canvas.definition)
    except CrdtValidationError:
        return False, False, False
    required_rules = set(formal_rules) | set(extra_rule_set_ids)
    if not await _check_rule_sets_readable(ctx, db, required_rules):
        return False, False, False
    can_edit = bool(access.can_edit and has_permission(ctx, ANALYSIS_CANVAS_MANAGE))
    can_author_python = bool(can_edit and has_permission(ctx, ANALYSIS_PYTHON_AUTHOR))
    return True, can_edit, can_author_python


async def _check_rule_sets_readable(
    ctx: TenantContext,
    db: AsyncSession,
    rule_set_ids: Collection[UUID],
) -> bool:
    """核查引用的全部规则集均真实存在且当前用户有权读取（含私有项目规则集检查）。"""
    ids = set(rule_set_ids)
    if not ids:
        return True
    from app.auth.analysis_access import evaluate_project_access

    rows = list((await db.scalars(sa.select(AnalysisRuleSet).where(AnalysisRuleSet.id.in_(ids)))).all())
    if len(rows) != len(ids):
        return False
    for rs in rows:
        if rs.project_id is not None:
            proj = await evaluate_project_access(db, ctx=ctx, project_id=rs.project_id)
            if not proj.can_read:
                return False
    return True


async def _resolve_visible_peer_names(
    ctx: TenantContext,
    db: AsyncSession,
    employee_ids: Iterable[UUID],
) -> dict[UUID, str]:
    """按接收者员工通讯录权限范围解析协作者姓名：本人始终可见，跨范围人员统一脱敏为「协作者」。"""
    ids = {eid for eid in employee_ids if eid is not None}
    if not ids:
        return {}
    names: dict[UUID, str] = {}
    if ctx.employee_id in ids:
        own = await db.scalar(sa.select(Employee.display_name).where(Employee.id == ctx.employee_id))
        if own:
            names[ctx.employee_id] = own.strip()[:100] or "协作者"
    others = ids - set(names)
    if others and has_permission(ctx, USER_EMPLOYEE_READ):
        rows = (
            await db.execute(
                sa.select(Employee.id, Employee.display_name).where(
                    Employee.id.in_(others),
                    scope_filter_all(
                        ctx,
                        (USER_EMPLOYEE_READ,),
                        domain_column=Employee.primary_department_id,
                        owner_column=Employee.id,
                    ),
                )
            )
        ).all()
        for eid, dname in rows:
            names[eid] = dname.strip()[:100] if isinstance(dname, str) and dname.strip() else "协作者"
    return names


# ---------------------------------------------------------------------------
# 一次性 WebSocket 握手票据签发（HTTP POST）
# ---------------------------------------------------------------------------


async def issue_canvas_collab_ws_ticket(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    canvas_id: UUID,
    clock: UtcClock = utc_now,
) -> p4c.CanvasCollabWsTicketResponse:
    """为当前租户员工签发 30 秒一次性画布 CRDT 协同 WebSocket 握手票据。"""
    ctx = (await enter_tenant_write_guard(ctx, platform, db, required_permission=ANALYSIS_CANVAS_READ, clock=clock)).ctx
    account_id, employee_id = _require_collab_employee(ctx)
    if ctx.session_id is None or ctx.session_version is None:
        raise AppError(ErrorCode.AUTH_REQUIRED, "实时协同需要有效的人工登录会话")

    canvas = await db.get(AnalysisCanvas, canvas_id)
    if canvas is None:
        raise AppError(ErrorCode.NOT_FOUND, "画布不可用")

    now = read_clock(clock)
    doc_row, draft = await ensure_crdt_doc_locked(db, canvas, now=now)

    can_view, can_edit, _can_py = await _evaluate_canvas_collab_access(
        ctx,
        db,
        canvas,
        extra_dataset_ids=draft.dataset_ids,
        extra_rule_set_ids=draft.rule_set_ids,
    )
    if not can_view:
        raise AppError(ErrorCode.NOT_FOUND, "画布不可用")

    # 顺带清理该画布已过期票据，防止表膨胀
    await db.execute(
        sa.delete(AnalysisCanvasWsTicket).where(
            AnalysisCanvasWsTicket.canvas_id == canvas.id,
            AnalysisCanvasWsTicket.expires_at <= now,
        )
    )

    secret_part = secrets.token_urlsafe(32)
    ticket_hash = _hash_ticket_secret(secret_part)
    expires_at = now + timedelta(seconds=WS_TICKET_TTL_SECONDS)

    ticket_row = AnalysisCanvasWsTicket(
        id=uuid4(),
        ticket_hash=ticket_hash,
        canvas_id=canvas.id,
        account_id=account_id,
        employee_id=employee_id,
        session_id=ctx.session_id,
        session_version=int(ctx.session_version),
        base_version=int(doc_row.base_version),
        can_edit=can_edit,
        expires_at=expires_at,
        consumed_at=None,
        created_at=now,
    )
    db.add(ticket_row)
    base_version = int(doc_row.base_version)
    server_epoch = int(doc_row.epoch)
    await db.commit()

    return p4c.CanvasCollabWsTicketResponse(
        ticket=f"{ctx.tenant_id.hex}.{secret_part}",
        protocol=WS_SUBPROTOCOL,
        ws_path=f"/api/v1/tenant/analysis/canvases/{canvas_id}/collab/ws",
        expires_at=expires_at,
        base_version=base_version,
        server_epoch=server_epoch,
        can_edit=can_edit,
    )


# ---------------------------------------------------------------------------
# WebSocket 连接中心（CanvasCrdtHub）与跨实例 LISTEN/NOTIFY 协调
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class _PeerAwarenessEntry:
    connection_id: str
    account_id: UUID
    employee_id: UUID
    color: str
    can_edit: bool
    cursor: dict[str, float] | None = None
    selected_node_id: str | None = None
    dragging_node_id: str | None = None
    updated_at_mono: float = 0.0
    is_remote_instance: bool = False


@dataclass(slots=True)
class _WsClientConnection:
    connection_id: str
    tenant_id: UUID
    canvas_id: UUID
    account_id: UUID
    employee_id: UUID
    session_id: UUID
    session_version: int
    can_edit: bool
    can_author_python: bool
    color: str
    websocket: WebSocket
    visible_name_cache: dict[UUID, str] = field(default_factory=dict)
    send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    update_timestamps: deque[float] = field(default_factory=deque)
    awareness_timestamps: deque[float] = field(default_factory=deque)
    closed: bool = False

    def allow_update_rate(self, now_mono: float) -> bool:
        cutoff = now_mono - 1.0
        while self.update_timestamps and self.update_timestamps[0] < cutoff:
            self.update_timestamps.popleft()
        if len(self.update_timestamps) >= MAX_WS_UPDATES_PER_SECOND:
            return False
        self.update_timestamps.append(now_mono)
        return True

    def allow_awareness_rate(self, now_mono: float) -> bool:
        cutoff = now_mono - 1.0
        while self.awareness_timestamps and self.awareness_timestamps[0] < cutoff:
            self.awareness_timestamps.popleft()
        if len(self.awareness_timestamps) >= MAX_WS_AWARENESS_PER_SECOND:
            return False
        self.awareness_timestamps.append(now_mono)
        return True

    async def send_json_safe(self, payload: Mapping[str, Any]) -> bool:
        if self.closed:
            return False
        async with self.send_lock:
            if self.closed:
                return False
            try:
                await self.websocket.send_json(dict(payload))
                return True
            except Exception:
                self.closed = True
                return False

    async def send_bytes_safe(self, data: bytes) -> bool:
        if self.closed:
            return False
        async with self.send_lock:
            if self.closed:
                return False
            try:
                await self.websocket.send_bytes(data)
                return True
            except Exception:
                self.closed = True
                return False

    async def close_with_reason(self, *, code: int, reason: str, message: str) -> None:
        if self.closed:
            return
        async with self.send_lock:
            if self.closed:
                return
            self.closed = True
            with contextlib.suppress(Exception):
                await self.websocket.send_json({"type": "access_revoked", "reason": reason, "message": message})
            with contextlib.suppress(Exception):
                await self.websocket.close(code=code, reason=reason[:120])


@dataclass(slots=True)
class _CanvasRoom:
    tenant_id: UUID
    canvas_id: UUID
    connections: dict[str, _WsClientConnection] = field(default_factory=dict)
    awareness: dict[str, _PeerAwarenessEntry] = field(default_factory=dict)
    last_epoch: int = 0
    last_seq: int = 0


class CanvasCrdtHub:
    """单 FastAPI 实例独占的画布 CRDT 协同房间中心：复用共享平台监听器，实现跨实例扇出与秒级撤权。"""

    def __init__(
        self,
        *,
        platform_engine: AsyncEngine,
        engine_pool: TenantEnginePool | None = None,
        grants_cache: GrantsCache | None = None,
        config_store: ConfigStore | None = None,
        clock: UtcClock = _utc_now,
        instance_id: str | None = None,
    ) -> None:
        self._platform_engine = platform_engine
        self._platform_session_factory: async_sessionmaker[AsyncSession] = create_platform_session_factory(
            platform_engine
        )
        self._engine_pool = engine_pool
        self._grants_cache = grants_cache
        self._config_store = config_store
        self._clock = clock
        self._instance_id = instance_id or uuid4().hex[:12]

        self._rooms: dict[tuple[UUID, UUID], _CanvasRoom] = {}
        self._connections: dict[str, _WsClientConnection] = {}
        self._by_account: dict[UUID, set[str]] = {}
        self._by_session: dict[UUID, set[str]] = {}
        self._by_tenant: dict[UUID, set[str]] = {}

        self._calibration_task: asyncio.Task[None] | None = None
        self._background_tasks: set[asyncio.Task[None]] = set()
        self._stop_event: asyncio.Event | None = None

    @property
    def instance_id(self) -> str:
        return self._instance_id

    @property
    def active_connection_count(self) -> int:
        return len(self._connections)

    @property
    def platform_engine(self) -> AsyncEngine:
        return self._platform_engine

    def register_on_listener(self, listener: PlatformNotifyListener) -> None:
        """复用平台库公共监听连接订阅 canvas_crdt_event，并观察 auth_policy_changed 与 session_changed。"""
        listener.register_channel(
            ChannelHandler(
                channel=CANVAS_CRDT_CHANNEL,
                on_notify=self._handle_crdt_event_notify,
                on_calibrate=self.calibrate_all_rooms,
                on_connected=lambda _connected: None,
                on_disconnect=lambda: None,
                get_calibration_interval=lambda: 3600.0,
            )
        )
        listener.add_channel_observer(AUTH_POLICY_CHANNEL, self._handle_auth_policy_notify)
        listener.add_channel_observer(SESSION_CHANGED_CHANNEL, self._handle_session_changed_notify)

    async def start(self) -> None:
        if self._calibration_task is not None and not self._calibration_task.done():
            return
        self._stop_event = asyncio.Event()
        self._calibration_task = asyncio.create_task(
            self._calibration_loop(),
            name=f"canvas-crdt-hub-calibration-{self._instance_id}",
        )

    async def aclose(self) -> None:
        if self._stop_event is not None:
            self._stop_event.set()
        if self._calibration_task is not None:
            self._calibration_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._calibration_task
            self._calibration_task = None
        for task in list(self._background_tasks):
            task.cancel()
        if self._background_tasks:
            await asyncio.gather(*self._background_tasks, return_exceptions=True)
            self._background_tasks.clear()
        for conn in list(self._connections.values()):
            await conn.close_with_reason(code=1001, reason="server_shutdown", message="服务正在重启，请稍后自动重连")
        self._connections.clear()
        self._rooms.clear()
        self._by_account.clear()
        self._by_session.clear()
        self._by_tenant.clear()

    def _spawn_background(self, coro: Awaitable[None], *, name: str) -> None:
        task = asyncio.create_task(self._run_bg_with_context(coro), name=name)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    async def _run_bg_with_context(self, coro: Awaitable[None]) -> None:
        try:
            if self._config_store is not None:
                with bind_config_store(self._config_store):
                    await coro
            else:
                await coro
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "画布协同中心后台任务异常",
                extra={"instance_id": self._instance_id, "error_type": type(exc).__name__},
            )

    async def _calibration_loop(self) -> None:
        assert self._stop_event is not None
        while not self._stop_event.is_set():
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=CALIBRATION_INTERVAL_SECONDS)
                break
            except TimeoutError:
                pass
            if not self._connections:
                continue
            try:
                if self._config_store is not None:
                    with bind_config_store(self._config_store):
                        await self.calibrate_all_rooms()
                else:
                    await self.calibrate_all_rooms()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    "画布协同周期校准失败",
                    extra={"instance_id": self._instance_id, "error_type": type(exc).__name__},
                )

    def can_accept_connection(self, *, tenant_id: UUID, canvas_id: UUID, account_id: UUID) -> bool:
        acc_set = self._by_account.get(account_id)
        if acc_set is not None and len(acc_set) >= MAX_WS_CONNECTIONS_PER_ACCOUNT:
            return False
        room = self._rooms.get((tenant_id, canvas_id))
        return not (room is not None and len(room.connections) >= MAX_WS_CONNECTIONS_PER_CANVAS)

    def register_connection(
        self,
        conn: _WsClientConnection,
        *,
        epoch: int,
        seq: int,
    ) -> _CanvasRoom:
        key = (conn.tenant_id, conn.canvas_id)
        room = self._rooms.get(key)
        if room is None:
            room = _CanvasRoom(tenant_id=conn.tenant_id, canvas_id=conn.canvas_id, last_epoch=epoch, last_seq=seq)
            self._rooms[key] = room
        else:
            if epoch > room.last_epoch:
                room.last_epoch = epoch
                room.last_seq = seq
            elif epoch == room.last_epoch and seq > room.last_seq:
                room.last_seq = seq

        room.connections[conn.connection_id] = conn
        room.awareness[conn.connection_id] = _PeerAwarenessEntry(
            connection_id=conn.connection_id,
            account_id=conn.account_id,
            employee_id=conn.employee_id,
            color=conn.color,
            can_edit=conn.can_edit,
            updated_at_mono=time.monotonic(),
            is_remote_instance=False,
        )
        self._connections[conn.connection_id] = conn
        self._by_account.setdefault(conn.account_id, set()).add(conn.connection_id)
        self._by_session.setdefault(conn.session_id, set()).add(conn.connection_id)
        self._by_tenant.setdefault(conn.tenant_id, set()).add(conn.connection_id)
        return room

    def unregister_connection(self, conn: _WsClientConnection) -> _CanvasRoom | None:
        conn.closed = True
        self._connections.pop(conn.connection_id, None)
        for index_map, key_id in (
            (self._by_account, conn.account_id),
            (self._by_session, conn.session_id),
            (self._by_tenant, conn.tenant_id),
        ):
            bucket = index_map.get(key_id)
            if bucket is not None:
                bucket.discard(conn.connection_id)
                if not bucket:
                    index_map.pop(key_id, None)

        room_key = (conn.tenant_id, conn.canvas_id)
        room = self._rooms.get(room_key)
        if room is None:
            return None
        room.connections.pop(conn.connection_id, None)
        room.awareness.pop(conn.connection_id, None)
        if not room.connections:
            self._rooms.pop(room_key, None)
            return None
        return room

    def build_peers_payload_for(self, room: _CanvasRoom, recipient: _WsClientConnection) -> list[dict[str, Any]]:
        """为指定接收者生成按其员工通讯录权限范围脱敏后的在线协作者与多光标状态列表。"""
        now_mono = time.monotonic()
        stale_remote_ids = [
            cid
            for cid, entry in room.awareness.items()
            if entry.is_remote_instance and (now_mono - entry.updated_at_mono) > 45.0
        ]
        for cid in stale_remote_ids:
            room.awareness.pop(cid, None)

        peers: list[dict[str, Any]] = []
        for entry in room.awareness.values():
            display_name = recipient.visible_name_cache.get(entry.employee_id, "协作者")
            peers.append(
                {
                    "connection_id": entry.connection_id,
                    "employee_id": str(entry.employee_id),
                    "display_name": display_name,
                    "color": entry.color,
                    "can_edit": entry.can_edit,
                    "is_self": entry.connection_id == recipient.connection_id,
                    "cursor": entry.cursor,
                    "selected_node_id": entry.selected_node_id,
                    "dragging_node_id": entry.dragging_node_id,
                }
            )
        peers.sort(key=lambda item: (not item["is_self"], item["display_name"], item["connection_id"]))
        return peers

    async def _ensure_recipient_names(
        self,
        recipient: _WsClientConnection,
        employee_ids: Collection[UUID],
        *,
        ctx: TenantContext | None = None,
        db: AsyncSession | None = None,
    ) -> None:
        missing = {eid for eid in employee_ids if eid not in recipient.visible_name_cache}
        if not missing:
            return
        if ctx is not None and db is not None:
            resolved = await _resolve_visible_peer_names(ctx, db, missing)
            for eid in missing:
                recipient.visible_name_cache[eid] = resolved.get(eid, "协作者")
            return

        now = read_clock(self._clock)
        async with self._open_live_connection_context(recipient, now=now) as live:
            if live is None:
                return
            live_ctx, t_sess, _canvas, _doc = live
            resolved = await _resolve_visible_peer_names(live_ctx, t_sess, missing)
            for eid in missing:
                recipient.visible_name_cache[eid] = resolved.get(eid, "协作者")

    async def broadcast_awareness(self, room: _CanvasRoom) -> None:
        emp_ids = {entry.employee_id for entry in room.awareness.values()}
        for conn in list(room.connections.values()):
            if conn.closed:
                continue
            await self._ensure_recipient_names(conn, emp_ids)
            peers = self.build_peers_payload_for(room, conn)
            await conn.send_json_safe({"type": "awareness_state", "peers": peers})

    async def broadcast_peer_left(self, room: _CanvasRoom, left_connection_id: str) -> None:
        for conn in list(room.connections.values()):
            if conn.closed:
                continue
            await conn.send_json_safe({"type": "peer_left", "connection_id": left_connection_id})
            peers = self.build_peers_payload_for(room, conn)
            await conn.send_json_safe({"type": "awareness_state", "peers": peers})

    async def _verify_conn_can_receive_draft(
        self,
        conn: _WsClientConnection,
        *,
        required_dataset_ids: Collection[UUID],
        required_rule_set_ids: Collection[UUID],
    ) -> tuple[bool, int, str, str]:
        """向接收者推送任意增量帧或基线快照前，实时复核会话、画布、全部数据集及规则集权限（严禁依赖缓存放行）。

        返回：(allowed, close_code, close_reason, close_message)
        """
        now = read_clock(self._clock)
        async with self._open_live_connection_context(conn, now=now) as live:
            if live is None:
                return (
                    False,
                    4401,
                    "session_or_access_revoked",
                    "会话已失效或画布访问权限已撤销，实时协同连接已断开",
                )
            live_ctx, t_sess, canvas, _doc = live
            can_view, can_edit, can_py = await _evaluate_canvas_collab_access(
                live_ctx,
                t_sess,
                canvas,
                extra_dataset_ids=required_dataset_ids,
                extra_rule_set_ids=required_rule_set_ids,
            )
            if not can_view:
                return (
                    False,
                    4403,
                    "permission_revoked",
                    "您已失去该画布或其依赖数据源/规则集的访问权限，实时协同连接已自动断开",
                )
            conn.can_author_python = can_py
            if conn.can_edit != can_edit:
                conn.can_edit = can_edit
                room = self._rooms.get((conn.tenant_id, conn.canvas_id))
                if room is not None and conn.connection_id in room.awareness:
                    room.awareness[conn.connection_id].can_edit = can_edit
                await conn.send_json_safe(
                    {
                        "type": "capability_changed",
                        "can_edit": can_edit,
                        "reason": "permission_updated",
                    }
                )
            return True, 0, "", ""

    async def broadcast_local_clean_update(
        self,
        *,
        tenant_id: UUID,
        canvas_id: UUID,
        epoch: int,
        base_version: int,
        seq: int,
        clean_update: bytes,
        origin_conn_id: str | None,
        origin_client_tx_id: int,
        required_dataset_ids: frozenset[UUID],
        required_rule_set_ids: frozenset[UUID],
    ) -> None:
        room = self._rooms.get((tenant_id, canvas_id))
        if room is None:
            return
        if epoch > room.last_epoch or (epoch == room.last_epoch and seq > room.last_seq):
            room.last_epoch = epoch
            room.last_seq = seq

        for conn in list(room.connections.values()):
            if conn.closed:
                continue
            is_self = origin_conn_id is not None and conn.connection_id == origin_conn_id
            if not is_self:
                allowed, close_code, close_reason, close_msg = await self._verify_conn_can_receive_draft(
                    conn,
                    required_dataset_ids=required_dataset_ids,
                    required_rule_set_ids=required_rule_set_ids,
                )
                if not allowed:
                    await conn.close_with_reason(code=close_code, reason=close_reason, message=close_msg)
                    continue
            frame = encode_server_update_frame(
                epoch=epoch,
                base_version=base_version,
                seq=seq,
                client_tx_id=origin_client_tx_id if is_self else 0,
                is_self_origin=is_self,
                clean_update=clean_update,
            )
            await conn.send_bytes_safe(frame)

    # -----------------------------------------------------------------------
    # 跨实例 PG NOTIFY 回调（复用 PlatformNotifyListener）
    # -----------------------------------------------------------------------

    def _handle_crdt_event_notify(self, raw_payload: str) -> bool:
        try:
            parsed = json.loads(raw_payload)
            if not isinstance(parsed, dict):
                return True
            kind = str(parsed.get("k", ""))
            tenant_id = UUID(str(parsed["t"]))
        except ValueError, TypeError, KeyError:
            return True

        if kind == "upd":
            src = str(parsed.get("src", ""))
            if src == self._instance_id:
                return True
            try:
                canvas_id = UUID(str(parsed["c"]))
                epoch = int(parsed["e"])
                seq = int(parsed["s"])
            except ValueError, TypeError, KeyError:
                return True
            if (tenant_id, canvas_id) in self._rooms:
                self._spawn_background(
                    self._sync_remote_updates_to_room(tenant_id=tenant_id, canvas_id=canvas_id, epoch=epoch, seq=seq),
                    name=f"crdt-sync-{canvas_id.hex[:8]}-{seq}",
                )
            return True

        if kind == "base":
            try:
                canvas_id = UUID(str(parsed["c"]))
                reason = str(parsed.get("r", "saved"))
            except ValueError, TypeError, KeyError:
                return True
            if (tenant_id, canvas_id) in self._rooms:
                self._spawn_background(
                    self._handle_baseline_changed_room(tenant_id=tenant_id, canvas_id=canvas_id, reason=reason),
                    name=f"crdt-base-{canvas_id.hex[:8]}",
                )
            return True

        if kind == "del":
            try:
                canvas_id = UUID(str(parsed["c"]))
            except ValueError, TypeError, KeyError:
                return True
            if (tenant_id, canvas_id) in self._rooms:
                self._spawn_background(
                    self._close_room_with_reason(
                        tenant_id=tenant_id,
                        canvas_id=canvas_id,
                        code=4403,
                        reason="canvas_deleted",
                        message="画布已被删除，协同连接已关闭",
                    ),
                    name=f"crdt-del-{canvas_id.hex[:8]}",
                )
            return True

        if kind == "aw":
            src = str(parsed.get("src", ""))
            if src == self._instance_id:
                return True
            try:
                canvas_id = UUID(str(parsed["c"]))
            except ValueError, TypeError, KeyError:
                return True
            if (tenant_id, canvas_id) in self._rooms:
                self._spawn_background(
                    self._apply_remote_awareness(tenant_id=tenant_id, canvas_id=canvas_id, payload=parsed),
                    name=f"crdt-aw-{canvas_id.hex[:8]}",
                )
            return True

        if kind == "rc":
            try:
                canvas_id = UUID(str(parsed["c"]))
            except ValueError, TypeError, KeyError:
                return True
            if (tenant_id, canvas_id) in self._rooms:
                self._spawn_background(
                    self.recheck_room(tenant_id=tenant_id, canvas_id=canvas_id),
                    name=f"crdt-rc-{canvas_id.hex[:8]}",
                )
            return True

        if kind == "rt":
            if tenant_id in self._by_tenant:
                self._spawn_background(
                    self.recheck_tenant_rooms(tenant_id=tenant_id),
                    name=f"crdt-rt-{tenant_id.hex[:8]}",
                )
            return True

        return True

    def _handle_auth_policy_notify(self, raw_payload: str) -> None:
        parsed = parse_policy_changed_notify(raw_payload)
        if parsed is None:
            return
        tenant_id, _ver = parsed
        if tenant_id in self._by_tenant:
            self._spawn_background(
                self.recheck_tenant_rooms(tenant_id=tenant_id),
                name=f"crdt-auth-{tenant_id.hex[:8]}",
            )

    def _handle_session_changed_notify(self, raw_payload: str) -> None:
        try:
            parsed = json.loads(raw_payload)
            if not isinstance(parsed, dict):
                return
            session_id = UUID(str(parsed["session_id"]))
            raw_ver = parsed["session_version"]
            if isinstance(raw_ver, bool) or not isinstance(raw_ver, int):
                return
            reason = str(parsed.get("reason", "revoked"))
        except ValueError, TypeError, KeyError:
            return

        conn_ids = list(self._by_session.get(session_id, ()))
        for cid in conn_ids:
            conn = self._connections.get(cid)
            if conn is None or conn.closed:
                continue
            if reason == "stale" and conn.session_version >= raw_ver:
                continue
            self._spawn_background(
                conn.close_with_reason(
                    code=4401,
                    reason=f"session_{reason}",
                    message="当前登录会话已变更或失效，请重新登录后恢复协同",
                ),
                name=f"crdt-sess-close-{cid[:8]}",
            )

    async def _apply_remote_awareness(
        self,
        *,
        tenant_id: UUID,
        canvas_id: UUID,
        payload: Mapping[str, Any],
    ) -> None:
        room = self._rooms.get((tenant_id, canvas_id))
        if room is None:
            return
        try:
            remote_cid = str(payload["cid"])
            if not remote_cid:
                return
            if payload.get("left"):
                if remote_cid in room.awareness:
                    room.awareness.pop(remote_cid, None)
                    await self.broadcast_peer_left(room, remote_cid)
                return
            aid = UUID(str(payload["aid"]))
            eid = UUID(str(payload["eid"]))
            can_edit = bool(payload.get("ce", False))
            raw_x = payload.get("x")
            raw_y = payload.get("y")
            cursor = (
                {"x": round(float(raw_x), 2), "y": round(float(raw_y), 2)}
                if isinstance(raw_x, (int, float))
                and isinstance(raw_y, (int, float))
                and math.isfinite(float(raw_x))
                and math.isfinite(float(raw_y))
                else None
            )
            sel = str(payload["sel"]) if isinstance(payload.get("sel"), str) and payload["sel"] else None
            drg = str(payload["drg"]) if isinstance(payload.get("drg"), str) and payload["drg"] else None
        except ValueError, TypeError, KeyError:
            return

        room.awareness[remote_cid] = _PeerAwarenessEntry(
            connection_id=remote_cid,
            account_id=aid,
            employee_id=eid,
            color=_peer_color(eid),
            can_edit=can_edit,
            cursor=cursor,
            selected_node_id=sel,
            dragging_node_id=drg,
            updated_at_mono=time.monotonic(),
            is_remote_instance=True,
        )
        await self.broadcast_awareness(room)

    async def _sync_remote_updates_to_room(
        self,
        *,
        tenant_id: UUID,
        canvas_id: UUID,
        epoch: int,
        seq: int,
    ) -> None:
        room = self._rooms.get((tenant_id, canvas_id))
        if room is None:
            return
        if epoch < room.last_epoch or (epoch == room.last_epoch and seq <= room.last_seq):
            return

        now = read_clock(self._clock)
        async with (
            self._platform_session_factory() as p_sess,
            open_tenant_session(tenant_id, platform_session=p_sess, engine_pool=self._engine_pool, now=now) as t_sess,
        ):
            doc_row = await t_sess.get(AnalysisCanvasCrdtDoc, canvas_id)
            if doc_row is None:
                return
            draft = extract_draft_from_snapshot(doc_row.snapshot_bytes)
            doc_epoch = int(doc_row.epoch)
            doc_base_ver = int(doc_row.base_version)
            doc_last_seq = int(doc_row.last_seq)

            if doc_epoch != room.last_epoch:
                # 跨代次：直接发送最新快照并通知基线变更（逐接收者实时复核画布、数据集与规则集权限）
                snap_frame = encode_snapshot_frame(
                    epoch=doc_epoch,
                    base_version=doc_base_ver,
                    seq=doc_last_seq,
                    snapshot_bytes=doc_row.snapshot_bytes,
                )
                room.last_epoch = doc_epoch
                room.last_seq = doc_last_seq
                for conn in list(room.connections.values()):
                    if conn.closed:
                        continue
                    allowed, close_code, close_reason, close_msg = await self._verify_conn_can_receive_draft(
                        conn,
                        required_dataset_ids=draft.dataset_ids,
                        required_rule_set_ids=draft.rule_set_ids,
                    )
                    if not allowed:
                        await conn.close_with_reason(code=close_code, reason=close_reason, message=close_msg)
                        continue
                    await conn.send_json_safe(
                        {
                            "type": "baseline_changed",
                            "epoch": doc_epoch,
                            "base_version": doc_base_ver,
                            "seq": doc_last_seq,
                            "reason": "saved",
                        }
                    )
                    await conn.send_bytes_safe(snap_frame)
                return

            prev_seq = room.last_seq
            updates = list(
                (
                    await t_sess.scalars(
                        sa.select(AnalysisCanvasCrdtUpdate)
                        .where(
                            AnalysisCanvasCrdtUpdate.canvas_id == canvas_id,
                            AnalysisCanvasCrdtUpdate.epoch == doc_epoch,
                            AnalysisCanvasCrdtUpdate.seq > prev_seq,
                        )
                        .order_by(AnalysisCanvasCrdtUpdate.seq.asc())
                    )
                ).all()
            )
            # 仅当恰有一条连续且等于当前权威最新序号的增量帧时直接增量分发（其后置态即 draft）；
            # 多步追平、压实或跳号一律下发经 GC 的当前权威洁净快照，严禁回放中间历史帧泄露曾添加后删除的数据源或规则。
            if len(updates) != 1 or int(updates[0].seq) != prev_seq + 1 or int(updates[0].seq) != doc_last_seq:
                snap_frame = encode_snapshot_frame(
                    epoch=doc_epoch,
                    base_version=doc_base_ver,
                    seq=doc_last_seq,
                    snapshot_bytes=doc_row.snapshot_bytes,
                )
                room.last_seq = doc_last_seq
                for conn in list(room.connections.values()):
                    if conn.closed:
                        continue
                    allowed, close_code, close_reason, close_msg = await self._verify_conn_can_receive_draft(
                        conn,
                        required_dataset_ids=draft.dataset_ids,
                        required_rule_set_ids=draft.rule_set_ids,
                    )
                    if not allowed:
                        await conn.close_with_reason(code=close_code, reason=close_reason, message=close_msg)
                        continue
                    await conn.send_bytes_safe(snap_frame)
                return

            single_upd = updates[0]
            await self.broadcast_local_clean_update(
                tenant_id=tenant_id,
                canvas_id=canvas_id,
                epoch=doc_epoch,
                base_version=doc_base_ver,
                seq=int(single_upd.seq),
                clean_update=single_upd.update_bytes,
                origin_conn_id=None,
                origin_client_tx_id=0,
                required_dataset_ids=draft.dataset_ids,
                required_rule_set_ids=draft.rule_set_ids,
            )

    async def _handle_baseline_changed_room(
        self,
        *,
        tenant_id: UUID,
        canvas_id: UUID,
        reason: str,
    ) -> None:
        room = self._rooms.get((tenant_id, canvas_id))
        if room is None:
            return
        now = read_clock(self._clock)
        async with (
            self._platform_session_factory() as p_sess,
            open_tenant_session(tenant_id, platform_session=p_sess, engine_pool=self._engine_pool, now=now) as t_sess,
        ):
            canvas = await t_sess.get(AnalysisCanvas, canvas_id)
            if canvas is None:
                await self._close_room_with_reason(
                    tenant_id=tenant_id,
                    canvas_id=canvas_id,
                    code=4403,
                    reason="canvas_deleted",
                    message="画布已被删除，协同连接已关闭",
                )
                return
            doc_row = await t_sess.get(AnalysisCanvasCrdtDoc, canvas_id)
            if doc_row is None:
                snap_bytes, _sv, draft = build_authoritative_snapshot(
                    definition=canvas.definition,
                    parameters=canvas.parameters or [],
                    name=canvas.name,
                )
                doc_epoch = max(1, room.last_epoch + 1)
                doc_base_ver = int(canvas.version)
                doc_seq = room.last_seq + 1
            else:
                snap_bytes = doc_row.snapshot_bytes
                draft = extract_draft_from_snapshot(snap_bytes)
                doc_epoch = int(doc_row.epoch)
                doc_base_ver = int(doc_row.base_version)
                doc_seq = int(doc_row.last_seq)

        room.last_epoch = doc_epoch
        room.last_seq = doc_seq
        snap_frame = encode_snapshot_frame(
            epoch=doc_epoch,
            base_version=doc_base_ver,
            seq=doc_seq,
            snapshot_bytes=snap_bytes,
        )
        for conn in list(room.connections.values()):
            if conn.closed:
                continue
            allowed, close_code, close_reason, close_msg = await self._verify_conn_can_receive_draft(
                conn,
                required_dataset_ids=draft.dataset_ids,
                required_rule_set_ids=draft.rule_set_ids,
            )
            if not allowed:
                await conn.close_with_reason(code=close_code, reason=close_reason, message=close_msg)
                continue
            await conn.send_json_safe(
                {
                    "type": "baseline_changed",
                    "epoch": doc_epoch,
                    "base_version": doc_base_ver,
                    "seq": doc_seq,
                    "reason": reason,
                }
            )
            await conn.send_bytes_safe(snap_frame)

    async def _close_room_with_reason(
        self,
        *,
        tenant_id: UUID,
        canvas_id: UUID,
        code: int,
        reason: str,
        message: str,
    ) -> None:
        room = self._rooms.get((tenant_id, canvas_id))
        if room is None:
            return
        for conn in list(room.connections.values()):
            await conn.close_with_reason(code=code, reason=reason, message=message)

    # -----------------------------------------------------------------------
    # 实时权限复核与周期校准（秒级撤权与降级只读）
    # -----------------------------------------------------------------------

    @contextlib.asynccontextmanager
    async def _open_live_connection_context(
        self,
        conn: _WsClientConnection,
        *,
        now: datetime,
    ) -> AsyncGenerator[tuple[TenantContext, AsyncSession, AnalysisCanvas, AnalysisCanvasCrdtDoc | None] | None]:
        """按平台会话 + 租户权限统一路径以完整 async with 生命周期持有并输出实时连接上下文。"""
        async with self._platform_session_factory() as p_sess:
            server_session = await p_sess.get(ServerSession, conn.session_id)
            if (
                server_session is None
                or server_session.account_id != conn.account_id
                or server_session.status is not SessionStatus.ACTIVE
                or server_session.session_type is not SessionType.TENANT
                or server_session.support_grant_id is not None
                or server_session.current_tenant_id != conn.tenant_id
                or int(server_session.session_version) != conn.session_version
                or now >= server_session.idle_expires_at
                or now >= server_session.absolute_expires_at
            ):
                yield None
                return
            account = await p_sess.get(PlatformAccount, conn.account_id)
            if (
                account is None
                or account.status is not PlatformAccountStatus.ACTIVE
                or account.password_change_required
            ):
                yield None
                return
            try:
                tenant, _plan, _membership, plan_permissions = await verify_tenant_workspace_access(
                    p_sess,
                    account_id=account.id,
                    tenant_id=conn.tenant_id,
                    now=now,
                )
            except AppError:
                yield None
                return
            if ANALYSIS_CANVAS_READ not in plan_permissions:
                yield None
                return

            async with open_tenant_session(
                conn.tenant_id,
                platform_session=p_sess,
                engine_pool=self._engine_pool,
                now=now,
            ) as t_sess:
                employee = (
                    await t_sess.execute(
                        sa.select(Employee).where(
                            Employee.id == conn.employee_id,
                            Employee.account_id == conn.account_id,
                            Employee.employee_type == EmployeeType.MEMBER.value,
                        )
                    )
                ).scalar_one_or_none()
                if employee is None:
                    yield None
                    return
                grants = await load_tenant_grants(
                    t_sess,
                    tenant_id=conn.tenant_id,
                    employee_id=employee.id,
                    plan_permissions=plan_permissions,
                    cache=self._grants_cache,
                    fresh=True,
                    now=now,
                    platform_session=p_sess,
                )
                await ensure_tenant_config_loaded(conn.tenant_id, tenant_session=t_sess)
                canvas = await t_sess.get(AnalysisCanvas, conn.canvas_id)
                if canvas is None:
                    yield None
                    return
                doc_row = await t_sess.get(AnalysisCanvasCrdtDoc, conn.canvas_id)
                live_ctx = TenantContext(
                    tenant_id=tenant.id,
                    tenant_code=tenant.code,
                    tenant_name=tenant.name,
                    account_id=account.id,
                    employee_id=employee.id,
                    session_id=server_session.id,
                    session_version=int(server_session.session_version),
                    plan_permissions=plan_permissions,
                    request_id=get_request_id(),
                    grants=grants,
                )
                yield live_ctx, t_sess, canvas, doc_row

    async def recheck_connection(self, conn: _WsClientConnection) -> None:
        if conn.closed:
            return
        now = read_clock(self._clock)
        try:
            async with self._open_live_connection_context(conn, now=now) as live:
                if live is None:
                    await conn.close_with_reason(
                        code=4401,
                        reason="session_or_access_revoked",
                        message="会话已失效或画布访问权限已撤销，实时协同连接已断开",
                    )
                    return

                live_ctx, t_sess, canvas, doc_row = live
                draft = extract_draft_from_snapshot(doc_row.snapshot_bytes) if doc_row is not None else None
                can_view, can_edit, can_py = await _evaluate_canvas_collab_access(
                    live_ctx,
                    t_sess,
                    canvas,
                    extra_dataset_ids=draft.dataset_ids if draft is not None else (),
                    extra_rule_set_ids=draft.rule_set_ids if draft is not None else (),
                )
                if not can_view:
                    await conn.close_with_reason(
                        code=4403,
                        reason="permission_revoked",
                        message="您对该画布或其依赖数据集/规则集的访问权限已被撤销，实时协同连接已断开",
                    )
                    return

                conn.can_author_python = can_py
                if conn.can_edit != can_edit:
                    conn.can_edit = can_edit
                    room = self._rooms.get((conn.tenant_id, conn.canvas_id))
                    if room is not None and conn.connection_id in room.awareness:
                        room.awareness[conn.connection_id].can_edit = can_edit
                    await conn.send_json_safe(
                        {
                            "type": "capability_changed",
                            "can_edit": can_edit,
                            "reason": "permission_updated",
                        }
                    )
                    if room is not None:
                        await self.broadcast_awareness(room)
        except Exception as exc:
            logger.warning(
                "复核画布协同连接权限异常",
                extra={"canvas_id": str(conn.canvas_id), "error_type": type(exc).__name__},
            )

    async def recheck_room(self, *, tenant_id: UUID, canvas_id: UUID) -> None:
        room = self._rooms.get((tenant_id, canvas_id))
        if room is None:
            return
        for conn in list(room.connections.values()):
            await self.recheck_connection(conn)

    async def recheck_tenant_rooms(self, *, tenant_id: UUID) -> None:
        room_keys = [key for key in list(self._rooms) if key[0] == tenant_id]
        for tid, cid in room_keys:
            await self.recheck_room(tenant_id=tid, canvas_id=cid)

    async def calibrate_all_rooms(self) -> None:
        for tid, cid in list(self._rooms):
            await self.recheck_room(tenant_id=tid, canvas_id=cid)


# ---------------------------------------------------------------------------
# WebSocket 握手校验与主消息循环
# ---------------------------------------------------------------------------


def _parse_ws_subprotocol_ticket(websocket: WebSocket) -> tuple[UUID, str, bool] | None:
    """从 Sec-WebSocket-Protocol 提取协商子协议、一次性票据与差分重连能力标记（严禁从 URL Query 读取）。"""
    raw_headers = websocket.headers.getlist("sec-websocket-protocol")
    tokens: list[str] = []
    for raw in raw_headers:
        tokens.extend(part.strip() for part in raw.split(",") if part.strip())
    if WS_SUBPROTOCOL not in tokens:
        return None
    wants_diff_sync = WS_DIFF_SYNC_SUBPROTOCOL in tokens
    ticket_tokens = [tok for tok in tokens if tok.startswith(WS_TICKET_PREFIX)]
    if len(ticket_tokens) != 1:
        return None
    raw_ticket = ticket_tokens[0].removeprefix(WS_TICKET_PREFIX)
    match = _TICKET_TOKEN_RE.match(raw_ticket)
    if match is None:
        return None
    try:
        tenant_id = UUID(hex=match.group(1))
    except ValueError:
        return None
    return tenant_id, match.group(2), wants_diff_sync


def _is_ws_origin_allowed(websocket: WebSocket) -> bool:
    """若浏览器携带 Origin 头，必须同时严格匹配协议（http/https）、主机名与端口（防 CSWSH 与降级伪造）。

    仅读取由 Nginx 生产反代强覆写的 Host 与 X-Forwarded-Proto，不信任未经反代覆写的外部伪造代理头。
    """
    origin = (websocket.headers.get("origin") or "").strip()
    if not origin:
        return True
    parsed = urlsplit(origin)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return False
    req_host = (websocket.headers.get("host") or "").split(",")[0].strip().lower()
    if not req_host:
        return False

    def _norm_host_port(netloc: str, scheme: str) -> str:
        lower = netloc.lower()
        if scheme == "https" and lower.endswith(":443"):
            return lower[:-4]
        if scheme == "http" and lower.endswith(":80"):
            return lower[:-3]
        return lower

    raw_fwd_proto = (websocket.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    if raw_fwd_proto in {"http", "https"}:
        norm_req_scheme = raw_fwd_proto
    else:
        url_scheme = (websocket.url.scheme or "ws").strip().lower()
        norm_req_scheme = "https" if url_scheme in {"https", "wss"} else "http"

    if parsed.scheme.lower() != norm_req_scheme:
        return False
    return _norm_host_port(parsed.netloc, parsed.scheme.lower()) == _norm_host_port(req_host, norm_req_scheme)


async def _authenticate_and_consume_ws_ticket(
    *,
    hub: CanvasCrdtHub,
    platform_session_factory: async_sessionmaker[AsyncSession],
    engine_pool: TenantEnginePool | None,
    grants_cache: GrantsCache | None,
    canvas_id: UUID,
    tenant_id: UUID,
    ticket_secret: str,
    now: datetime,
) -> (
    tuple[
        TenantContext,
        UUID,
        int,
        bool,
        bool,
        bytes,
        int,
        int,
        int,
        str,
    ]
    | None
):
    """原子消费一次性票据并按统一平台+租户鉴权链路实时复核身份、画布与依赖数据集权限。"""
    ticket_hash = _hash_ticket_secret(ticket_secret)
    async with platform_session_factory() as p_sess:
        # 1. 打开目标租户库并原子消费票据（防并发重放：仅首个到达的握手命中 consumed_at IS NULL）
        try:
            async with open_tenant_session(
                tenant_id,
                platform_session=p_sess,
                engine_pool=engine_pool,
                now=now,
            ) as t_sess:
                consumed = (
                    await t_sess.execute(
                        sa.update(AnalysisCanvasWsTicket)
                        .where(
                            AnalysisCanvasWsTicket.ticket_hash == ticket_hash,
                            AnalysisCanvasWsTicket.canvas_id == canvas_id,
                            AnalysisCanvasWsTicket.consumed_at.is_(None),
                            AnalysisCanvasWsTicket.expires_at > now,
                        )
                        .values(consumed_at=now)
                        .returning(
                            AnalysisCanvasWsTicket.account_id,
                            AnalysisCanvasWsTicket.employee_id,
                            AnalysisCanvasWsTicket.session_id,
                            AnalysisCanvasWsTicket.session_version,
                        )
                    )
                ).one_or_none()
                if consumed is None:
                    await t_sess.rollback()
                    return None
                account_id, employee_id, session_id, session_version = consumed
                await t_sess.commit()
        except AppError:
            return None

        # 2. 复核平台会话、账号状态与租户工作区准入
        server_session = await p_sess.get(ServerSession, session_id)
        if (
            server_session is None
            or server_session.account_id != account_id
            or server_session.status is not SessionStatus.ACTIVE
            or server_session.session_type is not SessionType.TENANT
            or server_session.support_grant_id is not None
            or server_session.current_tenant_id != tenant_id
            or int(server_session.session_version) != int(session_version)
            or now >= server_session.idle_expires_at
            or now >= server_session.absolute_expires_at
        ):
            return None

        account = await p_sess.get(PlatformAccount, account_id)
        if account is None or account.status is not PlatformAccountStatus.ACTIVE or account.password_change_required:
            return None

        try:
            tenant, _plan, _membership, plan_permissions = await verify_tenant_workspace_access(
                p_sess,
                account_id=account.id,
                tenant_id=tenant_id,
                now=now,
            )
        except AppError:
            return None

        if ANALYSIS_CANVAS_READ not in plan_permissions:
            return None

        if not hub.can_accept_connection(tenant_id=tenant_id, canvas_id=canvas_id, account_id=account_id):
            return None

        # 3. 复核租户员工、实时权限、画布及正式+草稿全部数据集依赖，并读取权威快照
        async with open_tenant_session(
            tenant_id,
            platform_session=p_sess,
            engine_pool=engine_pool,
            now=now,
        ) as t_sess:
            employee = (
                await t_sess.execute(
                    sa.select(Employee).where(
                        Employee.id == employee_id,
                        Employee.account_id == account_id,
                        Employee.employee_type == EmployeeType.MEMBER.value,
                    )
                )
            ).scalar_one_or_none()
            if employee is None:
                return None

            grants = await load_tenant_grants(
                t_sess,
                tenant_id=tenant_id,
                employee_id=employee.id,
                plan_permissions=plan_permissions,
                cache=grants_cache,
                fresh=True,
                now=now,
                platform_session=p_sess,
            )
            await ensure_tenant_config_loaded(tenant_id, tenant_session=t_sess)

            canvas = await t_sess.get(AnalysisCanvas, canvas_id)
            if canvas is None:
                return None

            doc_row, draft = await ensure_crdt_doc_locked(t_sess, canvas, now=now)
            ctx = TenantContext(
                tenant_id=tenant.id,
                tenant_code=tenant.code,
                tenant_name=tenant.name,
                account_id=account.id,
                employee_id=employee.id,
                session_id=server_session.id,
                session_version=int(server_session.session_version),
                plan_permissions=plan_permissions,
                request_id=get_request_id(),
                grants=grants,
            )
            can_view, can_edit, can_py = await _evaluate_canvas_collab_access(
                ctx,
                t_sess,
                canvas,
                extra_dataset_ids=draft.dataset_ids,
                extra_rule_set_ids=draft.rule_set_ids,
            )
            if not can_view:
                await t_sess.rollback()
                return None

            own_name = (employee.display_name.strip()[:100] if employee.display_name else "") or "协作者"
            snap_bytes = bytes(doc_row.snapshot_bytes)
            doc_epoch = int(doc_row.epoch)
            doc_base_ver = int(doc_row.base_version)
            doc_seq = int(doc_row.last_seq)
            await t_sess.commit()

            return (
                ctx,
                server_session.id,
                int(server_session.session_version),
                can_edit,
                can_py,
                snap_bytes,
                doc_epoch,
                doc_base_ver,
                doc_seq,
                own_name,
            )


async def _process_client_binary_update(
    *,
    hub: CanvasCrdtHub,
    conn: _WsClientConnection,
    raw_frame: bytes,
    clock: UtcClock,
) -> None:
    now_mono = time.monotonic()
    if not conn.allow_update_rate(now_mono):
        await conn.send_json_safe(
            {
                "type": "update_rejected",
                "client_tx_id": 0,
                "code": "rate_limited",
                "message": "协同写入过于频繁，请稍候自动合并",
                "server_epoch": 0,
                "server_base_version": 0,
            }
        )
        return

    try:
        client_epoch, client_base_version, client_tx_id, raw_yjs_update = decode_client_update_frame(raw_frame)
    except CrdtValidationError as exc:
        await conn.send_json_safe(
            {
                "type": "update_rejected",
                "client_tx_id": 0,
                "code": exc.code,
                "message": exc.message,
                "server_epoch": 0,
                "server_base_version": 0,
            }
        )
        return

    if not conn.can_edit:
        await conn.send_json_safe(
            {
                "type": "update_rejected",
                "client_tx_id": client_tx_id,
                "code": "read_only_connection",
                "message": "当前连接为只读协同视图，无法写入画布草稿",
                "server_epoch": client_epoch,
                "server_base_version": client_base_version,
            }
        )
        return

    now = read_clock(clock)
    async with hub._open_live_connection_context(conn, now=now) as live:
        if live is None:
            await conn.close_with_reason(
                code=4401,
                reason="session_revoked",
                message="当前登录会话已失效，协同连接已断开",
            )
            return

        live_ctx, t_sess, _canvas_unlocked, _doc_unlocked = live
        # 锁画布行与 CRDT 文档行（保持与 save_canvas 相同锁序：analysis_canvases -> analysis_canvas_crdt_docs）
        canvas = await t_sess.get(AnalysisCanvas, conn.canvas_id, with_for_update=True)
        if canvas is None:
            await t_sess.rollback()
            await conn.close_with_reason(
                code=4403,
                reason="canvas_deleted",
                message="画布已被删除，协同连接已关闭",
            )
            return

        doc_row, current_draft = await ensure_crdt_doc_locked(t_sess, canvas, now=now)
        can_view, can_edit, can_py = await _evaluate_canvas_collab_access(
            live_ctx,
            t_sess,
            canvas,
            extra_dataset_ids=current_draft.dataset_ids,
            extra_rule_set_ids=current_draft.rule_set_ids,
        )
        if not can_view:
            await t_sess.rollback()
            await conn.close_with_reason(
                code=4403,
                reason="permission_revoked",
                message="您已失去该画布访问权限，协同连接已断开",
            )
            return

        conn.can_author_python = can_py
        if not can_edit:
            conn.can_edit = False
            await t_sess.rollback()
            await conn.send_json_safe(
                {
                    "type": "capability_changed",
                    "can_edit": False,
                    "reason": "permission_downgraded",
                }
            )
            await conn.send_json_safe(
                {
                    "type": "update_rejected",
                    "client_tx_id": client_tx_id,
                    "code": "read_only_connection",
                    "message": "编辑权限已降级为只读，本次草稿写入已拒绝",
                    "server_epoch": int(doc_row.epoch),
                    "server_base_version": int(doc_row.base_version),
                }
            )
            return

        server_epoch = int(doc_row.epoch)
        server_base_ver = int(doc_row.base_version)
        server_seq = int(doc_row.last_seq)

        # 基线/代次冲突拦截：绝不允许落后正式版本的离线帧覆盖新基线！
        if client_base_version != server_base_ver or client_epoch != server_epoch:
            snap_bytes = bytes(doc_row.snapshot_bytes)
            await t_sess.rollback()
            await conn.send_json_safe(
                {
                    "type": "update_rejected",
                    "client_tx_id": client_tx_id,
                    "code": "baseline_conflict",
                    "message": f"画布已发布新正式版本 v{server_base_ver}，已为您同步最新基线供安全合并",
                    "server_epoch": server_epoch,
                    "server_base_version": server_base_ver,
                }
            )
            await conn.send_bytes_safe(
                encode_snapshot_frame(
                    epoch=server_epoch,
                    base_version=server_base_ver,
                    seq=server_seq,
                    snapshot_bytes=snap_bytes,
                )
            )
            return

        # 洁净室应用客户端增量并重编码（绝不落库或转发原始客户端字节）
        try:
            applied = apply_client_update_clean_room(
                current_snapshot=bytes(doc_row.snapshot_bytes),
                raw_client_update=raw_yjs_update,
                can_author_python=can_py,
                # 在事务内先核验真实 rule_set_id / subflow_id 后统一执行 check_constants，
                # 既避免真实 UUID 误判又杜绝伪造含手机号/邮箱片段的节点别名与配置常量外泄。
                check_pii_constants=False,
            )
        except CrdtValidationError as exc:
            snap_bytes_on_dep = bytes(doc_row.snapshot_bytes) if exc.code == "unsatisfied_dependency" else None
            await t_sess.rollback()
            await conn.send_json_safe(
                {
                    "type": "update_rejected",
                    "client_tx_id": client_tx_id,
                    "code": exc.code,
                    "message": exc.message,
                    "server_epoch": server_epoch,
                    "server_base_version": server_base_ver,
                }
            )
            if snap_bytes_on_dep is not None:
                await conn.send_bytes_safe(
                    encode_snapshot_frame(
                        epoch=server_epoch,
                        base_version=server_base_ver,
                        seq=server_seq,
                        snapshot_bytes=snap_bytes_on_dep,
                    )
                )
            return

        if not applied.changed:
            await t_sess.rollback()
            await conn.send_json_safe(
                {
                    "type": "update_ack",
                    "client_tx_id": client_tx_id,
                    "applied": False,
                    "seq": server_seq,
                    "epoch": server_epoch,
                    "base_version": server_base_ver,
                    "reason": "no_effective_change",
                }
            )
            return

        # 写者数据集依赖授权与规则集存在性/可读性复核
        # （先于 check_constants，确保不存在/无权引用的错误码确定且不受随机 UUID 形态干扰）
        if applied.after_draft.dataset_ids and (
            await authorized_dependencies(
                live_ctx,
                t_sess,
                set(applied.after_draft.dataset_ids),
                project_id=canvas.project_id,
            )
            is None
        ):
            await t_sess.rollback()
            await conn.send_json_safe(
                {
                    "type": "update_rejected",
                    "client_tx_id": client_tx_id,
                    "code": "dataset_unauthorized",
                    "message": "草稿引用了不可用或无权访问的数据集",
                    "server_epoch": server_epoch,
                    "server_base_version": server_base_ver,
                }
            )
            return

        if not await _check_rule_sets_readable(live_ctx, t_sess, applied.after_draft.rule_set_ids):
            await t_sess.rollback()
            await conn.send_json_safe(
                {
                    "type": "update_rejected",
                    "client_tx_id": client_tx_id,
                    "code": "validation_failed",
                    "message": "草稿引用了不存在或无权访问的规则集",
                    "server_epoch": server_epoch,
                    "server_base_version": server_base_ver,
                }
            )
            return

        # 同步草稿个人信息常量防护：沿用 collect_verified_asset_ref_ids + check_constants，
        # 拦截节点别名（label）、画布名称、筛选常量、分组名称及伪造 UUID 中的手机号/邮箱，严禁落库或广播。
        after_name, after_def, after_params_raw = applied.after_draft.to_definition_and_parameters()
        after_draft_plan = dto.DraftPlan.model_validate(after_def)
        after_params = [Parameter.model_validate(p) for p in after_params_raw]
        verified_refs = await collect_verified_asset_ref_ids(live_ctx, t_sess, after_draft_plan)
        try:
            check_constants(after_draft_plan, after_params, after_name, verified_ref_ids=verified_refs)
        except AppError as exc:
            await t_sess.rollback()
            await conn.send_json_safe(
                {
                    "type": "update_rejected",
                    "client_tx_id": client_tx_id,
                    "code": "pii_constant_forbidden",
                    "message": exc.message,
                    "server_epoch": server_epoch,
                    "server_base_version": server_base_ver,
                }
            )
            return

        new_seq = server_seq + 1
        doc_row.snapshot_bytes = applied.new_snapshot
        doc_row.state_vector = applied.new_state_vector
        doc_row.last_seq = new_seq
        doc_row.updated_at = now
        # 若本次变更移除了任意数据集或规则集引用，立即清除全部历史增量帧且不再落盘该步历史帧，
        # 确保跨实例追平与重连状态向量核验均强制回退至已 GC 的洁净快照，绝不回放已删除来源！
        removed_sources = bool(
            (applied.before_draft.dataset_ids - applied.after_draft.dataset_ids)
            or (applied.before_draft.rule_set_ids - applied.after_draft.rule_set_ids)
        )
        if removed_sources:
            await t_sess.execute(
                sa.delete(AnalysisCanvasCrdtUpdate).where(AnalysisCanvasCrdtUpdate.canvas_id == canvas.id)
            )
        else:
            t_sess.add(
                AnalysisCanvasCrdtUpdate(
                    canvas_id=canvas.id,
                    seq=new_seq,
                    epoch=server_epoch,
                    update_bytes=applied.clean_update,
                    author_account_id=conn.account_id,
                    author_employee_id=conn.employee_id,
                    created_at=now,
                )
            )
        # 自动压实：保留最近 CRDT_UPDATE_RETENTION_WINDOW 条增量帧，清理旧帧
        prune_before = new_seq - CRDT_UPDATE_RETENTION_WINDOW
        if prune_before > 0:
            await t_sess.execute(
                sa.delete(AnalysisCanvasCrdtUpdate).where(
                    AnalysisCanvasCrdtUpdate.canvas_id == canvas.id,
                    AnalysisCanvasCrdtUpdate.seq <= prune_before,
                )
            )
        await t_sess.commit()

    # 先确认并向本实例房间（含发件方与其他实时复核通过的订阅者）分发洁净增量帧
    await conn.send_json_safe(
        {
            "type": "update_ack",
            "client_tx_id": client_tx_id,
            "applied": True,
            "seq": new_seq,
            "epoch": server_epoch,
            "base_version": server_base_ver,
            "reason": None,
        }
    )
    await hub.broadcast_local_clean_update(
        tenant_id=conn.tenant_id,
        canvas_id=conn.canvas_id,
        epoch=server_epoch,
        base_version=server_base_ver,
        seq=new_seq,
        clean_update=applied.clean_update,
        origin_conn_id=conn.connection_id,
        origin_client_tx_id=client_tx_id,
        required_dataset_ids=applied.after_draft.dataset_ids,
        required_rule_set_ids=applied.after_draft.rule_set_ids,
    )
    # 跨实例扇出：发送轻量 PG NOTIFY（不含业务数据与二进制帧，对端实例按 seq 增量回读租户库）
    await emit_canvas_crdt_notify(
        hub.platform_engine,
        {
            "k": "upd",
            "t": str(conn.tenant_id),
            "c": str(conn.canvas_id),
            "e": server_epoch,
            "v": server_base_ver,
            "s": new_seq,
            "src": hub.instance_id,
        },
    )


async def _process_client_text_message(
    *,
    hub: CanvasCrdtHub,
    conn: _WsClientConnection,
    raw_text: str,
) -> None:
    if len(raw_text.encode("utf-8")) > MAX_WS_TEXT_FRAME_BYTES:
        return
    try:
        parsed = json.loads(raw_text)
    except ValueError:
        return
    if not isinstance(parsed, dict):
        return
    msg_type = parsed.get("type")

    if msg_type == "ping":
        ts_val = parsed.get("ts")
        await conn.send_json_safe({"type": "pong", "ts": int(ts_val) if isinstance(ts_val, int) else 0})
        return

    if msg_type == "awareness":
        if not conn.allow_awareness_rate(time.monotonic()):
            return
        try:
            msg = _ClientAwarenessMessage.model_validate(parsed)
            clean_cursor = msg.cursor.clean() if msg.cursor is not None else None
            sel_id = msg.validated_node_id(msg.selected_node_id)
            drg_id = msg.validated_node_id(msg.dragging_node_id) if conn.can_edit else None
        except ValidationError, ValueError:
            return

        room = hub._rooms.get((conn.tenant_id, conn.canvas_id))
        if room is None:
            return
        entry = room.awareness.get(conn.connection_id)
        if entry is None:
            return
        entry.cursor = clean_cursor
        entry.selected_node_id = sel_id
        entry.dragging_node_id = drg_id
        entry.updated_at_mono = time.monotonic()
        await hub.broadcast_awareness(room)

        # 跨实例广播光标位置（不含 display_name，由对端按各自权限范围本地解析）
        await emit_canvas_crdt_notify(
            hub.platform_engine,
            {
                "k": "aw",
                "t": str(conn.tenant_id),
                "c": str(conn.canvas_id),
                "src": hub.instance_id,
                "cid": conn.connection_id,
                "aid": str(conn.account_id),
                "eid": str(conn.employee_id),
                "ce": conn.can_edit,
                "x": clean_cursor["x"] if clean_cursor is not None else None,
                "y": clean_cursor["y"] if clean_cursor is not None else None,
                "sel": sel_id,
                "drg": drg_id,
            },
        )


async def handle_canvas_collab_websocket(
    websocket: WebSocket,
    canvas_id: UUID,
    *,
    clock: UtcClock = utc_now,
) -> None:
    """画布实时 CRDT 协同 WebSocket 入口：子协议一次性票据认证 -> 快照同步 -> 双向洁净室帧循环。"""
    app = websocket.app
    hub: object = getattr(app.state, "canvas_crdt_hub", None)
    platform_session_factory: object = getattr(app.state, "platform_session_factory", None)
    config_store: object = getattr(app.state, "config_store", None)
    policy_runtime: object = getattr(app.state, "policy_runtime", None)
    engine_pool: object = getattr(app.state, "tenant_engine_pool", None)
    mig_url_raw: object = getattr(app.state, "migration_database_url", None)
    resolved_mig_url = mig_url_raw if isinstance(mig_url_raw, str) and mig_url_raw else None

    if not isinstance(hub, CanvasCrdtHub) or not isinstance(platform_session_factory, async_sessionmaker):
        await websocket.close(code=1011)
        return

    if not _is_ws_origin_allowed(websocket):
        await websocket.close(code=4403)
        return

    parsed_ticket = _parse_ws_subprotocol_ticket(websocket)
    if parsed_ticket is None:
        await websocket.close(code=4401)
        return
    tenant_id, ticket_secret, wants_diff_sync = parsed_ticket

    grants_cache = getattr(policy_runtime, "cache", None)
    pool_opt = engine_pool if isinstance(engine_pool, TenantEnginePool) else None

    with (
        bind_migration_database_url(resolved_mig_url),
        bind_config_store(config_store) if isinstance(config_store, ConfigStore) else contextlib.nullcontext(),
    ):
        now = read_clock(clock)
        auth_result = await _authenticate_and_consume_ws_ticket(
            hub=hub,
            platform_session_factory=platform_session_factory,
            engine_pool=pool_opt,
            grants_cache=grants_cache,
            canvas_id=canvas_id,
            tenant_id=tenant_id,
            ticket_secret=ticket_secret,
            now=now,
        )
        if auth_result is None:
            # 握手前拒绝：Starlette 返回 HTTP 403，不回显任何票据或子协议
            await websocket.close(code=4401)
            return

        (
            ctx,
            session_id,
            session_version,
            can_edit,
            can_py,
            snap_bytes,
            doc_epoch,
            doc_base_ver,
            doc_seq,
            own_name,
        ) = auth_result

        # 仅回显协商协议名称，绝不回显 ticket.<secret>
        await websocket.accept(subprotocol=WS_SUBPROTOCOL)

        assert ctx.employee_id is not None
        assert ctx.account_id is not None
        conn_id = uuid4().hex
        conn = _WsClientConnection(
            connection_id=conn_id,
            tenant_id=tenant_id,
            canvas_id=canvas_id,
            account_id=ctx.account_id,
            employee_id=ctx.employee_id,
            session_id=session_id,
            session_version=session_version,
            can_edit=can_edit,
            can_author_python=can_py,
            color=_peer_color(ctx.employee_id),
            websocket=websocket,
            visible_name_cache={ctx.employee_id: own_name},
        )
        existing_room = hub._rooms.get((tenant_id, canvas_id))
        registered = False

        try:
            # 预解析当前房间协作者脱敏姓名（在注册接收推送前先完成初始同步，避免 0x03 增量早于 0x01/0x05 到达）
            if existing_room is not None:
                await hub._ensure_recipient_names(conn, {e.employee_id for e in existing_room.awareness.values()})
                peers = hub.build_peers_payload_for(existing_room, conn)
            else:
                peers = []
            await conn.send_json_safe(
                {
                    "type": "welcome",
                    "connection_id": conn.connection_id,
                    "canvas_id": str(canvas_id),
                    "base_version": doc_base_ver,
                    "epoch": doc_epoch,
                    "seq": doc_seq,
                    "can_edit": conn.can_edit,
                    "awaiting_sync_vector": wants_diff_sync,
                    "self": {
                        "connection_id": conn.connection_id,
                        "employee_id": str(conn.employee_id),
                        "display_name": own_name,
                        "color": conn.color,
                        "can_edit": conn.can_edit,
                    },
                    "peers": peers,
                }
            )

            sync_epoch = doc_epoch
            sync_base_ver = doc_base_ver
            sync_seq = doc_seq
            sync_snap = snap_bytes

            if wants_diff_sync:
                sync_done = False
                fallback_reason: str | None = None
                client_sv_frame: bytes | None = None
                deadline = time.monotonic() + WS_SYNC_VECTOR_WAIT_SECONDS
                while time.monotonic() < deadline and not conn.closed:
                    remaining = max(0.05, deadline - time.monotonic())
                    try:
                        msg = await asyncio.wait_for(websocket.receive(), timeout=remaining)
                    except TimeoutError:
                        fallback_reason = "timeout"
                        break
                    m_type = msg.get("type")
                    if m_type == "websocket.disconnect":
                        return
                    if m_type != "websocket.receive":
                        continue
                    raw_b = msg.get("bytes")
                    raw_t = msg.get("text")
                    if raw_b is not None:
                        client_sv_frame = bytes(raw_b)
                        break
                    if raw_t is not None:
                        # 兼容客户端在 0x04 前发出的心跳 ping，忽略其余文本直至完成同步
                        with contextlib.suppress(Exception):
                            parsed_t = json.loads(raw_t)
                            if isinstance(parsed_t, dict) and parsed_t.get("type") == "ping":
                                ts_v = parsed_t.get("ts")
                                await conn.send_json_safe(
                                    {"type": "pong", "ts": int(ts_v) if isinstance(ts_v, int) else 0}
                                )

                if client_sv_frame is not None:
                    try:
                        c_epoch, c_base_ver, c_seq, c_sv = decode_client_sync_vector_frame(client_sv_frame)
                    except CrdtValidationError:
                        fallback_reason = "invalid_state_vector"
                    else:
                        # 实时复核当前权限并读取最新权威文档与窗口连续性，绝不基于未复核或旧历史生成差分
                        async with hub._open_live_connection_context(conn, now=read_clock(clock)) as live_sync:
                            if live_sync is None:
                                await conn.close_with_reason(
                                    code=4401,
                                    reason="session_revoked",
                                    message="当前登录会话已失效，协同连接已断开",
                                )
                                return
                            live_ctx_s, t_sess_s, canvas_s, doc_s = live_sync
                            if doc_s is None:
                                fallback_reason = "missing_crdt_doc"
                                break_sync_ctx = True
                            else:
                                break_sync_ctx = False
                                cur_draft_s = extract_draft_from_snapshot(bytes(doc_s.snapshot_bytes))
                                can_view_s, can_edit_s, can_py_s = await _evaluate_canvas_collab_access(
                                    live_ctx_s,
                                    t_sess_s,
                                    canvas_s,
                                    extra_dataset_ids=cur_draft_s.dataset_ids,
                                    extra_rule_set_ids=cur_draft_s.rule_set_ids,
                                )
                                if not can_view_s:
                                    await conn.close_with_reason(
                                        code=4403,
                                        reason="permission_revoked",
                                        message="您已失去该画布或依赖数据源的访问权限，实时协同连接已断开",
                                    )
                                    return
                                conn.can_edit = can_edit_s
                                conn.can_author_python = can_py_s
                                sync_epoch = int(doc_s.epoch)
                                sync_base_ver = int(doc_s.base_version)
                                sync_seq = int(doc_s.last_seq)
                                sync_snap = bytes(doc_s.snapshot_bytes)

                                win_row = (
                                    await t_sess_s.execute(
                                        sa.select(
                                            sa.func.count(AnalysisCanvasCrdtUpdate.seq),
                                            sa.func.min(AnalysisCanvasCrdtUpdate.seq),
                                        ).where(
                                            AnalysisCanvasCrdtUpdate.canvas_id == canvas_id,
                                            AnalysisCanvasCrdtUpdate.epoch == sync_epoch,
                                            AnalysisCanvasCrdtUpdate.seq > c_seq,
                                        )
                                    )
                                ).one()
                                win_count = int(win_row[0] or 0)
                                win_min_seq = int(win_row[1]) if win_row[1] is not None else None

                        if not break_sync_ctx:
                            diff_bytes, fallback_reason = compute_state_vector_diff_from_snapshot(
                                current_snapshot=sync_snap,
                                doc_epoch=sync_epoch,
                                doc_base_version=sync_base_ver,
                                doc_seq=sync_seq,
                                client_epoch=c_epoch,
                                client_base_version=c_base_ver,
                                client_seq=c_seq,
                                client_state_vector=c_sv,
                                window_update_count=win_count,
                                window_min_seq=win_min_seq,
                            )
                            if diff_bytes is not None:
                                await conn.send_bytes_safe(
                                    encode_sync_diff_frame(
                                        epoch=sync_epoch,
                                        base_version=sync_base_ver,
                                        seq=sync_seq,
                                        diff_bytes=diff_bytes,
                                    )
                                )
                                await conn.send_json_safe(
                                    {
                                        "type": "sync_complete",
                                        "mode": "diff",
                                        "epoch": sync_epoch,
                                        "base_version": sync_base_ver,
                                        "seq": sync_seq,
                                        "fallback_reason": None,
                                    }
                                )
                                sync_done = True

                if not sync_done:
                    await conn.send_bytes_safe(
                        encode_snapshot_frame(
                            epoch=sync_epoch,
                            base_version=sync_base_ver,
                            seq=sync_seq,
                            snapshot_bytes=sync_snap,
                        )
                    )
                    await conn.send_json_safe(
                        {
                            "type": "sync_complete",
                            "mode": "snapshot",
                            "epoch": sync_epoch,
                            "base_version": sync_base_ver,
                            "seq": sync_seq,
                            "fallback_reason": fallback_reason or "fallback",
                        }
                    )
            else:
                await conn.send_bytes_safe(
                    encode_snapshot_frame(
                        epoch=sync_epoch,
                        base_version=sync_base_ver,
                        seq=sync_seq,
                        snapshot_bytes=sync_snap,
                    )
                )

            room = hub.register_connection(conn, epoch=sync_epoch, seq=sync_seq)
            registered = True
            await hub._ensure_recipient_names(conn, {e.employee_id for e in room.awareness.values()})
            # 通知同画布其他协作者有新成员上线（含跨实例）
            await hub.broadcast_awareness(room)
            await emit_canvas_crdt_notify(
                hub.platform_engine,
                {
                    "k": "aw",
                    "t": str(tenant_id),
                    "c": str(canvas_id),
                    "src": hub.instance_id,
                    "cid": conn.connection_id,
                    "aid": str(conn.account_id),
                    "eid": str(conn.employee_id),
                    "ce": conn.can_edit,
                    "x": None,
                    "y": None,
                    "sel": None,
                    "drg": None,
                },
            )

            while not conn.closed:
                message = await websocket.receive()
                msg_type = message.get("type")
                if msg_type == "websocket.disconnect":
                    break
                if msg_type != "websocket.receive":
                    continue
                raw_bytes = message.get("bytes")
                raw_text = message.get("text")
                if raw_bytes is not None:
                    await _process_client_binary_update(hub=hub, conn=conn, raw_frame=raw_bytes, clock=clock)
                elif raw_text is not None:
                    await _process_client_text_message(hub=hub, conn=conn, raw_text=raw_text)
        except WebSocketDisconnect:
            pass
        finally:
            if registered:
                remaining_room = hub.unregister_connection(conn)
                if remaining_room is not None:
                    await hub.broadcast_peer_left(remaining_room, conn.connection_id)
                await emit_canvas_crdt_notify(
                    hub.platform_engine,
                    {
                        "k": "aw",
                        "t": str(tenant_id),
                        "c": str(canvas_id),
                        "src": hub.instance_id,
                        "cid": conn.connection_id,
                        "left": True,
                    },
                )


__all__ = [
    "ALLOWED_CRDT_ROOTS",
    "ALLOWED_META_KEYS",
    "ALLOWED_NODE_TYPES",
    "CANVAS_CRDT_CHANNEL",
    "FRAME_CLIENT_UPDATE",
    "FRAME_SERVER_UPDATE",
    "FRAME_SNAPSHOT",
    "SERVER_CRDT_CLIENT_ID",
    "WS_SUBPROTOCOL",
    "WS_TICKET_PREFIX",
    "WS_TICKET_TTL_SECONDS",
    "CanonicalCanvasDraft",
    "CanvasCrdtHub",
    "CleanRoomApplyResult",
    "CrdtValidationError",
    "advance_canvas_crdt_baseline_in_tx",
    "apply_client_update_clean_room",
    "build_authoritative_snapshot",
    "create_crdt_doc",
    "decode_client_update_frame",
    "emit_canvas_crdt_notify",
    "encode_server_update_frame",
    "encode_snapshot_frame",
    "ensure_crdt_doc_locked",
    "extract_canonical_draft",
    "extract_draft_from_snapshot",
    "handle_canvas_collab_websocket",
    "issue_canvas_collab_ws_ticket",
    "notify_canvas_crdt_baseline_changed",
    "notify_canvas_crdt_deleted",
    "notify_canvas_crdt_recheck",
]
