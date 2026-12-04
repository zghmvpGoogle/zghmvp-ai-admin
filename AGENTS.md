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
- 当前只开发 v1，范围见两份方案的“实施路线”；v2 及以后的功能不要提前实现，但按方案预留扩展点。
- 方案没写清楚的产品细节先提问，不要自行发挥。
- 开发测试用模型的配置在本地 `.env.local`（不入库，变量名见 `.env.example`）。不要把密钥写进代码、种子数据或提交到 Git。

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
