"""BL-032C 服务端洁净室 CRDT 引擎、Origin 守卫与二进制帧编解码单元测试（零数据库依赖）。"""

from __future__ import annotations

import json
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID, uuid4

import pycrdt
import pytest
from fastapi import WebSocket
from starlette.datastructures import Headers

from app.modules.analysis.crdt_service import (
    CRDT_UPDATE_RETENTION_WINDOW,
    FRAME_CLIENT_SYNC_VECTOR,
    FRAME_CLIENT_UPDATE,
    FRAME_SYNC_DIFF,
    MAX_WS_STATE_VECTOR_BYTES,
    MAX_WS_UPDATE_BYTES,
    CleanRoomApplyResult,
    CrdtValidationError,
    _is_ws_origin_allowed,
    apply_client_update_clean_room,
    build_authoritative_snapshot,
    compute_state_vector_diff_from_snapshot,
    create_crdt_doc,
    decode_client_sync_vector_frame,
    decode_client_update_frame,
    encode_server_update_frame,
    encode_snapshot_frame,
    encode_sync_diff_frame,
    extract_draft_from_snapshot,
)


def _base_definition(dataset_id: str | None = None) -> dict[str, Any]:
    ds_id = dataset_id or str(uuid4())
    return {
        "schema_version": 2,
        "nodes": [
            {
                "id": "n1",
                "type": "dataset",
                "config_version": 1,
                "label": "源数据",
                "config": {"dataset_id": ds_id},
            }
        ],
        "edges": [],
        "positions": {"n1": {"x": 100, "y": 120}},
        "groups": [],
    }


def _client_doc_from_snapshot(snapshot: bytes, *, client_id: int) -> pycrdt.Doc:
    doc = create_crdt_doc(client_id=client_id)
    doc.apply_update(snapshot)
    return doc


def test_clean_room_strips_hidden_root_and_deleted_history_contraband() -> None:
    """客户端夹带的隐藏根与已删历史敏感词经洁净室重编码后，增量帧与快照均零字节残留。"""
    snap, _sv, _draft = build_authoritative_snapshot(
        definition=_base_definition(),
        parameters=[],
        name="渠道协同画布",
    )

    # 1. 纯隐藏根帧 -> 无有效白名单差异，零字节产出
    mal_only_hidden = _client_doc_from_snapshot(snap, client_id=101)
    sv0 = mal_only_hidden.get_state()
    mal_only_hidden["secret_hidden_root"] = pycrdt.Map({"leak": "SECRET_HIDDEN_PAYLOAD_001"})
    upd_hidden_only = mal_only_hidden.get_update(sv0)
    assert b"SECRET_HIDDEN_PAYLOAD_001" in upd_hidden_only

    res_hidden = apply_client_update_clean_room(
        current_snapshot=snap,
        raw_client_update=upd_hidden_only,
        can_author_python=False,
    )
    assert res_hidden.changed is False
    assert res_hidden.clean_update == b""
    assert b"SECRET_HIDDEN_PAYLOAD_001" not in res_hidden.new_snapshot

    # 2. 合法编辑 + 隐藏根 + 已删历史（先写敏感词再覆盖为合法坐标）-> 仅输出洁净合法差异
    mal_combo = _client_doc_from_snapshot(snap, client_id=102)
    sv_combo = mal_combo.get_state()
    mal_combo["exfil_text"] = pycrdt.Text("CONTRABAND_HIDDEN_TEXT_002")
    with mal_combo.transaction():
        mal_combo["positions"]["n1"] = "CONTRABAND_DELETED_HISTORY_003"
    u1 = mal_combo.get_update(sv_combo)
    sv_mid = mal_combo.get_state()
    with mal_combo.transaction():
        mal_combo["positions"]["n1"] = json.dumps({"x": 260, "y": 340})
    u2 = mal_combo.get_update(sv_mid)
    # 合并客户端双步历史帧：原始二进制同时携带隐藏根与已删历史
    merged_client_raw = pycrdt.merge_updates(u1, u2)
    assert b"CONTRABAND_HIDDEN_TEXT_002" in merged_client_raw

    res_combo = apply_client_update_clean_room(
        current_snapshot=snap,
        raw_client_update=merged_client_raw,
        can_author_python=False,
    )
    assert res_combo.changed is True
    assert b"CONTRABAND" not in res_combo.clean_update
    assert b"CONTRABAND" not in res_combo.new_snapshot
    assert json.loads(res_combo.after_draft.positions["n1"]) == {"x": 260, "y": 340}


