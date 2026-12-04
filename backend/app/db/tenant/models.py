"""租户库 ORM 模型加载入口：供 migrations/tenant/env.py 显式调用。"""

import app.db.tenant as tenant_pkg
from app.db.model_loader import load_models_in_package


def load_tenant_models() -> list[str]:
    return load_models_in_package(tenant_pkg)
