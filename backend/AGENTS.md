# AGENTS.md（后端）

本文件「后端开发规则」一节来自《数据分析后台后端技术架构方案》“AI 辅助开发”一节（[docs/architecture/backend/13-AI-辅助开发.md](../docs/architecture/backend/13-AI-辅助开发.md)），原样照录；「开发期补充」不是方案原文。根目录 `AGENTS.md` 的规则同样适用。`CLAUDE.md` 引用本文件。

## 后端开发规则
- 常用命令：uv sync / uv run pytest / uv run ruff check --fix / uv run ty check
- 每次修改后必须通过 ruff、ty 和全部测试才算完成。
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
- 错误提示、接口 message 使用简体中文。
- 只有在 Polars/DuckDB 原生写法经性能测试仍不达标时，才允许新增 Rust 代码。
- 不得引入本方案未列出的依赖；确需新增时按“可复现基线”中的批准路径处理。
- v3 外部数据分析平台重构全部四个阶段均已完成并经 **GPT-6.3-Astra（medium）** 终审验收闭环（[ADR 0024](../docs/adr/0024-external-data-analysis-refactor.md)，衔接 ADR 0019–0023）：第一阶段（基线 `d21684d3`，`#307` 已关闭）、第二阶段（基线 `25112459`，`#333` 已关闭）、第三阶段（基线 `4ce7ef79`，`#334` 已关闭）与第四阶段 · 企业协作与规模（基线 `e52a0d14`，`#335` 已通过 R2 验收并关闭）。已落地能力完整涵盖一期底座、二期版本化规则/子流程/派生集/仪表盘/动静态报告/7 格式可复核导出、三期 ML/异常/时序预测/关联规则算子/增量缓存/定时与数据更新调度/自动报告人工复核/有界自主探索/主动洞察/扩展只读连接器，以及四期实时协同与节点软锁/三方冲突合并/双人成果审核/默认关闭外部只读分享与 Nginx 动态受控嵌入/商业套餐 Q55 配额与多租户公平调度/私有部署冷备恢复演练。ADR 0018–0023 中保留的内部数据部门域、涉人保护汇总、本地域隔离/零落盘与外发/导出安全底线继续生效。

## 开发期补充（非方案原文，见 ADR 0012）

- 迁移：`migrations/platform`、`migrations/tenant` 两套迁移树（`uv run alembic -n platform|tenant …`）各保持单 head 且过 `alembic check`；未合入且未被其他工单依赖的迁移可直接改，已合入 `main` 只增不改。
- 测试与隔离：库、迁移、租户隔离、权限、发件箱去重跑真实 PostgreSQL（纯权限判定可单测）；每个 worktree 用独立 PG 实例（不同端口），测试自建自删库，`reset` 须核对当前 worktree 独占平台库与租户库后才允许删除。
- 并发测试与模板库：`uv run pytest` 默认用 `pytest-xdist` 并发，`-n0` 串行排障。共用 PG 集群级固定资源的测试文件必须登记在 `tests/conftest.py` 的 `_SERIAL_TEST_FILE_GROUPS`；经由临时库夹具建库又要验证迁移本身的测试传 `use_template=False` 绕过模板（直接迁移与真实运行链路不经过模板）。清单与机制以这两处代码及其注释为准，背景见 `docs/dev/本地开发环境.md`。
- 种子：一条命令重建开发环境，种子只调用服务层与开通任务（不直接写表），随功能增量扩充，重复运行保留已改口令，非开发环境拒绝运行。

## 文档与技能（按需读取）

方案“AI 辅助开发”表格中列出的官方资源：

- Pydantic AI：技能 `building-pydantic-ai-agents`；https://pydantic.dev/docs/ai/llms.txt 、https://pydantic.dev/docs/ai/llms-full.txt
- Polars：技能 `polars`
- DuckDB：技能 `duckdb-docs`、`query`、`read-file`、`attach-db`、`convert-file`（来自 `duckdb/duckdb-skills`）；https://duckdb.org/llms.txt
- Procrastinate：无官方 AI 文档，先查 https://procrastinate.readthedocs.io
- PyCasbin：只通过 app/auth/ 的封装调用；官方文档 https://casbin.org

项目级 MCP 和技能的清单、版本与更新方法见 [docs/agents/dev-environment.md](../docs/agents/dev-environment.md)。
