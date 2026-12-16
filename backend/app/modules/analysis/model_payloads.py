"""四档模型数据访问受控载荷构造、四重纵深脱敏防线与字节预算截断（Q2-08 / #383，ADR 0024 Q16）。

不注册为 AI 工具：本模块为服务端外发载荷消毒与有界切片安全防线，严禁由 AI 智能体自行调用或绕过。

纵深防线：
1. 绝对红线：涉人来源（person_related）或临时本地表格（excel）一律拒绝构造 sample/detail 行切片；
2. 隐藏列彻底剔除：仅保留实时可见列并强制剔除 hidden_columns，且全部列键编码为批准代号（F1..Fn），零真实列名外发；
3. 脱敏列强制重掩码：masked_columns 不信任含任意 ** 或 [已脱敏] 的混合原文，先过 PII 再强制掩码；
4. 全仓唯一 PII 正则脱敏（覆盖字符串及 int/Decimal/float 数值型 PII）+ 敏感键拦截 +
   含 JSON 数组括号的精确 UTF-8 字节与行数双重硬截断，附明确 scope_kind 与 sample_limitation。
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Final, Literal
from uuid import UUID

from app.core.errors import AppError, ErrorCode
from app.core.redaction import REDACTED_VALUE, is_sensitive_key, redact_text
from app.core.secret_box import SecretBox, SecretBoxDecryptError, build_secret_aad
from app.db.tenant.analysis import DatasetModelAccessLevel

type RowSliceTier = Literal["sample", "detail"]
type ModelDataScopeKind = Literal["schema_only", "full", "sample", "detail_slice"]

SAMPLE_MAX_ROWS: Final[int] = 10
SAMPLE_MAX_BYTES: Final[int] = 4096
DETAIL_MAX_ROWS: Final[int] = 30
DETAIL_MAX_BYTES: Final[int] = 10240
AUTONOMOUS_SAMPLE_MAX_ROWS: Final[int] = 10
AUTONOMOUS_DETAIL_MAX_ROWS: Final[int] = 25
MAX_CELL_CHARS: Final[int] = 120

# 仅整串严格匹配标准占位符或首尾单字符掩码才视作已安全掩码；禁止 search 放行混合原文（如「**机密商户A」）。
_STRICT_PLACEHOLDER_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?:\[(?:已脱敏|手机号|身份证号|邮箱|银行卡号)\]|\*{3,})$"
)
_STRICT_SINGLE_EDGE_MASK_RE: Final[re.Pattern[str]] = re.compile(r"^[^\s*\[\]]\*{3,6}[^\s*\[\]]?$")

# 否定/收紧/含糊语境守卫（用于自主探索档位识别，防止「不要抽样，只看汇总」「要不要看明细」误升档）
_SCHEMA_ONLY_TIGHTEN_RE: Final[re.Pattern[str]] = re.compile(r"(?:只看|仅看|只要|仅限|改为仅看|收紧为)\s*(?:表)?结构")
_SUMMARY_TIGHTEN_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:只看|仅看|只要|仅用|只用|改看|改为看|退回|停留在|收紧为|优先只看)\s*(?:分组)?汇总"
)
_NEGATED_DETAIL_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:不要|不用|不必|无需|别|切勿|禁止|不得|不可|不能|不|非|避免)\s*"
    r"(?:再)?(?:进行|做|查看|检查|核查|核对|使用|外发|发送|启用|提供|拉取|读取)?\s*"
    r"(?:明细分片|逐行核对|逐行检查|逐行核查|逐行明细|明细核对|明细核查|核对明细|核查明细|查看明细|检查明细|明细记录|明细数据|原始明细|明细)"
)
_NEGATED_SAMPLE_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:不要|不用|不必|无需|别|切勿|禁止|不得|不可|不能|不|非|避免)\s*"
    r"(?:再)?(?:进行|做|查看|检查|核查|核对|使用|外发|发送|启用|提供|拉取|读取)?\s*"
    r"(?:抽样(?:诊断|检查|核查|排查|查看|分析|核对)?|样本(?:诊断|检查|核查|数据|记录|特征)?|抽查|行数据|明细行)"
)
_UNCERTAIN_TIER_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:要不要|是否需要|是否要|需不需要|不确定要不要|不确定是否|先考虑是否|可以不|或许|也许|可能要)\s*"
    r"(?:进行|做|查看|检查|核查|核对|外发|发送|看|查|用)?\s*(?:抽样|样本|明细|逐行)"
)
_DETAIL_TIER_CUE_RE: Final[re.Pattern[str]] = re.compile(
    r"明细分片|逐行核对|逐行检查|逐行核查|逐行明细|明细核对|明细核查|核对明细|核查明细|查看明细|检查明细|明细记录|明细数据|原始明细"
)
_SAMPLE_TIER_CUE_RE: Final[re.Pattern[str]] = re.compile(
    r"抽样|样本诊断|样本核查|样本检查|样本数据|样本记录|抽查|脏值|脏数据|清洗规则|异常记录|异常行|数据质量抽查|核查异常行"
)


@dataclass(frozen=True, slots=True)
class SanitizedRowSlice:
    """经四重纵深脱敏与字节预算截断的有界样本/明细分片（列键严格为批准代号 F1..Fn）。"""

    tier: RowSliceTier
    scope_kind: Literal["sample", "detail_slice"]
    total_rows: int
    returned_rows: int
    truncated: bool
    byte_budget_truncated: bool
    sample_limitation: str
    column_codes: tuple[str, ...]
    rows: tuple[dict[str, str | int | float | bool | None], ...]


def _force_mask_string(text: str) -> str:
    """对策略标记为 mask 的文本强制执行确定性不可逆掩码，绝不放行夹带 ** 或 [已脱敏] 的混合原文。"""
    stripped = text.strip()
    if not stripped:
        return ""
    # 先经全仓唯一 PII 脱敏器，确保手机号/身份证/邮箱/银行卡/凭据立即替换为标准占位符
    pii_cleaned = redact_text(stripped)
    if _STRICT_PLACEHOLDER_RE.fullmatch(pii_cleaned):
        return pii_cleaned
    if _STRICT_SINGLE_EDGE_MASK_RE.fullmatch(pii_cleaned):
        return pii_cleaned
    # 若原文本身混含 * 或脱敏占位符片段（例如「**机密商户A」「[已脱敏]机密商户A」），一律整格置 [已脱敏]
    if "*" in pii_cleaned or "[" in pii_cleaned or "]" in pii_cleaned:
        return REDACTED_VALUE
    if len(pii_cleaned) <= 2:
        return "***"
    if len(pii_cleaned) <= 6:
        return f"{pii_cleaned[0]}****"
    return f"{pii_cleaned[0]}****{pii_cleaned[-1]}"


def _numeric_pii_digits(raw_value: int | float | Decimal) -> str | None:
    """提取整数/定点数无科学计数法的纯数字串供 PII 核查（防 BIGINT/NUMERIC 存储手机号、身份证、银行卡绕过）。"""
    if isinstance(raw_value, bool):
        return None
    if isinstance(raw_value, int):
        return str(abs(raw_value))
    if isinstance(raw_value, Decimal):
        if not raw_value.is_finite():
            return None
        if raw_value == raw_value.to_integral_value():
            return format(abs(raw_value.to_integral_value()), "f")
        return None
    if not math.isfinite(raw_value):
        return None
    if raw_value.is_integer():
        return str(abs(int(raw_value)))
    return None


def _sanitize_cell_value(
    col_name: str,
    raw_value: object,
    *,
    is_masked: bool,
    max_cell_chars: int = MAX_CELL_CHARS,
) -> str | int | float | bool | None:
    """对单个单元格值执行敏感键拦截、mask 强制掩码、全仓唯一 PII 脱敏（含数值型 PII）与长度截断。"""
    if raw_value is None:
        return None
    if is_sensitive_key(col_name):
        return REDACTED_VALUE
    if isinstance(raw_value, bool):
        return REDACTED_VALUE if is_masked else raw_value
    if isinstance(raw_value, (int, float, Decimal)):
        if is_masked:
            return REDACTED_VALUE
        if isinstance(raw_value, Decimal):
            if not raw_value.is_finite():
                return None
        elif not math.isfinite(float(raw_value)):
            return None
        digits = _numeric_pii_digits(raw_value)
        if digits is not None:
            checked = redact_text(digits)
            if checked != digits:
                return checked
        return float(raw_value) if isinstance(raw_value, Decimal) else raw_value
    text = str(raw_value)
    redacted = _force_mask_string(text) if is_masked else redact_text(text)
    if len(redacted) > max_cell_chars:
        redacted = redacted[: max_cell_chars - 1] + "…"
    return redacted


def _build_limitation_text(
    *,
    tier: RowSliceTier,
    returned_rows: int,
    total_rows: int,
    byte_budget_truncated: bool,
    include_total_rows: bool = True,
) -> str:
    budget_note = "（已触发字节预算截断）" if byte_budget_truncated else ""
    count_desc = (
        f"前 {returned_rows} / 共 {total_rows} 行"
        if include_total_rows
        else f"{returned_rows} 行（未附带全量汇总统计）"
    )
    if tier == "sample":
        return (
            f"有界抽样诊断：仅外发脱敏样本{count_desc}{budget_note}，"
            "仅用于异常记录、脏值排查与清洗规则识别，不可直接等同于全量统计结论。"
        )
    return (
        f"有界明细分片：仅外发脱敏明细分片{count_desc}{budget_note}，仅用于局部逐行明细核对，不可等同于全表无界导出。"
    )


def _json_array_utf8_bytes(rows: Sequence[Mapping[str, Any]]) -> int:
    return len(json.dumps(list(rows), ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def build_sanitized_row_slice(
    *,
    rows: Sequence[Mapping[str, Any]],
    col_to_code: Mapping[str, str],
    visible_columns: Sequence[str],
    hidden_columns: Collection[str],
    masked_columns: Collection[str],
    tier: RowSliceTier,
    total_rows: int | None = None,
    max_rows: int | None = None,
    max_bytes: int | None = None,
    person_related: bool = False,
    has_temp_excel: bool = False,
    include_total_rows: bool = True,
) -> SanitizedRowSlice:
    """按四重纵深防线构造可安全发往模型的有界样本/明细分片（仅限非涉人、非临时本地表格来源）。"""
    if person_related:
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            "涉人数据禁止外发样本或明细行，已按安全红线拦截。",
            detail={"reason": "person_row_slice_forbidden"},
        )
    if has_temp_excel:
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            "临时本地表格仅支持结构级外发，禁止外发任何业务行数据。",
            detail={"reason": "temp_excel_row_slice_forbidden"},
        )

    eff_max_rows = max_rows if max_rows is not None else (SAMPLE_MAX_ROWS if tier == "sample" else DETAIL_MAX_ROWS)
    eff_max_bytes = max_bytes if max_bytes is not None else (SAMPLE_MAX_BYTES if tier == "sample" else DETAIL_MAX_BYTES)
    hidden_set = set(hidden_columns)
    masked_set = set(masked_columns)

    # 仅保留实时可见、未被隐藏、且具备合法批准列代号 F1..Fn 的列
    allowed_cols: list[tuple[str, str, bool]] = []
    seen_codes: set[str] = set()
    for col in visible_columns:
        if col in hidden_set:
            continue
        code = col_to_code.get(col)
        if not code or not re.fullmatch(r"F[1-9][0-9]?", code) or code in seen_codes:
            continue
        seen_codes.add(code)
        allowed_cols.append((col, code, col in masked_set))

    sanitized_rows: list[dict[str, str | int | float | bool | None]] = []
    byte_truncated = False

    for raw_row in rows:
        if len(sanitized_rows) >= eff_max_rows:
            break
        encoded_row: dict[str, str | int | float | bool | None] = {}
        for col, code, is_masked in allowed_cols:
            encoded_row[code] = _sanitize_cell_value(col, raw_row.get(col), is_masked=is_masked)
        # 含 JSON 数组括号与分隔符的精确 UTF-8 字节预算校验（首行同样严格计入 [] 2 字节）
        candidate_bytes = _json_array_utf8_bytes([*sanitized_rows, encoded_row])
        if candidate_bytes > eff_max_bytes:
            if not sanitized_rows:
                compact_row = {
                    code: (val[:24] + "…" if isinstance(val, str) and len(val) > 25 else val)
                    for code, val in encoded_row.items()
                }
                if _json_array_utf8_bytes([compact_row]) <= eff_max_bytes:
                    sanitized_rows.append(compact_row)
                    byte_truncated = True
                    break
            byte_truncated = True
            break
        sanitized_rows.append(encoded_row)

    effective_total = max(int(total_rows) if total_rows is not None else len(rows), len(rows), len(sanitized_rows))
    is_truncated = byte_truncated or len(sanitized_rows) < effective_total
    scope_kind: Literal["sample", "detail_slice"] = "sample" if tier == "sample" else "detail_slice"
    return SanitizedRowSlice(
        tier=tier,
        scope_kind=scope_kind,
        total_rows=effective_total,
        returned_rows=len(sanitized_rows),
        truncated=is_truncated,
        byte_budget_truncated=byte_truncated,
        sample_limitation=_build_limitation_text(
            tier=tier,
            returned_rows=len(sanitized_rows),
            total_rows=effective_total,
            byte_budget_truncated=byte_truncated,
            include_total_rows=include_total_rows,
        ),
        column_codes=tuple(code for _, code, _ in allowed_cols),
        rows=tuple(sanitized_rows),
    )


def _parse_tier_directive(text: str) -> tuple[DatasetModelAccessLevel | None, bool, bool]:
    """解析单段文本的数据档位意图，返回 (明确档位或 None, 禁止抽样标记, 禁止明细标记)。

    - 先识别显式收紧与否定/含糊短语，剔除否定与含糊片段后再判定正向升档；
    - 严禁将「不要抽样，只看汇总」「不要查看明细」「不确定要不要看明细」误判为升档。
    """
    cleaned = text.strip()
    if not cleaned:
        return None, False, False

    if _SCHEMA_ONLY_TIGHTEN_RE.search(cleaned):
        return DatasetModelAccessLevel.SCHEMA, True, True

    forbid_detail = bool(_NEGATED_DETAIL_RE.search(cleaned))
    forbid_sample = bool(_NEGATED_SAMPLE_RE.search(cleaned))
    tighten_summary = bool(_SUMMARY_TIGHTEN_RE.search(cleaned))
    has_uncertain = bool(_UNCERTAIN_TIER_RE.search(cleaned))

    # 剥离否定短语与含糊试探短语后，检查是否仍有明确的正向升档诉求
    stripped = _NEGATED_DETAIL_RE.sub(" ", cleaned)
    stripped = _NEGATED_SAMPLE_RE.sub(" ", stripped)
    stripped = _UNCERTAIN_TIER_RE.sub(" ", stripped)

    wants_detail = (
        (not forbid_detail)
        and (not tighten_summary)
        and (not has_uncertain)
        and bool(_DETAIL_TIER_CUE_RE.search(stripped))
    )
    wants_sample = (
        (not forbid_sample)
        and (not tighten_summary)
        and (not has_uncertain)
        and bool(_SAMPLE_TIER_CUE_RE.search(stripped))
    )

    if wants_detail:
        return DatasetModelAccessLevel.DETAIL, forbid_sample, forbid_detail
    if wants_sample:
        return DatasetModelAccessLevel.SAMPLE, forbid_sample, forbid_detail
    if tighten_summary or forbid_detail or forbid_sample or has_uncertain:
        return DatasetModelAccessLevel.SUMMARY, forbid_sample, forbid_detail
    return None, False, False


def detect_autonomous_requested_tier(goal: str, instruction: str | None) -> DatasetModelAccessLevel:
    """按当前步指令优先、否定/收紧优先、默认优先汇总原则判定自主探索所需档位。"""
    inst_tier, inst_forbid_sample, inst_forbid_detail = _parse_tier_directive(instruction or "")
    if inst_tier is not None:
        return inst_tier

    goal_tier, _, _ = _parse_tier_directive(goal or "")
    if goal_tier is DatasetModelAccessLevel.DETAIL and inst_forbid_detail:
        return DatasetModelAccessLevel.SUMMARY
    if goal_tier is DatasetModelAccessLevel.SAMPLE and inst_forbid_sample:
        return DatasetModelAccessLevel.SUMMARY
    return goal_tier if goal_tier is not None else DatasetModelAccessLevel.SUMMARY


def sanitize_rows_for_sealed_storage(
    *,
    rows: Sequence[Mapping[str, Any]],
    visible_columns: Sequence[str],
    hidden_columns: Collection[str],
    masked_columns: Collection[str],
    max_rows: int = DETAIL_MAX_ROWS,
    max_bytes: int = DETAIL_MAX_BYTES,
) -> tuple[list[dict[str, str | int | float | bool | None]], bool]:
    """在封装短时凭据或加密工作副本缓存前按真实列名做第一道脱敏与精确含括号字节截断。"""
    hidden_set = set(hidden_columns)
    masked_set = set(masked_columns)
    cols = [(c, c in masked_set) for c in visible_columns if c not in hidden_set]
    cleaned: list[dict[str, str | int | float | bool | None]] = []
    byte_truncated = False
    for raw_row in rows:
        if len(cleaned) >= max_rows:
            break
        item: dict[str, str | int | float | bool | None] = {
            col: _sanitize_cell_value(col, raw_row.get(col), is_masked=is_masked) for col, is_masked in cols
        }
        if _json_array_utf8_bytes([*cleaned, item]) > max_bytes:
            byte_truncated = True
            break
        cleaned.append(item)
    return cleaned, byte_truncated


def encrypt_autonomous_sample_rows(
    box: SecretBox,
    *,
    tenant_id: UUID,
    task_id: UUID,
    step_no: int,
    auth_scope_sha256: str,
    rows: Sequence[Mapping[str, Any]],
    total_rows: int,
    columns: Mapping[str, Literal["dimension", "measure"]],
    byte_truncated: bool,
) -> str:
    """使用租户 SecretBox + AAD 认证加密自主探索步骤的已脱敏行切片，确保数据库中零明文业务行落地。"""
    aad = build_secret_aad(
        scope="tenant",
        key=f"autonomous_sample_rows:{task_id}:{step_no}:{auth_scope_sha256}",
        tenant_id=tenant_id,
    )
    payload = json.dumps(
        {
            "rows": list(rows),
            "total_rows": int(total_rows),
            "columns": dict(columns),
            "byte_truncated": bool(byte_truncated),
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return base64.urlsafe_b64encode(box.encrypt(payload, aad=aad)).decode("ascii")


def decrypt_autonomous_sample_rows(
    box: SecretBox,
    ciphertext_b64: str,
    *,
    tenant_id: UUID,
    task_id: UUID,
    step_no: int,
    auth_scope_sha256: str,
) -> tuple[list[dict[str, Any]], int, dict[str, Literal["dimension", "measure"]], bool] | None:
    """按当前实时 auth_scope_sha256 解密步骤脱敏行切片；授权范围变化或密文篡改时返回 None（Fail-Closed）。"""
    aad = build_secret_aad(
        scope="tenant",
        key=f"autonomous_sample_rows:{task_id}:{step_no}:{auth_scope_sha256}",
        tenant_id=tenant_id,
    )
    try:
        raw = base64.urlsafe_b64decode(ciphertext_b64.encode("ascii"))
        decoded = json.loads(box.decrypt(raw, aad=aad))
    except ValueError, SecretBoxDecryptError:
        return None
    if not isinstance(decoded, dict):
        return None
    raw_rows = decoded.get("rows")
    raw_cols = decoded.get("columns")
    if not isinstance(raw_rows, list) or not isinstance(raw_cols, dict):
        return None
    rows = [r for r in raw_rows if isinstance(r, dict)]
    cols: dict[str, Literal["dimension", "measure"]] = {
        str(k): ("measure" if v == "measure" else "dimension") for k, v in raw_cols.items() if isinstance(k, str)
    }
    total_rows = int(decoded.get("total_rows") or len(rows))
    byte_truncated = bool(decoded.get("byte_truncated", False))
    return rows, total_rows, cols, byte_truncated


def compute_evidence_policy_scope_digest(entries: Sequence[Mapping[str, Any]]) -> str:
    """计算依赖数据集实时行/列策略摘要，用于短时凭据 AAD 绑定，确保撤权或列策略收窄后旧凭据立废。"""
    canonical = json.dumps(list(entries), ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


__all__ = [
    "AUTONOMOUS_DETAIL_MAX_ROWS",
    "AUTONOMOUS_SAMPLE_MAX_ROWS",
    "DETAIL_MAX_BYTES",
    "DETAIL_MAX_ROWS",
    "MAX_CELL_CHARS",
    "SAMPLE_MAX_BYTES",
    "SAMPLE_MAX_ROWS",
    "ModelDataScopeKind",
    "RowSliceTier",
    "SanitizedRowSlice",
    "build_sanitized_row_slice",
    "compute_evidence_policy_scope_digest",
    "decrypt_autonomous_sample_rows",
    "detect_autonomous_requested_tier",
    "encrypt_autonomous_sample_rows",
    "sanitize_rows_for_sealed_storage",
]
