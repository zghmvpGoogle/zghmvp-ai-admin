# 数据分析后台

v1 提供多租户通用后台，覆盖组织权限、审批、审计、通知公告、任务与文件和 AI 助手。v3 提供数据源、数据集、统一分析画布和参数化配方，当前已批准启动外部数据分析平台重构第一阶段（[实施总览](docs/architecture/外部数据分析重构/README.md)、[ADR 0024](docs/adr/0024-external-data-analysis-refactor.md)；替代契约落地前，既有部门域、员工与涉人外表保护汇总约束继续生效）。

## 仓库结构

| 目录 | 内容 |
| --- | --- |
| `backend/` | Python + FastAPI 后端，平台库与租户库两套迁移，规则见 `backend/AGENTS.md` |
| `frontend/` | React 19 + HeroUI v3 前端，规则见 `frontend/AGENTS.md`，视觉规范见 `frontend/DESIGN.md` |
| `deploy/` | 生产容器编排、出网白名单与数据库配置 |
| `scripts/` | AI 开发环境脚本（MCP 桥接、技能安装、环境变量注入） |
| `docs/architecture/` | 前后端技术架构方案（见 `docs/architecture/frontend/README.md` 与 `docs/architecture/backend/README.md`）、画布设计记录（`docs/architecture/分析画布与AI.md`）与外部数据分析重构计划（`docs/architecture/外部数据分析重构/README.md`） |
| `docs/adr/` | 架构决策记录 |
| `docs/agents/` | AI 开发环境说明与 mattpocock skills 配置（工单、分拣标签、领域文档） |
| `docs/dev/` | 本地开发环境：运行时版本、开发库初始化与重置、种子与验收命令 |
| `docs/ops/` | 部署、维护窗口升级、恢复演练、高危审批服务器复核命令与 v1 验收清单 |

术语见 `GLOSSARY.md`。

## 开始开发

- 开发规则与流程见 `AGENTS.md`（`CLAUDE.md` 引用它）。
- 运行时版本、本地开发库初始化与重置、种子数据和常用命令见 `docs/dev/本地开发环境.md`。
- 工单放在本仓库 GitHub Issues。

## 注意

- 开发测试模型仅限开发环境。按 `.env.example` 的 `DEV_AI_BASE_URL`、`DEV_AI_API_KEY` 和 `DEV_AI_MODEL` 在本机 `.env.local` 配置并保留，由开发环境脚本录入。密钥不得写入文档、代码、种子数据或提交到 Git。
- 使用 HTTPS，HTTP 仅允许回环地址。测试模型不得处理真实员工数据，自动化测试只使用模拟模型。
