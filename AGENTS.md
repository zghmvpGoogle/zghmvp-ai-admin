# AGENTS.md

数据分析后台（v1 多租户后台与 v3 统一画布和 AI 分析平台）。各 AI 工具共用这套规则，`CLAUDE.md` 引用本文件。

## 开发前必读

- 架构方案是开发依据，按章节拆开，**只读与当前任务相关的章节**：前端 `docs/architecture/frontend/README.md`、后端 `docs/architecture/backend/README.md`（章节目录）。
- 术语以根目录 `GLOSSARY.md` 为准；改到哪个领域，先读 `docs/adr/` 中相关 ADR。
- 改哪边先读哪边的规则：`frontend/AGENTS.md`（UI 开发规则、文档索引、设计类技能）、`backend/AGENTS.md`（后端开发规则、开发期补充）。两份方案“AI 辅助开发”一节的规则已原样写入这两份文件，必须遵守。
- 项目级 MCP 与技能（`.agents/skills/`，`.claude/skills/` 为其相对链接）的清单、版本与更新方法见 `docs/agents/dev-environment.md`。
- 当前已完成 v3 外部数据分析平台重构第一阶段（[实施总览](docs/architecture/外部数据分析重构/README.md)、[ADR 0024](docs/adr/0024-external-data-analysis-refactor.md)，衔接 ADR 0019–0023）。**已验收签定能力（第一阶段 P1-01–P1-10 及验收整改已通过 GPT-6.3-Astra（medium）终审并经主人签定，基线 `d21684d3`，`#307` 已关闭）**包括自由本地表格临时零落盘输入（ADR 0022）、员工与部门授权读取（Q56 保留）、多源端口图画布与隔离执行、外部业务数据五级授权与无部门外表接入（含前端五级授权策略管理界面）、Q56 可选经办匹配、文件显式保存与跨源组合、字段绑定提案、四档模型访问门禁（已授权内默认生效、默认最小外发结构/汇总、主备重验）和后端可复核表格导出；**二至四阶段尚未批准开工**。ADR 0018–0023 中保留的内部数据部门域、涉人保护汇总、小样本抑制、临时文件本地域隔离/零落盘及安全底线继续生效。
- 方案没写清楚的项目特有产品细节先问主人（见下方“提问边界”）。
- 方案中的选型（技术栈、依赖库）与范围（版本归属、功能清单）只能由主人签定变更（ADR 记录）；修复类 PR 不得为迁就实现删改。暂未落地的签定项保留原文并标注实施状态（如“已签定；尚未实现”）。

## 开发期工程铁律（ADR 0012）

阶段：开发期；进入生产由主人改此行。
- 一步到位：改设计时同 PR 改完仓内调用方并删除旧代码，不写兼容层、废弃别名或双轨 fallback；方案规定的机制不在此列、不得删：任务参数版本、钉钉预留字段、权限码授权迁移、会话/策略/配置版本、维护窗口与单租户续跑、现行协议适配与主备模型、分析节点配置版本和确定性配置迁移及弃用诊断。整图格式 `schema_version`、节点配置 `config_version` 与保存乐观锁 `version` 各自独立。
- Fail-Fast：出错直接抛明确异常或返回稳定错误码，不吞错、不用假默认值掩盖契约不符；只允许方案规定的降级（配置声明默认值、`page_size` 截断、任务重试、单租户维护、NOTIFY 断线校准、AI 主备切换、工具约定的失败结果）。
- 鉴权红线：鉴权、租户隔离在各环境走同一条代码路径，禁止万能码、伪造会话和跳过校验开关。
- 契约闭环：改后端 schema、`operationId` 或错误码枚举时，同一 PR 内在 `frontend/` 运行 `pnpm api:generate`（OpenAPI → Orval → 样例 MSW）并修好前端。
- 安全网测试：权限矩阵、路由白名单、租户隔离、逐域判定和字段策略测试的断言与白名单只随签定契约变更，不得为通过测试而放宽。

## 开发流程

细节（命令、测试清单、合并步骤）见 `docs/agents/workflow.md`；审核说明见 `docs/agents/review-prompt.md`。