def test_clean_room_ignores_unsatisfied_dependency_frame_and_never_unlocks_later() -> None:
    """客户端发送缺失前置时钟依赖的待定帧时零字节落库，后续补发前置帧也绝不激活被丢弃的敏感载荷。"""
    snap, _sv, _draft = build_authoritative_snapshot(
        definition=_base_definition(),
        parameters=[],
        name="依赖帧隔离画布",
    )

    c = _client_doc_from_snapshot(snap, client_id=201)
    sv0 = c.get_state()
    with c.transaction():
        c["positions"]["n1"] = json.dumps({"x": 150, "y": 160})
    u_clock0 = c.get_update(sv0)
    sv1 = c.get_state()
    with c.transaction():
        # 依赖 clock0 才能应用的覆盖写
        c["positions"]["n1"] = json.dumps({"x": 999, "y": 888})
    u_clock1 = c.get_update(sv1)

    # 先发缺失依赖的 u_clock1 -> 检测到未满足前置依赖，明确拒绝且不破坏原坐标、不落库
    with pytest.raises(CrdtValidationError) as exc_dep:
        apply_client_update_clean_room(
            current_snapshot=snap,
            raw_client_update=u_clock1,
            can_author_python=False,
        )
    assert exc_dep.value.code == "unsatisfied_dependency"

    # 再发前置 u_clock0 -> 权威文档只应用 clock0（150, 160），绝不解锁先前被拒绝的 (999, 888)
    res2 = apply_client_update_clean_room(
        current_snapshot=snap,
        raw_client_update=u_clock0,
        can_author_python=False,
    )
    assert res2.changed is True
    assert json.loads(res2.after_draft.positions["n1"]) == {"x": 150, "y": 160}


