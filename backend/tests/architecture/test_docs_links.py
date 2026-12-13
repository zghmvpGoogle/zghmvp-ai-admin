"""文档链接守卫：仓库文档只允许仓库相对链接，禁止 file:// 与开发机绝对路径。"""

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
_DOC_GLOBS = ("*.md", "docs/**/*.md", "frontend/*.md", "backend/*.md")
_FORBIDDEN_LINK = re.compile(r"\]\((?:file://|/Users/|/home/)[^)]*\)")


def _collect_docs() -> list[Path]:
    files: set[Path] = set()
    for pattern in _DOC_GLOBS:
        files.update(path for path in REPO_ROOT.glob(pattern) if path.is_file())
    return sorted(files)


def test_acceptance_checklist_references_existing_test_files() -> None:
    checklist = REPO_ROOT / "docs/ops/v1-验收清单.md"
    references = re.findall(
        r"`((?:backend/tests|frontend/(?:src|e2e))/[^`\n]+)`", checklist.read_text(encoding="utf-8")
    )
    assert references, "验收清单未匹配到测试文件，检查追溯表格式"
    missing = sorted({path for path in references if not (REPO_ROOT / path).is_file()})
    assert not missing, "验收清单引用了不存在的文件：\n" + "\n".join(missing)


def test_markdown_links_never_point_at_local_machine_paths() -> None:
    docs = _collect_docs()
    assert docs, "未找到任何文档，守卫扫描范围失效"
    violations = [
        f"{doc.relative_to(REPO_ROOT)}:{lineno}: {match.group(0)}"
        for doc in docs
        for lineno, line in enumerate(doc.read_text(encoding="utf-8").splitlines(), start=1)
        for match in _FORBIDDEN_LINK.finditer(line)
    ]
    assert violations == [], "文档链接必须使用仓库相对路径：\n" + "\n".join(violations)
