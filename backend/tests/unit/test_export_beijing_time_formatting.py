"""正式导出水印、公告明细与审计时间列统一按北京时间（UTC+8）格式化，跨零点的 UTC 时间落到次日。"""

from collections.abc import Callable
from datetime import UTC, datetime

import pytest

from app.modules.announcements.publish_service import _fmt_dt
from app.modules.audit.service import _format_ts_shanghai
from app.modules.exports.service import build_watermark_text, format_export_datetime

_CROSS_MIDNIGHT_UTC = datetime(2026, 12, 7, 17, 30, 45, tzinfo=UTC)
_BEIJING_TEXT = "2026-12-08 01:30:45 (UTC+8)"


@pytest.mark.parametrize("formatter", [format_export_datetime, _fmt_dt, _format_ts_shanghai])
def test_cross_midnight_utc_formats_as_next_day_beijing_time(formatter: Callable[[datetime], str]) -> None:
    assert formatter(_CROSS_MIDNIGHT_UTC) == _BEIJING_TEXT


@pytest.mark.parametrize("formatter", [format_export_datetime, _fmt_dt])
def test_missing_datetime_formats_as_empty_text(formatter: Callable[[datetime | None], str]) -> None:
    assert formatter(None) == ""


def test_export_watermark_uses_beijing_time() -> None:
    watermark = build_watermark_text(
        exporter_display_name="王芳",
        exporter_username="wangfang",
        tenant_name="华东集团",
        exported_at=_CROSS_MIDNIGHT_UTC,
    )
    assert watermark == f"导出人：王芳（wangfang） 租户：华东集团 导出时间：{_BEIJING_TEXT}"
    assert "2026-12-07" not in watermark