def test_clean_room_rejects_excel_samples_unknown_node_python_perm_and_pii_param() -> None:
    """严防临时 Excel 样本行、未知节点类型、未授权 Python 节点、内嵌 Python 子流程与含 PII 参数。"""
    snap, _sv, _draft = build_authoritative_snapshot(
        definition=_base_definition(),
        parameters=[],
        name="安全校验画布",
    )

    def _apply_edit(mutator: Callable[[pycrdt.Doc], None], *, can_author_python: bool = False) -> CleanRoomApplyResult:
        c = _client_doc_from_snapshot(snap, client_id=301)
        sv = c.get_state()
        with c.transaction():
            mutator(c)
        return apply_client_update_clean_room(
            current_snapshot=snap,
            raw_client_update=c.get_update(sv),
            can_author_python=can_author_python,
        )

    # 1. 临时 Excel 节点夹带 sample_rows / rows / file_token -> 拒绝
    with pytest.raises(CrdtValidationError) as exc_excel:
        _apply_edit(
            lambda d: d["nodes"].__setitem__(
                "ex1",
                json.dumps(
                    {
                        "id": "ex1",
                        "type": "excel",
                        "config_version": 1,
                        "config": {
                            "columns": {"region": "dimension"},
                            "sample_rows": [{"region": "华东", "phone": "13800138000"}],
                        },
                    }
                ),
            )
        )
    assert exc_excel.value.code == "validation_failed"

    # 2. 未注册节点类型 -> 拒绝
    with pytest.raises(CrdtValidationError) as exc_unknown:
        _apply_edit(
            lambda d: d["nodes"].__setitem__(
                "bad1",
                json.dumps({"id": "bad1", "type": "shell_exec", "config_version": 1, "config": {}}),
            )
        )
    assert exc_unknown.value.code == "validation_failed"

    # 3. 无 ANALYSIS_PYTHON_AUTHOR 权限写 Python 节点 -> python_author_required
    def _add_py(d: pycrdt.Doc) -> None:
        d["nodes"]["py1"] = json.dumps(
            {
                "id": "py1",
                "type": "python",
                "config_version": 1,
                "config": {"code": "df = inputs[0]"},
            }
        )

    with pytest.raises(CrdtValidationError) as exc_py:
        _apply_edit(_add_py, can_author_python=False)
    assert exc_py.value.code == "python_author_required"

    # 具备 Python 编排权限时允许写入草稿（正式保存时仍须走签章治理）
    ok_py = _apply_edit(_add_py, can_author_python=True)
    assert ok_py.changed is True
    assert "py1" in ok_py.after_draft.python_node_digests

    # 4. 子流程内嵌 Python -> 拒绝
    with pytest.raises(CrdtValidationError) as exc_sub_py:
        _apply_edit(
            lambda d: d["nodes"].__setitem__(
                "sf1",
                json.dumps(
                    {
                        "id": "sf1",
                        "type": "subflow",
                        "config_version": 1,
                        "config": {"steps": [{"id": "s1", "type": "python", "config": {"code": "x=1"}}]},
                    }
                ),
            ),
            can_author_python=True,
        )
    assert exc_sub_py.value.code == "validation_failed"

    # 5. 配方参数默认值嵌入手机号 / 邮箱 -> 拒绝
    with pytest.raises(CrdtValidationError) as exc_pii:
        _apply_edit(
            lambda d: d["parameters"].__setitem__(
                "p_phone",
                json.dumps({"name": "p_phone", "kind": "dimension", "default_value": "13800138000"}),
            )
        )
    assert exc_pii.value.code == "validation_failed"

    # 5b. 节点别名（label）、画布名称、筛选常量嵌入手机号 / 邮箱 -> 沿用 check_constants 拦截
    ds_id = str(uuid4())
    with pytest.raises(CrdtValidationError) as exc_alias_phone:
        _apply_edit(
            lambda d: d["nodes"].__setitem__(
                "n1",
                json.dumps(
                    {
                        "id": "n1",
                        "type": "dataset",
                        "config_version": 1,
                        "label": "联系13800138000客户",
                        "config": {"dataset_id": ds_id},
                    }
                ),
            )
        )
    assert exc_alias_phone.value.code == "pii_constant_forbidden"

    with pytest.raises(CrdtValidationError) as exc_alias_email:
        _apply_edit(
            lambda d: d["nodes"].__setitem__(
                "n1",
                json.dumps(
                    {
                        "id": "n1",
                        "type": "dataset",
                        "config_version": 1,
                        "label": "owner@corp.example",
                        "config": {"dataset_id": ds_id},
                    }
                ),
            )
        )
    assert exc_alias_email.value.code == "pii_constant_forbidden"

    with pytest.raises(CrdtValidationError) as exc_name_pii:
        _apply_edit(lambda d: d["meta"].__setitem__("name", "账单13912345678"))
    assert exc_name_pii.value.code == "pii_constant_forbidden"

    # 5c. 真实已核验的 rule_set_id UUID（即使含 7 位连续数字）放行，未核验伪造 UUID 拦截
    seven_digit_rule_id = UUID("12345678-aaaa-4bbb-8ccc-1234567890ab")
    std_node_json = json.dumps(
        {
            "id": "std1",
            "type": "standardize",
            "config_version": 1,
            "label": "区域标准化",
            "config": {"column": "region", "rule_set_id": str(seven_digit_rule_id), "rule_version": 1},
        }
    )
    c_std = _client_doc_from_snapshot(snap, client_id=209)
    sv_std = c_std.get_state()
    with c_std.transaction():
        c_std["nodes"]["std1"] = std_node_json
    std_delta = c_std.get_update(sv_std)

    with pytest.raises(CrdtValidationError) as exc_unverified_uuid:
        apply_client_update_clean_room(
            current_snapshot=snap,
            raw_client_update=std_delta,
            can_author_python=False,
            verified_ref_ids=set(),
        )
    assert exc_unverified_uuid.value.code == "pii_constant_forbidden"

    ok_verified_uuid = apply_client_update_clean_room(
        current_snapshot=snap,
        raw_client_update=std_delta,
        can_author_python=False,
        verified_ref_ids={seven_digit_rule_id},
    )
    assert ok_verified_uuid.changed is True

    # 6. meta 夹带未知键 -> 拒绝
    with pytest.raises(CrdtValidationError) as exc_meta:
        _apply_edit(lambda d: d["meta"].__setitem__("injected_key", "evil"))
    assert exc_meta.value.code == "validation_failed"


