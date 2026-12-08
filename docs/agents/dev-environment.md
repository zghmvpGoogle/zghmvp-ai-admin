# AI 辅助开发环境

本文列出项目级的 MCP、Agent 技能和其他 AI 资源：用途、锁定的版本、安装方式和更新方法。依据是两份架构方案的“AI 辅助开发”一节和后端方案“可复现基线”。所有配置都入库，拉下代码后不需要额外安装就能读到技能和规则；MCP 首次使用时由各 AI 工具提示批准。

## 运行时与工具链

| 项目 | 锁定版本 | 锁定位置 |
| --- | --- | --- |
| Node.js | 26.x（LTS，`.nvmrc` 与构建镜像固定 `26.14.0`，`engines.node` 为 `>=26.0.0 <27`） | `frontend/.nvmrc`、`frontend/package.json` 的 `engines` |
| pnpm | 12.26.0 | `frontend/package.json` 的 `packageManager`（pnpm 会自动切换到该版本） |
| Python | 3.15.2 | `backend/.python-version`、`backend/pyproject.toml` 的 `requires-python` |
| PostgreSQL | 18.6（`postgres:18.6-bookworm@sha256:f1ea2a1a4fb7b68d4836be1fdcb8a6466a89b072158bf9d97663600538c294c5`） | `deploy/compose.yaml`、`.github/workflows/ci.yml` 与后端架构方案 |
| uv | 0.13.9（`ghcr.io/astral-sh/uv:0.13.9@sha256:d3b601f0c7b118bc1753febf7c41cc80981df678445e0254284eecf84db79a7d`） | `backend/Dockerfile`、`.github/workflows/ci.yml` |
| 生产容器基础镜像 | `python:3.15.2-slim-bookworm@sha256:498829c717b1e59fc42f0e7865eafe4e04ca0f70a3769d4ae70ba218df54507c`、`node:26.14.0-bookworm-slim@sha256:c54438ba7af5c051f986abcbd084d07111a0c442343f3c27941806a4dddcb57c`、`nginx:1.28.3-alpine@sha256:a8b39bd9cf0f83869a2162827a0caf6137ddf759d50a171451b335cecc87d236`、`glitchtip/glitchtip:7.0.0@sha256:c245745b4179667da3aebd73fb8d4f1fd918f7d68ba07d1fd73ea688933b6e01`、`valkey/valkey:8.1.11-alpine@sha256:2602ace2be6569bc2bbb06f873776516ab9089821525be34f4305c67eb9db02a` | `backend/Dockerfile`、`deploy/nginx/Dockerfile`、`deploy/compose.yaml` |
| 前端依赖 | 全部精确版本（含 Tiptap 富文本 `@tiptap/react 3.35.1`、`@tiptap/starter-kit 3.35.1`、`@tiptap/pm 3.35.1`、`@tiptap/extensions 3.35.1`（仅使用 `Placeholder` 与 `CharacterCount`，不引入 `@tiptap/extension-image` 与 HTML 清洗库）） | `frontend/pnpm-lock.yaml` |
| 后端依赖 | 全部精确版本（含运行底座 `psycopg 3.3.9`、`sqlalchemy[asyncio] 2.1.9`、`uvicorn 0.55.0`、`python-multipart 0.0.34`、`argon2-cffi 25.1.0`、`pyjwt 2.15.1`、`cryptography 51.0.1`、`procrastinate 3.12.0`、`openpyxl 3.1.5`、`pydantic-ai-slim 2.78.0`、`httpx2 2.17.0`（运行期 AI 出网守卫与测试客户端共用）、`markdown-it-py 4.3.0`、`sentry-sdk 3.0.2`） | `backend/pyproject.toml`、`backend/uv.lock` |

后端配置环境变量与双账号/文件注入约定（S7A / ADR 0012）：

- **双数据库账号**：`PLATFORM_DATABASE_URL` 供运行进程（`web` 与 `worker` 业务访问）使用低权限账号 `zghmvp_app`；`MIGRATION_DATABASE_URL` 专供 DDL、租户开通建库/迁移、每日备份、维护窗口升级与单租户恢复使用高权限迁移账号 `zghmvp_migrator`（与 `PLATFORM_DATABASE_URL` 必须同主机、同端口、同平台库名；缺失时 DDL 入口直接抛出 `SettingsError`，绝不静默回退；`web` 容器严禁注入该变量）。
- **`<NAME>_FILE` 密钥文件约定**：全部敏感环境变量（`PLATFORM_DATABASE_URL`、`MIGRATION_DATABASE_URL`、`TOKEN_SIGNING_KEY`、`CONFIG_ENCRYPTION_KEY`）均支持通过 `<NAME>_FILE` 指向 Docker secrets 只读文件（如 `/run/secrets/platform_database_url`）；同时设置 `<NAME>` 与 `<NAME>_FILE`、文件缺失或值为占位符 `CHANGE_ME` 时启动立即报错中止。
- **运维路径与发布标识**：`BACKUP_ROOT` 指定备份卷根目录（含 `base/`、`wal/`、`dumps/`、`maintenance/`，仅挂载到 `worker` 与 `ops` 容器）；`APP_RELEASE` 标识当前发布版本（写入后端 Sentry `release` 与构建期 `VITE_APP_RELEASE`）。
- 后端 pytest 夹具依赖真实 PostgreSQL 18（通过环境变量 `TEST_POSTGRES_ADMIN_URL` 指定管理库连接串，如 `postgresql+psycopg://postgres:postgres@localhost:5432/postgres`；缺失时直接报错，不静默跳过；B1–B4 备份/恢复演练依赖本机安装 PostgreSQL 18 客户端工具 `pg_dump`、`pg_restore`、`pg_basebackup`、`pg_verifybackup`、`pg_archivecleanup`）。

平台任务队列 worker（在 `backend/` 目录下运行，读取 `.env` 或环境变量中的 `PLATFORM_DATABASE_URL`、`TOKEN_SIGNING_KEY`、`CONFIG_ENCRYPTION_KEY`、`APP_ENV`、`FILE_STORAGE_ROOT`、`FILE_DELIVERY_MODE`；其中 `CONFIG_ENCRYPTION_KEY` 为 32 字节 URL 安全 Base64 主密钥，本地运行 `scripts/dev_env.py` 会与 `TOKEN_SIGNING_KEY` 一并自动生成并设置 `FILE_DELIVERY_MODE=direct` 写入未入库的本地 `.env`，绝不读取或打印 `.env.local`；生产部署经 Nginx 内部路径交付时设为 `FILE_DELIVERY_MODE=x_accel`）：

