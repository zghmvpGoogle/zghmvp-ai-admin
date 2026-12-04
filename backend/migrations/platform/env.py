from app.db.alembic_env import run_migrations
from app.db.platform.base import PlatformBase

run_migrations(PlatformBase.metadata)
