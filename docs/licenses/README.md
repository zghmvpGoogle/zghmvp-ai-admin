# 第三方许可与版权声明

本目录保留随仓库再分发的第三方 Agent 技能与快照资源的上游版权声明与完整许可正文。

| 上游仓库 | 许可 | 锁定提交 / 版本 | 仓库内适用路径 | 原始许可正文 |
| --- | --- | --- | --- | --- |
| `duckdb/duckdb-skills`（`https://github.com/duckdb/duckdb-skills`） | MIT | `44dfbbb414e54187964a2212eae28495f6ae21d9`（插件版本 `0.2.5`） | `.agents/skills/{attach-db,convert-file,duckdb-docs,query,read-file}/`（及 `.claude/skills/` 对应软链） | [duckdb-skills.LICENSE](./duckdb-skills.LICENSE) |
| `jakubkrehel/skills`（`https://github.com/jakubkrehel/skills`） | MIT | `672ae44ace6aaed65b86cbb1e2fd6fbea0e79578` | `.agents/skills/{better-accessibility,better-colors,better-interface,better-layout,better-motion,better-typography,better-ui,better-writing,break,build-design,explain-interface,interface-review,state-machine,variant}/`（及 `.claude/skills/` 对应软链） | [jakubkrehel-skills.LICENSE](./jakubkrehel-skills.LICENSE) |
| `mattpocock/skills`（`https://github.com/mattpocock/skills`） | MIT | `dc4eb4d7e5e8c7a6720fb10d7823984ad11b49bf` | `.agents/skills/{ask-matt,code-review,codebase-design,diagnosing-bugs,domain-modeling,grill-me,grill-with-docs,grilling,handoff,implement,implement-spec,improve-codebase-architecture,pr,prototype,research,retro,setup-matt-pocock-skills,tdd,teach,to-questionnaire,to-spec,to-tickets,triage,wait-what,wayfinder,wizard,writing-for-agents}/`（及 `.claude/skills/` 对应软链） | [mattpocock-skills.LICENSE](./mattpocock-skills.LICENSE) |
| `procrastinate-org/procrastinate`（`https://github.com/procrastinate-org/procrastinate`） | MIT | `3.12.0` | `backend/migrations/platform/sql/procrastinate_3_12_0_schema.sql`（及同目录 `procrastinate_3_12_0_schema.LICENSE`） | [procrastinate-MIT-LICENSE.txt](./procrastinate-MIT-LICENSE.txt) |

> 升级上述任意技能或依赖快照时，须同步核对并更新对应的原始许可文件与锁定版本，详见 [docs/agents/dev-environment.md](../agents/dev-environment.md)。
