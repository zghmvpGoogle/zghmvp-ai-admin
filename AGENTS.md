# AGENTS.md

数据分析后台（v1 通用后台管理平台）。不同 AI 工具共用这一套规则；`CLAUDE.md` 引用本文件。

## 开发前必读

- 先读 `docs/architecture/` 下的两份方案，它们是开发的唯一依据：
  - `docs/architecture/数据分析后台前端技术架构方案.md`
  - `docs/architecture/数据分析后台后端技术架构方案.md`
- 两份方案中“AI 辅助开发”一节的 AGENTS.md 规则（前端“UI 开发规则”与文档索引、后端“后端开发规则”）必须遵守。这些规则已原样写进 `frontend/AGENTS.md` 和 `backend/AGENTS.md`。
- 前后端各有自己的规则文件，改哪边的代码先读哪边：
  - `frontend/AGENTS.md`：方案中的“UI 开发规则”与文档索引，以及 TanStack Intent 的技能加载说明。
  - `backend/AGENTS.md`：方案中的“后端开发规则”。
- 项目级 MCP（Claude Code 读 `.mcp.json`，Codex 读 `.codex/config.toml`，Grok 读 `.grok/config.toml`，Antigravity 读 `.agents/mcp_config.json`）和技能（统一放在 `.agents/skills/`，供 Codex / Grok / Antigravity 直接读取，`.claude/skills/` 为指向它的相对链接供 Claude Code 读取）的清单、版本、启动方式与更新方法见 `docs/agents/dev-environment.md`。
- 当前处于 v2 开发阶段（含并入的 v1 尾批服务账号、季度权限复核、分片续传与 v2 考核业务），范围见两份方案的“实施路线”；v3-v4 的功能只保留扩展点，不得提前实现。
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

使用 mattpocock skills：

1. `/grill-with-docs`：对需求和方案逐条追问，沉淀术语到 `GLOSSARY.md`、决策到 `docs/adr/`。
2. `/to-spec`：把讨论结果写成规格。
3. `/to-tickets`：把规格拆成 GitHub Issues。
4. `/implement`：按工单实现。

bug 用 `/diagnosing-bugs`。

## Agent skills

### Issue tracker

工单放在本仓库的 GitHub Issues，用 `gh` CLI 操作。See `docs/agents/issue-tracker.md`.

### Triage labels

使用默认五个标签：needs-triage、needs-info、ready-for-agent、ready-for-human、wontfix。See `docs/agents/triage-labels.md`.

### Domain docs

single-context：根目录 `GLOSSARY.md` + `docs/adr/`。See `docs/agents/domain.md`.
