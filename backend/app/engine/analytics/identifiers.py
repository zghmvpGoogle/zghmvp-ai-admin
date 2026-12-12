"""白名单表、列及视图共用的 SQL 标识符约束。"""

from typing import Final

IDENTIFIER_PATTERN: Final[str] = r"^[A-Za-z_][A-Za-z0-9_]{0,62}$"