- 启动 worker：`uv run python -m app.tasks.worker`（监听 `default` 队列，并发数取自配置声明 `tasks.worker_concurrency`，默认 4）。
- 健康探针：`uv run python -m app.tasks.worker healthcheck`（核对平台库可连、Procrastinate 结构就位且最近 30 秒内有活跃 worker 心跳；健康返回退出码 0，否则向标准错误打印中文原因并以非 0 退出码退出）。

## 服务器高危第二层复核命令（`platform approve-high-risk`）

仅当平台高危审批单在创建时因仅有 1 名可用平台管理员而被锁定为 `platform_cli_single` 模式时，须在受控服务器上由第二复核人执行：

```sh
cd backend
uv run python -m app.cli platform approve-high-risk <approval_id> --operator "<执行人姓名>" --reason "<复核原因>"
```

安全边界（ADR 0012 / 0014）：

- 所有参数均必填：`approval_id` 为合法 UUID，`--operator` 限 1–64 字，`--reason` 限 1–200 字；操作系统用户按进程真实 UID（`pwd.getpwuid(os.getuid())`）读取，不信任 `USER`/`LOGNAME`。
- 仅接受 `mode = platform_cli_single`、`status = pending` 且未过期的审批单；对网页双人模式单、已过期、已执行、已撤回或不存在的编号一律输出中文错误并以非 0 码退出且不改审批单状态。
- 不提供 CLI 列表/拒绝命令；标准输出仅打印审批单编号、高危动作、目标快照摘要与执行状态（绝不输出任何密码、令牌、密钥或数据库连接串），完整记录 `high_risk_approval.approved_cli` 平台审计。

供应链策略：

- pnpm 默认只接受发布满 1 天的版本（`minimumReleaseAge`），锁文件没有任何例外条目；uv 用 `exclude-newer = "1 day"` 保持同样的口径。
- `frontend/pnpm-workspace.yaml` 中拒绝了 `esbuild` 的安装脚本（Orval 的间接依赖，不需要它的 postinstall），也拒绝了 pnpm 自带的“依赖包提供技能”权限（`@tanstack/*`、`ai`）：TanStack 技能统一走 TanStack Intent，AI SDK 技能走下方的 `ai-sdk` 技能，避免同一份技能出现两套入口。

提交前检查：根目录 `.husky/pre-commit` 先在 `frontend/` 跑 lint-staged（Prettier、ESLint、`tsc -b`），再跑 `backend/.pre-commit-config.yaml`（Ruff 检查与格式化、ty、pytest）。Husky 由 `frontend` 的 `pnpm install`（`prepare` 脚本）启用。合并前另由 `.github/workflows/ci.yml` 跑同样的检查，外加接口生成物漂移检查和两套迁移树检查（见 ADR 0012）。

## 本地开发数据库一键初始化与重置

每个 git worktree 必须使用独立的 PostgreSQL 18 实例（不同端口），避免并行分支与后续多租户开发库相互碰撞。一键命令仅在 `APP_ENV=development` 下允许运行，其余环境（`test`、`production`、未设置或未知值）会在触碰任何数据库前立即拒绝并返回非 0 退出码。

### 所需环境变量

变量名清单见根目录 `.env.example`（`.env` 与 `.env.local` 均不入库；本切片命令只读取以下 3 个变量，不触碰或修改 `.env.local` 中的其他密钥）：

| 变量名 | 来源与优先级 | 必填 | 说明 |
| --- | --- | --- | --- |
| `APP_ENV` | `os.environ` > `backend/.env` > `.env`（**不得由 `.env.local` 覆盖**） | 是 | 必须为 `development`；非开发环境立即拒绝执行 |
| `PLATFORM_DATABASE_URL` | `os.environ` > `backend/.env` > `.env`（**不得由 `.env.local` 覆盖**） | 是 | 指向本 worktree 自身 PostgreSQL 18 实例的目标开发平台库连接串（须使用 `postgresql+psycopg` 驱动，并在连接地址中显式写明用户名、主机与端口，如 `postgresql+psycopg://<user>@localhost:<port>/<db>`；禁止指向 `postgres` / `template0` / `template1` / `pg_*` 系统库） |
| `DEV_POSTGRES_ADMIN_URL` | `os.environ` > `backend/.env.local` > `.env.local` | 是 | 指向本 worktree 自身 PostgreSQL 18 实例的维护库管理连接串（须显式写明用户名、主机与端口，如 `postgresql+psycopg://<user>@localhost:<port>/postgres`）；主机与端口须与 `PLATFORM_DATABASE_URL` 唯一一致，且不能直接指向目标平台库 |