def test_clean_room_disjoint_concurrent_merge_and_delete_drag_convergence() -> None:
    """并发拖拽与改配置、并发删节点与拖拽均无冲突收敛，且自动裁掉孤儿坐标与悬空连线。"""
    ds_id = str(uuid4())
    base_def = _base_definition(ds_id)
    base_def["nodes"].append(
        {
            "id": "n2",
            "type": "filter",
            "config_version": 1,
            "label": "原筛选",
            "config": {"column": "region", "op": "eq", "value": "华东"},
        }
    )
    base_def["edges"].append(
        {"id": "e1", "source": "n1", "source_port": "output", "target": "n2", "target_port": "input", "ordinal": 0}
    )
    base_def["positions"]["n2"] = {"x": 380, "y": 120}

    snap0, _sv0, _ = build_authoritative_snapshot(definition=base_def, parameters=[], name="并发合并画布")

    # 协作者 A 拖拽 n2 坐标；协作者 B 修改 n2 配置标签；两者分别基于 snap0 生成并发增量
    c_a = _client_doc_from_snapshot(snap0, client_id=401)
    sv_a = c_a.get_state()
    with c_a.transaction():
        c_a["positions"]["n2"] = json.dumps({"x": 520, "y": 240})
    upd_a = c_a.get_update(sv_a)

    c_b = _client_doc_from_snapshot(snap0, client_id=402)
    sv_b = c_b.get_state()
    with c_b.transaction():
        node2 = json.loads(str(c_b["nodes"]["n2"]))
        node2["label"] = "华南筛选"
        c_b["nodes"]["n2"] = json.dumps(node2)
    upd_b = c_b.get_update(sv_b)

    step1 = apply_client_update_clean_room(current_snapshot=snap0, raw_client_update=upd_a, can_author_python=False)
    step2 = apply_client_update_clean_room(
        current_snapshot=step1.new_snapshot,
        raw_client_update=upd_b,
        can_author_python=False,
    )
    merged = extract_draft_from_snapshot(step2.new_snapshot)
    assert json.loads(merged.positions["n2"]) == {"x": 520, "y": 240}
    assert json.loads(merged.nodes["n2"])["label"] == "华南筛选"

    # 协作者 C 删除 n2 -> 孤儿坐标 positions["n2"] 与悬空连线 edges["e1"] 被自动清理
    c_c = _client_doc_from_snapshot(step2.new_snapshot, client_id=403)
    sv_c = c_c.get_state()
    with c_c.transaction():
        del c_c["nodes"]["n2"]
    step3 = apply_client_update_clean_room(
        current_snapshot=step2.new_snapshot,
        raw_client_update=c_c.get_update(sv_c),
        can_author_python=False,
    )
    assert "n2" not in step3.after_draft.nodes
    assert "n2" not in step3.after_draft.positions
    assert "e1" not in step3.after_draft.edges


