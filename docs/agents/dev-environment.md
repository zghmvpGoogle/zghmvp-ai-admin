# AI 辅助开发环境

本文列出项目级的 MCP、Agent 技能和其他 AI 资源：用途、锁定的版本、安装方式和更新方法。依据是两份架构方案的“AI 辅助开发”一节和后端方案“可复现基线”。所有配置都入库，拉下代码后不需要额外安装就能读到技能和规则；MCP 首次使用时由各 AI 工具提示批准。

## 运行时与工具链

| 项目 | 锁定版本 | 锁定位置 |
| --- | --- | --- |
| Node.js | 26.14.0（LTS） | `frontend/.nvmrc`、`frontend/package.json` 的 `engines` |
| pnpm | 12.26.0 | `frontend/package.json` 的 `packageManager`（pnpm 会自动切换到该版本） |
| Python | 3.15.2 | `backend/.python-version`、`backend/pyproject.toml` 的 `requires-python` |
| uv | 本机安装（核对时 0.13.9） | — |
| 前端依赖 | 全部精确版本 | `frontend/pnpm-lock.yaml` |
| 后端依赖 | 全部精确版本 | `backend/uv.lock` |

供应链策略：

- pnpm 默认只接受发布满 1 天的版本（`minimumReleaseAge`），锁文件没有任何例外条目；uv 用 `exclude-newer = "1 day"` 保持同样的口径。
- `frontend/pnpm-workspace.yaml` 中拒绝了 `esbuild` 的安装脚本（Orval 的间接依赖，不需要它的 postinstall），也拒绝了 pnpm 自带的“依赖包提供技能”权限（`@tanstack/*`、`ai`）：TanStack 技能统一走 TanStack Intent，AI SDK 技能走下方的 `ai-sdk` 技能，避免同一份技能出现两套入口。

提交前检查：根目录 `.husky/pre-commit` 先在 `frontend/` 跑 lint-staged（Prettier、ESLint、`tsc -b`），再跑 `backend/.pre-commit-config.yaml`（Ruff 检查与格式化、ty、pytest）。Husky 由 `frontend` 的 `pnpm install`（`prepare` 脚本）启用。

## MCP（`.mcp.json`）

前端方案规定只登记 4 个 MCP（HeroUI、TanStack、React Aria、Playwright），其余库通过 `frontend/AGENTS.md` 的文档索引按需读取 llms.txt。

| 名称 | 来源 | 锁定版本 | 用途 | 启动检查（2026-12-04） |
| --- | --- | --- | --- | --- |
| `heroui-react` | npm `@heroui/react-mcp` | 1.2.0 | 查 HeroUI 组件列表、文档、源码、样式和主题变量；辅助版本升级 | 通过：`initialize` 返回 `@heroui/react-mcp 1.2.0`，6 个工具 |
| `react-aria` | npm `@react-aria/mcp` | 1.2.1 | 查 React Aria Components 文档（补充组件自写时用） | 通过：返回 `react-aria-docs-server 1.2.1`，3 个工具 |
| `tanstack` | 远程 `https://tanstack.com/api/mcp`（HTTP） | 远程服务，无版本号 | 按版本查 TanStack Router / Query / Table / Virtual 文档 | **需要 API Key**：未带密钥时返回 401 `Authentication required`，见下方说明 |
| `playwright` | npm `@playwright/mcp` | 0.0.86 | AI 打开真实浏览器检查页面（每完成一个页面自查） | 通过：返回 `Playwright 1.66.0-alpha-2026-11-18`，25 个工具 |

启动检查方法：用 MCP 的 stdio 协议发送 `initialize` 和 `tools/list`，确认能返回服务器信息和工具列表；远程服务用 `curl` 发送 `initialize`。Claude Code 中可用 `claude mcp list` 查看状态（首次需在 `claude` 里批准项目级 MCP）。

**TanStack MCP 的密钥**：TanStack 远程 MCP 现在要求 API Key（在 https://tanstack.com/account/api-keys 申请），以 `Authorization: Bearer <key>` 传入。`.mcp.json` 写成 `Bearer ${TANSTACK_API_KEY:-}`：密钥只放在个人 shell 环境变量里，不入库；没设置时只有这一项连不上，其他 MCP 不受影响。方案中链接的说明页 `https://tanstack.com/mcp/latest/docs` 已经 404，TanStack CLI 的 MCP 也已移除（见 https://tanstack.com/cli/latest/docs/mcp-migration.md）。

**其他 AI 工具**：`.mcp.json` 是 Claude Code 的格式。Codex 等工具如需同样的 MCP，按各自的配置文件登记相同的包和版本，不要改成 `@latest`。

## Agent 技能

技能统一放在 `.agents/skills/<名称>/`（Codex 等工具读取的通用位置），`.claude/skills/<名称>` 是指向它的相对链接，供 Claude Code 读取。除 TanStack 外的技能都是安装时的快照，入库后不会自动变化。

