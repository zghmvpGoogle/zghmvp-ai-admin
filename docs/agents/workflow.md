# 开发流程细节

根目录 `AGENTS.md`“开发流程”一节是规则本身，本文只补命令和清单。按 [ADR 0024](../adr/0024-external-data-analysis-refactor.md)，本项目正式开发、迁移、测试代码与整改**仅由 agy Neon XHigh 承担**（经 `scripts/with-agent-env.sh agy` 显式选定并核对实际模型，模型不可用、限流或额度异常即停报，不得擅自替换）；**Codex** 负责拆单、提交、独立验证、PR、合并与监督验收（按依赖串行派发，不直接写正式实现，未达标交回同一开发方修正）。

## 改动分档对应的检查

| 档位 | 动手前 | 开发中 | 合并前 |
| --- | --- | --- | --- |
| 小改（单点修复、文案、样式、文档） | 无 | 相关测试文件 + 类型检查 | 同左；改到后端代码时 `ruff`、`ty` 也要过 |
| 中等（一个功能点、几个文件） | 在会话里列简短计划 | 相关测试文件 + 类型检查 | 下方“合并前检查”全部 |
| 大功能 | `/grill-with-docs` → `/to-spec` → `/to-tickets` | 同一会话按就绪顺序逐张实现，每张跑相关测试 | 每张工单合并前跑“合并前检查” |

`backend/AGENTS.md` 照录段里“每次修改后必须通过 ruff、ty 和全部测试才算完成”的“完成”指合并前，按上表执行。

## 合并前检查

在本机执行，不触发 GitHub Actions（主人要求时才跑云端）：

- 后端（`backend/`）：`uv run ruff check`、`uv run ruff format --check`、`uv run ty check`、`uv run pytest`（默认 pytest-xdist 并行，临时库从会话模板库克隆；`-n0` 只用于排障，机制见 `docs/dev/本地开发环境.md`）。
- 前端（`frontend/`）：`pnpm lint`、`pnpm typecheck`、`pnpm format:check`、`pnpm test`。改了构建配置、依赖或路由分包时加 `pnpm build`，再用 `git diff --exit-code -- src/routeTree.gen.ts` 核对路由树。手动触发的 CI 每次都执行构建及路由树检查。
  - 跑完前端命令后，如果 `frontend/pnpm-lock.yaml` 出现差异，必须先查明原因，不得随手 `git checkout` 丢弃。
- 改了迁移：两套迁移树（`uv run alembic -n platform|tenant …`）各保持单 head 且过 `alembic check`。涉及数据清理时，另用升级前种子验证存量库升级、空库开通与单租户失败续跑，记录文件留存和审计核对结果。
- 改了后端契约：`pnpm api:generate` 后 `backend/openapi.json` 与 `frontend/src/api/generated/` 和提交一致。
- E2E：只跑受影响流程的用例，如 `pnpm test:e2e e2e/<相关用例>.spec.ts`。`playwright.config.ts` 固定 `workers: 1`、本地用已装的 Chrome（`channel: 'chrome'`），不执行 `playwright install chromium`。全仓 E2E 只在发版前或主人要求时跑。

## 高风险改动的审核

范围：权限与认证、租户隔离、数据库迁移、审批流程、密钥与外部数据源。

1. agy Neon XHigh 完成工作区编辑与自查后，由 Codex 独立复测合并前检查并提交、推送 PR。
2. 请 Claude Opus 5.5（high）独立审核，提示词为“按 `docs/agents/review-prompt.md` 审 #N”，由 Codex 汇总把关；独立审核不可用时不得标记通过。
3. 只修评论里的阻塞问题（交由 agy Neon XHigh 整改），推送后请审核方只复核阻塞项。
4. 最多 2 轮修复；仍有阻塞就停下问主人。

其他改动不单独审，由 agy Neon XHigh 自查并由 Codex 独立复测即可。

## 合并

```sh
gh pr merge <n> --match-head-commit <审过/测过的 SHA> --squash --delete-branch
git -C <主工作区> pull --ff-only
```

`--match-head-commit` 保证合入的就是审过、测过的那个提交；PR 头部在此之后又有新提交时合并会被拒绝，需重新检查。

## 多工作区

同时开多个 worktree 时，每个用独立的 PostgreSQL 18 实例与独立端口（后端、前端 dev/preview、Playwright），用 `scripts/dev-pg.sh` 启停；`.env.local` 从主工作区复制。
