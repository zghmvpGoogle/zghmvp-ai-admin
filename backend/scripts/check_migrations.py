"""校验 platform 与 tenant 两套迁移树：各单 head、从空库升级到 head 并通过 alembic check。"""

import argparse
import sys
from pathlib import Path
from uuid import uuid4

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.pool import NullPool

BACKEND_DIR = Path(__file__).resolve().parent.parent
ALEMBIC_INI = BACKEND_DIR / "alembic.ini"
SECTIONS = ("platform", "tenant")


def _check_section(admin_url: URL, section: str) -> None:
    cfg = Config(str(ALEMBIC_INI), ini_section=section)
    heads = ScriptDirectory.from_config(cfg).get_heads()
    if len(heads) > 1:
        raise RuntimeError(f"迁移树 {section} 存在多个 head：{', '.join(heads)}")

    temp_db = f"alembic_check_{section}_{uuid4().hex[:8]}"
    admin_engine = create_engine(admin_url, isolation_level="AUTOCOMMIT", poolclass=NullPool)
    created = False
    try:
        with admin_engine.connect() as admin_conn:
            admin_conn.execute(text(f'CREATE DATABASE "{temp_db}"'))
            created = True

        target_engine = create_engine(admin_url.set(database=temp_db), poolclass=NullPool)
        try:
            with target_engine.connect() as target_conn:
                cfg.attributes["connection"] = target_conn
                command.upgrade(cfg, "head")
                command.check(cfg)
        finally:
            target_engine.dispose()
    finally:
        if created:
            with admin_engine.connect() as admin_conn:
                admin_conn.execute(text(f'DROP DATABASE IF EXISTS "{temp_db}" WITH (FORCE)'))
        admin_engine.dispose()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="检查 platform 与 tenant 迁移树")
    parser.add_argument(
        "--admin-url",
        required=True,
        help="PostgreSQL 管理库连接串，如 postgresql+psycopg://postgres:postgres@localhost:5432/postgres",
    )
    args = parser.parse_args(argv)
    admin_url = make_url(args.admin_url)

    for section in SECTIONS:
        _check_section(admin_url, section)
        print(f"[ok] {section} 迁移树检查通过（单 head、upgrade head、alembic check）")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"[error] 迁移检查失败：{exc}", file=sys.stderr)
        sys.exit(1)