> 首个开发平台管理员账号固定为 `admin` / `平台管理员` / `admin@example.com`（代码常量，无明文密码）；初始密码始终通过 T3 服务层 `create_platform_admin` 安全随机生成，仅在首次创建时于终端打印一次，且首次登录必须修改密码。
>
> 默认基础套餐、双开发租户与跨部门权限黄金样表（全部通过服务层与真实开通任务幂等创建，不直接写表）：
> - 默认基础套餐：`code="basic"`、`name="基础套餐"`，采用套餐默认配额（用户数 200、存储 10 GB、并发任务 5、AI 月度 Token 500 万、单用户 AI 每分钟 10 次），权限码为当前权限目录中的全部租户类权限码；
> - 双开发租户：`alpha`（`开发租户 Alpha`，物理库 `tenant_alpha`）与 `beta`（`开发租户 Beta`，物理库 `tenant_beta`），均绑定 `basic` 套餐并指定 `admin` 为初始管理员，命令内通过真实 Procrastinate worker 同步执行 6 步开通任务直至全部 `ready`。分权角色部署时，`PLATFORM_DATABASE_URL` 对应角色须具备 `CREATEDB` 权限以便运行期与种子执行租户建库/删库；
> - 跨部门权限黄金样表（对齐 ADR 0014 §2.1）：
>   - `alpha`：5 节点部门树（根部门 → `华东大区` → `销售一部` / `销售二部`，同级 `财务部`）；3 个自定义角色（`dept_manager` 本部门及下级 + 手机号明文、`staff` 本部门 + 手机号脱敏、`hidden_viewer` 本部门 + 手机号隐藏）；目标记录 `R1`（`golden_r1`，`销售一部`）、`R2`（`golden_r2`，`销售二部`）、`R3`（`golden_r3`，`财务部`）及 5 名测试主体 `zhang_ming`（张明，主部门 `销售一部` + 兼职 `销售二部`，`dept_manager@销售一部` + `staff@销售二部`）、`li_hua`（李华，`dept_manager@销售一部` + 经 `grants.service.create_deny_rule` 建立同域拒绝导出与拒绝手机号明文）、`zhao_lei`（赵磊，`staff@销售二部`）、`wang_fang`（王芳，`dept_manager@华东大区`）、`chen_jing`（陈静，`dept_manager@销售一部`）；
>   - `beta`：部门 `运营部`、自定义角色 `hidden_viewer`、目标记录 `R4`（`golden_r4`，`运营部`）及复用同一平台账号的跨租户主体 `chen_jing`（陈静，`hidden_viewer@运营部`）；
>   - S4 数据字典与系统参数覆盖样例（全部经服务层幂等写入，不写任何敏感配置值）：`alpha` 新增 2 个自定义字典类型（`customer_level`「客户等级」含 3 项、`contract_type`「合同类型」含 3 项）及 `session.idle_timeout_seconds = 14400` 调严覆盖；`beta` 开启 `watermark.enabled = true` 水印覆盖；
>   - S5A 租户审计员样例：`alpha` 新增角色 `tenant_auditor`（`audit:log:read` + `audit:log:export`）与示例账号 `sun_lin`（孙林，工号 `S5A_AUDITOR`）；
>   - S3B 权限治理与高危审批样例（全部经服务层幂等写入，不含任何硬编码密码）：
>     - 平台保持 1 名可用平台管理员（`admin`），默认处于单首管 CLI 第二层复核场景；需测试平台网页双人审批 / 自审拦截时，由 `uv run python -m app.cli platform create-platform-admin` 补充第二名平台管理员；
>     - `alpha` 保持 2 名可用租户管理员：初始管理员 `admin` + 第二名租户管理员 `zhou_min`（周敏，工号 `S3B_TADMIN2`，仅用于租户内双人审批与全量归档导出验证）；`beta` 保持 1 名可用租户管理员（仅 `admin`），用于单租户管理员跨层级补位（`tenant_cross_platform`）与 `#41` 全量导出前置阻断场景；
>     - `alpha` 追加 1 条职责分离示例规则（`角色管理与审计导出职责分离`：`audit:log:export` × `role:role:update`）、1 个示例用户组（`sales_ops_group`「销售运营示例组」，成员张明，授予销售二部 `staff` 角色，不改变既有黄金样表有效权限）与 1 套岗位权限模板（`sales_staff_onboarding`「销售新员工标准模板」，含主部门 `staff` 角色与 `sales_ops_group` 用户组）；
>   - S5B 通知与公告样例（全部经服务层幂等写入，不含任何 `.env.local` 密钥）：`basic` 套餐自动包含 S5B 全部 8 个租户公告权限码；`alpha` 新增“公告发布员”示例角色（`announcement_publisher`，持有 `announcement:item:read`、`announcement:draft:edit`、`announcement:item:publish`、`announcement:item:publish_urgent`，不含强制发布与撤回权限）及 1 条未发布示例草稿公告（「季度系统巡检安排（示例草稿）」）；
>   - 所有新建种子平台账号均由服务层随机生成一次性初始密码，仅在首次创建时于终端打印一次（首次登录必须修改密码）；重复执行 `setup` 自动跳过已存在的部门、角色、员工、角色分配、拒绝规则、自定义字典、参数覆盖、职责分离规则、用户组与权限模板，绝不覆盖已改密码。

### 常用命令（在 `backend/` 目录下执行）

- **一键初始化 / 增量重建（幂等）**：
  ```bash
  uv run python -m scripts.dev_env setup
  ```
  1. 校验 `APP_ENV=development` 与两条连接串端点唯一一致（要求显式声明用户名、单一主机与端口，拒绝多主机列表以及 `dbname` / `database` / `service` / `servicefile` / `user` / `host` / `port` / `hostaddr` / `target_session_attrs` / `load_balance_hosts` / `password` / `sslpassword` 等覆盖或敏感查询参数）；
  2. 统一在目标 PostgreSQL 实例的固定公共维护库 `postgres` 上以目标库名获取跨进程咨询锁（`pg_advisory_lock`），防止并发 `setup` / `reset`（含经不同维护库连接）竞态；
  3. 目标平台库不存在时创建并立即写入当前 worktree 归属标记，分权场景下保持管理角色为库 owner 并向普通平台角色授予库及 `public` 模式建表权限；已存在时核对归属标记匹配当前 worktree 生命周期与目标库名；
  4. 在实际迁移物理连接上复核库名与归属标记后执行 `platform` Alembic 迁移至 `head`；
  5. 在实际种子物理会话上复核库名与归属标记后，依次经服务层幂等创建：
     - 首个开发平台管理员 `admin` 并打印一次性初始密码（若 `admin` 已存在，跳过创建并完整保留原账号与已改密码）；
     - 默认基础套餐 `basic`（若已存在则跳过）；
     - 双开发租户 `alpha`、`beta`：已处于 `ready`（或开发者手动调整后的 `disabled` / `maintenance` / 已到期状态）的租户幂等跳过并完整保留原 UUID、数据与管理员密码；若上次 `setup` 在提交租户登记后被中断而停留在 `provisioning`，再次 `setup` 会将其纳入真实 Procrastinate worker 消费批次收敛至 `ready`；若任一租户处于 `failed`（或 worker 消费后仍未达到 `ready`），命令立即报错并以非 0 退出码中止，提示中文失败原因及处置建议（`请前往平台管理页续跑或放弃开通，或执行 reset 重建开发环境`）。

