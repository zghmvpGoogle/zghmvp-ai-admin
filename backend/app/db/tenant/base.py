"""租户库 ORM 基类：租户库模型都继承它，迁移树 migrations/tenant 以它的元数据为准。"""

from sqlalchemy import MetaData
from sqlalchemy.orm import DeclarativeBase

from app.db.naming import NAMING_CONVENTION


class TenantBase(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)
