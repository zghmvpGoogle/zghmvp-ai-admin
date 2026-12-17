"""配置主密钥加解密原语（全项目唯一实现，AES-256-GCM + AAD 绑定位置 + 末四位提取）。

密文格式（二进制）：
  1 字节格式版本（0x01）|| 8 字节主密钥指纹（SHA-256 前 8 字节）|| 12 字节 nonce || GCM 密文与 16 字节标签。

不注册为 AI 工具：主密钥加解密属于安全基础设施原语，严禁开放给 AI 智能体调用。
"""

import base64
import hashlib
import hmac
import re
import secrets
from typing import Final, Literal
from uuid import UUID

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

MASTER_KEY_BYTES: Final[int] = 32
CIPHERTEXT_FORMAT_VERSION: Final[int] = 0x01
FINGERPRINT_BYTES: Final[int] = 8
NONCE_BYTES: Final[int] = 12
GCM_TAG_BYTES: Final[int] = 16
MIN_CIPHERTEXT_BYTES: Final[int] = 1 + FINGERPRINT_BYTES + NONCE_BYTES + GCM_TAG_BYTES
MIN_SECRET_PLAINTEXT_LEN: Final[int] = 12
SECRET_LAST4_LEN: Final[int] = 4

# URL 安全 Base64 编码的 32 字节（43 字符无填充或 44 字符带单 '=' 填充）
_URLSAFE_B64_32B_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9_-]{43}=?$")


class SecretBoxError(RuntimeError):
    """主密钥配置或加解密失败时抛出的安全异常（消息绝不含密钥或明文）。"""


class SecretBoxDecryptError(SecretBoxError):
    """密文损坏、主密钥指纹不符或附加认证数据不匹配导致解密失败。"""


def generate_encryption_key() -> str:
    """生成 URL 安全 Base64 编码的 32 字节随机主密钥。"""
    return base64.urlsafe_b64encode(secrets.token_bytes(MASTER_KEY_BYTES)).decode("ascii")


def decode_encryption_key(raw_key: str) -> bytes:
    """严格解析 URL 安全 Base64 编码的 32 字节主密钥；缺失、格式非法或长度不符均抛 ValueError。"""
    if not isinstance(raw_key, str):
        raise ValueError("配置加密主密钥 CONFIG_ENCRYPTION_KEY 必须为字符串")
    stripped = raw_key.strip()
    if not stripped:
        raise ValueError("配置加密主密钥 CONFIG_ENCRYPTION_KEY 不能为空")
    if stripped != raw_key:
        raise ValueError("配置加密主密钥 CONFIG_ENCRYPTION_KEY 不能包含首尾空白字符")
    if not _URLSAFE_B64_32B_RE.fullmatch(stripped):
        raise ValueError("配置加密主密钥 CONFIG_ENCRYPTION_KEY 必须为 URL 安全 Base64 编码的 32 字节随机值")
    padded = stripped if len(stripped) == 44 else f"{stripped}="
    try:
        decoded = base64.urlsafe_b64decode(padded.encode("ascii"))
    except ValueError:
        raise ValueError("配置加密主密钥 CONFIG_ENCRYPTION_KEY 无法按 URL 安全 Base64 解码") from None
    if len(decoded) != MASTER_KEY_BYTES:
        raise ValueError(
            f"配置加密主密钥 CONFIG_ENCRYPTION_KEY 解码后必须为 {MASTER_KEY_BYTES} 字节（当前 {len(decoded)} 字节）"
        )
    # 校验规范编码，拦截末尾非零填充比特
    canonical = base64.urlsafe_b64encode(decoded).decode("ascii").rstrip("=")
    if canonical != stripped.rstrip("="):
        raise ValueError("配置加密主密钥 CONFIG_ENCRYPTION_KEY 不是规范的 URL 安全 Base64 编码")
    return decoded


def compute_key_fingerprint(key_bytes: bytes) -> bytes:
    """计算主密钥指纹：SHA-256(主密钥) 前 8 字节。"""
    if len(key_bytes) != MASTER_KEY_BYTES:
        raise ValueError(f"主密钥长度必须为 {MASTER_KEY_BYTES} 字节")
    return hashlib.sha256(key_bytes).digest()[:FINGERPRINT_BYTES]


def build_secret_aad(
    *,
    scope: Literal["platform", "tenant"],
    key: str,
    tenant_id: UUID | None = None,
) -> bytes:
    """构造绑定层级、租户编号与配置键的附加认证数据（AAD），防止密文跨键或跨租户挪用。"""
    clean_key = key.strip()
    if not clean_key or clean_key != key:
        raise ValueError("配置键不能为空或包含首尾空白")
    if scope == "platform":
        if tenant_id is not None:
            raise ValueError("平台级附加认证数据不得传入 tenant_id")
        return f"platform:-:{clean_key}".encode()
    if scope == "tenant":
        if tenant_id is None:
            raise ValueError("租户级附加认证数据必须传入 tenant_id")
        return f"tenant:{tenant_id}:{clean_key}".encode()
    raise ValueError(f"不支持的密文作用域：{scope!r}")


