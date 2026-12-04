"""按包路径加载某套数据库下的全部 ORM 模型模块，确保 Base.metadata 注册完整且两库互不串库。"""

import importlib
import pkgutil
from types import ModuleType


def load_models_in_package(package: ModuleType) -> list[str]:
    """导入指定包下的全部子模块（仅排除根入口 base 与 models，不排除嵌套子包中的 models.py）。"""
    loaded: list[str] = []
    package_path = getattr(package, "__path__", None)
    if package_path is None:
        return loaded
    prefix = f"{package.__name__}."
    excluded_roots = frozenset({f"{package.__name__}.base", f"{package.__name__}.models"})
    for module_info in pkgutil.walk_packages(package_path, prefix=prefix):
        if module_info.name in excluded_roots:
            continue
        importlib.import_module(module_info.name)
        loaded.append(module_info.name)
    return loaded
