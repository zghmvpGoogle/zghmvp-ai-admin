"""访问令牌（JWT HS256）与刷新令牌原语单元测试。"""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import jwt
import pytest

from app.core.errors import AppError, ErrorCode
from app.core.tokens import (
    ACCESS_TOKEN_ALGORITHM,
    create_access_token,
    decode_access_token,
    generate_refresh_token,
    hash_refresh_token_secret,
    parse_refresh_token,
    verify_refresh_token_secret,
)

SIGNING_KEY = "a" * 48
OTHER_KEY = "b" * 48


def test_access_token_roundtrip_contains_only_allowed_claims() -> None:
    account_id = uuid4()
    session_id = uuid4()
    issued_at = datetime(2026, 12, 4, 12, 0, 0, tzinfo=UTC)

    issued = create_access_token(
        account_id=account_id,
        session_id=session_id,
        session_version=2,
        signing_key=SIGNING_KEY,
        ttl_seconds=900,
        issued_at=issued_at,
    )

    assert issued.expires_in == 900
    assert issued.issued_at == issued_at
    assert issued.expires_at == issued_at + timedelta(seconds=900)

    raw_payload = jwt.decode(
        issued.token,
        SIGNING_KEY,
        algorithms=[ACCESS_TOKEN_ALGORITHM],
        options={"verify_exp": False},
    )
    assert set(raw_payload.keys()) == {"sub", "sid", "sv", "iat", "exp"}
    assert raw_payload["sub"] == str(account_id)
    assert raw_payload["sid"] == str(session_id)
    assert raw_payload["sv"] == 2

    claims = decode_access_token(
        issued.token,
        signing_key=SIGNING_KEY,
        now=issued_at + timedelta(seconds=899),
    )
    assert claims.account_id == account_id
    assert claims.session_id == session_id
    assert claims.session_version == 2
    assert claims.issued_at == issued_at
    assert claims.expires_at == issued_at + timedelta(seconds=900)


def test_access_token_expiry_returns_auth_token_expired() -> None:
    account_id = uuid4()
    session_id = uuid4()
    issued_at = datetime(2026, 12, 4, 12, 0, 0, tzinfo=UTC)

    issued = create_access_token(
        account_id=account_id,
        session_id=session_id,
        session_version=1,
        signing_key=SIGNING_KEY,
        ttl_seconds=900,
        issued_at=issued_at,
    )

    # 精确到达 exp 时刻即视为过期（RFC 7519）
    with pytest.raises(AppError) as exc_info:
        decode_access_token(issued.token, signing_key=SIGNING_KEY, now=issued_at + timedelta(seconds=900))
    assert exc_info.value.code is ErrorCode.AUTH_TOKEN_EXPIRED

    with pytest.raises(AppError) as exc_info_after:
        decode_access_token(issued.token, signing_key=SIGNING_KEY, now=issued_at + timedelta(seconds=901))
    assert exc_info_after.value.code is ErrorCode.AUTH_TOKEN_EXPIRED


def test_tampered_or_wrong_key_token_returns_auth_required_even_if_expired() -> None:
    account_id = uuid4()
    session_id = uuid4()
    issued_at = datetime(2026, 12, 4, 12, 0, 0, tzinfo=UTC)

    issued = create_access_token(
        account_id=account_id,
        session_id=session_id,
        session_version=1,
        signing_key=SIGNING_KEY,
        ttl_seconds=60,
        issued_at=issued_at,
    )

    # 签名密钥错误且令牌本身也已过期时，必须先验签失败返回 AUTH_REQUIRED 而非 AUTH_TOKEN_EXPIRED
    with pytest.raises(AppError) as exc_wrong_key:
        decode_access_token(issued.token, signing_key=OTHER_KEY, now=issued_at + timedelta(seconds=120))
    assert exc_wrong_key.value.code is ErrorCode.AUTH_REQUIRED

    # 篡改最后一段签名字符
    parts = issued.token.split(".")
    flipped = "A" if parts[2][-1] != "A" else "B"
    tampered = f"{parts[0]}.{parts[1]}.{parts[2][:-1]}{flipped}"
    with pytest.raises(AppError) as exc_tampered:
        decode_access_token(tampered, signing_key=SIGNING_KEY, now=issued_at + timedelta(seconds=10))
    assert exc_tampered.value.code is ErrorCode.AUTH_REQUIRED


