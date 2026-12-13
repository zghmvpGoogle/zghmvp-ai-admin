"""AI 架构安全网守卫（A5 / C4 / ALLOW_MODEL_REQUESTS / TOOL_MODULES / 页面 AI 签定键恒等断言）。"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import get_args, get_origin

import pydantic_ai.models
from pydantic import BaseModel

from app.ai.prompts import compute_all_prompt_hashes, load_prompt_lockfile
from app.ai.tools.registry import (
    FORBIDDEN_OUTPUT_FIELD_NAMES,
    SIGNED_FORM_FILL_KEYS,
    SIGNED_LIST_FILTER_PAGE_KEYS,
    SIGNED_RECORD_SUMMARY_PAGE_KEYS,
    SIGNED_WRITING_ASSIST_KEYS,
    TOOL_MODULES,
    ToolRisk,
    _make_pydantic_tool,
    list_registered_page_ai_keys,
    list_registered_tools,
)
from app.auth.permissions import PERMISSION_CATALOG, PermissionScope
from tests.architecture.import_rules import collect_imports

BACKEND_DIR = Path(__file__).resolve().parents[2]
APP_DIR = BACKEND_DIR / "app"
TESTS_DIR = BACKEND_DIR / "tests"


def test_only_gateway_imports_openai_model_and_providers() -> None:
    """A5 架构守卫：全仓 app/ 仅 app.ai.gateway 可导入 pydantic_ai.models.openai 或 pydantic_ai.providers.*。"""
    edges = collect_imports(APP_DIR, "app")
    violations: list[str] = []
    for edge in edges:
        is_provider_or_openai = edge.imported == "pydantic_ai.models.openai" or edge.imported.startswith(
            ("pydantic_ai.models.openai.", "pydantic_ai.providers")
        )
        if is_provider_or_openai and edge.importer != "app.ai.gateway":
            violations.append(
                f"{edge.importer}:{edge.lineno} 禁止直接导入 {edge.imported}，模型构造必须经 app.ai.gateway"
            )
    assert violations == []


def test_app_never_imports_mock_ai_provider() -> None:
    """C5 架构守卫：生产应用代码 app/ 严禁导入 scripts.mock_ai_provider。"""
    edges = collect_imports(APP_DIR, "app")
    violations = [
        f"{edge.importer}:{edge.lineno} 禁止导入 {edge.imported}"
        for edge in edges
        if "mock_ai_provider" in edge.imported
    ]
    assert violations == []


def test_business_modules_never_use_raw_pydantic_ai_tool_or_agent_tool() -> None:
    """B2/C4 架构守卫：业务模块 app/modules/ 严禁直接使用 @agent.tool 或 pydantic_ai.Tool，须统一经注册表声明。"""
    violations: list[str] = []
    modules_dir = APP_DIR / "modules"
    for py_file in sorted(modules_dir.rglob("*.py")):
        rel = py_file.relative_to(BACKEND_DIR).as_posix()
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("pydantic_ai"):
                violations.extend(
                    f"{rel}:{node.lineno} 禁止业务模块直接导入 pydantic_ai.Tool"
                    for alias in node.names
                    if alias.name == "Tool"
                )
            if (
                isinstance(node, ast.Attribute)
                and node.attr in {"tool", "tool_plain"}
                and isinstance(node.value, ast.Name)
                and "agent" in node.value.id.lower()
            ):
                violations.append(f"{rel}:{node.lineno} 禁止业务模块直接使用 @{node.value.id}.{node.attr}")
    assert violations == []


def test_tool_modules_matches_exact_tools_files_on_disk() -> None:
    """C4 架构守卫：TOOL_MODULES 显式清单与磁盘上全部 app/modules/*/tools.py 一一对应，零遗漏零多余。"""
    discovered = tuple(sorted(f"app.modules.{p.parent.name}.tools" for p in (APP_DIR / "modules").glob("*/tools.py")))
    assert tuple(sorted(TOOL_MODULES)) == discovered
    assert set(TOOL_MODULES) == {
        "app.modules.users.tools",
        "app.modules.analysis.tools",
        "app.modules.announcements.tools",
    }


def test_allow_model_requests_globally_false_and_never_re_enabled_in_tests() -> None:
    """A5/B1 安全网守卫：ALLOW_MODEL_REQUESTS 全局为 False，且任何测试代码均不得改回 True。"""
    assert pydantic_ai.models.ALLOW_MODEL_REQUESTS is False

    violations: list[str] = []
    for py_file in sorted(TESTS_DIR.rglob("*.py")):
        rel = py_file.relative_to(BACKEND_DIR).as_posix()
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant) and node.value.value is True:
                for target in node.targets:
                    if isinstance(target, ast.Attribute) and target.attr == "ALLOW_MODEL_REQUESTS":
                        violations.append(f"{rel}:{node.lineno} 禁止将 ALLOW_MODEL_REQUESTS 改回 True")
                    if isinstance(target, ast.Name) and target.id == "ALLOW_MODEL_REQUESTS":
                        violations.append(f"{rel}:{node.lineno} 禁止将 ALLOW_MODEL_REQUESTS 改回 True")
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "setattr"
                and len(node.args) >= 3
            ):
                arg_name = node.args[1]
                arg_val = node.args[2]
                if (
                    isinstance(arg_name, ast.Constant)
                    and arg_name.value == "ALLOW_MODEL_REQUESTS"
                    and isinstance(arg_val, ast.Constant)
                    and arg_val.value is True
                ):
                    violations.append(f"{rel}:{node.lineno} 禁止 monkeypatch 将 ALLOW_MODEL_REQUESTS 设为 True")
    assert violations == []


