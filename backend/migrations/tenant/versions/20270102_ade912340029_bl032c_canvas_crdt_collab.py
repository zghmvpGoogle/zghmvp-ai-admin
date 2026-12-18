"""BL-032C / ADR 0026：新增画布 CRDT 协同文档快照、增量帧日志与一次性 WebSocket 握手票据表。

Revision ID: ade912340029
Revises: ade912340028
Create Date: 2027-01-02 00:00:00+00:00
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

import pycrdt
import sqlalchemy as sa
from alembic import op

revision: str = "ade912340029"
down_revision: str | Sequence[str] | None = "ade912340028"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "analysis_canvas_crdt_docs",
        sa.Column("canvas_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("base_version", sa.Integer(), nullable=False),
        sa.Column("epoch", sa.Integer(), nullable=False, server_default=sa.text("1")),
        sa.Column("snapshot_bytes", sa.LargeBinary(), nullable=False),
        sa.Column("state_vector", sa.LargeBinary(), nullable=False),
        sa.Column("last_seq", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.PrimaryKeyConstraint("canvas_id", name=op.f("pk_analysis_canvas_crdt_docs")),
        sa.ForeignKeyConstraint(
            ["canvas_id"],
            ["analysis_canvases.id"],
            name=op.f("fk_analysis_canvas_crdt_docs_canvas_id_analysis_canvases"),
            ondelete="CASCADE",
        ),
        sa.CheckConstraint("base_version >= 1", name=op.f("ck_analysis_canvas_crdt_docs_base_version_positive")),
        sa.CheckConstraint("epoch >= 1", name=op.f("ck_analysis_canvas_crdt_docs_epoch_positive")),
        sa.CheckConstraint("last_seq >= 0", name=op.f("ck_analysis_canvas_crdt_docs_last_seq_non_negative")),
        sa.CheckConstraint(
            "octet_length(snapshot_bytes) <= 4194304",
            name=op.f("ck_analysis_canvas_crdt_docs_snapshot_bytes_max_4m"),
        ),
        sa.CheckConstraint(
            "octet_length(state_vector) <= 65536",
            name=op.f("ck_analysis_canvas_crdt_docs_state_vector_max_64k"),
        ),
    )

    op.create_table(
        "analysis_canvas_crdt_updates",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("canvas_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("seq", sa.BigInteger(), nullable=False),
        sa.Column("epoch", sa.Integer(), nullable=False),
        sa.Column("update_bytes", sa.LargeBinary(), nullable=False),
        sa.Column("author_account_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("author_employee_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_analysis_canvas_crdt_updates")),
        sa.ForeignKeyConstraint(
            ["canvas_id"],
            ["analysis_canvases.id"],
            name=op.f("fk_analysis_canvas_crdt_updates_canvas_id_analysis_canvases"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["author_employee_id"],
            ["employees.id"],
            name=op.f("fk_analysis_canvas_crdt_updates_author_employee_id_employees"),
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint("canvas_id", "seq", name=op.f("uq_analysis_canvas_crdt_updates_canvas_seq")),
        sa.CheckConstraint("seq >= 1", name=op.f("ck_analysis_canvas_crdt_updates_seq_positive")),
        sa.CheckConstraint("epoch >= 1", name=op.f("ck_analysis_canvas_crdt_updates_epoch_positive")),
        sa.CheckConstraint(
            "octet_length(update_bytes) >= 1 AND octet_length(update_bytes) <= 262144",
            name=op.f("ck_analysis_canvas_crdt_updates_update_bytes_bounded"),
        ),
    )
    op.create_index(
        "ix_analysis_canvas_crdt_updates_canvas_epoch_seq",
        "analysis_canvas_crdt_updates",
        ["canvas_id", "epoch", "seq"],
    )

    op.create_table(
        "analysis_canvas_ws_tickets",
        sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("ticket_hash", sa.String(length=64), nullable=False),
        sa.Column("canvas_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("account_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("employee_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("session_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("session_version", sa.Integer(), nullable=False),
        sa.Column("base_version", sa.Integer(), nullable=False),
        sa.Column("can_edit", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_analysis_canvas_ws_tickets")),
        sa.ForeignKeyConstraint(
            ["canvas_id"],
            ["analysis_canvases.id"],
            name=op.f("fk_analysis_canvas_ws_tickets_canvas_id_analysis_canvases"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["employee_id"],
            ["employees.id"],
            name=op.f("fk_analysis_canvas_ws_tickets_employee_id_employees"),
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint("ticket_hash", name=op.f("uq_analysis_canvas_ws_tickets_ticket_hash")),
        sa.CheckConstraint(
            "char_length(ticket_hash) = 64 AND ticket_hash ~ '^[0-9a-f]{64}$'",
            name=op.f("ck_analysis_canvas_ws_tickets_ticket_hash_hex64"),
        ),
        sa.CheckConstraint("session_version >= 1", name=op.f("ck_analysis_canvas_ws_tickets_session_version_positive")),
        sa.CheckConstraint("base_version >= 1", name=op.f("ck_analysis_canvas_ws_tickets_base_version_positive")),
        sa.CheckConstraint("expires_at > created_at", name=op.f("ck_analysis_canvas_ws_tickets_expires_after_created")),
    )
    op.create_index(
        "ix_analysis_canvas_ws_tickets_canvas_expires",
        "analysis_canvas_ws_tickets",
        ["canvas_id", "expires_at"],
    )
    op.create_index(
        "ix_analysis_canvas_ws_tickets_expires",
        "analysis_canvas_ws_tickets",
        ["expires_at"],
    )


def _canonical_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _normalize_node_for_compare(raw: Mapping[str, Any]) -> dict[str, Any]:
    out = dict(raw)
    label = out.get("label")
    if label is None or (isinstance(label, str) and not label.strip()):
        out.pop("label", None)
    elif isinstance(label, str):
        out["label"] = label.strip()
    return out


def _normalize_group_for_compare(raw: Mapping[str, Any], live_nodes: set[str]) -> dict[str, Any]:
    return {
        "id": raw.get("id"),
        "label": raw.get("label"),
        "node_ids": [nid for nid in (raw.get("node_ids") or []) if isinstance(nid, str) and nid in live_nodes],
        "color": raw.get("color", None),
        "collapsed": bool(raw.get("collapsed", False)),
    }


def _normalize_param_for_compare(raw: Mapping[str, Any]) -> dict[str, Any]:
    out = dict(raw)
    if out.get("default_value") is None:
        out.pop("default_value", None)
    return out


def _formal_canvas_canonical_maps(
    *,
    name: str,
    definition: Mapping[str, Any],
    parameters: Sequence[Mapping[str, Any]],
) -> dict[str, dict[str, str]]:
    raw_nodes_val = definition.get("nodes")
    raw_nodes: list[Any] = raw_nodes_val if isinstance(raw_nodes_val, list) else []
    nodes_map: dict[str, str] = {}
    for item in raw_nodes:
        if isinstance(item, Mapping) and isinstance(item.get("id"), str):
            norm = _normalize_node_for_compare(item)
            nodes_map[str(item["id"])] = _canonical_json(norm)
    live_nodes = set(nodes_map)

    raw_positions_val = definition.get("positions")
    raw_positions: Mapping[str, Any] = raw_positions_val if isinstance(raw_positions_val, Mapping) else {}
    positions_map: dict[str, str] = {}
    for nid, pos in raw_positions.items():
        if isinstance(nid, str) and nid in live_nodes and isinstance(pos, Mapping):
            positions_map[nid] = _canonical_json({"x": int(pos["x"]), "y": int(pos["y"])})

    raw_edges_val = definition.get("edges")
    raw_edges: list[Any] = raw_edges_val if isinstance(raw_edges_val, list) else []
    edges_map: dict[str, str] = {}
    for item in raw_edges:
        if (
            isinstance(item, Mapping)
            and isinstance(item.get("id"), str)
            and item.get("source") in live_nodes
            and item.get("target") in live_nodes
        ):
            edges_map[str(item["id"])] = _canonical_json(dict(item))

    raw_groups_val = definition.get("groups")
    raw_groups: list[Any] = raw_groups_val if isinstance(raw_groups_val, list) else []
    groups_map: dict[str, str] = {}
    for item in raw_groups:
        if isinstance(item, Mapping) and isinstance(item.get("id"), str):
            groups_map[str(item["id"])] = _canonical_json(_normalize_group_for_compare(item, live_nodes))

    params_map: dict[str, str] = {}
    for item in parameters or ():
        if isinstance(item, Mapping) and isinstance(item.get("name"), str):
            params_map[str(item["name"])] = _canonical_json(_normalize_param_for_compare(item))

    return {
        "nodes": nodes_map,
        "positions": positions_map,
        "edges": edges_map,
        "groups": groups_map,
        "parameters": params_map,
        "meta": {"schema_version": "2", "name": name.strip()},
    }


def _snapshot_canonical_maps(snapshot_bytes: bytes) -> dict[str, dict[str, str]] | None:
    try:
        doc = pycrdt.Doc()
        for root_name in ("nodes", "positions", "edges", "groups", "parameters", "meta"):
            doc[root_name] = pycrdt.Map()
        doc.apply_update(bytes(snapshot_bytes))

        nodes_raw = dict(doc["nodes"])
        nodes_map: dict[str, str] = {}
        for k, v in nodes_raw.items():
            parsed = json.loads(str(v))
            if not isinstance(parsed, dict):
                return None
            nodes_map[str(k)] = _canonical_json(_normalize_node_for_compare(parsed))
        live_nodes = set(nodes_map)

        positions_map: dict[str, str] = {}
        for k, v in dict(doc["positions"]).items():
            if str(k) not in live_nodes:
                continue
            parsed = json.loads(str(v))
            if not isinstance(parsed, dict):
                return None
            positions_map[str(k)] = _canonical_json({"x": int(parsed["x"]), "y": int(parsed["y"])})

        edges_map: dict[str, str] = {}
        for k, v in dict(doc["edges"]).items():
            parsed = json.loads(str(v))
            if not isinstance(parsed, dict):
                return None
            if parsed.get("source") in live_nodes and parsed.get("target") in live_nodes:
                edges_map[str(k)] = _canonical_json(parsed)

        groups_map: dict[str, str] = {}
        for k, v in dict(doc["groups"]).items():
            parsed = json.loads(str(v))
            if not isinstance(parsed, dict):
                return None
            groups_map[str(k)] = _canonical_json(_normalize_group_for_compare(parsed, live_nodes))

        params_map: dict[str, str] = {}
        for k, v in dict(doc["parameters"]).items():
            parsed = json.loads(str(v))
            if not isinstance(parsed, dict):
                return None
            params_map[str(k)] = _canonical_json(_normalize_param_for_compare(parsed))

        meta_raw = {str(k): str(v) for k, v in dict(doc["meta"]).items()}
        if "name" in meta_raw:
            meta_raw["name"] = meta_raw["name"].strip()
        return {
            "nodes": nodes_map,
            "positions": positions_map,
            "edges": edges_map,
            "groups": groups_map,
            "parameters": params_map,
            "meta": meta_raw,
        }
    except Exception:
        return None


def downgrade() -> None:
    conn = op.get_bind()

    pending_updates = conn.execute(sa.text("SELECT COUNT(*) FROM analysis_canvas_crdt_updates")).scalar_one()
    if int(pending_updates) > 0:
        raise RuntimeError(
            f"无法无损降级 ade912340029：检测到 {int(pending_updates)} 条未发布的画布协同增量记录，"
            "拒绝执行有损降级；请先完成正式保存或清理后再重试"
        )

    doc_rows = conn.execute(
        sa.text(
            "SELECT d.canvas_id, d.base_version, d.snapshot_bytes, "
            "c.version, c.name, c.definition, c.parameters "
            "FROM analysis_canvas_crdt_docs d "
            "LEFT JOIN analysis_canvases c ON c.id = d.canvas_id"
        )
    ).all()
    unpublished_docs = 0
    for _canvas_id, doc_base_ver, snapshot_bytes, canvas_ver, canvas_name, canvas_def, canvas_params in doc_rows:
        if canvas_ver is None or int(doc_base_ver) != int(canvas_ver):
            unpublished_docs += 1
            continue
        if not isinstance(canvas_def, Mapping) or not isinstance(canvas_name, str):
            unpublished_docs += 1
            continue
        snap_maps = _snapshot_canonical_maps(bytes(snapshot_bytes))
        if snap_maps is None:
            unpublished_docs += 1
            continue
        formal_maps = _formal_canvas_canonical_maps(
            name=canvas_name,
            definition=canvas_def,
            parameters=canvas_params if isinstance(canvas_params, Sequence) else (),
        )
        if snap_maps != formal_maps:
            unpublished_docs += 1

    if unpublished_docs > 0:
        raise RuntimeError(
            f"无法无损降级 ade912340029：检测到 {unpublished_docs} 个包含未发布或已压实协同草稿改动的画布文档，"
            "拒绝执行有损降级；请先正式保存后再重试"
        )

    op.drop_index("ix_analysis_canvas_ws_tickets_expires", table_name="analysis_canvas_ws_tickets")
    op.drop_index("ix_analysis_canvas_ws_tickets_canvas_expires", table_name="analysis_canvas_ws_tickets")
    op.drop_table("analysis_canvas_ws_tickets")

    op.drop_index("ix_analysis_canvas_crdt_updates_canvas_epoch_seq", table_name="analysis_canvas_crdt_updates")
    op.drop_table("analysis_canvas_crdt_updates")

    op.drop_table("analysis_canvas_crdt_docs")
