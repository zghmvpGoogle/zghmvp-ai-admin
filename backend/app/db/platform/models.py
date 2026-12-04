"""平台库 ORM 模型加载入口：供 migrations/platform/env.py 显式调用。"""

import app.db.platform as platform_pkg
from app.db.model_loader import load_models_in_package


def load_platform_models() -> list[str]:
    return load_models_in_package(platform_pkg)
