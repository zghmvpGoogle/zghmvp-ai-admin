"""按包路径加载某套数据库下的全部 ORM 模型模块，确保 Base.metadata 注册完整且两库互不串库。"""

import importlib
import pkgutil
from types import ModuleType


def load_models_in_package(package: ModuleType) -> list[str]:
    """导入指定包下的全部子模块（跳过 base 与 models 入口本身）。"""
    loaded: list[str] = []
    package_path = getattr(package, "__path__", None)
    if package_path is None:
        return loaded
    prefix = f"{package.__name__}."
    for module_info in pkgutil.walk_packages(package_path, prefix=prefix):
        leaf = module_info.name.rsplit(".", maxsplit=1)[-1]
        if leaf in {"base", "models"}:
            continue
        importlib.import_module(module_info.name)
        loaded.append(module_info.name)
    return loaded
