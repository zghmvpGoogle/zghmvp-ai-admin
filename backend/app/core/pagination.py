"""分页每页条数的唯一截断入口：按平台配置 page.size_max 截断（方案规定的分页降级），配置非法直接报错。"""

from app.core.config_registry import PAGE_SIZE_MAX_KEY
from app.core.config_store import get_config_value


def _page_size_max() -> int:
    """当前生效的每页条数上限（平台级配置，不允许租户覆盖）。"""
    value = get_config_value(PAGE_SIZE_MAX_KEY)
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise RuntimeError(f"配置项 {PAGE_SIZE_MAX_KEY} 必须为正整数")
    return value


def clamp_page_size(requested: int) -> int:
    """把请求的每页条数截断到 [1, page.size_max]。"""
    return min(max(1, requested), _page_size_max())