- **一键两阶段安全重置（删库重建）**：
  ```bash
  uv run python -m scripts.dev_env reset
  ```
  1. 校验 `APP_ENV=development` 与连接串合法性并获取同库名 PG 实例级咨询锁；
  2. **阶段 1（全量只读核验）**：若目标平台库已存在，先核对平台库上的 worktree 归属标记匹配当前 worktree 生命周期标识、规范路径与当前库名；在平台库表共享锁与租户库咨询锁保护下读取本平台库登记的全部租户清单，逐一核对每个已登记租户对应物理库的存在性（仅第 1 步建库尚未成功且物理库确实不存在的 `provisioning` / `failed` 租户允许尚未建库；若物理库存在则标记仍须匹配）、真实连通性与库身份标记（`zghmvp-tenant:<tenant_id>`）。**只要平台库或任意一个登记租户库缺失、不可连接或标记不符，立即报错中止，一个库也不删（平台库与所有租户库均保持原状）**；
  3. **阶段 2（统一删库并重建）**：全程持锁并复核登记租户集合未变后，按顺序先删除已核验的登记租户库，再强制断开残留连接并删除旧平台库（绝不删除未登记在当前平台库中的其他数据库），最后执行完整 `setup` 流程重新建库、迁移与种子化，并在末尾自动执行 `seed-ai`（若 `.env.local` 配置了 `DEV_AI_*`）。

- **开发测试用 AI 模型一键录入（`seed-ai`，仅 `APP_ENV=development`）**：
  ```bash
  uv run python -m scripts.dev_env seed-ai
  ```
  1. 仅限 `APP_ENV=development` 在 Python 进程内读取 `.env.local` 中的 `DEV_AI_BASE_URL`、`DEV_AI_API_KEY`、`DEV_AI_MODEL`（缺失任一项时直接提示“未配置开发测试用模型，已跳过。”并正常退出）；
  2. 经 `SecretBox` 加密写入 `ai_providers(dev_local)`、登记模型并把 5 个 AI 场景默认路由指向该模型，标准输出仅打印固定中文摘要“已录入开发测试用模型与默认路由。”，**严禁在日志、终端、审计或测试中查看、打印、复述或提交 `.env.local` 中的 `DEV_AI_*` 原值与末四位**；
  3. 自动化测试与 CI 中统一使用临时目录虚构 `.env.local` 与本地模拟供应商，全局锁定 `pydantic_ai.models.ALLOW_MODEL_REQUESTS = False`。

- **本地开发与 E2E 模拟供应商（`backend/scripts/mock_ai_provider.py`，仅开发/测试，应用代码不导入）**：
  ```bash
  uv run python -m scripts.mock_ai_provider --port 19999 --capture /tmp/ai-egress.jsonl
  ```
  - 仅绑定回环 `127.0.0.1`，实现 OpenAI 兼容 `GET /v1/models`、`POST /v1/chat/completions`（流式 SSE 与非流式 JSON、含 `tool_calls`）及故障注入与节奏控制口 `POST /__mock/fail-next`（支持 `429`、`500`、`timeout`）、`POST /__mock/hold-next` / `POST /__mock/release-hold` / `GET /__mock/status`（供 S6 全栈 E2E `s6-e2e` 确定性测试中途发布强制公告拦截）；
  - 按最后一条用户消息中的确定性场景标记（如 `【模拟:双草稿】`、`【模拟:单草稿】`、`【模拟:查员工】`、`【模拟:查详情】`、`【模拟:两步查员工】`、`【模拟:筛选】`、`【模拟:摘要】`、`【模拟:主用429】`）返回固定剧本，并把收到的完整请求体追加写入 `--capture` JSONL 文件以便外发脱敏断言（S6 全栈 E2E 由 `frontend/e2e/support/fullstack-harness.ts` 自动拉起与回收，绝不读取 `.env.local`）。

### Worktree 归属标记与防误删保护

- 归属标记仅作误配置时的防误删兜底，**不是**多 worktree 共享同一 PostgreSQL 实例的隔离手段；每个 worktree 仍须使用独立端口的 PostgreSQL 18 实例。
- 命令在当前 worktree 私有 Git 元数据目录（`git rev-parse --path-format=absolute --git-dir`）下原子生成并持久化一次性随机 UUID 生命周期标识（`zghmvp-dev-worktree-id`，不入 Git、不含密钥），与规范绝对路径及目标库名一起写入 `COMMENT ON DATABASE`（JSON 结构 `schema = "zghmvp-ai-admin.dev-db-owner.v1"`、`kind = "platform"`、`database`、`worktree_id`、`worktree_path`）。
- 删除重建同路径 worktree 会生成新的生命周期标识，将某库注释复制到同实例另一库会因 `database` 不符被拦截；`setup` 与 `reset` 遇到缺少有效标记、归属于其他/旧 worktree 或绑定库名不符的目标库时均拒绝执行并输出中文原因（退出码非 0），绝不覆盖或删除原库数据。
- 系统库（`postgres`、`template0`、`template1` 及 `pg_*` 前缀）会被前置校验直接拒绝。

## 四客户端支持矩阵

仓库内置一套统一的规则（`AGENTS.md` / `CLAUDE.md`）、技能（`.agents/skills/` + `.claude/skills/` + TanStack Intent）与四份版本一致的项目级 MCP 配置，同时支持 **Claude Code (`claude`)、Codex (`codex`)、Grok (`grok`)、Antigravity (`agy`)**，不修改本机用户级全局配置。