| 技能 | 来源 | 版本 / 提交 | 用途 | 安装命令（在仓库根目录执行） |
| --- | --- | --- | --- | --- |
| `heroui-theming` | HeroUI 官方安装脚本 `https://heroui.com/install` | 技能元数据 1.0.0；压缩包 sha256 `258dfc3a…f56c2` | 改 HeroUI 主题、生成完整亮暗主题 | `curl -fsSL https://heroui.com/install \| BASE_URL=https://heroui.com HEROUI_SKILL_SCOPE=project bash -s heroui-theming` |
| `heroui-react` | 同上 | 技能元数据 3.0.1；压缩包 sha256 `853b323a…16d58` | 用 HeroUI 组件搭界面 | 同上，参数换成 `heroui-react` |
| `react-aria` | `https://react-aria.adobe.com`（well-known 端点） | 摘要 `sha256:50874b8b…de414`（见 `skills-lock.json`） | React Aria Components 写法 | `npx skills@1.10.1 add https://react-aria.adobe.com -a claude-code codex -y` |
| `ai-sdk` | GitHub `vercel/ai` | 提交 `67f696fb5743cda65670aeb6cbcc1b4994abdce2` | AI SDK（`useChat` 等）；要求先读 `node_modules/ai/docs/` | `npx skills@1.10.1 add https://github.com/vercel/ai --skill ai-sdk -a claude-code codex -y` |
| `streamdown` | GitHub `vercel/streamdown` | 提交 `fce220c2a1d9858960864d1b9b2814ef6491abb7` | 流式 Markdown 渲染 | `npx skills@1.10.1 add https://github.com/vercel/streamdown --skill streamdown -a claude-code codex -y` |
| `building-pydantic-ai-agents` | GitHub `pydantic/skills` | 提交 `06d0f39341721a983bd6ac931e3629d2006ed70d`（技能元数据 1.1.2） | Pydantic AI 智能体、工具、流式输出与测试 | `npx skills@1.10.1 add https://github.com/pydantic/skills --skill building-pydantic-ai-agents -a claude-code codex -y` |
| `polars` | GitHub `polars-inc/skills`（Polars PyPI 页面列出的官方技能） | 提交 `2a54e745c96793b10e4db3031af868a507b72d7c` | Polars 表达式写法 | `npx skills@1.10.1 add https://github.com/polars-inc/skills --skill polars -a claude-code codex -y` |
| TanStack 技能（Router、Table 等） | TanStack Intent，随 npm 包分发 | 跟随 `pnpm-lock.yaml` 中的包版本；CLI `@tanstack/intent` 0.5.6 | 按已安装版本加载 TanStack 技能 | 在 `frontend/` 执行 `pnpm install` 后执行 `pnpm exec intent install` |

说明：

- `skills-lock.json` 由 `skills` CLI 维护，记录每个技能的来源、提交和内容哈希。HeroUI 的两个技能由 HeroUI 自己的脚本安装，不在该文件里，以上表的压缩包 sha256 为准。
- HeroUI 安装脚本默认从 `https://docs.heroui.com/skills/` 下载，该域名在当前网络下无法连接；脚本支持 `BASE_URL` 覆盖，`https://heroui.com/skills/` 提供同样的压缩包。安装时用一个只含 `.claude`、`.codex` 的临时 `HOME` 运行脚本，只写入 `.claude/skills` 和 `.agents/skills`，再把 `.claude/skills` 下的副本换成链接。
- TanStack Intent 的允许清单写在 `frontend/package.json` 的 `intent.skills`：只允许 `@tanstack/react-router`、`@tanstack/router-core`、`@tanstack/router-plugin`、`@tanstack/virtual-file-routes`、`@tanstack/react-table`、`@tanstack/table-core`。`ai` 包也随包提供技能，但未加入（与上面的 `ai-sdk` 技能重复）。TanStack Query、Virtual 目前没有 Intent 技能。`intent install` 把加载说明写进 `frontend/AGENTS.md` 顶部的 `intent-skills` 块，用 `pnpm exec intent list` / `pnpm exec intent load <包>#<技能>` 使用。
- DuckDB 技能（`duckdb/duckdb-skills`）按后端方案从 v2 开始安装，v1 不装。

## 其他 AI 资源

| 资源 | 位置 | 版本 | 说明 |
| --- | --- | --- | --- |
| HeroUI DESIGN.md | `frontend/DESIGN.md` | 从 `https://heroui.com/react/DESIGN.md` 下载的默认主题版，sha256 `29fb406f…e2b9` | 尚未按本项目主题改写；主题定稿后用 heroui-theming 技能改写，以后主题每次改动都要同步更新 |
| HeroUI 包内文档 | `frontend/node_modules/@heroui/react/docs/llms.txt` | 与 `@heroui/react` 3.2.8 一致 | 写组件前先读 |
| AI SDK 包内文档 | `frontend/node_modules/ai/docs/` | 与 `ai` 7.0.188 一致 | 写 AI 前端代码前先读 |
| 各库 llms.txt | 见 `frontend/AGENTS.md`、`backend/AGENTS.md` 的文档索引 | 在线最新版 | 按需读取 |

## 更新方法

更新任何一项都走普通 PR，并在 PR 中说明新旧版本；涉及 AI SDK 大版本时，前端 `ai`/`@ai-sdk/react` 与后端 `VercelAIAdapter` 的 `sdk_version` 在同一个 PR 里修改。

- **MCP**：在 `.mcp.json` 中把包版本改成新的具体版本（不用 `@latest`），按上面的方法做一次启动检查，更新本文的表格。
- **`skills` CLI 安装的技能**：用表中的安装命令重新安装（会更新 `skills-lock.json` 中的提交和哈希），检查 `git diff .agents/skills` 的内容变化后提交。不要运行无确认的 `npx skills update`。
- **HeroUI 技能与 DESIGN.md**：先下载安装脚本并阅读内容，再按上表命令重新执行；记下新压缩包的 sha256，`.claude/skills` 下的副本换回链接。DESIGN.md 更新后要重新套用本项目主题。
- **TanStack 技能**：升级 `frontend` 中的 TanStack 包后执行 `pnpm exec intent install`（更新 `AGENTS.md` 中的块）；要调整允许清单用 `pnpm exec intent install --review`。
- **依赖**：前端用 `pnpm add -E <包>@<版本>`，后端用 `uv add <包>==<版本>`；新增依赖先按方案的选型原则评估并在方案中登记，经批准后才能加入锁文件。
