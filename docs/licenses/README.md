# 第三方许可与版权声明

本目录保留随仓库再分发的第三方 Agent 技能与快照资源的上游版权声明与完整许可正文。

| 上游仓库 | 许可 | 锁定提交 / 版本 | 仓库内适用路径 | 原始许可正文 |
| --- | --- | --- | --- | --- |
| `jakubkrehel/skills`（`https://github.com/jakubkrehel/skills`） | MIT | `672ae44ace6aaed65b86cbb1e2fd6fbea0e79578` | `.agents/skills/{better-accessibility,better-colors,better-interface,better-layout,better-motion,better-typography,better-ui,better-writing,break,build-design,explain-interface,interface-review,state-machine,variant}/`（及 `.claude/skills/` 对应软链） | [jakubkrehel-skills.LICENSE](./jakubkrehel-skills.LICENSE) |
| `nextlevelbuilder/ui-ux-pro-max-skill`（`https://github.com/nextlevelbuilder/ui-ux-pro-max-skill`） | MIT | `0cc7527f7ab6308c7049d548f4e12e4ab58c09bb`（技能版本 `2.15.0`） | `.agents/skills/ui-ux-pro-max/`（及 `.claude/skills/ui-ux-pro-max` 软链） | [ui-ux-pro-max-skill.LICENSE](./ui-ux-pro-max-skill.LICENSE) |
| `procrastinate-org/procrastinate`（`https://github.com/procrastinate-org/procrastinate`） | MIT | `3.12.0` | `backend/migrations/platform/sql/procrastinate_3_12_0_schema.sql`（及同目录 `procrastinate_3_12_0_schema.LICENSE`） | [procrastinate-MIT-LICENSE.txt](./procrastinate-MIT-LICENSE.txt) |

> 升级上述任意技能或依赖快照时，须同步核对并更新对应的原始许可文件与锁定版本，详见 [docs/agents/dev-environment.md](../agents/dev-environment.md)。