| 客户端 | MCP 配置文件 | TanStack 密钥注入方式 | 规则与技能发现 | 启动命令（注入 `.env.local`） | 验证方式 | 已知限制与注意事项 |
| --- | --- | --- | --- | --- | --- | --- |
| **Claude Code**（`claude`） | `.mcp.json` | `headers.Authorization` 写 `Bearer ${TANSTACK_API_KEY:-}` | 规则读 `CLAUDE.md`（`@AGENTS.md`）；技能读 `.claude/skills/`（相对链接到 `.agents/skills/`） | `scripts/with-agent-env.sh claude` | `claude mcp list` | 首次使用需在 `claude` 会话里批准项目级 MCP |
| **Codex**（`codex`） | `.codex/config.toml` | `bearer_token_env_var = "TANSTACK_API_KEY"` | 规则读根目录及子目录 `AGENTS.md`；技能直接读 `.agents/skills/` | `scripts/with-agent-env.sh codex` | `codex mcp list` | 仅在项目被标记为可信时读取 `.codex/config.toml` |
| **Grok**（`grok`） | `.grok/config.toml` | `bearer_token_env_var = "TANSTACK_API_KEY"` | 规则自动读 `AGENTS.md` 与 `CLAUDE.md`；技能直接读 `.agents/skills/`（自动去重 `.claude/skills/`，无需额外 `.grok/skills/`） | `scripts/with-agent-env.sh grok`（支持别名 `g`） | `grok mcp list`、`grok inspect`、`grok mcp doctor` | 需先信任项目目录才会加载项目指令、技能与仓库级 MCP（git worktree 按主仓库根判定信任）；同时存在 `.grok/config.toml` 与 `.mcp.json` 时以 `.grok/config.toml` 为准且自动去重；单个规则文件上限 10,000 字符 |
| **Antigravity**（`agy`） | `.agents/mcp_config.json` | 通过 `scripts/tanstack-mcp-proxy.mjs` stdio 桥接读取 `process.env.TANSTACK_API_KEY` | 规则按目录层级自动读 `AGENTS.md`；技能自动发现 `.agents/skills/*/SKILL.md` | `scripts/with-agent-env.sh agy` | 会话内 `/mcp` 查看工作区服务器；离线校验跑 `node --test scripts/dev-env.test.mjs` | `mcp_config.json` 不展开 HTTP `headers` 中的 `${ENV_VAR}`，故 `tanstack` 走本地 stdio 桥接；`agy mcp list` 仅列出全局 `~/.gemini/config/mcp_config.json`，不包含工作区 `.agents/mcp_config.json`；从子目录启动时 stdio 子进程 `cwd` 为启动目录，故配置用 `git rev-parse --show-toplevel` 定位桥接脚本 |

说明：

- 四个客户端共用 `frontend/AGENTS.md` 顶部的 `intent-skills` 块，按需通过 `pnpm exec intent list` / `pnpm exec intent load <包>#<技能>` 使用 TanStack 技能。
- `scripts/with-agent-env.sh` 用 Node.js 内置 `util.parseEnv` 安全解析当前仓库根目录的 `.env.local`（不执行文件内容，正确处理多行引号值、CRLF 与行尾注释），**仅导出 `TANSTACK_API_KEY`**，不泄露 `DEV_AI_*` 等其他变量；额外参数原样透传（如 `scripts/with-agent-env.sh grok --version` 或 `scripts/with-agent-env.sh g`）。git worktree 各自读取自己根目录的 `.env.local`，也可直接在 shell 中 `export TANSTACK_API_KEY=...`。

## MCP（四客户端项目级配置）

前端方案规定只登记 4 个 MCP（HeroUI、TanStack、React Aria、Playwright），其余库通过 `frontend/AGENTS.md` 的文档索引按需读取 llms.txt。

同一份清单分别登记在四份项目级配置文件中：`.mcp.json`（Claude Code）、`.codex/config.toml`（Codex）、`.grok/config.toml`（Grok）、`.agents/mcp_config.json`（Antigravity）。四份文件的服务器名称、包名和锁定版本必须完全一致，改一处就要同步其余三处，并运行 `node --test scripts/dev-env.test.mjs` 校验一致性。

| 名称 | 来源 | 锁定版本 | 用途 | 启动检查（2026-12-04） |
| --- | --- | --- | --- | --- |
| `heroui-react` | npm `@heroui/react-mcp` | 1.2.0 | 查 HeroUI 组件列表、文档、源码、样式和主题变量；辅助版本升级 | 通过：`initialize` 返回 `@heroui/react-mcp 1.2.0`，6 个工具 |
| `react-aria` | npm `@react-aria/mcp` | 1.2.1 | 查 React Aria Components 文档（补充组件自写时用） | 通过：返回 `react-aria-docs-server 1.2.1`，3 个工具 |
| `tanstack` | 远程 `https://tanstack.com/api/mcp`（Streamable HTTP；Antigravity 经 `scripts/tanstack-mcp-proxy.mjs` 桥接） | 远程服务，无版本号 | 按版本查 TanStack Router / Query / Table / Virtual 文档 | **需要 API Key**：未带密钥时返回 401 `Authentication required`，见下方说明 |
| `playwright` | npm `@playwright/mcp` | 0.0.86 | AI 打开真实浏览器检查页面（每完成一个页面自查） | 通过：返回 `Playwright 1.66.0-alpha-2026-11-18`，25 个工具 |

启动检查方法：用 MCP 的 stdio 协议发送 `initialize` 和 `tools/list`，确认能返回服务器信息和工具列表；远程服务用 `curl` 发送 `initialize`。各客户端查看方式见上方「四客户端支持矩阵」，仓库级一致性与桥接/注入脚本自测可执行 `node --test scripts/dev-env.test.mjs`。

**TanStack MCP 的密钥（可选）**：TanStack 远程 MCP 现在要求 API Key（先登录 tanstack.com，再在 https://tanstack.com/account/integrations 的 API Keys 区创建；未登录时该页会跳转到登录页。MCP 报错文案里的 `/account/api-keys` 地址已过时，打开是 404），以 `Authorization: Bearer <key>` 传入。是否申请尚未决定，所以这一项是可选的：

- 四个客户端统一从环境变量 `TANSTACK_API_KEY` 取密钥：
  - Claude Code（`.mcp.json`）写成 `Bearer ${TANSTACK_API_KEY:-}`；
  - Codex（`.codex/config.toml`）与 Grok（`.grok/config.toml`）均写成 `bearer_token_env_var = "TANSTACK_API_KEY"`（未设置时不发送 `Authorization` 头）；
  - Antigravity（`.agents/mcp_config.json`）因原生不支持在 `headers` 中展开环境变量，通过零依赖脚本 `scripts/tanstack-mcp-proxy.mjs` 以 stdio 方式运行，从子进程继承的 `TANSTACK_API_KEY` 转发到固定的 `https://tanstack.com/api/mcp`。