@pytest.mark.parametrize(
    "bad_token",
    [
        "",
        "   ",
        "not-a-jwt",
        "a.b.c",
    ],
)
def test_malformed_access_token_returns_auth_required(bad_token: str) -> None:
    with pytest.raises(AppError) as exc_info:
        decode_access_token(bad_token, signing_key=SIGNING_KEY)
    assert exc_info.value.code is ErrorCode.AUTH_REQUIRED


def test_access_token_rejects_extra_claims_invalid_types_and_none_alg() -> None:
    now = datetime(2026, 12, 4, 12, 0, 0, tzinfo=UTC)
    iat = int(now.timestamp())
    exp = iat + 900
    base = {"sub": str(uuid4()), "sid": str(uuid4()), "sv": 1, "iat": iat, "exp": exp}

    # 含租户或权限等非白名单载荷必须拒绝
    extra_token = jwt.encode({**base, "tenant_id": str(uuid4())}, SIGNING_KEY, algorithm=ACCESS_TOKEN_ALGORITHM)
    with pytest.raises(AppError) as exc_extra:
        decode_access_token(extra_token, signing_key=SIGNING_KEY, now=now)
    assert exc_extra.value.code is ErrorCode.AUTH_REQUIRED

    # sv 为布尔值或 <= 0 必须拒绝
    for bad_sv in (True, 0, -1, "1"):
        bad_sv_token = jwt.encode({**base, "sv": bad_sv}, SIGNING_KEY, algorithm=ACCESS_TOKEN_ALGORITHM)
        with pytest.raises(AppError) as exc_sv:
            decode_access_token(bad_sv_token, signing_key=SIGNING_KEY, now=now)
        assert exc_sv.value.code is ErrorCode.AUTH_REQUIRED

    # sub/sid 非法 UUID 必须拒绝
    bad_sub_token = jwt.encode({**base, "sub": "not-uuid"}, SIGNING_KEY, algorithm=ACCESS_TOKEN_ALGORITHM)
    with pytest.raises(AppError) as exc_sub:
        decode_access_token(bad_sub_token, signing_key=SIGNING_KEY, now=now)
    assert exc_sub.value.code is ErrorCode.AUTH_REQUIRED

    # alg=none 无签名令牌必须拒绝
    unsigned_token = jwt.encode(base, "", algorithm="none")
    with pytest.raises(AppError) as exc_none:
        decode_access_token(unsigned_token, signing_key=SIGNING_KEY, now=now)
    assert exc_none.value.code is ErrorCode.AUTH_REQUIRED


def test_create_access_token_fail_fast_on_invalid_arguments() -> None:
    with pytest.raises(ValueError, match="密钥"):
        create_access_token(account_id=uuid4(), session_id=uuid4(), session_version=1, signing_key="short")
    with pytest.raises(ValueError, match="版本号"):
        create_access_token(account_id=uuid4(), session_id=uuid4(), session_version=0, signing_key=SIGNING_KEY)
    with pytest.raises(ValueError, match="有效期"):
        create_access_token(
            account_id=uuid4(), session_id=uuid4(), session_version=1, signing_key=SIGNING_KEY, ttl_seconds=0
        )


def test_refresh_token_generation_parsing_and_digest_verification() -> None:
    session_id = uuid4()
    issued = generate_refresh_token(session_id)

    assert issued.raw_token.startswith(f"{session_id}.")
    assert len(issued.secret_hash) == 64
    assert issued.secret_hash == issued.secret_hash.lower()
    assert issued.secret_hash not in issued.raw_token

    parsed = parse_refresh_token(issued.raw_token)
    assert parsed is not None
    assert parsed.session_id == session_id
    assert hash_refresh_token_secret(parsed.secret) == issued.secret_hash
    assert verify_refresh_token_secret(parsed.secret, issued.secret_hash) is True
    assert verify_refresh_token_secret(f"{parsed.secret}x", issued.secret_hash) is False

    # 连续生成的刷新令牌高熵随机部分互不相同
    second = generate_refresh_token(session_id)
    assert second.raw_token != issued.raw_token
    assert second.secret_hash != issued.secret_hash

    # 非法格式解析返回 None
    bad_samples = (
        "",
        "no-dot",
        f"not-a-uuid.{'a' * 43}",
        f"{session_id}.short",
        f"{session_id}.a.b",
        f"{session_id}.bad!char{'a' * 40}",
    )
    for bad in bad_samples:
        assert parse_refresh_token(bad) is None