def test_ws_origin_check_enforces_scheme_host_port_and_ignores_spoofed_forwarded_host() -> None:
    """WebSocket Origin 核验同时校验协议、域名与端口，拒绝协议降级与外部伪造的 X-Forwarded-Host。"""

    def _fake_ws(headers: dict[str, str], scheme: str = "ws") -> WebSocket:
        return cast(WebSocket, SimpleNamespace(headers=Headers(headers), url=SimpleNamespace(scheme=scheme)))

    # 无 Origin（非浏览器原生客户端）允许进入票据校验
    assert _is_ws_origin_allowed(_fake_ws({"host": "app.example.com"})) is True

    # 同协议同主机同端口（含默认端口归一化）通过
    assert (
        _is_ws_origin_allowed(
            _fake_ws(
                {
                    "origin": "https://app.example.com:443",
                    "host": "app.example.com",
                    "x-forwarded-proto": "https",
                }
            )
        )
        is True
    )
    assert (
        _is_ws_origin_allowed(
            _fake_ws(
                {
                    "origin": "http://127.0.0.1:8000",
                    "host": "127.0.0.1:8000",
                },
                scheme="ws",
            )
        )
        is True
    )

    # 协议不匹配（http Origin 撞 https/wss 服务）必须拒绝
    assert (
        _is_ws_origin_allowed(
            _fake_ws(
                {
                    "origin": "http://app.example.com",
                    "host": "app.example.com",
                    "x-forwarded-proto": "https",
                }
            )
        )
        is False
    )

    # 端口不匹配必须拒绝
    assert (
        _is_ws_origin_allowed(
            _fake_ws(
                {
                    "origin": "http://127.0.0.1:5173",
                    "host": "127.0.0.1:8000",
                },
                scheme="ws",
            )
        )
        is False
    )

    # 伪造 X-Forwarded-Host 与恶意 Origin 匹配但与 Nginx 覆写的 Host 不一致 -> 必须拒绝
    assert (
        _is_ws_origin_allowed(
            _fake_ws(
                {
                    "origin": "https://evil.attacker.test",
                    "host": "app.example.com",
                    "x-forwarded-host": "evil.attacker.test",
                    "x-forwarded-proto": "https",
                }
            )
        )
        is False
    )


def test_binary_frame_encode_decode_and_bounds() -> None:
    snap_frame = encode_snapshot_frame(epoch=2, base_version=5, seq=11, snapshot_bytes=b"\x01\x02")
    assert snap_frame[0] == 0x01
    srv_frame = encode_server_update_frame(
        epoch=2,
        base_version=5,
        seq=12,
        client_tx_id=77,
        is_self_origin=True,
        clean_update=b"\x03\x04",
    )
    assert srv_frame[0] == 0x03

    import struct

    valid_client = struct.pack("!BIII", FRAME_CLIENT_UPDATE, 2, 5, 77) + b"\xaa\xbb"
    assert decode_client_update_frame(valid_client) == (2, 5, 77, b"\xaa\xbb")

    with pytest.raises(CrdtValidationError) as exc_short:
        decode_client_update_frame(b"\x02\x00")
    assert exc_short.value.code == "invalid_frame"

    with pytest.raises(CrdtValidationError) as exc_big:
        decode_client_update_frame(
            struct.pack("!BIII", FRAME_CLIENT_UPDATE, 1, 1, 1) + b"x" * (MAX_WS_UPDATE_BYTES + 1)
        )
    assert exc_big.value.code == "payload_too_large"