- 密钥写在本地 `.env.local`（不入库，变量名见 `.env.example`）。MCP 客户端不会自动读取 `.env.local`，要用 `scripts/with-agent-env.sh <claude|codex|grok|agy>` 启动（`grok` 亦支持 `g` 别名）：脚本只从 `.env.local` 取出 `TANSTACK_API_KEY` 注入环境，不加载其他变量（例如开发用模型密钥）。也可以直接在自己的 shell 里 `export TANSTACK_API_KEY=...`。
- 没有密钥时只有 tanstack 这一项连不上（返回 401 被拒），其他三个 MCP 照常可用。方案中链接的说明页 `https://tanstack.com/mcp/latest/docs` 已经 404，TanStack CLI 的 MCP 也已移除（见 https://tanstack.com/cli/latest/docs/mcp-migration.md）。

**其他 AI 工具**：Cursor 等其他工具如需同样的 MCP，按各自的配置文件登记相同的包和版本，不要改成 `@latest`。

## Agent 技能

技能统一放在 `.agents/skills/<名称>/`（Codex、Grok、Antigravity 直接读取的通用位置），`.claude/skills/<名称>` 是指向它的相对链接，供 Claude Code 读取（Grok 启用 Claude Code 兼容层时会自动按技能名去重，不会重复加载或冲突）。除 TanStack 外的技能都是安装时的快照，入库后不会自动变化。

| 技能 | 来源 | 版本 / 提交 | 用途 | 安装命令（在仓库根目录执行） |
| --- | --- | --- | --- | --- |
| `heroui-theming` | HeroUI 官方技能包 `https://heroui.com/skills/heroui-theming.tar.gz` | 技能元数据 1.0.0；压缩包 sha256 `258dfc3a34d96bb6d6ac867d22996c7e2d46f5751ea9798e07f683abc45f56c2` | 改 HeroUI 主题、生成完整亮暗主题 | `scripts/install-heroui-skills.sh` |
| `heroui-react` | HeroUI 官方技能包 `https://heroui.com/skills/heroui-react.tar.gz` | 技能元数据 3.0.1；压缩包 sha256 `853b323ad0f8405a1883313162405e0581b49098bb7ded3f2a15fabc4cd16d58` | 用 HeroUI 组件搭界面 | 同上（一次安装两个） |
| `react-aria` | `https://react-aria.adobe.com`（well-known 端点） | 摘要 `sha256:50874b8b…de414`（见 `skills-lock.json`） | React Aria Components 写法 | `npx skills@1.10.1 add https://react-aria.adobe.com -a claude-code codex -y` |
| `ai-sdk` | GitHub `vercel/ai` | 提交 `67f696fb5743cda65670aeb6cbcc1b4994abdce2` | AI SDK（`useChat` 等）；要求先读 `node_modules/ai/docs/` | `npx skills@1.10.1 add https://github.com/vercel/ai --skill ai-sdk -a claude-code codex -y` |
| `streamdown` | GitHub `vercel/streamdown` | 提交 `fce220c2a1d9858960864d1b9b2814ef6491abb7` | 流式 Markdown 渲染 | `npx skills@1.10.1 add https://github.com/vercel/streamdown --skill streamdown -a claude-code codex -y` |
| `building-pydantic-ai-agents` | GitHub `pydantic/skills` | 提交 `06d0f39341721a983bd6ac931e3629d2006ed70d`（技能元数据 1.1.2） | Pydantic AI 智能体、工具、流式输出与测试 | `npx skills@1.10.1 add https://github.com/pydantic/skills --skill building-pydantic-ai-agents -a claude-code codex -y` |
| `polars` | GitHub `polars-inc/skills`（Polars PyPI 页面列出的官方技能） | 提交 `2a54e745c96793b10e4db3031af868a507b72d7c` | Polars 表达式写法 | `npx skills@1.10.1 add https://github.com/polars-inc/skills --skill polars -a claude-code codex -y` |
| `ui-ux-pro-max` | GitHub `nextlevelbuilder/ui-ux-pro-max-skill`（[MIT 许可正文](../licenses/ui-ux-pro-max-skill.LICENSE)） | 提交 `0cc7527f7ab6308c7049d548f4e12e4ab58c09bb`（技能版本 `2.15.0`） | 全局 Design System（Token、配色、字体、图表色板、UX 基线）本地检索；仅确立/调整全局视觉基线时参考 | `npx skills@1.10.1 add https://github.com/nextlevelbuilder/ui-ux-pro-max-skill/tree/0cc7527f7ab6308c7049d548f4e12e4ab58c09bb --skill ui-ux-pro-max -a claude-code codex -y`（含本地测试补丁，见下） |
| `jakubkrehel/skills`（14 个设计技能，见下） | GitHub `jakubkrehel/skills`（[MIT 许可正文](../licenses/jakubkrehel-skills.LICENSE)） | 提交 `672ae44ace6aaed65b86cbb1e2fd6fbea0e79578` | 日常 B 端界面打磨（布局、排版、色彩、动效、可访问性、文案、UI 细节）与变更评审（`interface-review`、`break` 等） | `npx skills@1.10.1 add https://github.com/jakubkrehel/skills/tree/672ae44ace6aaed65b86cbb1e2fd6fbea0e79578 --skill better-accessibility better-colors better-interface better-layout better-motion better-typography better-ui better-writing break build-design explain-interface interface-review state-machine variant -a claude-code codex -y`（`explain-interface` 含本地安全补丁，见下） |
| TanStack 技能（Router、Table 等） | TanStack Intent，随 npm 包分发 | 跟随 `pnpm-lock.yaml` 中的包版本；CLI `@tanstack/intent` 0.5.6 | 按已安装版本加载 TanStack 技能 | 在 `frontend/` 执行 `pnpm install` 后执行 `pnpm exec intent install` |

说明：

