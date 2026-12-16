# AGENTS.md（前端）

本文件「UI 开发规则」与「文档索引（按需读取）」两节来自《数据分析后台前端技术架构方案》“AI 辅助开发”一节（[docs/architecture/frontend/09-AI-辅助开发.md](../docs/architecture/frontend/09-AI-辅助开发.md)），规则原样照录，相对链接按所在目录换算。其余小节（Skill Loading、常用命令、设计类技能使用约定、接口契约、AI 工具清单）为非方案原文补充。根目录 `AGENTS.md` 的规则同样适用。`CLAUDE.md` 引用本文件。

<!-- intent-skills:start -->
## Skill Loading

Use the repository’s installed Intent. If it is unavailable, report the missing dependency instead of downloading a replacement.
Before editing files for a substantial task:
- Run `pnpm exec intent list` from the workspace root to see available local skills.
- If a listed skill matches the task, run `pnpm exec intent load <package>#<skill>` before changing files.
- Use the loaded `SKILL.md` guidance while making the change.
- Monorepos: when working across packages, run the skill check from the workspace root and prefer the local skill for the package being changed.
- Multiple matches: prefer the most specific local skill for the package or concern you are changing; load additional skills only when the task spans multiple packages or concerns.
<!-- intent-skills:end -->

## 常用命令

在 `frontend/` 下执行（运行时版本见 `.nvmrc`，包管理器版本见 `package.json` 的 `packageManager`）：

- `pnpm install`
- `pnpm lint` / `pnpm typecheck` / `pnpm format:check`
- `pnpm test`（Vitest）/ `pnpm test:e2e`（Playwright）
- `pnpm dev` / `pnpm build`（含 `pnpm check:bundle` 首屏体积与代码分割门禁）
- `pnpm api:generate`（导出后端 OpenAPI → Orval 生成 → 样例 MSW，需本机有 uv）

## UI 开发规则
- 使用 HeroUI 组件前，先读 node_modules/@heroui/react/docs/llms.txt 及该组件对应页面。
- 所有界面文字使用简体中文，日期、数字按 zh-CN 格式显示，统一调用 lib/format.ts。
- 使用 AI SDK 前先读 node_modules/ai/docs/ 中与已安装版本匹配的文档。
- 所有视觉与交互决策遵循 [DESIGN.md](./DESIGN.md)。
- 只用语义类（bg-background、text-foreground、bg-surface、border-separator 等），不写死颜色值。
- 修改主题用 heroui-theming 技能，令牌和选择器从已安装版本读取。
- 业务页面优先使用 components/common/ 中已有的封装。
- 开发业务页面时评估 AI 接入，只接入签定的工具清单中的能力：列表页评估是否接入 <AiFilter>，表单页评估是否接入 <AiFill>；后端注册的 AI 工具在前端都要有对应的结果展示或确认卡片。
- 通知和公告一律通过 features/notifications 的统一组件展示，不在业务页面自己写弹窗提醒。
- 切换租户只能调用统一的切换函数（取消请求、关闭流、清空缓存、重置会话状态、广播其他标签页）；不得在 localStorage 中保存租户业务数据。
- 接口错误按后端稳定错误码在请求客户端统一处理，业务页面不解析 message。
- 正式导出一律调用后端导出接口，不在浏览器里生成导出文件。
- AI 写操作只能通过确认卡片提交后端下发的确认凭证执行。
- 使用任何第三方库前，先查对应 MCP 或下方文档索引，不凭记忆写 API。
- 每完成一个页面，用 Playwright MCP 打开页面，检查显示、亮暗模式和控制台报错。
- 图表、透视表、画布只能通过 components/charts/ 和 features/canvas/ 的封装使用。
- 不得自行引入本方案未列出的依赖；确需新增时，先按“AI 优先选型原则”评估，在本方案中写明用途和版本并经主人批准后才能加入锁文件。
- v3 外部数据分析平台重构全部四个阶段均已完成并经 **GPT-6.3-Astra（medium）** 终审验收闭环（[ADR 0024](../docs/adr/0024-external-data-analysis-refactor.md)，衔接 ADR 0019–0023）：第一阶段（基线 `d21684d3`，`#307` 已关闭）、第二阶段（基线 `25112459`，`#333` 已关闭）、第三阶段（基线 `4ce7ef79`，`#334` 已关闭）与第四阶段 · 企业协作与规模（基线 `e52a0d14`，`#335` 已通过 R2 验收并关闭）。已落地能力完整涵盖一期画布底座、二期密度/分组/历史回滚/规则库/仪表盘/报告与导出、三期 ML/异常/预测算子表单与评估局限卡片/增量缓存弹层/调度与自动报告人工复核工作台/有界自主探索与主动洞察弹窗/扩展只读数据源配置，以及四期画布实时在线协作者与软锁/三方冲突合并工作台/双人成果审核弹窗/默认关闭外部分享管理与零租户壳层公开只读查看页/平台套餐 Q55 配额表单与租户分析配额治理卡片。ADR 0018–0023 中保留的权限、保护与运行安全底线继续生效。

