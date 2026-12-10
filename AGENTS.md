# AGENTS.md

数据分析后台（多租户后台管理平台，v2 起含考核业务）。不同 AI 工具共用这一套规则；`CLAUDE.md` 引用本文件。

## 开发前必读

- 架构方案是开发的依据，已按章节拆开，**只读和当前工单相关的章节**，不要通读：
  - 前端：`docs/architecture/frontend/README.md`（章节目录）
  - 后端：`docs/architecture/backend/README.md`（章节目录）
- 术语以根目录 `GLOSSARY.md` 为准；改到哪个领域，先读 `docs/adr/` 中相关的 ADR。
- 前后端各有自己的规则文件，改哪边的代码先读哪边：
  - `frontend/AGENTS.md`：方案中的“UI 开发规则”与文档索引、设计类技能约定、TanStack Intent 技能加载说明。
  - `backend/AGENTS.md`：方案中的“后端开发规则”与开发期补充。
- 两份方案中“AI 辅助开发”一节的 AGENTS.md 规则必须遵守，已原样写进上面两份文件。
- 项目级 MCP（Claude Code 读 `.mcp.json`，Codex 读 `.codex/config.toml`，Grok 读 `.grok/config.toml`，Antigravity 读 `.agents/mcp_config.json`）和技能（统一放在 `.agents/skills/`，供 Codex / Grok / Antigravity 直接读取，`.claude/skills/` 为指向它的相对链接供 Claude Code 读取）的清单、版本、启动方式与更新方法见 `docs/agents/dev-environment.md`。
- 当前处于 v2 开发阶段（含并入的 v1 尾批服务账号、季度权限复核、分片续传与 v2 考核业务），范围见两份方案的“实施路线”章节；v3-v4 的功能只保留扩展点，不得提前实现。
- 方案没写清楚的产品细节先提问，不要自行发挥。
- 两份方案中的选型（技术栈、依赖库）与范围（版本归属、功能清单）条目只能由主人签定变更（ADR 记录）；修复类 PR 不得为迁就实现而删改这些条目。实现暂未落地的签定项保留原文并标注实施状态（如“已签定；v2 引入”“已签定；尚未实现”）。
- 开发测试用模型的配置在本地 `.env.local`（不入库，变量名见 `.env.example`）。不要把密钥写进代码、种子数据或提交到 Git。

## 开发期工程铁律（ADR 0012）

阶段：开发期；进入生产由主人改此行。
- 一步到位：改设计时同 PR 改完仓内调用方并删除旧代码，不写兼容层、废弃别名或双轨 fallback；方案规定的机制不在此列、不得删：任务参数版本、钉钉预留字段、权限码授权迁移、会话/策略/配置/公式版本、维护窗口与单租户续跑、现行协议适配与主备模型。
- Fail-Fast：出错直接抛明确异常或返回稳定错误码，不吞错、不用假默认值掩盖契约不符；只允许方案规定的降级（配置声明默认值、`page_size` 截断、任务重试、单租户维护、NOTIFY 断线校准、AI 主备切换、工具约定的失败结果）。
- 鉴权红线：鉴权、租户隔离在各环境走同一条代码路径，禁止万能码、伪造会话和跳过校验开关。
- 契约闭环：改后端 schema、`operationId` 或错误码枚举时，同一 PR 内在 `frontend/` 运行 `pnpm api:generate`（OpenAPI → Orval → 样例 MSW）并修好前端。
- 安全网测试：权限矩阵、路由白名单、租户隔离、逐域判定和字段策略测试的断言与白名单只随签定契约变更，不得为通过测试而放宽。

## 开发流程

全部开发按 mattpocock skills 进行（Claude Code、Codex、Antigravity 均已在用户级安装，见 `docs/agents/dev-environment.md`）：

1. `/grill-with-docs`：需求有歧义时逐条追问，术语写进 `GLOSSARY.md`，决定写进 `docs/adr/`。
2. `/to-spec`：把讨论结果写成规格，发 GitHub Issue。
3. `/to-tickets`：把规格拆成竖切工单（每张一个全新上下文能做完，标明阻塞关系），发 GitHub Issues。
4. `/implement-spec`：所有工单汇总到同一条集成分支，每张工单用 `/tdd` 实现；小改动直接 `/implement`。
5. 收尾 `/retro`：它禁止模型自行调用，由协调方或主人在派发的任务说明里显式调用，实现工单的代理不自行运行。bug 用 `/diagnosing-bugs`；大而模糊的需求用 `/wayfinder`；PR 正文按 `/pr`。

本项目的约定：

- 子代理并行度按模型区分（所有代理一律禁止 `run_workflow`）：
  - Claude 与 Codex：开发、修复与审查均严格串行，同一时间最多 1 个子代理，避免耗尽额度；`/implement-spec` 按就绪顺序逐张实现工单，`code-review` 的 Standards 与 Spec 两路依次运行。
  - Antigravity（Gemini）：子代理并行数不设上限。
  - 子代理并行时，各自在基于集成分支的独立分支与 git worktree 中开发，并使用独立 PostgreSQL 18 实例与独立端口（后端、前端 dev/preview、Playwright）；完成后由合并子代理合入集成分支，合入时保持两套 Alembic 迁移树各单 head、契约变更时重跑 `pnpm api:generate`，并重跑受影响的安全网测试。
- 开发中只跑类型检查和相关测试文件；提交 PR 前在本机跑一次全量（后端 ruff、ty、pytest，前端 lint、typecheck、vitest、build，迁移与契约检查，全仓 Playwright E2E）。只跑本机测试，不触发 GitHub Actions。`backend/AGENTS.md` 中“每次修改后必须通过 ruff、ty 和全部测试才算完成”的“完成”指提交 PR 前。
- 自带的 `code-review` 用作开发者自查；合并前再由另一个模型审查一次，禁止同一模型自写自审。
- 前端 PR 的审查任务说明里要显式写出 `/interface-review`（Codex 写 `$interface-review`），由审查方运行，见 `frontend/AGENTS.md`“设计类技能使用约定”。

## Agent skills

### Issue tracker

工单放在本仓库的 GitHub Issues，用 `gh` CLI 操作。See `docs/agents/issue-tracker.md`.

### Triage labels

使用默认五个标签：needs-triage、needs-info、ready-for-agent、ready-for-human、wontfix。See `docs/agents/triage-labels.md`.

### Domain docs

single-context：根目录 `GLOSSARY.md` + `docs/adr/`。See `docs/agents/domain.md`.