- **`skills-lock.json`、环境复现与本地受控补丁**：
  - 所有技能实体与 `.claude/skills/` 软链已完整入库，**日常环境复现直接 `git clone` / `git checkout` 即可使用，不需要重新执行 `skills add` 或 `skills install`**。
  - `skills-lock.json` 由 `skills` CLI 维护，记录每个上游技能的来源、锁定提交与**上游原始快照哈希**（HeroUI 的两个技能由 `scripts/install-heroui-skills.sh` 校验安装，不在该文件里，以上表压缩包 sha256 为准）。
  - 本仓库对以下两项上游技能应用了**本地受控补丁**（保留 `skills-lock.json` 记录上游原始提交与哈希，便于对比审计）：
    1. `.agents/skills/explain-interface/no-browser.md`：移除无校验 `curl -L`，限定协议（默认仅 `https://`，本地调试显式限 `http://localhost` / `http://127.0.0.1`，通过 `--proto` / `--proto-redir` 禁用 `file://` 等）、默认同源（跨域需用户明确授权）、逐跳校验重定向与内网/保留地址黑名单，并强制超时、单文件体积与抓取数量上限。
    2. `.agents/skills/ui-ux-pro-max/scripts/tests/`（`test_skill_script_paths.py`、`test_catalog_summary_line_endings.py`、`test_design_system_tokens.py`、`test_catalog_refresh.py`、`test_relevance_evaluator.py`）：移除导入期查找上游仓库夹具的 `StopIteration` 崩溃，改为用 `unittest.skipUnless` 显式跳过上游专属用例，并在 `test_skill_script_paths.py` 增加本仓安装布局（`.agents/skills/ui-ux-pro-max/`）脚本路径验证。
  - **只读核对上游锁文件**：可运行 `npx skills@1.10.1 install --dry-run --frozen-lockfile -a claude-code codex` 检查本地目录与上游快照的差异；正常状态下 18 项未改动技能显示 `already installed`（`tracked`），仅带本地补丁的 `explain-interface` 与 `ui-ux-pro-max` 会提示与上游快照不同。**切勿对已有工作区直接执行不带 `--dry-run` 的 `npx skills@1.10.1 install`**，否则 CLI 会按上游哈希把这两个技能还原为未打补丁的版本。
  - 随仓库再分发的两套 MIT 技能的完整上游版权与许可正文统一归档在 [docs/licenses/README.md](../licenses/README.md)。
- **`ui-ux-pro-max` 的裁剪与运行方式**：
  - 上游仓库 `.claude/skills/` 另附 6 个 `claudekit` 扩展技能（`banner-design`、`brand`、`design`、`design-system`、`slides`、`ui-styling`），其中 `ui-styling`（5.8 MB）基于 shadcn/ui + Radix UI，与本项目 HeroUI v3 + React Aria 技术栈冲突，其余属于营销/海报/PPT/外部生图场景，因此仅安装核心的 `ui-ux-pro-max` 技能，不全局安装 `ui-ux-pro-max-cli`，也不引入新的 npm/Python 依赖。
  - 其本地检索脚本 `.agents/skills/ui-ux-pro-max/scripts/search.py` 仅使用 Python 3 标准库，无网络请求与外部依赖，可在仓库根目录直接用 `python3 .agents/skills/ui-ux-pro-max/scripts/search.py "<查询>" --design-system`（或 `--domain <领域>`）运行；未获明确授权时不要使用 `--persist` 覆写已有设计规范，项目最终视觉基线统一以 `frontend/DESIGN.md` 为准。
- **`jakubkrehel/skills` 的落地清单与安全裁剪**：
  - 已落地的 14 个设计/界面评审技能均为纯 Markdown 规范（无可执行脚本或二进制）：
    - 日常自动/按需触发的 9 个领域技能：`better-accessibility`（WCAG 2.2 可访问性/键盘焦点）、`better-colors`（语义色/对比度）、`better-interface`（整屏综合审计）、`better-layout`（分组/对齐/响应式与信息密度）、`better-motion`（微交互与动效节奏）、`better-typography`（字阶/行高/等宽数字与截断）、`better-ui`（圆角/阴影/图标状态打磨）、`better-writing`（标签/错误/空态/确认文案）、`build-design`（按 Figma 或设计稿还原）。
    - 手动调用的 5 个专项技能（frontmatter 含 `disable-model-invocation: true`，不会在普通任务中自动触发）：`interface-review`（分支/PR 界面回归审查）、`break`（组件极端状态压测）、`state-machine`（枚举并预览组件全部状态）、`variant`（多方案变体对比）、`explain-interface`（拆解参考页面或动效实现）。
  - 审阅中排除了同仓库的 2 个非设计技能：`upskill`（读取本机 `~/.claude`、`~/.codex` 等跨客户端历史会话并生成持久化钩子，被 Gen Agent Trust Hub 标为 High Risk）和 `afk`（无人值守长时自动探索提交脚本，非设计用途）。
  - 与项目既有规则的边界约定见 `frontend/AGENTS.md` 的“设计类技能使用约定”。
- HeroUI 官方安装方式是 `curl https://heroui.com/install | bash`，远程脚本的内容随时可能变化，执行的不一定是审阅过的代码，所以不直接执行它。`scripts/install-heroui-skills.sh` 先下载官方安装脚本并比对审阅时的 sha256（`9e438a7ae364044d8104399d729c639ed4861bfd16a439d942f043789bfbab06`），再下载技能压缩包并比对上表的完整 sha256，任何一项不一致都会停下；校验通过后，按官方脚本 project 模式的做法解压到 `.agents/skills/`，并在 `.claude/skills/` 建相对链接。官方脚本本身只做“下载压缩包并解压到各工具的 skills 目录”这一件事。
- 官方脚本默认从 `https://docs.heroui.com/skills/` 下载，该域名在部分网络下无法连接；`https://heroui.com/skills/` 提供同样的压缩包，本仓库的脚本使用后者。
- TanStack Intent 的允许清单写在 `frontend/package.json` 的 `intent.skills`：只允许 `@tanstack/react-router`、`@tanstack/router-core`、`@tanstack/router-plugin`、`@tanstack/virtual-file-routes`、`@tanstack/react-table`、`@tanstack/table-core`。`ai` 包也随包提供技能，但未加入（与上面的 `ai-sdk` 技能重复）。TanStack Query、Virtual 目前没有 Intent 技能。`intent install` 把加载说明写进 `frontend/AGENTS.md` 顶部的 `intent-skills` 块，用 `pnpm exec intent list` / `pnpm exec intent load <包>#<技能>` 使用。
- DuckDB 技能（`duckdb/duckdb-skills`）按后端方案从 v2 开始安装，v1 不装。

## 其他 AI 资源