## 设计类技能使用约定

仓库安装了 `jakubkrehel/skills` 设计类项目技能（清单与版本见 [docs/agents/dev-environment.md](../docs/agents/dev-environment.md)），按需使用：

- **用到哪个加载哪个**：`better-*`（`better-layout` 布局密度、`better-typography` 排版与数字对齐、`better-colors` 语义色与对比度、`better-motion` 微交互、`better-accessibility` 键盘与 WCAG 2.2、`better-writing` 中文文案、`better-ui` 表面与图标、`better-interface` 整屏审计）、HeroUI（`heroui-react`、`heroui-theming`）、`react-aria`、TanStack Intent 等，按改动内容挑相关的加载，不强制全部加载。
- **界面自检**：有可见界面改动时，提 PR 前由作者跑一次 `/interface-review`（Codex 写 `$interface-review`），并对照 [DESIGN.md](./DESIGN.md) 在真实浏览器里检查（亮暗模式、多视口宽度含左右侧栏同时展开、居中弹窗、右侧固定操作列、不用浏览器原生控件），结论写进 PR 正文。
- `/interface-review`、`/break`、`/state-machine`、`/variant` 禁止模型自行调用（Claude Code 的 `disable-model-invocation`、Codex 的 `allow_implicit_invocation: false`），需要时在消息里显式写出调用。不要为放开调用去改上游技能文件，升级时会被还原。
- **防冲突与技术栈红线**：上述技能仅作为视觉、交互与评审参考，**不得覆盖**本项目已确立的技术栈与架构约束——包括 HeroUI v3 + React Aria 组件与语义类、TanStack（Router / Query / Table / Virtual）、AI SDK 及后端确认凭证写操作、Orval 接口契约、权限与脱敏规则、简体中文与 `lib/format.ts`、以及禁止私自引入 shadcn/ui、Radix UI、GSAP 等未批准依赖。

## 文档索引（按需读取）
- React: https://react.dev/llms.txt
- Vite: https://vite.dev/llms.txt
- Vitest: https://vitest.dev/llms.txt
- Zustand: https://zustand.docs.pmnd.rs/llms.txt
- Zod: https://zod.dev/llms.txt
- ECharts: https://echarts.apache.org/en/llms.txt
- React Flow: https://reactflow.dev/llms-medium.txt
- tailwind-variants: https://www.tailwind-variants.org/llms.txt
- TanStack 各库: https://tanstack.com/router/latest/llms.txt 等，优先用 TanStack MCP

## 接口契约

后端方案“前后端契约也提供给 AI”要求：写页面前先从后端 OpenAPI 重新生成接口类型（Orval，输出到 `src/api/generated/`，禁止手改）。

改后端 schema、`operationId` 或错误码枚举时，同一 PR 内运行 `pnpm api:generate` 并修好调用处；合并前在本机重新生成，确认 `backend/openapi.json` 与 `src/api/generated/` 和提交完全一致（`ci.yml` 只能手动触发，同样做这项检查，平时不触发）。

## AI 工具清单

项目级 MCP 和技能的清单、版本与更新方法见 [docs/agents/dev-environment.md](../docs/agents/dev-environment.md)。
