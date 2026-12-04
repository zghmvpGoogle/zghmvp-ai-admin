from app.db.alembic_env import run_migrations
from app.db.tenant.base import TenantBase

run_migrations(TenantBase.metadata)
