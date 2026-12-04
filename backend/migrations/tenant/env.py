from app.db.alembic_env import run_migrations
from app.db.tenant.base import TenantBase
from app.db.tenant.models import load_tenant_models

load_tenant_models()
run_migrations(TenantBase.metadata)