def test_state_vector_diff_sync_converges_and_falls_back_on_window_epoch_or_invalid_vector() -> None:
    """同 epoch 连续窗口内基于已鉴权洁净文档生成受限差分并收敛；跨基线/超窗口/断层/非法向量全部回退全量快照。"""
    import struct

    ds_id = str(uuid4())
    base_def = _base_definition(ds_id)
    for i in range(6):
        nid = f"extra_{i}"
        base_def["nodes"].append(
            {
                "id": nid,
                "type": "filter",
                "config_version": 1,
                "label": f"已有保留节点_{i}_" + ("华东" * 8),
                "config": {"column": "region", "op": "eq", "value": "华东"},
            }
        )
        base_def["positions"][nid] = {"x": 100 + i * 80, "y": 240}

    snap0, sv0, _ = build_authoritative_snapshot(definition=base_def, parameters=[], name="差分同步测试画布")
    client_doc = create_crdt_doc(client_id=501)
    client_doc.apply_update(snap0)
    client_sv0 = client_doc.get_state()
    assert client_sv0 == sv0

    # 连续两次干净编辑（修改 extra_0 别名、删除 extra_1、新增 extra_new）
    c1 = _client_doc_from_snapshot(snap0, client_id=502)
    sv_c1 = c1.get_state()
    with c1.transaction():
        n0 = json.loads(str(c1["nodes"]["extra_0"]))
        n0["label"] = "已更新节点零"
        c1["nodes"]["extra_0"] = json.dumps(n0)
        del c1["nodes"]["extra_1"]
    res1 = apply_client_update_clean_room(
        current_snapshot=snap0,
        raw_client_update=c1.get_update(sv_c1),
        can_author_python=False,
    )

    c2 = _client_doc_from_snapshot(res1.new_snapshot, client_id=503)
    sv_c2 = c2.get_state()
    with c2.transaction():
        c2["nodes"]["extra_new"] = json.dumps(
            {
                "id": "extra_new",
                "type": "filter",
                "config_version": 1,
                "label": "重连新增节点",
                "config": {"column": "region", "op": "eq", "value": "华南"},
            }
        )
        c2["positions"]["extra_new"] = json.dumps({"x": 720, "y": 320})
    res2 = apply_client_update_clean_room(
        current_snapshot=res1.new_snapshot,
        raw_client_update=c2.get_update(sv_c2),
        can_author_python=False,
    )

    # 1. 同 epoch 且窗口连续（seq 0 -> 2）-> 返回严格小于整份快照的洁净差分，且客户端原地应用后完全收敛
    diff_bytes, fallback = compute_state_vector_diff_from_snapshot(
        current_snapshot=res2.new_snapshot,
        doc_epoch=1,
        doc_base_version=1,
        doc_seq=2,
        client_epoch=1,
        client_base_version=1,
        client_seq=0,
        client_state_vector=client_sv0,
        window_update_count=2,
        window_min_seq=1,
    )
    assert fallback is None
    assert diff_bytes is not None
    assert 0 < len(diff_bytes) < len(res2.new_snapshot)

    client_doc.apply_update(diff_bytes)
    assert extract_draft_from_snapshot(client_doc.get_update()).root_maps() == res2.after_draft.root_maps()

    # 2. 已追平（seq 2 -> 2 且 sv 匹配）-> 返回 0 字节空差分，不发整份快照
    empty_diff, fb_zero = compute_state_vector_diff_from_snapshot(
        current_snapshot=res2.new_snapshot,
        doc_epoch=1,
        doc_base_version=1,
        doc_seq=2,
        client_epoch=1,
        client_base_version=1,
        client_seq=2,
        client_state_vector=res2.new_state_vector,
        window_update_count=0,
        window_min_seq=None,
    )
    assert fb_zero is None
    assert empty_diff == b""

    # 3. 跨基线 / 跨 epoch -> 回退全量快照
    d_base, fb_base = compute_state_vector_diff_from_snapshot(
        current_snapshot=res2.new_snapshot,
        doc_epoch=2,
        doc_base_version=2,
        doc_seq=2,
        client_epoch=1,
        client_base_version=1,
        client_seq=0,
        client_state_vector=client_sv0,
        window_update_count=2,
        window_min_seq=1,
    )
    assert d_base is None
    assert fb_base == "epoch_or_baseline_mismatch"

    # 4. 超出压实保留窗口 -> 回退全量快照
    d_win, fb_win = compute_state_vector_diff_from_snapshot(
        current_snapshot=res2.new_snapshot,
        doc_epoch=1,
        doc_base_version=1,
        doc_seq=CRDT_UPDATE_RETENTION_WINDOW + 5,
        client_epoch=1,
        client_base_version=1,
        client_seq=0,
        client_state_vector=client_sv0,
        window_update_count=CRDT_UPDATE_RETENTION_WINDOW,
        window_min_seq=6,
    )
    assert d_win is None
    assert fb_win == "out_of_compaction_window"

    # 5. 删源清洗导致历史窗口断层 -> 回退全量快照
    d_gap, fb_gap = compute_state_vector_diff_from_snapshot(
        current_snapshot=res2.new_snapshot,
        doc_epoch=1,
        doc_base_version=1,
        doc_seq=2,
        client_epoch=1,
        client_base_version=1,
        client_seq=0,
        client_state_vector=client_sv0,
        window_update_count=0,
        window_min_seq=None,
    )
    assert d_gap is None
    assert fb_gap == "history_gap_or_purged"

    # 6. 非法状态向量（外部 client_id / 尾随脏字节 / 时钟不符）-> 全部回退全量快照
    foreign_doc = create_crdt_doc(client_id=777)
    with foreign_doc.transaction():
        foreign_doc["meta"]["name"] = "x"
    d_foreign, fb_foreign = compute_state_vector_diff_from_snapshot(
        current_snapshot=res2.new_snapshot,
        doc_epoch=1,
        doc_base_version=1,
        doc_seq=2,
        client_epoch=1,
        client_base_version=1,
        client_seq=0,
        client_state_vector=foreign_doc.get_state(),
        window_update_count=2,
        window_min_seq=1,
    )
    assert d_foreign is None
    assert fb_foreign == "invalid_state_vector"

    d_trailing, fb_trailing = compute_state_vector_diff_from_snapshot(
        current_snapshot=res2.new_snapshot,
        doc_epoch=1,
        doc_base_version=1,
        doc_seq=2,
        client_epoch=1,
        client_base_version=1,
        client_seq=0,
        client_state_vector=client_sv0 + b"\x00",
        window_update_count=2,
        window_min_seq=1,
    )
    assert d_trailing is None
    assert fb_trailing == "invalid_state_vector"

    d_clk, fb_clk = compute_state_vector_diff_from_snapshot(
        current_snapshot=res2.new_snapshot,
        doc_epoch=1,
        doc_base_version=1,
        doc_seq=2,
        client_epoch=1,
        client_base_version=1,
        client_seq=2,
        client_state_vector=client_sv0,
        window_update_count=0,
        window_min_seq=None,
    )
    assert d_clk is None
    assert fb_clk == "vector_mismatch"

    # 7. 0x04 / 0x05 二进制帧编解码与上限校验
    sv_frame = struct.pack("!BIIQ", FRAME_CLIENT_SYNC_VECTOR, 3, 5, 12) + client_sv0
    assert decode_client_sync_vector_frame(sv_frame) == (3, 5, 12, client_sv0)
    with pytest.raises(CrdtValidationError) as exc_sv_big:
        decode_client_sync_vector_frame(
            struct.pack("!BIIQ", FRAME_CLIENT_SYNC_VECTOR, 1, 1, 0) + (b"x" * (MAX_WS_STATE_VECTOR_BYTES + 1))
        )
    assert exc_sv_big.value.code == "invalid_state_vector"

    diff_frame = encode_sync_diff_frame(epoch=1, base_version=1, seq=2, diff_bytes=diff_bytes)
    assert diff_frame[0] == FRAME_SYNC_DIFF
    assert diff_frame[17:] == diff_bytes
