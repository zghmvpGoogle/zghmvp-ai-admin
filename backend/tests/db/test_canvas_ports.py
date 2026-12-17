"""从上一版租户库升级正式画布与配方，保留确认和对象授权。"""

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool

from app.db.audit_partitioning import APP_RUNTIME_ROLE
from app.engine.analytics.graph import PlanGraph
from app.engine.analytics.plan import Plan, digest
from tests.conftest import ALEMBIC_INI, temporary_tenant_database


def test_canvas_ports_upgrade(platform_admin_url: str) -> None:
    with (
        temporary_tenant_database(platform_admin_url, use_template=False) as (_, url),
        create_engine(url, poolclass=NullPool).connect() as db,
    ):
        cfg = Config(str(ALEMBIC_INI), ini_section="tenant")
        cfg.attributes["connection"] = db
        command.check(cfg)
        command.downgrade(cfg, "e23456789abc")
        db.exec_driver_sql("""
        INSERT INTO departments (id,name,sort_order) VALUES (gen_random_uuid(),'总部',0);
        INSERT INTO employees (id,account_id,employee_type,employee_no,display_name,primary_department_id)
            SELECT gen_random_uuid(),gen_random_uuid(),'member','A','测试',id FROM departments;
        INSERT INTO analysis_datasets(id,name,owner_employee_id,definition,version)
            SELECT gen_random_uuid(),'部门',id,'{"kind":"departments"}',1 FROM employees;
        INSERT INTO analysis_canvases(id,name,created_by,dataset_id,definition,is_recipe,
            parameters,confirmations,version)
            SELECT gen_random_uuid(),n,owner_employee_id,id,
                jsonb_build_object('schema_version',1,'positions','{"root":{"x":31,"y":9}}'::jsonb,
                'nodes',jsonb_build_array(jsonb_build_object('id','root','type','dataset','dataset_id',id),
                    CASE WHEN r THEN '{"id":"next","type":"filter","column":"name","parameter":"dept"}'::jsonb
                    ELSE '{"id":"next","type":"python","code":"def compute(df): return 1","code_source":"user"}'::jsonb
                    END),
                'edges','[{"source":"root","target":"next"}]'::jsonb),r,
                CASE WHEN r THEN '[{"name":"dept","kind":"dimension"}]'::jsonb ELSE '[]'::jsonb END,
                CASE WHEN r THEN '{}'::jsonb ELSE '{"next":{"version":5}}'::jsonb END,5
            FROM analysis_datasets CROSS JOIN (VALUES ('画布',false),('配方',true)) t(n,r);
        INSERT INTO analysis_datasets(id,name,owner_employee_id,definition,version)
            SELECT gen_random_uuid(),'员工',id,'{"kind":"employees"}',1 FROM employees;
        INSERT INTO analysis_canvases(id,name,created_by,dataset_id,definition,is_recipe,
            parameters,confirmations,version)
            SELECT gen_random_uuid(),'员工分叉',owner_employee_id,id,
                jsonb_build_object('nodes',jsonb_build_array(jsonb_build_object('id','root','type','dataset','dataset_id',id),
                    '{"id":"agg","type":"aggregate","groups":["department_name"],
                      "measures":[{"op":"distinct_person","alias":"people"}]}'::jsonb,
                    '{"id":"left","type":"output"}'::jsonb,'{"id":"right","type":"output"}'::jsonb),
                    'edges','[{"source":"root","target":"agg"},{"source":"agg","target":"left"},
                              {"source":"agg","target":"right"}]'::jsonb),false,'[]','{}',1
            FROM analysis_datasets WHERE name='员工';
        INSERT INTO object_grants(id,object_type,object_id,grantee_type,grantee_id,access_level,granted_by_employee_id)
            SELECT gen_random_uuid(),'analysis_canvas',id,'employee',created_by,'read',created_by
            FROM analysis_canvases;
        """)
        preserved = (
            "SELECT id,dataset_id,created_by,parameters,confirmations,version,updated_at "
            "FROM analysis_canvases ORDER BY id"
        )
        before = db.exec_driver_sql(preserved).all()
        command.upgrade(cfg, "a456789abcde")
        db.exec_driver_sql("""
            INSERT INTO analysis_drafts(revision,account_id,employee_id,canvas_id,content)
            SELECT gen_random_uuid(),e.account_id,e.id,c.id,jsonb_build_object(
                'canvas_id',c.id,'version',c.version,'definition',c.definition,'dataset_version',7
            ) FROM analysis_canvases c JOIN employees e ON e.id=c.created_by
        """)
        drafts = db.exec_driver_sql("SELECT revision,content FROM analysis_drafts ORDER BY revision").all()
        command.upgrade(cfg, "ade912340009")
        # 独立升级连接可能未配置默认授权，依赖表必须显式授予运行角色读写权限。
        db.exec_driver_sql(f"ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON TABLES FROM {APP_RUNTIME_ROLE}")
        command.upgrade(cfg, "head")
        for privilege in ("SELECT", "INSERT", "DELETE"):
            assert db.exec_driver_sql(
                "SELECT has_table_privilege(%s, 'public.analysis_canvas_datasets', %s)", (APP_RUNTIME_ROLE, privilege)
            ).scalar_one()
        for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE"):
            assert db.exec_driver_sql(
                "SELECT has_table_privilege(%s, 'public.analysis_asset_shares', %s)", (APP_RUNTIME_ROLE, privilege)
            ).scalar_one()
        for revision, content in drafts:
            identifier = content["definition"]["nodes"][0]["config"]["dataset_id"]
            content["dataset_versions"] = {identifier: content.pop("dataset_version")}
            assert (
                db.exec_driver_sql("SELECT content FROM analysis_drafts WHERE revision=%s", (revision,)).scalar_one()
                == content
            )
        assert (
            db.exec_driver_sql(
                preserved.replace(
                    "FROM analysis_canvases", "FROM analysis_canvases JOIN analysis_canvas_datasets ON canvas_id=id"
                )
            ).all()
            == before
        )
        source, account = db.exec_driver_sql("""
            SELECT python_provenance->'next', account_id FROM analysis_canvases c
            JOIN employees e ON e.id=c.created_by WHERE c.name='画布'
        """).one()
        assert source == {
            "author_account_id": str(account),
            "version": 5,
            "origin": "user",
            "migrated": True,
            "code_sha256": digest("def compute(df): return 1"),
        }
        # ade912340025 将 3 张独立画布的历史 object_grants 一次性迁入 analysis_asset_shares
        assert db.exec_driver_sql("SELECT count(*) FROM object_grants").scalar_one() == 0
        assert (
            db.exec_driver_sql("SELECT count(*) FROM analysis_asset_shares WHERE asset_type = 'canvas'").scalar_one()
            == 3
        )
        definitions = db.exec_driver_sql("SELECT definition FROM analysis_canvases").scalars().all()
        assert len(definitions) == 3
        assert sum(len(d["nodes"]) == 4 for d in definitions) == 1
        for definition in definitions:
            plan = Plan.model_validate(definition)
            assert not PlanGraph(plan).issues
            if len(plan.nodes) == 4:
                assert not plan.positions
                assert [e.target for e in plan.edges if e.source == "agg"] == ["left", "right"]
                assert plan.nodes[1].model_dump()["config"]["groups"] == ["department_name"]
                continue
            assert plan.positions["root"].x == 31
            assert [n.id for n in plan.nodes] == ["root", "next"]
            assert plan.edges[0].model_dump() == {
                "id": "edge_1",
                "source": "root",
                "target": "next",
                "source_port": "output",
                "target_port": "main",
                "ordinal": 0,
            }
        command.check(cfg)