def test_prompt_versions_lockfile_is_immutable_and_complete() -> None:
    """A6 守卫：已发布提示词版本内容哈希与 versions.lock.json 完全一致。"""
    assert compute_all_prompt_hashes() == load_prompt_lockfile()


def _collect_model_field_names(model_cls: type[BaseModel], visited: set[type[BaseModel]] | None = None) -> set[str]:
    seen = visited if visited is not None else set()
    if model_cls in seen:
        return set()
    seen.add(model_cls)
    names: set[str] = set()
    for fname, field_info in model_cls.model_fields.items():
        names.add(fname)
        ann = field_info.annotation
        for candidate in _iter_submodels(ann):
            names |= _collect_model_field_names(candidate, seen)
    return names


def _iter_submodels(annotation: object) -> list[type[BaseModel]]:
    found: list[type[BaseModel]] = []
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        found.append(annotation)
        return found
    origin = get_origin(annotation)
    if origin is not None:
        for arg in get_args(annotation):
            found.extend(_iter_submodels(arg))
    return found


def test_c4_tool_registry_self_check_and_signed_page_ai_keys() -> None:
    """C4 工具注册表全量自检与页面 AI 键签定集合恒等断言。"""
    tools = list_registered_tools()
    tool_names = {t.name for t in tools}
    assert tool_names == {
        "employee_search",
        "analysis_describe",
        "analysis_propose",
        "analysis_draft_sql",
        "analysis_draft_python",
        "analysis_draft_formula",
        "analysis_read_facts",
        "employee_get",
        "announcement_list_drafts",
        "announcement_get_draft",
        "announcement_update_draft",
    }

    for tool in tools:
        assert {scene.value for scene in tool.scenes} == (
            {"analysis_chat"} if tool.name.startswith("analysis_") else {"assistant_chat"}
        )
    write_tools = [t for t in tools if t.risk is ToolRisk.CONFIRM_WRITE]
    assert [t.name for t in write_tools] == ["announcement_update_draft"]

    for tool in tools:
        assert tool.title.strip(), f"工具 {tool.name} 缺少中文标题"
        assert tool.description.strip(), f"工具 {tool.name} 缺少中文说明"
        perm = PERMISSION_CATALOG.get(tool.permission)
        assert perm is not None, f"工具 {tool.name} 权限码非法"
        assert perm.scope is PermissionScope.TENANT, f"工具 {tool.name} 权限码非法"

        # 所有参数字段必须有中文 description
        for param_name, field_info in tool.params_model.model_fields.items():
            assert field_info.description is not None, f"工具 {tool.name} 参数 {param_name} 缺少中文 description"
            assert field_info.description.strip(), f"工具 {tool.name} 参数 {param_name} 缺少中文 description"

        # 出参白名单递归检查：绝不含任何敏感字段名
        out_fields = _collect_model_field_names(tool.output_model)
        leaked = out_fields & FORBIDDEN_OUTPUT_FIELD_NAMES
        assert not leaked, f"工具 {tool.name} 出参白名单泄露敏感字段：{leaked}"

        runtime_tool = _make_pydantic_tool(tool, read_tool_retries=3)
        if tool.risk is ToolRisk.CONFIRM_WRITE:
            assert runtime_tool.requires_approval is True
            assert runtime_tool.max_retries == 0
            assert tool.requires_approval is True
            assert tool.fixed_retries == 0
            assert tool.target_resolver is not None
            assert tool.card_builder is not None
        else:
            assert runtime_tool.requires_approval is False
            assert runtime_tool.max_retries == 3
            assert tool.requires_approval is False

    # 页面 AI 签定键恒等断言（只随签定契约变更）
    page_keys = list_registered_page_ai_keys()
    assert page_keys == {
        "list_filter": SIGNED_LIST_FILTER_PAGE_KEYS,
        "record_summary": SIGNED_RECORD_SUMMARY_PAGE_KEYS,
        "form_fill": SIGNED_FORM_FILL_KEYS,
        "writing_assist": SIGNED_WRITING_ASSIST_KEYS,
    }
    assert page_keys["list_filter"] == frozenset({"users.employees"})
    assert page_keys["record_summary"] == frozenset({"users.employees", "users.employee"})
    assert page_keys["form_fill"] == frozenset({"announcements.edit"})
    assert page_keys["writing_assist"] == frozenset({"announcements.edit"})
