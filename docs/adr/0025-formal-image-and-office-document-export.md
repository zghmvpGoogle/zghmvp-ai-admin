# 静态图（PNG/SVG）与正式办公文档（PDF/Word/PPT）后端导出方案（BL-030）

已签定（2026-12-18）。负责人已正式批准 **BL-030 方案 A1**，并已先在隔离环境完成 Python 3.15 依赖兼容、离线无头 Chromium 三层防 SSRF 正反对照、中文排版与五种格式产物结构验证后进入实施。

## 一、背景与前提约束

1. 既有分析导出已覆盖 7 类数据/轻文档格式（`xlsx` / `csv` / `json` / `parquet` / `html` / `md` / `canvas_json`），静态报告快照导出覆盖 3 类格式（`html` / `md` / `json`），但缺少可用于汇报与归档的静态图（`svg` / `png`）与正式可编辑办公文档（`pdf` / `docx` / `pptx`）。
2. 严守 [ADR 0004](0004-formal-export-generated-by-backend.md)、[ADR 0014](0014-v1-product-details-and-runtime-parameters.md)、[ADR 0018](0018-v3-analytics-scope-privacy-and-suppression.md) 与 [ADR 0024](0024-external-data-analysis-refactor.md)：
   - 所有正式导出文件一律由后端按当前调用者实时权限生成、入库受控文件空间（画布节点导出）并写入放行/拒绝审计，**禁止在浏览器端生成正式导出文件或以改后缀伪造办公文档**；
   - 小样本保护触发（`suppressed=True`）时，五种新增格式均严禁绘图或输出原始业务数值，仅展示规范「—」占位与保护声明；
   - 画布节点导出下载前继续执行逐来源实时权限、字段策略与行级范围复核；静态报告导出继续校验报告及全部来源、受控图片 SHA-256 完整性并先落审计再交付字节。

## 二、签定技术方案（方案 A1）

| 导出格式 | 适用入口 | 签定实现与批准依赖 |
|---|---|---|
| **SVG（`.svg`）** | 画布节点导出 | 纯 Python 标准库 XML 模板渲染（`xml.sax.saxutils.escape` 严格转义防 XSS，零新增依赖），内置中文字体栈、水印层与数据摘要/图表可视化。 |
| **PNG（`.png`）** | 画布节点导出 | 后端将确定性 SVG/语义 HTML 经严格 CSP 封装后提交至**独立无外网只读 Chromium 渲染服务**（`deploy/renderer/`），输出高分位图（DPR=2）并校验 `\x89PNG` 魔数。 |
| **PDF（`.pdf`）** | 画布节点导出、静态报告快照导出 | 后端复用语义 HTML 模板（含品牌页眉、受控内嵌图片、数据表、指标摘要、图块内嵌 SVG、人工手填隔离警示、水印与完整复核依据）提交至独立无外网只读 `renderer` 服务，经 `Page.printToPDF` 生成矢量分页 PDF 并校验 `%PDF-` 头部。 |
| **Word（`.docx`）** | 画布节点导出、静态报告快照导出 | 批准引入 `python-docx==1.2.0` + `lxml==6.2.1` + `pillow==13.0.0`（Python 3.15 全平台预编译 wheel），生成真实可编辑 OOXML 文档（含中文字体设置、水印页眉、受控图片/图表插图、数据表与复核依据表，清洗 XML 1.0 非法控制字符，严禁宏/VBA 与外部 OLE 链接）。 |
| **PowerPoint（`.pptx`）** | 画布节点导出、静态报告快照导出 | 批准引入 `python-pptx==1.0.2`（传递依赖 `xlsxwriter==3.3.6`）+ `lxml` + `pillow`，按 16:9 版式编排封面、品牌色与水印、图表/图片页、核心指标与表格页、认识论结论与人工手填隔离页及末页复核依据。 |

## 三、生产隔离边界与安全红线

1. **独立无外网只读 `renderer` Sidecar 与专属隔离网络（生产强制）**：
   - `deploy/compose.yaml` 新增专属内部网络 `render`（`internal: true`）与独立 `renderer` 服务（`deploy/renderer/Dockerfile` 基于 Debian Bookworm 预装 `chromium` 与 `fonts-noto-cjk`）；
   - **`renderer` 仅加入 `render` 网络**，与数据库（`postgres`）、出网代理（`egress`）、网关（`nginx`）、监控（`glitchtip`）和运维（`ops`）完全网络隔离；仅 `web` 与 `worker` 同时接入 `render` 网络并通过 `RENDERER_SERVICE_URL=http://renderer:8090` 调用；
   - `renderer` 不挂载任何密钥或持久化数据卷，开启 `read_only: true`、`cap_drop: [ALL]`、`no-new-privileges:true` 与内存上限；
   - **生产环境（`APP_ENV=production`）严格禁止在 `web` / `worker` 业务进程内直接启动 Chromium**，未配置合法内部 `RENDERER_SERVICE_URL` 时立即 Fail-Fast 拒绝；仅在 `development` / `test` 环境未指定 `RENDERER_SERVICE_URL` 时允许拉起本机独立临时无头 Chrome 子进程以支撑自动化测试。
2. **四层独立防 SSRF / 禁脚本与资源上限**：
   - 第 1 层：渲染 HTML 强制携带严格 CSP（`default-src 'none'; img-src data:; style-src 'unsafe-inline'; font-src data:; script-src 'none'; object-src 'none'; frame-src 'none'; connect-src 'none';`），所有图片仅允许后端已验 SHA-256 的位图 `data:` URI；
   - 第 2 层：通过 CDP 显式下发 `Emulation.setScriptExecutionDisabled(true)` 从引擎侧禁用脚本执行；
   - 第 3 层：通过 CDP 启用 `Fetch.enable`，拦截并拒绝一切非 `about:blank` / `data:image/*` / `data:font/*` 的外部资源请求；
   - 第 4 层：启动参数强制 `--proxy-server=http://127.0.0.1:1 --proxy-bypass-list=<-loopback> --disable-background-networking --disable-extensions`，阻断包括 `127.0.0.1` 与云元数据地址在内的一切直连；
   - 并发与超时守卫：限制单次 HTML 输入大小（8 MiB）、输出字节上限（20 MiB）、渲染并发信号量与硬超时（30 秒），每次任务使用独立临时 `--user-data-dir`，结束或超时立即对独立进程组执行 `SIGKILL` 并清理临时目录，确保零僵尸进程与零文件残留。
3. **数据库前向迁移**：
   - 租户库迁移 `ade912340028` 扩展 `analysis_exports.ck_analysis_exports_export_format` 检查约束至 12 种格式，降级时若存量行含新格式显式拒绝降级以防静默丢数据。
