# AGENTS.md（后端）

本文件的规则来自《数据分析后台后端技术架构方案》“AI 辅助开发”一节，原样照录；根目录 `AGENTS.md` 的规则同样适用。`CLAUDE.md` 引用本文件。

## 后端开发规则
- 常用命令：uv sync / uv run pytest / uv run ruff check --fix / uv run ty check
- 每次修改后必须通过 ruff、ty 和全部测试（v2 起含 tests/golden/）才算完成。
- 接口层只做校验和调用服务层，业务逻辑写在 services/，计算写在 engine/。
- 数据处理用 Polars 表达式或 DuckDB SQL，禁止 Python 逐行循环和 map_elements。
- 业务数据库只读；所有写入只能在应用数据库。
- 每个接口必须声明路由类别（公开、限用途、平台、租户），平台和租户类必须声明权限码；权限判定只调用 app/auth/ 的统一判定入口；数据查询必须经过数据范围引擎，禁止手写部门过滤；导出、接口返回和 AI 工具结果都经过字段策略处理。
- 正式导出只能由后端导出服务生成，与列表接口共用同一套筛选和字段策略。
- 业务变更需要创建任务或发通知时，通过服务层的发件箱投递，不得直接写平台库队列。
- 平台库模型放在 app/db/platform/，租户库模型放在 app/db/tenant/；业务代码只使用框架注入的当前租户库会话，不得自行创建数据库连接或拼接租户库名。
- 新增服务函数时必须评估是否注册为 AI 工具（写在 app/ai/tools/ 下对应业务模块的文件中）；不注册的要在代码中写明原因。AI 工具必须声明权限码和风险等级，参数必须有中文说明。
- AI 智能体只用 Pydantic AI，写 AI 代码前先查其官方技能或 llms.txt；工具只通过 app/ai/tools/ 的注册表声明，不直接用 @agent.tool；测试中禁止真实模型请求，只用 TestModel 或 FunctionModel。
- 发送通知一律调用 notify()，不得直接写通知表。
- 日志和审计中不得记录口令、密钥、令牌和敏感字段明文。
- 新增配置项必须在配置声明中登记，并能在后台页面修改；除首次部署必需的几项外，不得新增环境变量。
- 已发布的公式版本不可修改，只能新建版本。
- 不得修改 tests/golden/ 中的标准答案来让测试通过。
- 错误提示、接口 message 使用简体中文。
- 只有在 Polars/DuckDB 原生写法经性能测试仍不达标时，才允许新增 Rust 代码。
- 不得引入本方案未列出的依赖；确需新增时按“可复现基线”中的批准路径处理。
- v2-v4 的功能只保留扩展点，不得提前实现。

## 文档与技能（按需读取）

方案“AI 辅助开发”表格中列出的官方资源：

- Pydantic AI：技能 `building-pydantic-ai-agents`；https://pydantic.dev/docs/ai/llms.txt 、https://pydantic.dev/docs/ai/llms-full.txt
- Polars：技能 `polars`
- Procrastinate：无官方 AI 文档，先查 https://procrastinate.readthedocs.io
- PyCasbin：只通过 app/auth/ 的封装调用；官方文档 https://casbin.org

项目级 MCP 和技能的清单、版本与更新方法见 [docs/agents/dev-environment.md](../docs/agents/dev-environment.md)。
