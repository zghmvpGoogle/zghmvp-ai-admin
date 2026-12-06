"""公告模块 AI 工具占位说明。

按 #114 / #116 签定规格：
- `announcement_update_draft` 工具随 S6 注册表落地时注册，直接复用本模块 `service.save_draft` 与草稿乐观锁；
- 本切片（S5B）不注册任何 AI 工具。
"""
