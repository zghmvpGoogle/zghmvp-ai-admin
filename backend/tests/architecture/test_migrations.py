from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory

BACKEND_DIR = Path(__file__).resolve().parents[2]
ALEMBIC_INI = BACKEND_DIR / "alembic.ini"


def test_migration_trees_are_isolated_and_single_head() -> None:
    locations: dict[str, Path] = {}
    for section in ("platform", "tenant"):
        cfg = Config(str(ALEMBIC_INI), ini_section=section)
        script_dir = ScriptDirectory.from_config(cfg)
        heads = script_dir.get_heads()
        assert len(heads) <= 1, f"迁移树 {section} 存在多个 head：{heads}"

        script_location = Path(script_dir.dir).resolve()
        assert (script_location / "versions").is_dir(), f"{section} 缺少 versions/ 目录"
        locations[section] = script_location

    assert locations["platform"] != locations["tenant"]
