"""审计脱敏、读时白名单复核与留存截止时间（自然 6 个月 / 闰年 / 上海时区）单元测试（#103）。"""

from datetime import UTC, datetime

from app.db.audit_partitioning import SHANGHAI_TZ
from app.modules.audit.catalog import format_audit_detail, mask_email
from app.modules.audit.retention import compute_effective_audit_cutoff, subtract_calendar_months_shanghai


def test_mask_email_rules() -> None:
    assert mask_email("alice@example.com") == "a***@example.com"
    assert mask_email("a@example.com") == "***@example.com"
    assert mask_email("  Bob.Smith@corp.cn  ") == "B***@corp.cn"
    assert mask_email("not-an-email") == "***"


def test_format_audit_detail_re_filters_whitelist_and_masks_email() -> None:
    raw = {
        "email": "secret.user@example.com",
        "username": "alice",
        "leaked_legacy_key": "must_not_be_returned",
        "tenant_admin_created": True,
        "count": 5,
    }
    items = format_audit_detail(raw, allowed_keys=frozenset({"email", "username", "tenant_admin_created"}))
    by_key = {it.key: it for it in items}

    assert set(by_key.keys()) == {"email", "username", "tenant_admin_created"}
    assert "leaked_legacy_key" not in by_key
    assert "count" not in by_key
    assert by_key["email"].value == "s***@example.com"
    assert by_key["email"].label == "邮箱地址"
    assert by_key["username"].value == "alice"
    assert by_key["tenant_admin_created"].value == "是"


def test_subtract_calendar_months_shanghai_clamps_month_end_and_leap_year() -> None:
    # 非闰年 8 月 31 日退 6 个月 -> 2 月 28 日
    non_leap = datetime(2026, 8, 31, 12, 30, 0, tzinfo=SHANGHAI_TZ)
    assert subtract_calendar_months_shanghai(non_leap, 6).astimezone(SHANGHAI_TZ) == datetime(
        2026, 2, 28, 12, 30, 0, tzinfo=SHANGHAI_TZ
    )

    # 闰年 8 月 31 日退 6 个月 -> 2 月 29 日
    leap = datetime(2024, 8, 31, 9, 15, 0, tzinfo=SHANGHAI_TZ)
    assert subtract_calendar_months_shanghai(leap, 6).astimezone(SHANGHAI_TZ) == datetime(
        2024, 2, 29, 9, 15, 0, tzinfo=SHANGHAI_TZ
    )

    # UTC 跨日但上海时区已是 9 月 1 日 00:30 -> 退 6 个月为上海 3 月 1 日 00:30
    utc_cross = datetime(2026, 8, 31, 16, 30, 0, tzinfo=UTC)
    assert subtract_calendar_months_shanghai(utc_cross, 6).astimezone(SHANGHAI_TZ) == datetime(
        2026, 3, 1, 0, 30, 0, tzinfo=SHANGHAI_TZ
    )


def test_compute_effective_audit_cutoff_enforces_both_180d_and_6_calendar_months() -> None:
    # 2025-03-01 到 2025-08-30 相隔 182 天（> 180 天），但自然 6 个月为 2025-02-28，
    # 生效截止时间必须取更严的 2025-02-28，确保上界为 2025-03-01 的 2 月分区不被提前删除。
    now_182d = datetime(2025, 8, 30, 0, 0, 0, tzinfo=SHANGHAI_TZ)
    cutoff_182d = compute_effective_audit_cutoff(now_182d, 180)
    assert cutoff_182d.astimezone(SHANGHAI_TZ) == datetime(2025, 2, 28, 0, 0, 0, tzinfo=SHANGHAI_TZ)
    assert datetime(2025, 3, 1, 0, 0, 0, tzinfo=SHANGHAI_TZ) > cutoff_182d

    # 2025-09-01 00:00+08:00 距 2025-03-01 满 184 天且满自然 6 个月 -> 截止时间为 2025-03-01，2 月分区可删除
    now_184d = datetime(2025, 9, 1, 0, 0, 0, tzinfo=SHANGHAI_TZ)
    cutoff_184d = compute_effective_audit_cutoff(now_184d, 180)
    assert cutoff_184d.astimezone(SHANGHAI_TZ) == datetime(2025, 3, 1, 0, 0, 0, tzinfo=SHANGHAI_TZ)
    assert datetime(2025, 3, 1, 0, 0, 0, tzinfo=SHANGHAI_TZ) <= cutoff_184d

    # 配置大于 180 天（如 365 天）时按 365 天生效
    cutoff_365 = compute_effective_audit_cutoff(now_184d, 365)
    assert cutoff_365 < cutoff_184d