| 资源 | 位置 | 版本 | 说明 |
| --- | --- | --- | --- |
| HeroUI DESIGN.md | `frontend/DESIGN.md` | 从 `https://heroui.com/react/DESIGN.md` 下载的默认主题版，sha256 `29fb406ffad4e5a642a4fc2e6cc01de9ba9fb0df21c1474e85f990770ae8e2b9`（`scripts/install-heroui-skills.sh --with-design-md` 校验后写入） | 尚未按本项目主题改写；主题定稿后用 heroui-theming 技能改写，以后主题每次改动都要同步更新 |
| HeroUI 包内文档 | `frontend/node_modules/@heroui/react/docs/llms.txt` | 与 `@heroui/react` 3.2.8 一致 | 写组件前先读 |
| AI SDK 包内文档 | `frontend/node_modules/ai/docs/` | 与 `ai` 7.0.188 一致 | 写 AI 前端代码前先读 |
| 各库 llms.txt | 见 `frontend/AGENTS.md`、`backend/AGENTS.md` 的文档索引 | 在线最新版 | 按需读取 |

## 更新方法

更新任何一项都走普通 PR，并在 PR 中说明新旧版本；涉及 AI SDK 大版本时，前端 `ai`/`@ai-sdk/react` 与后端 `VercelAIAdapter` 的 `sdk_version` 在同一个 PR 里修改。

- **MCP**：在 `.mcp.json`、`.codex/config.toml`、`.grok/config.toml` 和 `.agents/mcp_config.json` 中同时把包版本改成新的具体版本（不用 `@latest`），运行 `node --test scripts/dev-env.test.mjs` 校验四份配置一致，按上面的方法做一次启动检查，更新本文的表格。
- **`skills` CLI 安装的技能**：
  - **环境复现**：直接拉取 Git 仓库即可，不要运行会改写本地受控补丁的 `install` / `add`；只读核对使用 `npx skills@1.10.1 install --dry-run --frozen-lockfile -a claude-code codex`。
  - **按锁定提交重拉上游基线（仅对比/审计用）**：使用上表带 `/tree/<commit>` 的固定提交 URL，避免静默拉取上游默认分支变动。
  - **显式升级并重审上游技能**：先选定目标新提交 SHA，在独立分支运行 `npx skills@1.10.1 add https://github.com/<owner>/<repo>/tree/<新commit> --skill <名称> -a claude-code codex -y`（会更新 `skills-lock.json`），逐项安全审阅 `git diff .agents/skills`，重新核对并合入上文“本地受控补丁”清单，并同步更新 `docs/licenses/` 与本文表格，最后运行 `node --test scripts/dev-env.test.mjs` 校验技能清单与软链。不要运行无确认的 `npx skills update` 或不带提交锁定的默认分支命令。
- **HeroUI 技能与 DESIGN.md**：运行 `scripts/install-heroui-skills.sh`。摘要不一致时脚本会停下：先人工审阅新的官方安装脚本、技能压缩包（或 DESIGN.md）的内容，确认无误后把新的 sha256 写进脚本和本文，再重新运行。DESIGN.md 更新后要重新套用本项目主题。
- **TanStack 技能**：升级 `frontend` 中的 TanStack 包后执行 `pnpm exec intent install`（更新 `AGENTS.md` 中的块）；要调整允许清单用 `pnpm exec intent install --review`。
- **依赖**：前端用 `pnpm add -E <包>@<版本>`，后端用 `uv add <包>==<版本>`；新增依赖先按方案的选型原则评估并在方案中登记，经批准后才能加入锁文件。

## S5A 开发种子与全栈端到端验收运行方式

### 开发种子（`backend/scripts/dev_env.py`）

- 仅限 `APP_ENV=development` 运行 `cd backend && uv run python -m scripts.dev_env setup`（或 `reset`）；所有记录均经正规服务层函数写入，严禁读取或打印 `.env.local` 中的模型密钥。
- 默认 `basic` 基础套餐自动包含 S5A 全部租户权限码（`file:item:read`、`task:item:read`、`audit:log:read`、`audit:log:export`）。
- 开发租户 `alpha` 幂等预置租户审计员角色 `tenant_auditor`（“租户审计员”，持有 `audit:log:read` + `audit:log:export`，全租户数据范围）与示例员工账号 `sun_lin`（工号 `SUBJ_SL`，姓名“孙林”，邮箱 `sun_lin@example.com`）；首次创建时在标准输出打印一次随机初始密码，首次登录必须改密，重复运行 `setup` 幂等跳过并保留已改密码。

### S5A 全栈端到端验收与 D1 安全网复核

本地运行需先启动 PostgreSQL 18 并提供 `TEST_POSTGRES_ADMIN_URL`：

```bash
# 1) D1 最小权限运行角色审计只追加安全网 + 路由白名单 / 权限矩阵复核（pytest）
cd backend && \
TEST_POSTGRES_ADMIN_URL=postgresql+psycopg://postgres:postgres@localhost:5432/postgres \
FILE_STORAGE_ROOT=/tmp/zghmvp-local-storage \
FILE_DELIVERY_MODE=direct \
CONFIG_ENCRYPTION_KEY=AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA= \
uv run pytest tests/db/test_s5a_migrations_and_audit_partitions.py tests/architecture/test_routes.py tests/architecture/test_permission_matrix.py

# 2) S5A 双实例全栈 Playwright E2E（真实 uvicorn ×2 + Procrastinate worker + PostgreSQL 18 + Chromium）
cd frontend && \
TEST_POSTGRES_ADMIN_URL=postgresql+psycopg://postgres:postgres@localhost:5432/postgres \
pnpm exec playwright test e2e/s5a-sse-tasks-files-audit.spec.ts
```

端到端验收通过 `FILE_DELIVERY_MODE=direct` 覆盖双标签页令牌与 SSE 同时到期单飞刷新恢复、异步导出 SSE 实时推进/重试/权限变更禁重试、跨租户文件下载 404 与零路径泄露、跨实例撤销会话即断连、切换租户 SSE 断流隔离、开通 6 步 SSE 无轮询、租户审计查询/明细/带水印导出、`uv run python -m app.cli retention run` 留存清理（保护未满自然 6 个月的分区）及亮暗模式截图与零控制台错误。