- **讨论与动手**：主人提问或讨论时只回答，不改代码、不替主人拿主意；主人明确决定后才动手。执行中出现的技术细节按最佳实践自行处理。
- **提问边界**：行业通用或有标准做法的问题自己定，并在规格 / PR 里列「自行决定的事项」；只有项目特有的产品或业务问题才问主人。
- **按改动大小分档**：
  - 小改（单点修复、文案、样式、文档）：直接改，跑相关测试；易回归的逻辑改动可按 `/tdd` 红-绿-重构推进。
  - 中等（一个功能点、几个文件）：先对齐边界（必要时 `/grill-with-docs`）并列简短计划，按 `/tdd` 实现，提 PR 前自查 `/code-review` 并跑一次后端全量测试。
  - 大功能：按 `mattpocock/skills` 官方工程流程推进（全部技能已入库到 `.agents/skills/`）——先 `/grill-with-docs`（同步打磨 `GLOSSARY.md` 与 `docs/adr/`）→ `/to-spec` → `/to-tickets`（工单直接发 GitHub Issues，不用等确认；跨多会话的大主题可先用 `/wayfinder` 建地图，不确定方案可先 `/prototype` 或 `/research`）→ 在同一会话按依赖顺序逐张用 `/implement` + `/tdd` 实现（不为每张工单另开并行写代码子代理）→ `/code-review` → 按 `/pr` 写 PR 正文。架构深化用 `/improve-codebase-architecture` + `/domain-modeling`，分拣用 `/triage`，排查 bug 用 `/diagnosing-bugs`，不确定选哪个技能用 `/ask-matt`，`/retro` 只在主人要求时做。
- **分工与子代理**：本项目正式开发、迁移、测试代码与整改，以及任务调度、命令执行、本地测试、Git 提交、PR 创建与合并，经主人授权**由 agy Neon XHigh 统一承担**（显式选定并核对模型；不可用、限流或额度异常即停报，不得擅自替换），按依赖串行推进。子代理默认不开，只读检索可用；正式开发串行，不并行开写代码子代理，禁止 `run_workflow`。
- **测试**：开发中只跑相关测试文件和类型检查。合并前跑一次后端全量（pytest-xdist 并行 + 模板库建库）和前端类型检查 / 单测。E2E 只跑受影响流程的用例，全量只在发版前或主人要求时跑；E2E 一次只跑一个（`workers: 1`，已定，不再提并行）。本地用已装好的 Chrome，不执行 `playwright install chromium`。只跑本机测试，不触发 GitHub Actions，主人要求时才跑云端。
- **审核**：高风险改动（权限与认证、租户隔离、数据库迁移、审批流程、密钥与外部数据源）仍由 Claude Opus 5.5（high）按 `docs/agents/review-prompt.md` 独立审核一轮；只看本次改动、只修阻塞项、最多 2 轮修复，仍有阻塞交主人决定，独立审核不可用时不得标记通过。其他改动不单独审，由 agy Neon XHigh 完成完整本机验证与自查；第一阶段全部完成后交 **GPT-6.3-Astra（medium）**（astra 6.3 med）整体验收审核。
- **合并**：本机测试通过（需审核的已无阻塞）后，按审过 / 测过的提交合并：`gh pr merge <n> --match-head-commit <SHA> --squash --delete-branch`，再在主工作区 `git pull --ff-only` 同步。
- **质量底线**：任何为提速而影响质量的做法都不用；发现已影响质量的，恢复原做法。
- **额度**：撞到额度上限或限流，不许不查原因就换别的模型接着跑；先查是否有异常消耗，再告诉主人。
- **密钥**：开发测试用模型等配置在本地 `.env.local`（变量名见 `.env.example`），其中密钥永久保留，不删、不提轮换；新工作区需要时从主工作区复制。密钥绝不进代码、种子数据或 Git。
- **语言**：给模型的任务说明可用英文；文档、代码注释、界面文字、PR 正文和给主人的汇报一律用简体中文。
- **前端技能**：用到哪个加载哪个（jakubkrehel `better-*`、HeroUI、react-aria、TanStack Intent 等），不强制全部加载；有可见界面改动时，提 PR 前跑一次 `/interface-review` 并写进 PR。

## Agent skills

### Issue tracker

工单放在本仓库的 GitHub Issues，用 `gh` CLI 操作。See `docs/agents/issue-tracker.md`.

### Triage labels

使用默认五个标签：needs-triage、needs-info、ready-for-agent、ready-for-human、wontfix。See `docs/agents/triage-labels.md`.

### Domain docs

single-context：根目录 `GLOSSARY.md` + `docs/adr/`。See `docs/agents/domain.md`.
