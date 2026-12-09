# AGENTS.md（后端）

本文件「后端开发规则」一节来自《数据分析后台后端技术架构方案》“AI 辅助开发”一节（[docs/architecture/backend/13-AI-辅助开发.md](../docs/architecture/backend/13-AI-辅助开发.md)），原样照录；「开发期补充」不是方案原文。根目录 `AGENTS.md` 的规则同样适用。`CLAUDE.md` 引用本文件。

## 后端开发规则
- 常用命令：uv sync / uv run pytest / uv run ruff check --fix / uv run ty check
- 每次修改后必须通过 ruff、ty 和全部测试（v2 起含 tests/golden/）才算完成。
- 业务代码按领域放在 app/modules/<领域>/（router.py、schemas.py、service.py、tools.py）：router 只做校验和调用本模块 service，业务逻辑写在 service.py，计算写在 engine/；模块之间只调用对方的 service（及其 schemas），不得导入对方的 router、tools 或其他内部文件。
- 数据处理用 Polars 表达式或 DuckDB SQL，禁止 Python 逐行循环和 map_elements。
- 业务数据库只读；所有写入只能在应用数据库。
- 每个接口必须声明路由类别（公开、限用途、平台、租户），平台和租户类必须声明权限码；权限判定只调用 app/auth/ 的统一判定入口；数据查询必须经过数据范围引擎，禁止手写部门过滤；导出、接口返回和 AI 工具结果都经过字段策略处理。
- 正式导出只能由后端导出服务生成，与列表接口共用同一套筛选和字段策略。
- 业务变更需要创建任务或发通知时，通过服务层的发件箱投递，不得直接写平台库队列。
- 平台库模型放在 app/db/platform/，租户库模型放在 app/db/tenant/；业务代码只使用框架注入的当前租户库会话，不得自行创建数据库连接或拼接租户库名。
- 新增服务函数时必须评估是否注册为 AI 工具（写在所属模块的 tools.py，经 app/ai/tools/ 的注册表登记）；不注册的要在代码中写明原因。AI 工具必须声明权限码和风险等级，参数必须有中文说明。
- AI 智能体只用 Pydantic AI，写 AI 代码前先查其官方技能或 llms.txt；工具只通过 app/ai/tools/ 的注册表声明，不直接用 @agent.tool；测试中禁止真实模型请求，只用 TestModel 或 FunctionModel。
- 发送通知一律调用 notify()，不得直接写通知表。
- 日志和审计中不得记录口令、密钥、令牌和敏感字段明文。
- 新增配置项必须在配置声明中登记，并能在后台页面修改；除首次部署必需的几项外，不得新增环境变量。
- 已发布的公式版本不可修改，只能新建版本。
- 不得修改 tests/golden/ 中的标准答案来让测试通过。
- 错误提示、接口 message 使用简体中文。
- 只有在 Polars/DuckDB 原生写法经性能测试仍不达标时，才允许新增 Rust 代码。
- 不得引入本方案未列出的依赖；确需新增时按“可复现基线”中的批准路径处理。
- 当前处于 v2 开发阶段（含并入的 v1 尾批服务账号、季度权限复核、分片续传与 v2 考核业务）；v3-v4 的功能只保留扩展点，不得提前实现。

## 开发期补充（非方案原文，见 ADR 0012）

- 迁移：`migrations/platform`、`migrations/tenant` 两套迁移树（`uv run alembic -n platform|tenant …`）各保持单 head 且过 `alembic check`；未合入且未被其他工单依赖的迁移可直接改，已合入 `main` 只增不改。
- 测试与隔离：库、迁移、租户隔离、权限、发件箱去重跑真实 PostgreSQL（纯权限判定可单测）；每个 worktree 用独立 PG 实例（不同端口），测试自建自删库，`reset` 须核对当前 worktree 独占平台库与租户库后才允许删除。
- 并发测试与模板库：`uv run pytest` 默认通过 `pytest-xdist`（`-n auto --maxprocesses=5`，适配默认 `max_connections=100` 的独立 PG 18 实例）多核并发执行，仅支持默认 `--dist=load` 分组调度或 `-n0` 串行排障（显式传其他 `--dist` 模式将立即报错）；`tests/conftest.py`（`_GroupedLoadScheduling`）将共用 PG 集群级固定资源的 5 个测试文件（`tests/db/test_dev_env.py`、`tests/api/test_scope_isolation_and_egress_regressions.py` + `tests/db/test_ops_maintenance_backup_restore_drills.py` + `tests/db/test_ops_upgrade_restore_backup_regressions.py`、`tests/test_e2e_db_script.py`）归入同 worker 串行，其余用例逐条动态均衡。主控 / `-n0` 在会话启动时清理崩溃残留（集群级审计/运行角色由迁移内的跨库并发安全引导创建，见 #223）；`temporary_platform_database` / `temporary_tenant_database`（含 `tests/support/pg.py` 的 `migrate=True` 路径）默认按单次测试会话懒建一次预迁移至 `head` 的模板库、`CREATE DATABASE … TEMPLATE` 克隆后重放库级 ACL 与 `pg_db_role_setting`（禁止跨会话复用，会话结束无条件幂等删除）；迁移行为测试（`tests/architecture/test_migrations.py`、各 `tests/db/*migration*` 及 `test_platform_queue_plans_tenants.py` / `test_ops_dual_roles_and_egress_redaction.py` 显式传 `use_template=False`）、所有 `migrate=False` 裸库调用以及开通/迁移器/运维升级/`dev_env`/`e2e_db` 真实链路始终执行完整 Alembic 迁移。
- 种子：一条命令重建开发环境，种子只调用服务层与开通任务（不直接写表），随功能增量扩充，重复运行保留已改口令，非开发环境拒绝运行。

## 文档与技能（按需读取）

方案“AI 辅助开发”表格中列出的官方资源：

- Pydantic AI：技能 `building-pydantic-ai-agents`；https://pydantic.dev/docs/ai/llms.txt 、https://pydantic.dev/docs/ai/llms-full.txt
- Polars：技能 `polars`
- DuckDB：技能 `duckdb-docs`、`query`、`read-file`、`attach-db`、`convert-file`（来自 `duckdb/duckdb-skills`）；https://duckdb.org/llms.txt
- Procrastinate：无官方 AI 文档，先查 https://procrastinate.readthedocs.io
- PyCasbin：只通过 app/auth/ 的封装调用；官方文档 https://casbin.org

项目级 MCP 和技能的清单、版本与更新方法见 [docs/agents/dev-environment.md](../docs/agents/dev-environment.md)。