def extract_secret_last4(plaintext: str) -> str:
    """提取敏感配置明文的末四位用于前端只读展示。"""
    if not isinstance(plaintext, str) or len(plaintext) < SECRET_LAST4_LEN:
        raise ValueError(f"敏感配置明文长度不能少于 {SECRET_LAST4_LEN} 个字符")
    return plaintext[-SECRET_LAST4_LEN:]


class SecretBox:
    """AES-256-GCM 敏感配置加解密盒子。"""

    def __init__(self, master_key: bytes | str) -> None:
        key_bytes = decode_encryption_key(master_key) if isinstance(master_key, str) else master_key
        if not isinstance(key_bytes, bytes) or len(key_bytes) != MASTER_KEY_BYTES:
            raise ValueError(f"主密钥必须为 {MASTER_KEY_BYTES} 字节")
        self._key_bytes = bytes(key_bytes)
        self._aesgcm = AESGCM(key_bytes)
        self._fingerprint = compute_key_fingerprint(key_bytes)

    @property
    def fingerprint(self) -> bytes:
        return self._fingerprint

    def compute_hmac_hex(self, *, purpose: str, message: bytes) -> str:
        """按用途域隔离派生子密钥并计算不可逆 HMAC-SHA256 十六进制摘要（不暴露主密钥）。"""
        if not isinstance(purpose, str) or not purpose.strip() or purpose.strip() != purpose:
            raise ValueError("HMAC 用途标识 purpose 必须为不含首尾空白的非空字符串")
        if not isinstance(message, (bytes, bytearray, memoryview)):
            raise TypeError("HMAC 消息载荷必须为字节串")
        subkey = hmac.new(
            self._key_bytes,
            b"secret_box_hmac_v1:" + purpose.encode("utf-8"),
            hashlib.sha256,
        ).digest()
        return hmac.new(subkey, bytes(message), hashlib.sha256).hexdigest()

    def encrypt(self, plaintext: str, *, aad: bytes) -> bytes:
        """使用 12 字节随机 nonce 与 AES-256-GCM 加密明文并附加版本与主密钥指纹。"""
        if not isinstance(plaintext, str):
            raise TypeError("待加密明文必须为字符串")
        if not isinstance(aad, bytes) or not aad:
            raise ValueError("附加认证数据 aad 必须为非空字节串")
        nonce = secrets.token_bytes(NONCE_BYTES)
        ct_and_tag = self._aesgcm.encrypt(nonce, plaintext.encode("utf-8"), aad)
        return bytes([CIPHERTEXT_FORMAT_VERSION]) + self._fingerprint + nonce + ct_and_tag

    def decrypt(self, ciphertext: bytes, *, aad: bytes) -> str:
        """校验格式版本、主密钥指纹与 GCM 认证标签并解密明文；任何不符均 Fail-Fast 抛 SecretBoxDecryptError。"""
        if not isinstance(ciphertext, (bytes, bytearray, memoryview)):
            raise SecretBoxDecryptError("配置密文类型无效")
        raw = bytes(ciphertext)
        if not isinstance(aad, bytes) or not aad:
            raise SecretBoxDecryptError("附加认证数据缺失")
        if len(raw) < MIN_CIPHERTEXT_BYTES:
            raise SecretBoxDecryptError("配置密文长度无效")
        version = raw[0]
        if version != CIPHERTEXT_FORMAT_VERSION:
            raise SecretBoxDecryptError(f"不支持的配置密文格式版本：{version}")
        fingerprint_end = 1 + FINGERPRINT_BYTES
        nonce_end = fingerprint_end + NONCE_BYTES
        stored_fingerprint = raw[1:fingerprint_end]
        if not hmac.compare_digest(stored_fingerprint, self._fingerprint):
            raise SecretBoxDecryptError("配置密文主密钥指纹不匹配")
        nonce = raw[fingerprint_end:nonce_end]
        ct_and_tag = raw[nonce_end:]
        try:
            plaintext_bytes = self._aesgcm.decrypt(nonce, ct_and_tag, aad)
        except InvalidTag:
            raise SecretBoxDecryptError("配置密文认证校验失败") from None
        try:
            return plaintext_bytes.decode("utf-8")
        except UnicodeDecodeError:
            raise SecretBoxDecryptError("配置密文解密结果不是有效 UTF-8 文本") from None


__all__ = [
    "CIPHERTEXT_FORMAT_VERSION",
    "FINGERPRINT_BYTES",
    "GCM_TAG_BYTES",
    "MASTER_KEY_BYTES",
    "MIN_CIPHERTEXT_BYTES",
    "MIN_SECRET_PLAINTEXT_LEN",
    "NONCE_BYTES",
    "SECRET_LAST4_LEN",
    "SecretBox",
    "SecretBoxDecryptError",
    "SecretBoxError",
    "build_secret_aad",
    "compute_key_fingerprint",
    "decode_encryption_key",
    "extract_secret_last4",
    "generate_encryption_key",
]
