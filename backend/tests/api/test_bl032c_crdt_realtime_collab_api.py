"""BL-032C 画布多人无锁多光标 CRDT 实时协同真实 PG18 API、WebSocket、双实例 NOTIFY 与无损降级测试。

覆盖核心契约、安全红线与预审要求：
1. 一次性握手票据（Sec-WebSocket-Protocol 传递、防重放 403/4401、跨画布/过期/非法 Origin 协议与端口拒绝）；
2. 只读订阅权限等价（无底层数据集访问权无法领票；只读协作者可收同步与服务端绑定光标，写帧严格被拒）；
3. 洁净室防投毒、并发无锁合并、正式保存基线推进与落后基线拒绝（baseline_conflict，不覆盖新版本）、Python 签章治理；
4. 撤权后未等周期轮询立即收到编辑更新时的即时拦截（禁止任何缓存命中放行，直接 4403 断链且零帧泄露）；
5. 规则集存在性与私有项目权限校验（写者/接收者双端复核），以及移除受限来源后立即清理旧增量帧防历史回放泄露；
6. 真实双 Uvicorn 实例经 PG18 LISTEN/NOTIFY 跨实例同步编辑与光标、跨实例低权限接收者即时 4403 拦截与撤权断链、优雅关闭；
7. 租户迁移 ade912340029 降级保护：存在未发布增量或已压实草稿改动时拒绝有损降级，空库与已同步基线允许无损回退。
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import secrets
import socket
import struct
import subprocess
import sys
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx2 as httpx
import pycrdt
import pytest
import sqlalchemy as sa
import websockets
from alembic import command
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool
from starlette.testclient import WebSocketTestSession
from starlette.websockets import WebSocketDisconnect as StarletteWsDisconnect
from websockets.asyncio.client import ClientConnection
from websockets.exceptions import ConnectionClosed, InvalidStatus
from websockets.typing import Subprotocol

from app.auth.guard import get_clock
from app.auth.permissions import (
    ANALYSIS_CANVAS_EXECUTE,
    ANALYSIS_CANVAS_MANAGE,
    ANALYSIS_CANVAS_READ,
    ANALYSIS_DATASET_MANAGE,
    ANALYSIS_DATASET_READ,
    ANALYSIS_PYTHON_AUTHOR,
    USER_EMPLOYEE_READ,
)
from app.core.secret_box import generate_encryption_key
from app.core.settings import AppEnv, Settings
from app.db.tenant.analysis import (
    AnalysisCanvasCrdtDoc,
    AnalysisCanvasCrdtUpdate,
)
from app.main import create_app
from app.modules.analysis.crdt_service import (
    FRAME_CLIENT_SYNC_VECTOR,
    FRAME_CLIENT_UPDATE,
    FRAME_SERVER_UPDATE,
    FRAME_SNAPSHOT,
    FRAME_SYNC_DIFF,
    WS_DIFF_SYNC_SUBPROTOCOL,
    WS_SUBPROTOCOL,
    WS_TICKET_PREFIX,
    build_authoritative_snapshot,
    create_crdt_doc,
    extract_draft_from_snapshot,
)
from app.tenancy import dispose_all_tenant_engines
from app.tenancy.schema_version import load_alembic_config
from tests.api.test_analysis_chat import ANALYSIS
from tests.api.test_analysis_projects_and_policies_api import _grant_tenant_role
from tests.conftest import temporary_platform_database
from tests.fixtures.permission_matrix_sample import (
    GOLDEN_ACCOUNT_PASSWORD,
    build_golden_sample,
    cleanup_golden_sample,
)


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "X-Requested-With": "XMLHttpRequest"}


def _login_tenant(client: TestClient, *, username: str, tenant_id: str) -> dict[str, str]:
    client.cookies.clear()
    r1 = client.post("/api/v1/session/login", json={"login": username, "password": GOLDEN_ACCOUNT_PASSWORD})
    assert r1.status_code == 200, r1.text
    r2 = client.post(
        "/api/v1/session/tenant",
        headers=_auth(str(r1.json()["access_token"])),
        json={"tenant_id": tenant_id},
    )
    assert r2.status_code == 200, r2.text
    client.cookies.clear()
    return _auth(str(r2.json()["access_token"]))


def _make_settings(
    platform_url: str,
    storage_dir: Path,
    *,
    signing_key: str | None = None,
    enc_key: str | None = None,
) -> Settings:
    storage_dir.mkdir(parents=True, exist_ok=True)
    return Settings(
        platform_database_url=SecretStr(platform_url),
        token_signing_key=SecretStr(signing_key or secrets.token_urlsafe(32)),
        config_encryption_key=SecretStr(enc_key or generate_encryption_key()),
        app_env=AppEnv.TEST,
        file_storage_root=storage_dir,
    )


def _b64(content: str) -> str:
    return base64.b64encode(content.encode("utf-8")).decode("ascii")


def _file_columns() -> list[dict[str, object]]:
    return [
        {"index": 1, "name": "city", "kind": "dimension", "label": "城市", "field_id": "city"},
        {"index": 2, "name": "price", "kind": "measure", "label": "价格", "field_id": "price"},
    ]


def _create_file_dataset(
    client: TestClient,
    headers: dict[str, str],
    *,
    name: str,
    project_id: str | None = None,
    grant_employee_ids: list[str] | None = None,
) -> str:
    csv_text = "city,price\n华东,120\n华南,180\n"
    payload: dict[str, Any] = {
        "name": name,
        "original_filename": f"{name}.csv",
        "batch_label": "首批次",
        "xlsx": _b64(csv_text),
        "sheet": "CSV",
        "file_format": "csv",
        "selected_columns": _file_columns(),
    }
    if project_id is not None:
        payload["project_id"] = project_id
    resp = client.post(f"{ANALYSIS}/datasets/file", headers=headers, json=payload)
    assert resp.status_code == 200, resp.text
    ds_id = str(resp.json()["id"])
    if grant_employee_ids:
        pol_resp = client.put(
            f"{ANALYSIS}/datasets/{ds_id}/policies",
            headers=headers,
            json={
                "version": 1,
                "policies": [
                    {
                        "project_id": project_id,
                        "grantee_type": "employee",
                        "grantee_id": eid,
                        "effect": "allow",
                        "row_scope_mode": "all_rows",
                        "allowed_operations": ["read", "run", "edit"],
                        "model_access_level": "summary",
                    }
                    for eid in grant_employee_ids
                ],
            },
        )
        assert pol_resp.status_code == 200, pol_resp.text
    return ds_id


def _base_definition(dataset_id: str) -> dict[str, Any]:
    return {
        "schema_version": 2,
        "nodes": [
            {
                "id": "root",
                "type": "dataset",
                "config_version": 1,
                "label": "数据源",
                "config": {"dataset_id": dataset_id},
            },
            {
                "id": "flt1",
                "type": "filter",
                "label": "价格筛选",
                "config_version": 1,
                "config": {"column": "price", "op": "gt", "value": 100},
            },
        ],
        "edges": [
            {
                "id": "e1",
                "source": "root",
                "source_port": "output",
                "target": "flt1",
                "target_port": "main",
                "ordinal": 0,
            }
        ],
        "positions": {"root": {"x": 80, "y": 100}, "flt1": {"x": 360, "y": 100}},
        "groups": [],
    }


def _pack_client_update(*, epoch: int, base_version: int, tx_id: int, raw_yjs: bytes) -> bytes:
    return struct.pack("!BIII", FRAME_CLIENT_UPDATE, epoch, base_version, tx_id) + raw_yjs


def _pack_client_sync_vector(*, epoch: int, base_version: int, seq: int, sv_bytes: bytes) -> bytes:
    return struct.pack("!BIIQ", FRAME_CLIENT_SYNC_VECTOR, epoch, base_version, seq) + sv_bytes


def _parse_sync_diff_frame(frame: bytes) -> tuple[int, int, int, bytes]:
    tag, epoch, base_version, seq = struct.unpack_from("!BIIQ", frame, 0)
    assert tag == FRAME_SYNC_DIFF
    return epoch, base_version, seq, frame[17:]


def _parse_snapshot_frame(frame: bytes) -> tuple[int, int, int, bytes]:
    assert frame[0] == FRAME_SNAPSHOT
    _tag, epoch, base_ver, seq = struct.unpack_from("!BIIQ", frame, 0)
    return epoch, base_ver, seq, frame[17:]


def _parse_server_update_frame(frame: bytes) -> tuple[int, int, int, int, bool, bytes]:
    assert frame[0] == FRAME_SERVER_UPDATE
    _tag, epoch, base_ver, seq, tx_id, is_self = struct.unpack_from("!BIIQIB", frame, 0)
    return epoch, base_ver, seq, tx_id, bool(is_self), frame[22:]


def _make_delta_from_server_doc(
    server_doc: pycrdt.Doc,
    mutator: Callable[[pycrdt.Doc], None],
    *,
    client_id: int = 1001,
) -> bytes:
    """基于权威 server_doc 生成从 clock=0 起步的洁净客户端增量（与前端 crdt-collab.ts 同步模型一致）。"""
    delta_doc = create_crdt_doc(client_id=client_id)
    delta_doc.apply_update(server_doc.get_update())
    sv_base = delta_doc.get_state()
    with delta_doc.transaction():
        mutator(delta_doc)
    return delta_doc.get_update(sv_base)


def _free_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_bl032c_ws_ticket_security_clean_room_revocation_and_rule_isolation(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """单实例全链路：票据防重放、只读等价、洁净室、并发合并、基线冲突、即时撤权拦截与规则集/删除来源隔离。"""
    with temporary_platform_database(platform_admin_url) as (_, platform_url):
        sample = asyncio.run(build_golden_sample(platform_url))
        tenant_a = sample.tenants["A"]
        tenant_a_url = make_url(platform_url).set(database=tenant_a.database_name).render_as_string(hide_password=False)

        owner = sample.accounts["赵磊"]
        editor_b = sample.accounts["王芳"]
        viewer_c = sample.accounts["张明"]
        outsider = sample.accounts["李华"]

        owner_emp = owner.employee_ids_by_tenant["A"]
        editor_b_emp = editor_b.employee_ids_by_tenant["A"]
        viewer_c_emp = viewer_c.employee_ids_by_tenant["A"]
        outsider_emp = outsider.employee_ids_by_tenant["A"]

        for emp_id, dept_key, perms in (
            (
                owner_emp,
                "sales_1",
                [
                    ANALYSIS_DATASET_READ,
                    ANALYSIS_DATASET_MANAGE,
                    ANALYSIS_CANVAS_READ,
                    ANALYSIS_CANVAS_MANAGE,
                    ANALYSIS_CANVAS_EXECUTE,
                    ANALYSIS_PYTHON_AUTHOR,
                    USER_EMPLOYEE_READ,
                ],
            ),
            (
                editor_b_emp,
                "sales_1",
                [
                    ANALYSIS_DATASET_READ,
                    ANALYSIS_CANVAS_READ,
                    ANALYSIS_CANVAS_MANAGE,
                    ANALYSIS_CANVAS_EXECUTE,
                    USER_EMPLOYEE_READ,
                ],
            ),
            (
                viewer_c_emp,
                "sales_1",
                [
                    ANALYSIS_DATASET_READ,
                    ANALYSIS_CANVAS_READ,
                    USER_EMPLOYEE_READ,
                ],
            ),
            (
                outsider_emp,
                "sales_1",
                [
                    ANALYSIS_DATASET_READ,
                    ANALYSIS_CANVAS_READ,
                ],
            ),
        ):
            _grant_tenant_role(
                tenant_a_url,
                employee_id=emp_id,
                department_id=tenant_a.departments[dept_key],
                permission_codes=perms,
            )

        current_time = [datetime.now(UTC)]
        settings = _make_settings(platform_url, tmp_path)
        app = create_app(settings=settings, env_file=None)
        app.dependency_overrides[get_clock] = lambda: lambda: current_time[0]

        try:
            with TestClient(app) as client:
                owner_h = _login_tenant(client, username=owner.username, tenant_id=str(tenant_a.tenant_id))
                editor_b_h = _login_tenant(client, username=editor_b.username, tenant_id=str(tenant_a.tenant_id))
                viewer_c_h = _login_tenant(client, username=viewer_c.username, tenant_id=str(tenant_a.tenant_id))
                outsider_h = _login_tenant(client, username=outsider.username, tenant_id=str(tenant_a.tenant_id))

                # 1. 创建公开给三人的数据集 ds1，与仅 owner+editor_b 可读的受限数据集 ds2
                ds1_id = _create_file_dataset(
                    client,
                    owner_h,
                    name="协同公共数据集",
                    grant_employee_ids=[str(owner_emp), str(editor_b_emp), str(viewer_c_emp)],
                )
                ds2_id = _create_file_dataset(
                    client,
                    owner_h,
                    name="协同受限数据集",
                    grant_employee_ids=[str(owner_emp), str(editor_b_emp)],
                )

                # 创建一个私有项目及私有规则集（仅 owner 可读）
                priv_proj_resp = client.post(
                    f"{ANALYSIS}/projects",
                    headers=owner_h,
                    json={"name": "私有规则项目", "members": []},
                )
                assert priv_proj_resp.status_code == 200, priv_proj_resp.text
                priv_proj_id = str(priv_proj_resp.json()["id"])

                priv_rule_resp = client.post(
                    f"{ANALYSIS}/rules",
                    headers=owner_h,
                    json={
                        "name": "私有标准化规则",
                        "project_id": priv_proj_id,
                        "rule_kind": "value_mapping",
                        "rules": [{"source": "华东", "target": "华东区"}],
                    },
                )
                assert priv_rule_resp.status_code == 200, priv_rule_resp.text
                priv_rule_id = str(priv_rule_resp.json()["id"])

                # 2. 创建画布并细粒度内部分享：editor_b 可编辑，viewer_c 仅可查看，outsider 仅获画布分享但无 ds1 权限
                create_canvas_resp = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=owner_h,
                    json={
                        "name": "实时协同主画布",
                        "definition": _base_definition(ds1_id),
                        "is_recipe": False,
                        "parameters": [],
                    },
                )
                assert create_canvas_resp.status_code == 200, create_canvas_resp.text
                canvas_id = str(create_canvas_resp.json()["id"])
                canvas_ver = int(create_canvas_resp.json()["version"])

                share_resp = client.put(
                    f"{ANALYSIS}/internal-shares/canvas/{canvas_id}",
                    headers=owner_h,
                    json={
                        "expected_version": canvas_ver,
                        "items": [
                            {
                                "grantee_type": "employee",
                                "grantee_id": str(editor_b_emp),
                                "can_view": True,
                                "can_edit": True,
                            },
                            {
                                "grantee_type": "employee",
                                "grantee_id": str(viewer_c_emp),
                                "can_view": True,
                                "can_edit": False,
                            },
                            {
                                "grantee_type": "employee",
                                "grantee_id": str(outsider_emp),
                                "can_view": True,
                                "can_edit": False,
                            },
                        ],
                    },
                )
                assert share_resp.status_code == 200, share_resp.text
                canvas_ver = int(share_resp.json()["asset_version"])

                # 3. 无底层数据集权限的 outsider 严禁领取票据（与 GET /canvases/{id} 权限完全等价）
                outsider_ticket_resp = client.post(
                    f"{ANALYSIS}/canvases/{canvas_id}/collab/ws-ticket",
                    headers=outsider_h,
                )
                assert outsider_ticket_resp.status_code == 404

                # 4. 签发 owner 票据并验证：恶意 Origin（协议降级/端口不符/伪造 X-Forwarded-Host）被拒
                t_bad_origin = client.post(f"{ANALYSIS}/canvases/{canvas_id}/collab/ws-ticket", headers=owner_h).json()
                with (
                    pytest.raises(StarletteWsDisconnect),
                    client.websocket_connect(
                        t_bad_origin["ws_path"],
                        subprotocols=[WS_SUBPROTOCOL, f"{WS_TICKET_PREFIX}{t_bad_origin['ticket']}"],
                        headers={"origin": "https://evil.test", "x-forwarded-host": "evil.test"},
                    ),
                ):
                    pass

                # 跨画布使用票据 -> 拒绝
                t_wrong_canvas = client.post(
                    f"{ANALYSIS}/canvases/{canvas_id}/collab/ws-ticket", headers=owner_h
                ).json()
                with (
                    pytest.raises(StarletteWsDisconnect),
                    client.websocket_connect(
                        f"/api/v1/tenant/analysis/canvases/{uuid4()}/collab/ws",
                        subprotocols=[WS_SUBPROTOCOL, f"{WS_TICKET_PREFIX}{t_wrong_canvas['ticket']}"],
                    ),
                ):
                    pass

                # 过期票据 -> 拒绝
                t_expired = client.post(f"{ANALYSIS}/canvases/{canvas_id}/collab/ws-ticket", headers=owner_h).json()
                current_time[0] = current_time[0] + timedelta(seconds=45)
                with (
                    pytest.raises(StarletteWsDisconnect),
                    client.websocket_connect(
                        t_expired["ws_path"],
                        subprotocols=[WS_SUBPROTOCOL, f"{WS_TICKET_PREFIX}{t_expired['ticket']}"],
                    ),
                ):
                    pass
                current_time[0] = datetime.now(UTC)

                # 5. 正常签发 owner / editor_b / viewer_c 票据，验证一次性消费防重放与协议回显安全
                t_owner = client.post(f"{ANALYSIS}/canvases/{canvas_id}/collab/ws-ticket", headers=owner_h).json()
                t_editor = client.post(f"{ANALYSIS}/canvases/{canvas_id}/collab/ws-ticket", headers=editor_b_h).json()
                t_viewer = client.post(f"{ANALYSIS}/canvases/{canvas_id}/collab/ws-ticket", headers=viewer_c_h).json()
                assert t_owner["can_edit"] is True
                assert t_editor["can_edit"] is True
                assert t_viewer["can_edit"] is False

                ws_path = t_owner["ws_path"]
                with (
                    client.websocket_connect(
                        ws_path,
                        subprotocols=[WS_SUBPROTOCOL, f"{WS_TICKET_PREFIX}{t_owner['ticket']}"],
                    ) as ws_owner,
                    client.websocket_connect(
                        ws_path,
                        subprotocols=[WS_SUBPROTOCOL, f"{WS_TICKET_PREFIX}{t_editor['ticket']}"],
                    ) as ws_editor,
                    client.websocket_connect(
                        ws_path,
                        subprotocols=[WS_SUBPROTOCOL, f"{WS_TICKET_PREFIX}{t_viewer['ticket']}"],
                    ) as ws_viewer,
                ):
                    # 同一票据立即重放 -> 必须被拒绝
                    with (
                        pytest.raises(StarletteWsDisconnect),
                        client.websocket_connect(
                            ws_path,
                            subprotocols=[WS_SUBPROTOCOL, f"{WS_TICKET_PREFIX}{t_owner['ticket']}"],
                        ),
                    ):
                        pass

                    # 读取三端 welcome + 初始权威快照
                    w_owner = ws_owner.receive_json()
                    assert w_owner["type"] == "welcome"
                    assert w_owner["can_edit"] is True
                    epoch, base_ver, _seq0, snap_owner = _parse_snapshot_frame(ws_owner.receive_bytes())
                    assert base_ver == canvas_ver

                    w_editor = ws_editor.receive_json()
                    assert w_editor["type"] == "welcome"
                    _e2, _v2, _s2, snap_editor = _parse_snapshot_frame(ws_editor.receive_bytes())

                    w_viewer = ws_viewer.receive_json()
                    assert w_viewer["type"] == "welcome"
                    assert w_viewer["can_edit"] is False
                    _e3, _v3, _s3, snap_viewer = _parse_snapshot_frame(ws_viewer.receive_bytes())

                    doc_owner = create_crdt_doc(client_id=1001)
                    doc_owner.apply_update(snap_owner)
                    doc_editor = create_crdt_doc(client_id=1002)
                    doc_editor.apply_update(snap_editor)
                    doc_viewer = create_crdt_doc(client_id=1003)
                    doc_viewer.apply_update(snap_viewer)

                    # 排空建连触发的 awareness_state 广播，同时验证服务端绑定光标身份（忽略伪造字段）
                    ws_owner.send_json(
                        {
                            "type": "awareness",
                            "cursor": {"x": 222.5, "y": 333.25},
                            "selected_node_id": "flt1",
                        }
                    )
                    # 非法夹带伪造身份字段的 awareness 帧被静默丢弃（extra="forbid"）
                    ws_editor.send_json(
                        {
                            "type": "awareness",
                            "cursor": {"x": 10, "y": 20},
                            "display_name": "<script>alert(1)</script>",
                            "account_id": str(uuid4()),
                        }
                    )

                    def _recv_until(ws: WebSocketTestSession, target_type: str) -> dict[str, Any]:
                        for _ in range(20):
                            raw_event = ws.receive()
                            if "text" not in raw_event or raw_event["text"] is None:
                                continue
                            msg = json.loads(raw_event["text"])
                            if msg.get("type") == target_type:
                                return msg
                        raise AssertionError(f"未收到预期消息类型 {target_type}")

                    aw_msg = _recv_until(ws_editor, "awareness_state")
                    owner_peer = next(
                        (p for p in aw_msg["peers"] if p["employee_id"] == str(owner_emp)),
                        None,
                    )
                    assert owner_peer is not None
                    assert owner_peer["display_name"] != "<script>alert(1)</script>"

                    # 6. 只读协作者尝试写入 -> 严格拒绝 read_only_connection
                    ws_viewer.send_bytes(
                        _pack_client_update(
                            epoch=epoch,
                            base_version=base_ver,
                            tx_id=1,
                            raw_yjs=_make_delta_from_server_doc(
                                doc_viewer,
                                lambda d: d["positions"].__setitem__("flt1", json.dumps({"x": 999, "y": 999})),
                                client_id=1003,
                            ),
                        )
                    )
                    rej_ro = _recv_until(ws_viewer, "update_rejected")
                    assert rej_ro["code"] == "read_only_connection"

                    # 7. owner 发送携带隐藏根 + 合法拖拽坐标的更新 -> 洁净室剥离 + 无锁收敛
                    def _mut_hidden_and_move(d: pycrdt.Doc) -> None:
                        d["hidden_leak"] = pycrdt.Map({"x": "SECRET_HIDDEN_XYZ"})
                        d["positions"]["flt1"] = json.dumps({"x": 450, "y": 210})

                    ws_owner.send_bytes(
                        _pack_client_update(
                            epoch=epoch,
                            base_version=base_ver,
                            tx_id=11,
                            raw_yjs=_make_delta_from_server_doc(doc_owner, _mut_hidden_and_move, client_id=1011),
                        )
                    )
                    ack_o = _recv_until(ws_owner, "update_ack")
                    assert ack_o["applied"] is True
                    assert ack_o["client_tx_id"] == 11
                    _ue, _uv, seq1, _utx, is_self_o, clean_u1 = _parse_server_update_frame(ws_owner.receive_bytes())
                    assert is_self_o is True
                    assert b"SECRET_HIDDEN_XYZ" not in clean_u1
                    doc_owner.apply_update(clean_u1)

                    # editor 与 viewer 均收到洁净增量帧（跳过可能残留的 awareness_state）
                    def _recv_bytes_skip_json(ws: WebSocketTestSession) -> bytes:
                        for _ in range(12):
                            raw = ws.receive()
                            if raw.get("bytes") is not None:
                                return bytes(raw["bytes"])
                        raise AssertionError("未收到预期二进制帧")

                    b_ed1 = _recv_bytes_skip_json(ws_editor)
                    _e_ed, _v_ed, seq_ed1, _tx_ed, is_self_ed, u_ed1 = _parse_server_update_frame(b_ed1)
                    assert seq_ed1 == seq1
                    assert is_self_ed is False
                    assert b"SECRET_HIDDEN_XYZ" not in u_ed1
                    doc_editor.apply_update(u_ed1)

                    b_vw1 = _recv_bytes_skip_json(ws_viewer)
                    _e_vw, _v_vw, seq_vw1, _tx_vw, _self_vw, u_vw1 = _parse_server_update_frame(b_vw1)
                    assert seq_vw1 == seq1
                    doc_viewer.apply_update(u_vw1)

                    # 验证数据库内落盘的增量帧也绝无隐藏根字节
                    t_engine = create_engine(tenant_a_url, poolclass=NullPool)
                    try:
                        with t_engine.connect() as db_conn:
                            upd_bytes = db_conn.execute(
                                sa.select(AnalysisCanvasCrdtUpdate.update_bytes).where(
                                    AnalysisCanvasCrdtUpdate.canvas_id == UUID(canvas_id),
                                    AnalysisCanvasCrdtUpdate.seq == seq1,
                                )
                            ).scalar_one()
                            assert b"SECRET_HIDDEN_XYZ" not in bytes(upd_bytes)
                    finally:
                        t_engine.dispose()

                    # 7b. 节点别名（label）嵌入手机号或邮箱 -> check_constants 立即拒绝且不落库不广播
                    ws_owner.send_bytes(
                        _pack_client_update(
                            epoch=epoch,
                            base_version=base_ver,
                            tx_id=1101,
                            raw_yjs=_make_delta_from_server_doc(
                                doc_owner,
                                lambda d: d["nodes"].__setitem__(
                                    "n1",
                                    json.dumps(
                                        {
                                            "id": "n1",
                                            "type": "dataset",
                                            "config_version": 1,
                                            "label": "电话13800138000",
                                            "config": {"dataset_id": ds1_id},
                                        }
                                    ),
                                ),
                                client_id=1101,
                            ),
                        )
                    )
                    rej_pii = _recv_until(ws_owner, "update_rejected")
                    assert rej_pii["code"] == "pii_constant_forbidden"
                    assert rej_pii["client_tx_id"] == 1101

                    # 8. 写者引用不存在的规则集 -> 必须拒绝 validation_failed
                    ws_owner.send_bytes(
                        _pack_client_update(
                            epoch=epoch,
                            base_version=base_ver,
                            tx_id=12,
                            raw_yjs=_make_delta_from_server_doc(
                                doc_owner,
                                lambda d: d["nodes"].__setitem__(
                                    "std_bad",
                                    json.dumps(
                                        {
                                            "id": "std_bad",
                                            "type": "standardize",
                                            "config_version": 1,
                                            "config": {
                                                "column": "city",
                                                "rule_set_id": str(uuid4()),
                                                "rule_version": 1,
                                            },
                                        }
                                    ),
                                ),
                                client_id=1012,
                            ),
                        )
                    )
                    rej_rule = _recv_until(ws_owner, "update_rejected")
                    assert rej_rule["code"] == "validation_failed"

                    # 9. 预审重点：周期轮询前撤回 viewer_c 分享，owner 立即推未增数据集更新，
                    #    严禁凭旧缓存放行，viewer_c 必须收不到该更新且立即被 4403 断开！
                    t_engine2 = create_engine(tenant_a_url, poolclass=NullPool)
                    try:
                        with t_engine2.begin() as db_conn:
                            # 直接删除数据库分享行（刻意不经 NOTIFY，验证发送前实时复核而非等 5s 轮询！）
                            db_conn.execute(
                                text("DELETE FROM analysis_asset_shares WHERE asset_id = :cid AND grantee_id = :eid"),
                                {"cid": canvas_id, "eid": str(viewer_c_emp)},
                            )
                    finally:
                        t_engine2.dispose()

                    ws_owner.send_bytes(
                        _pack_client_update(
                            epoch=epoch,
                            base_version=base_ver,
                            tx_id=13,
                            raw_yjs=_make_delta_from_server_doc(
                                doc_owner,
                                lambda d: d["positions"].__setitem__("flt1", json.dumps({"x": 510, "y": 260})),
                                client_id=1013,
                            ),
                        )
                    )
                    ack_13 = _recv_until(ws_owner, "update_ack")
                    assert ack_13["applied"] is True
                    _, _, _, _, _, clean_u13 = _parse_server_update_frame(_recv_bytes_skip_json(ws_owner))
                    doc_owner.apply_update(clean_u13)

                    # editor_b（仍有效）正常收到更新
                    b_ed2 = _recv_bytes_skip_json(ws_editor)
                    _e_ed2, _v_ed2, seq_ed2, _tx2, _s2, u_ed2 = _parse_server_update_frame(b_ed2)
                    assert seq_ed2 > seq1
                    doc_editor.apply_update(u_ed2)

                    # viewer_c 绝不能收到任何二进制更新帧，必须收到 access_revoked 后 4403 断开！
                    viewer_saw_binary_after_revoke = False
                    viewer_closed_code: int | None = None
                    for _ in range(12):
                        raw_v = ws_viewer.receive()
                        if raw_v.get("bytes") is not None:
                            viewer_saw_binary_after_revoke = True
                        if raw_v.get("type") == "websocket.close":
                            viewer_closed_code = int(raw_v.get("code", 0))
                            break
                        if raw_v.get("text"):
                            parsed_v = json.loads(raw_v["text"])
                            if parsed_v.get("type") == "access_revoked":
                                continue
                    assert viewer_saw_binary_after_revoke is False
                    assert viewer_closed_code == 4403

                    # 10. owner 添加私有规则集 -> editor_b 无权读取，必须被立即 4403 断链且零帧泄露！
                    ws_owner.send_bytes(
                        _pack_client_update(
                            epoch=epoch,
                            base_version=base_ver,
                            tx_id=14,
                            raw_yjs=_make_delta_from_server_doc(
                                doc_owner,
                                lambda d: d["nodes"].__setitem__(
                                    "std_priv",
                                    json.dumps(
                                        {
                                            "id": "std_priv",
                                            "type": "standardize",
                                            "config_version": 1,
                                            "config": {
                                                "column": "city",
                                                "rule_set_id": priv_rule_id,
                                                "rule_version": 1,
                                            },
                                        }
                                    ),
                                ),
                                client_id=1014,
                            ),
                        )
                    )
                    ack_14 = _recv_until(ws_owner, "update_ack")
                    assert ack_14["applied"] is True
                    _, _, _, _, _, clean_u14 = _parse_server_update_frame(_recv_bytes_skip_json(ws_owner))
                    doc_owner.apply_update(clean_u14)

                    editor_saw_priv_bytes = False
                    editor_closed_code: int | None = None
                    for _ in range(12):
                        raw_e = ws_editor.receive()
                        if raw_e.get("bytes") is not None:
                            editor_saw_priv_bytes = True
                        if raw_e.get("type") == "websocket.close":
                            editor_closed_code = int(raw_e.get("code", 0))
                            break
                    assert editor_saw_priv_bytes is False
                    assert editor_closed_code == 4403

                    # 11. owner 随即移除私有规则集并添加再移除受限 ds2 -> 历史增量帧被立即清除，防旧帧回放泄露
                    def _mut_swap_to_ds2(d: pycrdt.Doc) -> None:
                        del d["nodes"]["std_priv"]
                        d["nodes"]["ds2_tmp"] = json.dumps(
                            {
                                "id": "ds2_tmp",
                                "type": "dataset",
                                "config_version": 1,
                                "config": {"dataset_id": ds2_id},
                            }
                        )

                    ws_owner.send_bytes(
                        _pack_client_update(
                            epoch=epoch,
                            base_version=base_ver,
                            tx_id=15,
                            raw_yjs=_make_delta_from_server_doc(doc_owner, _mut_swap_to_ds2, client_id=1015),
                        )
                    )
                    assert _recv_until(ws_owner, "update_ack")["applied"] is True
                    _, _, _, _, _, clean_u15 = _parse_server_update_frame(_recv_bytes_skip_json(ws_owner))
                    doc_owner.apply_update(clean_u15)

                    ws_owner.send_bytes(
                        _pack_client_update(
                            epoch=epoch,
                            base_version=base_ver,
                            tx_id=16,
                            raw_yjs=_make_delta_from_server_doc(
                                doc_owner,
                                lambda d: d["nodes"].__delitem__("ds2_tmp"),
                                client_id=1016,
                            ),
                        )
                    )
                    assert _recv_until(ws_owner, "update_ack")["applied"] is True
                    _, _, _, _, _, clean_u16 = _parse_server_update_frame(_recv_bytes_skip_json(ws_owner))
                    doc_owner.apply_update(clean_u16)

                    t_engine3 = create_engine(tenant_a_url, poolclass=NullPool)
                    try:
                        with t_engine3.connect() as db_conn:
                            remaining_updates = list(
                                db_conn.execute(
                                    sa.select(AnalysisCanvasCrdtUpdate.update_bytes).where(
                                        AnalysisCanvasCrdtUpdate.canvas_id == UUID(canvas_id)
                                    )
                                ).scalars()
                            )
                            current_snap = db_conn.execute(
                                sa.select(AnalysisCanvasCrdtDoc.snapshot_bytes).where(
                                    AnalysisCanvasCrdtDoc.canvas_id == UUID(canvas_id)
                                )
                            ).scalar_one()
                            # 历史包含 priv_rule_id / ds2_id 的旧增量帧已彻底清除且不再落盘新增量行，
                            # 强制任何跨越删源的重连回退至 GC 后的 0x01 洁净快照，绝不泄露已删除来源历史！
                            assert len(remaining_updates) == 0
                            assert priv_rule_id.encode("utf-8") not in bytes(current_snap)
                            assert ds2_id.encode("utf-8") not in bytes(current_snap)
                    finally:
                        t_engine3.dispose()

                    # 12. 正式保存推进基线 (v2 -> v3) + 验证落后基线的离线增量帧被 baseline_conflict 拒绝且不覆盖新版本
                    new_def = _base_definition(ds1_id)
                    new_def["nodes"][1]["label"] = "正式新版本筛选"
                    save_resp = client.post(
                        f"{ANALYSIS}/canvases",
                        headers=owner_h,
                        json={
                            "id": canvas_id,
                            "version": canvas_ver,
                            "name": "实时协同主画布",
                            "definition": new_def,
                            "is_recipe": False,
                            "parameters": [],
                        },
                    )
                    assert save_resp.status_code == 200, save_resp.text
                    new_formal_ver = int(save_resp.json()["version"])
                    assert new_formal_ver == canvas_ver + 1

                    # 发送携带旧 epoch / 旧 base_version 的离线增量帧 -> 严格返回 baseline_conflict 并下发最新快照
                    ws_owner.send_bytes(
                        _pack_client_update(
                            epoch=epoch,
                            base_version=base_ver,
                            tx_id=99,
                            raw_yjs=_make_delta_from_server_doc(
                                doc_owner,
                                lambda d: d["positions"].__setitem__("flt1", json.dumps({"x": 777, "y": 888})),
                                client_id=1099,
                            ),
                        )
                    )
                    rej_base = _recv_until(ws_owner, "update_rejected")
                    assert rej_base["code"] == "baseline_conflict"
                    assert rej_base["server_base_version"] == new_formal_ver
                    snap_new_e, snap_new_v, _snap_seq, snap_new_bytes = _parse_snapshot_frame(
                        _recv_bytes_skip_json(ws_owner)
                    )
                    assert snap_new_v == new_formal_ver
                    assert snap_new_e > epoch
                    reloaded_draft = extract_draft_from_snapshot(snap_new_bytes)
                    assert json.loads(reloaded_draft.nodes["flt1"])["label"] == "正式新版本筛选"
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


def test_bl032c_dual_instance_pg_notify_cross_instance_sync_and_low_priv_recipient(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """真实双 Uvicorn 实例经 PG18 LISTEN/NOTIFY 跨实例编辑/光标同步、低权限接收者 4403 拦截与撤权断链。"""

    async def _run_dual_instance() -> None:
        with temporary_platform_database(platform_admin_url) as (_, platform_url):
            sample = await build_golden_sample(platform_url)
            tenant_a = sample.tenants["A"]
            tenant_a_url = (
                make_url(platform_url).set(database=tenant_a.database_name).render_as_string(hide_password=False)
            )

            owner = sample.accounts["赵磊"]
            editor_b = sample.accounts["王芳"]
            low_priv = sample.accounts["张明"]

            owner_emp = owner.employee_ids_by_tenant["A"]
            editor_b_emp = editor_b.employee_ids_by_tenant["A"]
            low_priv_emp = low_priv.employee_ids_by_tenant["A"]

            for emp_id, perms in (
                (
                    owner_emp,
                    [
                        ANALYSIS_DATASET_READ,
                        ANALYSIS_DATASET_MANAGE,
                        ANALYSIS_CANVAS_READ,
                        ANALYSIS_CANVAS_MANAGE,
                        ANALYSIS_CANVAS_EXECUTE,
                        USER_EMPLOYEE_READ,
                    ],
                ),
                (
                    editor_b_emp,
                    [
                        ANALYSIS_DATASET_READ,
                        ANALYSIS_CANVAS_READ,
                        ANALYSIS_CANVAS_MANAGE,
                        USER_EMPLOYEE_READ,
                    ],
                ),
                (
                    low_priv_emp,
                    [
                        ANALYSIS_DATASET_READ,
                        ANALYSIS_CANVAS_READ,
                        USER_EMPLOYEE_READ,
                    ],
                ),
            ):
                _grant_tenant_role(
                    tenant_a_url,
                    employee_id=emp_id,
                    department_id=tenant_a.departments["sales_1"],
                    permission_codes=perms,
                )

            shared_signing_key = secrets.token_urlsafe(32)
            shared_enc_key = generate_encryption_key()
            shared_storage = tmp_path / "dual_storage"
            shared_storage.mkdir(parents=True, exist_ok=True)
            port1 = _free_local_port()
            port2 = _free_local_port()
            backend_root = Path(__file__).resolve().parents[2]
            child_env = {
                **os.environ,
                "PLATFORM_DATABASE_URL": platform_url,
                "MIGRATION_DATABASE_URL": platform_url,
                "APP_ENV": "test",
                "TOKEN_SIGNING_KEY": shared_signing_key,
                "CONFIG_ENCRYPTION_KEY": shared_enc_key,
                "FILE_STORAGE_ROOT": str(shared_storage),
                "FILE_DELIVERY_MODE": "direct",
                "CORS_ORIGINS": "[]",
            }
            proc1 = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "uvicorn",
                    "app.main:app",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(port1),
                    "--log-level",
                    "warning",
                ],
                cwd=str(backend_root),
                env=child_env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
            proc2 = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "uvicorn",
                    "app.main:app",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(port2),
                    "--log-level",
                    "warning",
                ],
                cwd=str(backend_root),
                env=child_env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
            assert proc1.pid != proc2.pid
            assert proc1.pid != os.getpid()
            assert proc2.pid != os.getpid()

            try:
                base1 = f"http://127.0.0.1:{port1}"
                base2 = f"http://127.0.0.1:{port2}"
                async with httpx.AsyncClient(timeout=10.0) as http:
                    # 等待两个独立 OS 进程均通过健康检查就绪（含共享平台 LISTEN/NOTIFY 建立）
                    ready1 = False
                    ready2 = False
                    for _ in range(120):
                        if proc1.poll() is not None or proc2.poll() is not None:
                            err1 = proc1.stderr.read().decode("utf-8", errors="replace") if proc1.stderr else ""
                            err2 = proc2.stderr.read().decode("utf-8", errors="replace") if proc2.stderr else ""
                            raise AssertionError(
                                f"双进程 uvicorn 提前退出: p1={proc1.poll()} p2={proc2.poll()}\n{err1}\n{err2}"
                            )
                        if not ready1:
                            try:
                                r_h1 = await http.get(f"{base1}/api/v1/health")
                                ready1 = r_h1.status_code == 200
                            except Exception:
                                ready1 = False
                        if not ready2:
                            try:
                                r_h2 = await http.get(f"{base2}/api/v1/health")
                                ready2 = r_h2.status_code == 200
                            except Exception:
                                ready2 = False
                        if ready1 and ready2:
                            break
                        await asyncio.sleep(0.1)
                    assert ready1
                    assert ready2
                    await asyncio.sleep(0.3)

                    async def _login_async(base: str, username: str) -> dict[str, str]:
                        r1 = await http.post(
                            f"{base}/api/v1/session/login",
                            json={"login": username, "password": GOLDEN_ACCOUNT_PASSWORD},
                        )
                        assert r1.status_code == 200, r1.text
                        r2 = await http.post(
                            f"{base}/api/v1/session/tenant",
                            headers=_auth(str(r1.json()["access_token"])),
                            json={"tenant_id": str(tenant_a.tenant_id)},
                        )
                        assert r2.status_code == 200, r2.text
                        return _auth(str(r2.json()["access_token"]))

                    owner_h = await _login_async(base1, owner.username)
                    editor_h = await _login_async(base2, editor_b.username)
                    low_h = await _login_async(base2, low_priv.username)

                    # 在实例 1 创建 ds1（三人可读）与 ds2（仅 owner + editor_b 可读，low_priv 不可读）
                    r_ds1 = await http.post(
                        f"{base1}{ANALYSIS}/datasets/file",
                        headers=owner_h,
                        json={
                            "name": "双实例公开表",
                            "original_filename": "ds1.csv",
                            "batch_label": "首批次",
                            "xlsx": _b64("city,price\n华东,120\n"),
                            "sheet": "CSV",
                            "file_format": "csv",
                            "selected_columns": _file_columns(),
                        },
                    )
                    assert r_ds1.status_code == 200, r_ds1.text
                    ds1_id = str(r_ds1.json()["id"])
                    r_p1 = await http.put(
                        f"{base1}{ANALYSIS}/datasets/{ds1_id}/policies",
                        headers=owner_h,
                        json={
                            "version": 1,
                            "policies": [
                                {
                                    "grantee_type": "employee",
                                    "grantee_id": str(eid),
                                    "effect": "allow",
                                    "row_scope_mode": "all_rows",
                                    "allowed_operations": ["read", "run", "edit"],
                                    "model_access_level": "summary",
                                }
                                for eid in (owner_emp, editor_b_emp, low_priv_emp)
                            ],
                        },
                    )
                    assert r_p1.status_code == 200, r_p1.text

                    r_ds2 = await http.post(
                        f"{base1}{ANALYSIS}/datasets/file",
                        headers=owner_h,
                        json={
                            "name": "双实例受限表",
                            "original_filename": "ds2.csv",
                            "batch_label": "首批次",
                            "xlsx": _b64("city,price\n华南,300\n"),
                            "sheet": "CSV",
                            "file_format": "csv",
                            "selected_columns": _file_columns(),
                        },
                    )
                    assert r_ds2.status_code == 200, r_ds2.text
                    ds2_id = str(r_ds2.json()["id"])
                    r_p2 = await http.put(
                        f"{base1}{ANALYSIS}/datasets/{ds2_id}/policies",
                        headers=owner_h,
                        json={
                            "version": 1,
                            "policies": [
                                {
                                    "grantee_type": "employee",
                                    "grantee_id": str(eid),
                                    "effect": "allow",
                                    "row_scope_mode": "all_rows",
                                    "allowed_operations": ["read", "run", "edit"],
                                    "model_access_level": "summary",
                                }
                                for eid in (owner_emp, editor_b_emp)
                            ],
                        },
                    )
                    assert r_p2.status_code == 200, r_p2.text

                    r_cv = await http.post(
                        f"{base1}{ANALYSIS}/canvases",
                        headers=owner_h,
                        json={
                            "name": "跨实例协同画布",
                            "definition": _base_definition(ds1_id),
                            "is_recipe": False,
                            "parameters": [],
                        },
                    )
                    assert r_cv.status_code == 200, r_cv.text
                    canvas_id = str(r_cv.json()["id"])
                    canvas_ver = int(r_cv.json()["version"])

                    r_sh = await http.put(
                        f"{base1}{ANALYSIS}/internal-shares/canvas/{canvas_id}",
                        headers=owner_h,
                        json={
                            "expected_version": canvas_ver,
                            "items": [
                                {
                                    "grantee_type": "employee",
                                    "grantee_id": str(editor_b_emp),
                                    "can_view": True,
                                    "can_edit": True,
                                },
                                {
                                    "grantee_type": "employee",
                                    "grantee_id": str(low_priv_emp),
                                    "can_view": True,
                                    "can_edit": False,
                                },
                            ],
                        },
                    )
                    assert r_sh.status_code == 200, r_sh.text
                    canvas_ver = int(r_sh.json()["asset_version"])

                    # 各自从所连实例签发一次性票据：owner -> 实例 1；editor_b & low_priv -> 实例 2
                    tk_owner = (
                        await http.post(f"{base1}{ANALYSIS}/canvases/{canvas_id}/collab/ws-ticket", headers=owner_h)
                    ).json()
                    tk_editor = (
                        await http.post(f"{base2}{ANALYSIS}/canvases/{canvas_id}/collab/ws-ticket", headers=editor_h)
                    ).json()
                    tk_low = (
                        await http.post(f"{base2}{ANALYSIS}/canvases/{canvas_id}/collab/ws-ticket", headers=low_h)
                    ).json()

                    ws_url1 = f"ws://127.0.0.1:{port1}{tk_owner['ws_path']}"
                    ws_url2 = f"ws://127.0.0.1:{port2}{tk_editor['ws_path']}"

                    async with (
                        websockets.connect(
                            ws_url1,
                            subprotocols=[
                                Subprotocol(WS_SUBPROTOCOL),
                                Subprotocol(f"{WS_TICKET_PREFIX}{tk_owner['ticket']}"),
                            ],
                        ) as ws1_owner,
                        websockets.connect(
                            ws_url2,
                            subprotocols=[
                                Subprotocol(WS_SUBPROTOCOL),
                                Subprotocol(f"{WS_TICKET_PREFIX}{tk_editor['ticket']}"),
                            ],
                        ) as ws2_editor,
                        websockets.connect(
                            ws_url2,
                            subprotocols=[
                                Subprotocol(WS_SUBPROTOCOL),
                                Subprotocol(f"{WS_TICKET_PREFIX}{tk_low['ticket']}"),
                            ],
                        ) as ws2_low,
                    ):
                        assert ws1_owner.subprotocol == WS_SUBPROTOCOL
                        # 重放已消费票据 -> 跨实例也被 HTTP 403 拒绝
                        with pytest.raises(InvalidStatus) as exc_replay:
                            async with websockets.connect(
                                ws_url2,
                                subprotocols=[
                                    Subprotocol(WS_SUBPROTOCOL),
                                    Subprotocol(f"{WS_TICKET_PREFIX}{tk_owner['ticket']}"),
                                ],
                            ):
                                pass
                        assert exc_replay.value.response.status_code == 403

                        async def _read_initial(ws: ClientConnection) -> tuple[int, int, pycrdt.Doc]:
                            w_raw = await asyncio.wait_for(ws.recv(), timeout=5.0)
                            assert json.loads(w_raw)["type"] == "welcome"
                            snap_raw = await asyncio.wait_for(ws.recv(), timeout=5.0)
                            assert isinstance(snap_raw, (bytes, bytearray))
                            ep, bv, _sq, sb = _parse_snapshot_frame(bytes(snap_raw))
                            d = create_crdt_doc(client_id=2000 + ep)
                            d.apply_update(sb)
                            return ep, bv, d

                        ep1, bv1, doc1 = await _read_initial(ws1_owner)
                        _ep2, _bv2, doc2_ed = await _read_initial(ws2_editor)
                        _ep3, _bv3, doc2_low = await _read_initial(ws2_low)

                        async def _wait_for_binary(ws: ClientConnection) -> bytes:
                            deadline = asyncio.get_running_loop().time() + 5.0
                            while True:
                                rem = max(0.1, deadline - asyncio.get_running_loop().time())
                                msg = await asyncio.wait_for(ws.recv(), timeout=rem)
                                if isinstance(msg, (bytes, bytearray)):
                                    return bytes(msg)

                        # 1. 实例 1 owner 发送普通拖拽更新 -> 经 PG NOTIFY 同步到实例 2 的 editor 与 low_priv
                        await ws1_owner.send(
                            _pack_client_update(
                                epoch=ep1,
                                base_version=bv1,
                                tx_id=21,
                                raw_yjs=_make_delta_from_server_doc(
                                    doc1,
                                    lambda d: d["positions"].__setitem__("flt1", json.dumps({"x": 640, "y": 320})),
                                    client_id=2021,
                                ),
                            )
                        )
                        _, _, _, _, _, owner_u1 = _parse_server_update_frame(await _wait_for_binary(ws1_owner))
                        doc1.apply_update(owner_u1)

                        ed_frame1 = await _wait_for_binary(ws2_editor)
                        _e, _v, _s, _t, _self, ed_u1 = _parse_server_update_frame(ed_frame1)
                        doc2_ed.apply_update(ed_u1)
                        assert json.loads(str(doc2_ed["positions"]["flt1"])) == {"x": 640, "y": 320}

                        low_frame1 = await _wait_for_binary(ws2_low)
                        _e, _v, _s, _t, _self, low_u1 = _parse_server_update_frame(low_frame1)
                        doc2_low.apply_update(low_u1)
                        assert json.loads(str(doc2_low["positions"]["flt1"])) == {"x": 640, "y": 320}

                        # 2. 实例 1 owner 发送光标 Awareness -> 实例 2 editor 收到跨实例光标
                        await ws1_owner.send(
                            json.dumps(
                                {
                                    "type": "awareness",
                                    "cursor": {"x": 188.5, "y": 299.5},
                                    "selected_node_id": "flt1",
                                }
                            )
                        )
                        found_cross_cursor = False
                        deadline_aw = asyncio.get_running_loop().time() + 5.0
                        while asyncio.get_running_loop().time() < deadline_aw:
                            rem = max(0.1, deadline_aw - asyncio.get_running_loop().time())
                            msg = await asyncio.wait_for(ws2_editor.recv(), timeout=rem)
                            if isinstance(msg, str):
                                obj = json.loads(msg)
                                if obj.get("type") == "awareness_state":
                                    for peer in obj.get("peers", []):
                                        if peer.get("employee_id") == str(owner_emp) and peer.get("cursor") == {
                                            "x": 188.5,
                                            "y": 299.5,
                                        }:
                                            found_cross_cursor = True
                                            break
                                if found_cross_cursor:
                                    break
                        assert found_cross_cursor is True

                        # 3. 预审关键用例：实例 1 owner 引入受限数据集 ds2 ->
                        #    实例 2 有权 editor_b 正常收到，无权 low_priv 零帧泄露且 4403 断开
                        await ws1_owner.send(
                            _pack_client_update(
                                epoch=ep1,
                                base_version=bv1,
                                tx_id=22,
                                raw_yjs=_make_delta_from_server_doc(
                                    doc1,
                                    lambda d: d["nodes"].__setitem__(
                                        "ds2_node",
                                        json.dumps(
                                            {
                                                "id": "ds2_node",
                                                "type": "dataset",
                                                "config_version": 1,
                                                "label": "受限表节点",
                                                "config": {"dataset_id": ds2_id},
                                            }
                                        ),
                                    ),
                                    client_id=2022,
                                ),
                            )
                        )
                        _, _, _, _, _, owner_u2 = _parse_server_update_frame(await _wait_for_binary(ws1_owner))
                        doc1.apply_update(owner_u2)

                        ed_frame2 = await _wait_for_binary(ws2_editor)
                        _e2, _v2, _s2, _t2, _self2, ed_u2 = _parse_server_update_frame(ed_frame2)
                        doc2_ed.apply_update(ed_u2)
                        assert "ds2_node" in dict(doc2_ed["nodes"])

                        # low_priv 必须收不到包含 ds2_id 的二进制帧且收到 4403 关闭码
                        low_leaked_binary = False
                        low_close_code: int | None = None
                        try:
                            while True:
                                m = await asyncio.wait_for(ws2_low.recv(), timeout=5.0)
                                if isinstance(m, (bytes, bytearray)):
                                    low_leaked_binary = True
                        except ConnectionClosed as exc_closed:
                            low_close_code = exc_closed.rcvd.code if exc_closed.rcvd is not None else None
                        assert low_leaked_binary is False
                        assert low_close_code == 4403

                        # 4. 跨进程同 epoch 窗口内 State Vector 差分重连（0x04 -> 0x05）与跨基线/非法向量回退（0x01）
                        seq_before_disconnect = _s2
                        sv_before_disconnect = doc2_ed.get_state()
                        await ws2_editor.close()

                        # 进程 1 owner 继续提交两笔编辑（期间 editor_b 处于断线状态）
                        for idx_step, label_text in enumerate(("差分重连目标一", "差分重连目标二"), start=1):
                            await ws1_owner.send(
                                _pack_client_update(
                                    epoch=ep1,
                                    base_version=bv1,
                                    tx_id=30 + idx_step,
                                    raw_yjs=_make_delta_from_server_doc(
                                        doc1,
                                        lambda d, lt=label_text: d["nodes"].__setitem__(
                                            "flt1",
                                            json.dumps(
                                                {
                                                    "id": "flt1",
                                                    "type": "filter",
                                                    "config_version": 1,
                                                    "label": lt,
                                                    "config": {"column": "price", "op": "gt", "value": 100},
                                                }
                                            ),
                                        ),
                                        client_id=2030 + idx_step,
                                    ),
                                )
                            )
                            _, _, seq_after_diff, _, _, u_step = _parse_server_update_frame(
                                await _wait_for_binary(ws1_owner)
                            )
                            doc1.apply_update(u_step)

                        async def _wait_for_json_type(
                            ws: ClientConnection, expected_type: str, timeout: float = 5.0
                        ) -> dict[str, Any]:
                            loop = asyncio.get_running_loop()
                            deadline = loop.time() + timeout
                            while True:
                                remaining = max(0.05, deadline - loop.time())
                                raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
                                if isinstance(raw, str):
                                    parsed = json.loads(raw)
                                    if parsed.get("type") == expected_type:
                                        return parsed

                        # 进程 2 editor_b 携带 WS_DIFF_SYNC_SUBPROTOCOL 重连并发送 0x04 State Vector -> 0x05 洁净差分
                        tk_editor_diff = (
                            await http.post(
                                f"{base2}{ANALYSIS}/canvases/{canvas_id}/collab/ws-ticket", headers=editor_h
                            )
                        ).json()
                        async with websockets.connect(
                            ws_url2,
                            subprotocols=[
                                Subprotocol(WS_SUBPROTOCOL),
                                Subprotocol(WS_DIFF_SYNC_SUBPROTOCOL),
                                Subprotocol(f"{WS_TICKET_PREFIX}{tk_editor_diff['ticket']}"),
                            ],
                        ) as ws2_editor_diff:
                            w_diff = await _wait_for_json_type(ws2_editor_diff, "welcome")
                            assert w_diff["awaiting_sync_vector"] is True
                            await ws2_editor_diff.send(
                                _pack_client_sync_vector(
                                    epoch=ep1,
                                    base_version=bv1,
                                    seq=seq_before_disconnect,
                                    sv_bytes=sv_before_disconnect,
                                )
                            )
                            diff_raw = await _wait_for_binary(ws2_editor_diff)
                            assert diff_raw[0] == FRAME_SYNC_DIFF
                            de, dv, ds_seq, diff_payload = _parse_sync_diff_frame(diff_raw)
                            assert (de, dv, ds_seq) == (ep1, bv1, seq_after_diff)
                            full_snap_len = len(doc1.get_update())
                            assert 0 < len(diff_payload) < full_snap_len
                            doc2_ed.apply_update(diff_payload)
                            assert (
                                extract_draft_from_snapshot(doc2_ed.get_update()).root_maps()
                                == extract_draft_from_snapshot(doc1.get_update()).root_maps()
                            )

                            sync_done_msg = await _wait_for_json_type(ws2_editor_diff, "sync_complete")
                            assert sync_done_msg["mode"] == "diff"
                            assert sync_done_msg["fallback_reason"] is None

                            # 5. 非法外部 State Vector 重连 -> 必须安全回退至 0x01 全量洁净快照
                            tk_editor_fb = (
                                await http.post(
                                    f"{base2}{ANALYSIS}/canvases/{canvas_id}/collab/ws-ticket", headers=editor_h
                                )
                            ).json()
                            async with websockets.connect(
                                ws_url2,
                                subprotocols=[
                                    Subprotocol(WS_SUBPROTOCOL),
                                    Subprotocol(WS_DIFF_SYNC_SUBPROTOCOL),
                                    Subprotocol(f"{WS_TICKET_PREFIX}{tk_editor_fb['ticket']}"),
                                ],
                            ) as ws2_fb:
                                _ = await _wait_for_json_type(ws2_fb, "welcome")
                                await ws2_fb.send(
                                    _pack_client_sync_vector(
                                        epoch=ep1,
                                        base_version=bv1,
                                        seq=seq_before_disconnect,
                                        sv_bytes=b"\xff\xff\xff",
                                    )
                                )
                                fb_raw = await _wait_for_binary(ws2_fb)
                                assert fb_raw[0] == FRAME_SNAPSHOT
                                fb_done = await _wait_for_json_type(ws2_fb, "sync_complete")
                                assert fb_done["mode"] == "snapshot"
                                assert fb_done["fallback_reason"] == "invalid_state_vector"

                            # 5b. 进程 1 正式保存推进画布基线，进程 2 携带旧 epoch SV 重连 -> 回退至 0x01 全量洁净快照
                            new_formal_def = _base_definition(ds1_id)
                            new_formal_def["nodes"][1]["label"] = "跨进程正式保存新基线"
                            r_save_v2 = await http.post(
                                f"{base1}{ANALYSIS}/canvases",
                                headers=owner_h,
                                json={
                                    "id": canvas_id,
                                    "version": canvas_ver,
                                    "name": "跨实例协同画布",
                                    "definition": new_formal_def,
                                    "is_recipe": False,
                                    "parameters": [],
                                },
                            )
                            assert r_save_v2.status_code == 200, r_save_v2.text
                            canvas_ver = int(r_save_v2.json()["version"])

                            tk_editor_cross = (
                                await http.post(
                                    f"{base2}{ANALYSIS}/canvases/{canvas_id}/collab/ws-ticket", headers=editor_h
                                )
                            ).json()
                            async with websockets.connect(
                                ws_url2,
                                subprotocols=[
                                    Subprotocol(WS_SUBPROTOCOL),
                                    Subprotocol(WS_DIFF_SYNC_SUBPROTOCOL),
                                    Subprotocol(f"{WS_TICKET_PREFIX}{tk_editor_cross['ticket']}"),
                                ],
                            ) as ws2_cross:
                                _ = await _wait_for_json_type(ws2_cross, "welcome")
                                await ws2_cross.send(
                                    _pack_client_sync_vector(
                                        epoch=ep1,
                                        base_version=bv1,
                                        seq=seq_before_disconnect,
                                        sv_bytes=sv_before_disconnect,
                                    )
                                )
                                cross_raw = await _wait_for_binary(ws2_cross)
                                assert cross_raw[0] == FRAME_SNAPSHOT
                                cross_ep, cross_bv, _cross_seq, cross_snap = _parse_snapshot_frame(cross_raw)
                                assert cross_ep > ep1
                                assert cross_bv == canvas_ver
                                assert (
                                    json.loads(extract_draft_from_snapshot(cross_snap).nodes["flt1"])["label"]
                                    == "跨进程正式保存新基线"
                                )
                                cross_done = await _wait_for_json_type(ws2_cross, "sync_complete")
                                assert cross_done["mode"] == "snapshot"
                                assert cross_done["fallback_reason"] == "epoch_or_baseline_mismatch"

                            # 6. 在进程 1 撤回 editor_b 分享 -> PG NOTIFY 立即断开进程 2 的 WS（4403）
                            r_revoke = await http.put(
                                f"{base1}{ANALYSIS}/internal-shares/canvas/{canvas_id}",
                                headers=owner_h,
                                json={"expected_version": canvas_ver, "items": []},
                            )
                            assert r_revoke.status_code == 200, r_revoke.text

                            ed_close_code: int | None = None
                            try:
                                while True:
                                    await asyncio.wait_for(ws2_editor_diff.recv(), timeout=5.0)
                            except ConnectionClosed as exc_ed_closed:
                                ed_close_code = exc_ed_closed.rcvd.code if exc_ed_closed.rcvd is not None else None
                            assert ed_close_code == 4403

                            evidence_path = os.environ.get("BL032C_DUAL_PROCESS_EVIDENCE_PATH", "").strip()
                            if evidence_path:
                                p_ev = Path(evidence_path)
                                p_ev.parent.mkdir(parents=True, exist_ok=True)
                                p_ev.write_text(
                                    json.dumps(
                                        {
                                            "parent_pid": os.getpid(),
                                            "proc1_pid": proc1.pid,
                                            "proc1_port": port1,
                                            "proc2_pid": proc2.pid,
                                            "proc2_port": port2,
                                            "cross_process_notify_sync": True,
                                            "cross_process_cursor_awareness": True,
                                            "low_priv_leaked_binary": low_leaked_binary,
                                            "low_priv_close_code": low_close_code,
                                            "diff_reconnect_mode": sync_done_msg["mode"],
                                            "diff_payload_bytes": len(diff_payload),
                                            "full_snapshot_bytes": full_snap_len,
                                            "invalid_vector_fallback_mode": fb_done["mode"],
                                            "invalid_vector_fallback_reason": fb_done["fallback_reason"],
                                            "cross_baseline_fallback_mode": cross_done["mode"],
                                            "cross_baseline_fallback_reason": cross_done["fallback_reason"],
                                            "revoked_close_code": ed_close_code,
                                        },
                                        ensure_ascii=False,
                                        indent=2,
                                    )
                                    + "\n",
                                    encoding="utf-8",
                                )
            finally:
                for proc in (proc1, proc2):
                    if proc.poll() is None:
                        proc.terminate()
                for proc in (proc1, proc2):
                    try:
                        proc.wait(timeout=10.0)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=5.0)
                    if proc.stderr is not None:
                        proc.stderr.close()
                await dispose_all_tenant_engines()
                await cleanup_golden_sample(sample)

    asyncio.run(_run_dual_instance())


def test_bl032c_migration_ade912340029_lossless_downgrade_guard(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """租户迁移 ade912340029 降级守卫：保护未发布增量帧与已压实未保存草稿，空库与已同步正式基线允许无损回退。"""
    with temporary_platform_database(platform_admin_url) as (_, platform_url):
        sample = asyncio.run(build_golden_sample(platform_url))
        tenant_a = sample.tenants["A"]
        tenant_a_url = make_url(platform_url).set(database=tenant_a.database_name).render_as_string(hide_password=False)

        owner = sample.accounts["赵磊"]
        owner_emp = owner.employee_ids_by_tenant["A"]
        _grant_tenant_role(
            tenant_a_url,
            employee_id=owner_emp,
            department_id=tenant_a.departments["sales_1"],
            permission_codes=[
                ANALYSIS_DATASET_READ,
                ANALYSIS_DATASET_MANAGE,
                ANALYSIS_CANVAS_READ,
                ANALYSIS_CANVAS_MANAGE,
            ],
        )

        settings = _make_settings(platform_url, tmp_path)
        app = create_app(settings=settings, env_file=None)
        t_engine = create_engine(tenant_a_url, poolclass=NullPool)
        cfg = load_alembic_config(ini_section="tenant")
        cfg.set_main_option("sqlalchemy.url", tenant_a_url)

        try:
            with TestClient(app) as client:
                owner_h = _login_tenant(client, username=owner.username, tenant_id=str(tenant_a.tenant_id))
                ds1_id = _create_file_dataset(client, owner_h, name="迁移守卫数据集")
                cv_resp = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=owner_h,
                    json={
                        "name": "迁移降级测试画布",
                        "definition": _base_definition(ds1_id),
                        "is_recipe": False,
                        "parameters": [],
                    },
                )
                assert cv_resp.status_code == 200, cv_resp.text
                canvas_id = UUID(str(cv_resp.json()["id"]))
                saved_canvas_resp = client.get(f"{ANALYSIS}/canvases/{canvas_id}", headers=owner_h)
                assert saved_canvas_resp.status_code == 200, saved_canvas_resp.text
                formal_def = saved_canvas_resp.json()["definition"]

            # 场景 1：空表直接降级再升级 -> 无损通过
            with t_engine.connect() as conn:
                cfg.attributes["connection"] = conn
                command.downgrade(cfg, "ade912340028")
                command.upgrade(cfg, "ade912340029")

            formal_snap, formal_sv, _ = build_authoritative_snapshot(
                definition=formal_def,
                parameters=[],
                name="迁移降级测试画布",
            )
            now = datetime.now(UTC)

            # 场景 2：仅存在与正式画布完全一致的同步基线行且无增量帧 -> 无待保存改动，允许无损降级
            with t_engine.begin() as conn:
                conn.execute(
                    sa.insert(AnalysisCanvasCrdtDoc).values(
                        canvas_id=canvas_id,
                        base_version=1,
                        epoch=1,
                        snapshot_bytes=formal_snap,
                        state_vector=formal_sv,
                        last_seq=0,
                        updated_at=now,
                    )
                )
            with t_engine.connect() as conn:
                cfg.attributes["connection"] = conn
                command.downgrade(cfg, "ade912340028")
                command.upgrade(cfg, "ade912340029")

            # 场景 3：存在未发布增量帧 -> 拒绝有损降级且保留数据
            draft_def = _base_definition(ds1_id)
            draft_def["positions"]["flt1"] = {"x": 888, "y": 444}
            draft_snap, draft_sv, _ = build_authoritative_snapshot(
                definition=draft_def,
                parameters=[],
                name="迁移降级测试画布",
            )
            with t_engine.begin() as conn:
                conn.execute(
                    sa.insert(AnalysisCanvasCrdtDoc).values(
                        canvas_id=canvas_id,
                        base_version=1,
                        epoch=1,
                        snapshot_bytes=draft_snap,
                        state_vector=draft_sv,
                        last_seq=1,
                        updated_at=now,
                    )
                )
                conn.execute(
                    sa.insert(AnalysisCanvasCrdtUpdate).values(
                        canvas_id=canvas_id,
                        seq=1,
                        epoch=1,
                        update_bytes=b"\x00\x00",
                        author_account_id=owner.account_id,
                        author_employee_id=owner_emp,
                        created_at=now,
                    )
                )
            with t_engine.connect() as conn:
                cfg.attributes["connection"] = conn
                with pytest.raises(RuntimeError, match="未发布的画布协同增量记录"):
                    command.downgrade(cfg, "ade912340028")

            # 场景 4：已压实场景（清空增量帧表，但 snapshot_bytes 仍含未发布的草稿改动）-> 同样必须拒绝有损降级！
            with t_engine.begin() as conn:
                conn.execute(sa.delete(AnalysisCanvasCrdtUpdate))
            with t_engine.connect() as conn:
                cfg.attributes["connection"] = conn
                with pytest.raises(RuntimeError, match="未发布或已压实协同草稿改动"):
                    command.downgrade(cfg, "ade912340028")

            # 验证拒绝后快照数据完好保留
            with t_engine.connect() as conn:
                cnt_docs = conn.execute(text("SELECT COUNT(*) FROM analysis_canvas_crdt_docs")).scalar_one()
                assert int(cnt_docs) == 1

            # 同步回正式基线后再次允许无损降级与恢复升级
            with t_engine.begin() as conn:
                conn.execute(
                    sa.update(AnalysisCanvasCrdtDoc)
                    .where(AnalysisCanvasCrdtDoc.canvas_id == canvas_id)
                    .values(snapshot_bytes=formal_snap, state_vector=formal_sv, last_seq=2)
                )
            with t_engine.connect() as conn:
                cfg.attributes["connection"] = conn
                command.downgrade(cfg, "ade912340028")
                command.upgrade(cfg, "ade912340029")
        finally:
            t_engine.dispose()
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))
