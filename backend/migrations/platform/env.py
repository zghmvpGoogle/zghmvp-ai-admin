from app.db.alembic_env import run_migrations
from app.db.platform.base import PlatformBase
from app.db.platform.models import load_platform_models

load_platform_models()
run_migrations(PlatformBase.metadata)
