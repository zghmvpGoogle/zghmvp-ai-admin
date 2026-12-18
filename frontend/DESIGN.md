---
name: 极客蓝混合品牌主题（Geek Blue Mix）
library: "@heroui/react"
styles: "@heroui/styles"
version: "3.2.8"
modes:
  - brand-light
  - brand-dark
source: "frontend/src/themes/brand/index.css"
---

# 数据分析后台 · 视觉与设计系统规范（DESIGN.md）

本文档是数据分析后台（v1 通用后台管理平台）前端唯一的视觉与交互实现契约。所有页面、通用组件、AI 组件与数据可视化封装都必须遵守本规范；当文档与代码存在差异时，以 `frontend/src/themes/brand/` 下的主题 CSS 与已安装的 `@heroui/styles@3.2.8` 为准。

> **技术栈红线**：视觉风格对齐 Ant Design 5 / Ant Design Pro Mix Layout / Ant Design X，但底层**严格使用 HeroUI v3（`@heroui/react` 3.2.8 + `@heroui/styles` 3.2.8）+ Tailwind CSS v4** 通过语义令牌（`@layer theme`）与 BEM 组件覆写（`@layer components`）实现，**严禁引入 `antd`、shadcn/ui、Radix UI 或任何未批准依赖**。

---

## 1. 主题接入与亮暗模式挂载

### CSS 导入顺序（固定不可调换）

在 `frontend/src/styles/index.css` 中固定按以下顺序引入：

```css
@import 'tailwindcss';
@import '@heroui/styles';
@import '../themes/brand/index.css';
```

### 主题目录结构（遵循 `heroui-theming` 命名主题结构）

```text
frontend/src/themes/brand/
├── index.css                 # 入口：无层导入 utilities.css，按 layer(theme) 导入 variables.css，按 layer(components) 导入 components/index.css
├── utilities.css             # @custom-variant dark（兼容 brand-dark）+ 字体栈与扩展语义令牌 @theme inline 映射
├── variables.css             # brand-light 与 brand-dark 完整 OKLCH 令牌集（含计算令牌与图表色板）
└── components/
    ├── index.css             # 组件覆写汇总
    ├── button.css            # Button / ToggleButton / ButtonGroup / ToggleButtonGroup：32px 高度、6px 圆角（sm 4px / 内接角 0px）、主按钮轻阴影、描边次按钮、AA 实心危险按钮
    ├── card.css              # Card：8px 圆角、1px separator 细边、重申 secondary/tertiary/transparent 变体
    ├── chip.css              # Chip / Tag：4px 微圆角、AntD 5 浅底细边语义色
    ├── field.css             # Input / TextArea / InputGroup / Select / SearchField / NumberField / DateField / Checkbox：32px 高度、6px 输入框圆角、4px 复选框圆角、InputGroup 内嵌单位后缀与防重叠收缩、Select/Autocomplete 右侧箭头预留与单行截断、紧凑步进与日期分段
    ├── overlay.css           # Popover / Select / Dropdown / ComboBox / Autocomplete / DatePicker / DateRangePicker / Calendar / Modal / AlertDialog / Tooltip / Toast / Alert / MenuItem / ListBoxItem：收敛至 6px/8px 微圆角、统一居中弹窗与选中态高亮
    └── navigation.css        # Pagination / Tabs / Table：32px/6px 分页块（sm 28px）与等宽页码、6px 标签页、44px 标准表行、8px 表格白卡与 selected / drop-target 独立状态底色
```

### 根节点激活方式

主题属性**必须挂载在 `<html>` 根节点**（而非内层节点），确保挂载于 `<body>` 的 Portal 浮层（Modal、AlertDialog、Popover、Dropdown、Select、Toast）与派生计算令牌同步生效：

```html
<html lang="zh-CN" data-theme="brand-light">
  <body class="bg-background font-sans text-foreground antialiased">
    <div id="root"></div>
  </body>
</html>
```

- 默认启用亮色主题 `data-theme="brand-light"`；
- 切换暗色主题时将 `<html>` 的 `data-theme` 更新为 `brand-dark`（CSS 会同步切换 `color-scheme: light | dark`，无需在组件里按模式写分支逻辑）。

---

## 2. 视觉定位与基础原则

- **整体气质**：**极客蓝混合（Geek Blue · Mix ProLayout）**——纯白工作区与白卡、高对比极客蓝主强调、克制的微圆角与清晰信息层级，天然承载「平台管理 + 租户工作台」双工作区与多租户切换。
- **语义优先**：业务代码**只允许使用语义类**（`bg-background`、`bg-surface`、`text-foreground`、`text-muted`、`border-separator`、`bg-accent`、`bg-accent-soft` 等），严禁写死 hex/rgb/oklch 任意色值类名（ESLint `better-tailwindcss/no-restricted-classes` 已强制拦截）。
- **中文本地化**：全站界面文字采用简体中文；字体使用系统中文无衬线栈（`-apple-system, BlinkMacSystemFont, "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif`），**不引入大型中文网络字体**；日期、千分位、百分比与大数统一调用 `lib/format.ts`（`zh-CN` / `Asia/Shanghai`），列表数字、指标值、分页总数、金额与比例**必须添加 `tabular-nums`**。
- **纯白表面**：顶栏、侧栏、卡片、表格、弹窗等容器一律纯白 `bg-surface`（亮色 `#FFFFFF`），不得换成带灰调的底色；工作区 `bg-background` 同为纯白，浅灰只用于表头、悬停等次级层级。
- **身份展示红线**：系统采用纯账号密码登录，顶栏身份区仅展示用户头像、姓名与角色标签（如「租户管理员」）。

---

## 3. 色彩与语义令牌（100% sRGB OKLCH）

所有颜色均定义在 `frontend/src/themes/brand/variables.css`，全部处于 100% sRGB 色域内，且文本与背景组合均满足 **WCAG 2.2 AA（≥ 4.5:1）**。

### 3.1 画布、容器与中性层级

| 语义角色 | Tailwind 工具类 | CSS 变量 | 亮色（`brand-light`） | 暗色（`brand-dark`） | 用途 |
| --- | --- | --- | --- | --- | --- |
| 画布背景 | `bg-background` | `--background` | `oklch(1 0 0)` (`#FFFFFF`) | `oklch(0.1448 0 0)` (`#0A0A0A`) | 全局工作区底层画布 |
| 主文字 | `text-foreground` | `--foreground` | `oklch(0.18 0 0)` | `oklch(0.93 0 0)` | 标题、正文、表行主文字（亮 18.81:1 / 暗 14.99:1） |
| 次级文字 | `text-muted` | `--muted` | `oklch(0.47 0 0)` | `oklch(0.71 0 0)` | 辅助说明、占位符、次级图标（亮 6.83:1 / 暗 7.16:1） |
| 主容器表面 | `bg-surface` | `--surface` | `oklch(1 0 0)` (`#FFFFFF`) | `oklch(0.1913 0 0)` (`#141414`) | 顶栏、侧栏、白底卡片、表格卡片、AI 面板 |
| 次级表面 | `bg-surface-secondary` | `--surface-secondary` | `oklch(0.9851 0 0)` (`#FAFAFA`) | `oklch(0.2393 0 0)` (`#1F1F1F`) | 表头背景、表行悬停、浅灰内嵌块 |
| 三级表面 | `bg-surface-tertiary` | `--surface-tertiary` | `oklch(0.9702 0 0)` (`#F5F5F5`) | `oklch(0.2686 0 0)` (`#262626`) | 嵌套低强调区、骨架屏底色 |
| 浮层表面 | `bg-overlay` | `--overlay` | `oklch(1 0 0)` (`#FFFFFF`) | `oklch(0.2393 0 0)` (`#1F1F1F`) | Modal、Popover、Dropdown、Select 列表、Tooltip |
| 遮罩层 | `bg-backdrop` | `--backdrop` | `oklch(0 0 0 / 0.45)` | `oklch(0 0 0 / 0.6)` | Modal / AlertDialog 背景遮罩 |
| 中性填充 | `bg-default` | `--default` | `oklch(0.9551 0 0)` (`#F0F0F0`) | `oklch(0.2686 0 0)` (`#262626`) | 悬停底色、Tabs 轨道、中性控件背景 |
| 控件边框 | `border-border` | `--border` / `--field-border` | `oklch(0.64 0 0)` (`#8C8C8C`) | `oklch(0.53 0 0)` (`#6C6C6C`) | 输入框、选择框、复选框、描边按钮、中性 Tag 边框（满足 WCAG 1.4.11：亮 3.36:1 / 暗 3.49:1） |
| 分隔线 | `border-separator` | `--separator` | `oklch(0.9551 0 0)` (`#F0F0F0`) | `oklch(0.2686 0 0)` (`#262626`) | 装饰性卡片外框细边、表格行分隔线、表头列间竖线 |

### 3.2 品牌极客蓝与状态语义色

| 语义角色 | Tailwind 工具类 | CSS 变量 | 亮色（`brand-light`） | 暗色（`brand-dark`） | 对比度与用途 |
| --- | --- | --- | --- | --- | --- |
| 品牌主色 | `bg-accent text-accent-foreground` | `--accent` / `--accent-foreground` | `oklch(0.5218 0.2301 266.85)` (`#2F54EB`) / `var(--snow)` | `oklch(0.5423 0.2118 267.88)` (`#3C5EE8`) / `var(--snow)` | 主按钮、选中开关/复选框、聚焦环（亮 5.71:1 / 暗 5.17:1） |
| 品牌浅底高亮 | `bg-accent-soft text-accent-soft-foreground` | `--accent-soft` / `--accent-soft-foreground` | `oklch(0.9693 0.0144 264.5)` (`#F0F5FF`) / `oklch(0.5218 0.2301 266.85)` | `oklch(0.2077 0.038 275.77)` (`#131629`) / `oklch(0.7357 0.1357 268.13)` (`#85A5FF`) | 导航选中项、信息类 Tag、表格链接（亮 5.35:1 / 暗 7.51:1） |
| 链接文字 | `text-link` | `--link` | `var(--accent)` | `var(--accent-soft-foreground)` | 表格操作链接、面包屑、文字链接（亮 5.85:1 / 暗 7.74:1） |
| 成功（实色） | `bg-success text-success-foreground` | `--success` / `--success-foreground` | `oklch(0.7256 0.2182 138.49)` (`#52C41A`) / `var(--eclipse)` | `oklch(0.654 0.1937 138.26)` (`#49AA19`) / `var(--eclipse)` | 状态小圆点、进度完成、图形标识 |
| 成功（软态） | `bg-success-soft text-success-soft-foreground` | `--success-soft` / `--success-soft-foreground` | `oklch(0.9884 0.0254 128.75)` (`#F6FFED`) / `oklch(0.5022 0.1597 140.04)` (`#237804`) | `oklch(0.2385 0.0362 138.53)` (`#162312`) / `oklch(0.7739 0.2017 136.45)` (`#73D13D`) | 成功 Tag、状态文字（亮 5.44:1 / 暗 8.51:1） |
| 警告（实色） | `bg-warning text-warning-foreground` | `--warning` / `--warning-foreground` | `oklch(0.8016 0.1651 76)` (`#FAAD14`) / `var(--eclipse)` | `oklch(0.7201 0.147 76.41)` (`#D89614`) / `var(--eclipse)` | 告警圆点、注意图标 |
| 警告（软态） | `bg-warning-soft text-warning-soft-foreground` | `--warning-soft` / `--warning-soft-foreground` | `oklch(0.9856 0.0278 98.05)` (`#FFFBE6`) / `oklch(0.526 0.119 64.01)` (`#995900`) | `oklch(0.255 0.0311 78.43)` (`#2B2111`) / `oklch(0.8537 0.1572 84.13)` (`#FFC53D`) | 警告 Tag、告警说明文字（亮 5.34:1 / 暗 10.02:1） |
| 危险（实色） | `bg-danger text-danger-foreground` | `--danger` / `--danger-foreground` | `oklch(0.56 0.215 25.5)` (`#D61B28`) / `var(--snow)` | `oklch(0.7 0.185 24)` (`#FC6663`) / `var(--eclipse)` | 错误文案（`FieldError` / 无效 `Label`）、实心 danger `Chip` 与校验框（亮 5.20:1 / 5.07:1；暗 6.34:1 / 6.48:1）；实心危险按钮读取 `--brand-danger-solid` + `--snow`（亮 5.07:1 / 暗 4.85:1） |
| 危险（软态） | `bg-danger-soft text-danger-soft-foreground` | `--danger-soft` / `--danger-soft-foreground` | `oklch(0.9708 0.0143 28.01)` (`#FFF2F0`) / `oklch(0.5434 0.2132 25.86)` (`#CF1322`) | `oklch(0.2189 0.0398 12.97)` (`#2A1215`) / `oklch(0.7309 0.1655 23.3)` (`#FF7875`) | 危险 Tag、错误提示文案（亮 5.10:1 / 暗 6.85:1） |

### 3.3 品牌扩展语义令牌（`utilities.css` 已映射为 Tailwind 工具类）

| Tailwind 工具类 | CSS 变量 | 用途 |
| --- | --- | --- |
| `border-accent-border` | `--brand-accent-border` | 信息/极客蓝软态 Tag 细边框 |
| `border-success-border` | `--brand-success-border` | 成功软态 Tag 细边框 |
| `border-warning-border` | `--brand-warning-border` | 警告软态 Tag 细边框 |
| `border-danger-border` | `--brand-danger-border` | 危险软态 Tag 细边框 |
| `bg-ai-user` / `border-ai-user-border` | `--brand-ai-user-bg` / `--brand-ai-user-border` | Ant Design X 风格 AI 助手用户消息气泡 |
| `bg-chart-1` … `bg-chart-8` | `--chart-1` … `--chart-8` | 图表 8 分类色板（与极客蓝主色协调，亮暗自动切换） |

---

## 4. 微圆角红线与阴影规则

### 4.1 严格微圆角体系（Shapes）

本项目执行 Ant Design 5 微圆角体系，基准令牌固定为 `--radius: 0.5rem`（8px）与 `--field-radius: 0.375rem`（6px）：

| 档位 | Tailwind 工具类 / 变量 | 尺寸 | 适用组件 |
| --- | --- | --- | --- |
| XS | `rounded-xs` | `2px` | 极小角标、色块图例、迷你进度条 |
| SM | `rounded-sm` | `4px` | Chip / Tag、Checkbox、小号按钮（`.button--sm`）、表格脱敏标签 |
| Base | `rounded-md` / `rounded-field` | `6px` | 标准按钮、输入框、选择框、搜索框、菜单项、分页块、Tooltip、Tabs 选中项 |
| LG | `rounded-lg` | `8px` | Card、QueryFilter 白卡、ProTable 容器、Statistic 卡片、AI 确认卡、Popover、Modal、Alert、Toast |

> **圆角禁令（红线）**：
> - 业务组件**严禁**使用 `10px+` 大圆角（`rounded-xl`、`rounded-2xl`、`rounded-3xl`、`rounded-4xl`）；
> - **严禁**使用药丸胶囊按钮与胶囊 Tag；`rounded-full` **仅限** 6px 状态小圆点、Switch 开关与圆形 Avatar 头像。

### 4.2 阴影与表单描边规则

- **卡片轻投影（`shadow-surface`）**：亮色采用 AntD 5 三层轻投影（`--surface-shadow`），暗色为 `0 0 0 0 transparent` 并以 `1px solid var(--separator)` 维持容器边界。
- **浮层投影（`shadow-overlay`）**：亮色为柔和多层扩散投影，暗色为内发光细边 + 深阴影。
- **表单描边与零阴影**：必须成对声明 `--field-border-width: 1px` 与 `--field-border: var(--border)`，且 `--field-shadow` 设为 `0 0 0 0 transparent`。
- **关键红线**：所有阴影令牌**禁止写 `none`**，无阴影一律写 `0 0 0 0 transparent`，避免破坏 Tailwind 的 `box-shadow` 组合变量导致键盘焦点环丢失。

---

## 5. Mix ProLayout 混合通栏布局与密度规范

### 5.1 全局页面骨架

```text
┌──────────────────────────────────────────────────────────────────────────────┐
│  52px 全宽纯白通栏顶栏（bg-surface + border-b border-separator）             │
│  [品牌标识] [租户切换器] [租户工作台 | 平台管理]   [全局搜索] [通知] [主题] [用户+角色] │
├──────────────┬──────────────────────────────────────────────────┬────────────┤
│ 204px 侧栏   │  纯白工作区（bg-background，p-4，gap-3）       │ 328px AI   │
│ bg-surface   │  ┌────────┐ ┌────────┐ ┌────────┐ ┌────────┐     │ 助手侧栏   │
│ 可折叠至56px │  │Stat 1  │ │Stat 2  │ │Stat 3  │ │Stat 4  │     │ bg-surface │
│ 菜单项 40px  │  └────────┘ └────────┘ └────────┘ └────────┘     │ 可收起     │
│ 选中项6px圆角│  ┌──────────────────────────────────────────┐    │            │
│ bg-accent-   │  │ QueryFilter 独立白卡（8px 圆角）          │    │ 语境+脱敏  │
│ soft         │  └──────────────────────────────────────────┘    │ 对话流     │
│              │  ┌──────────────────────────────────────────┐    │ ThoughtChn │
│              │  │ ProTable 独立白卡（8px 圆角）             │    │ 确认卡8px  │
│              │  └──────────────────────────────────────────┘    │ Sender输入 │
└──────────────┴──────────────────────────────────────────────────┴────────────┘
```

### 5.2 全站界面密度

按 [ADR 0028](../docs/adr/0028-interface-density.md) 执行。下文固定尺寸描述标准模式。尺寸入口为 `src/themes/brand/density.css`，表格行高由 `ProTable` 统一维护。

| 桌面场景 | 表单和常规按钮 | 小号控件 | 文字 / 图标 | 间距 / 圆角 | 表格行高 |
| --- | --- | --- | --- | --- | --- |
| 标准 | 32px | 28px | 14px / 16px | 8px / 6px | 44px |
| 紧凑 | 26px | 24px | 12px / 14px | 4px / 4px | 34px |

账号菜单可选择自动、标准或紧凑。自动模式在画布、AI 助手、仪表盘工作区使用紧凑布局，其余默认标准。工作区根元素使用 `data-ui-workbench`，定高工具栏内的页签使用 `data-ui-toolbar-tabs`。窄屏和触摸设备优先使用 36px 常规及 32px 小号控件。表格手动设置、画布节点信息量和缩放各自独立。避免在业务组件内覆盖通用控件的高度和最小高度。

#### 标准密度参数

| 维度 | 规范值 | 说明 |
| --- | --- | --- |
| 顶栏高度 | `52px`（`h-[52px]`） | 全宽通栏，固定置顶，承载品牌、租户切换、双工作区切换、全局搜索、通知、主题、身份区 |
| 侧栏宽度 | `204px`（折叠 `56px`） | 位于顶栏下方，纯白底色 + 右侧 `1px border-separator`；采用 `SidebarTreeMenu` 二级可折叠树形分组菜单（分组头 `36px`、子项 `32px`、`rounded-md` 6px、缩进树线 `border-l border-separator`，默认仅展开当前路由所属分组；折叠态通过分组图标 Popover 展示子菜单）。小于 640px 时使用居中弹窗展示同一棵导航树，选择页面后关闭，不占用内容宽度 |
| AI 助手侧栏 | `328px`（可收起） | 1280px 起位于工作区右侧，纯白底色 + 左侧 `1px border-separator`。更窄时使用居中弹窗，消息区独立滚动 |
| 工作区内边距 / 卡片间距 | `16px`（小于 640px 时为 `12px`） / `12px`（`gap-3`） | 保持顶部 Statistic + QueryFilter + ProTable 一屏完整可见 |
| 标准控件高度 | `32px`（`--ui-control`） | 按钮、输入框、选择框、分页块统一 32px；小号按钮 `28px` |
| 表头 / 表行高度 | 表头 `40px` / 标准行 `44px` | 密度切换支持：宽松（52px）、默认（44px）、紧凑（34px） |
| 字号阶梯 | 页面标题 `16px` / 正文 `14px` / 表格与表头 `13px` / Tag 与辅助 `12px` | 正文行高 `1.57`，数字一律 `tabular-nums` |

---

## 6. 核心业务范式（ProTable / Statistic / QueryFilter）

### 6.1 顶部 4 列 Statistic 统计条

- 位于工作区最上方，采用 4 列等宽网格（`grid-cols-1 sm:grid-cols-2 xl:grid-cols-4 gap-3`）；
- 每张白卡使用 HeroUI `<Card>`（8px 圆角 + `1px border-separator`），内含指标名称（12px `text-muted`）、大号数值（22–24px `font-semibold tabular-nums text-foreground`）与环比趋势（语义绿/红文字）；
- 分析汇总结果由后端计算返回，前端仅格式化展示（`lib/format.ts`）。

### 6.2 独立 QueryFilter 筛选白卡

- 独立于表格的 `<Card>` 容器，单行横排高频筛选项（`Input`、`ProSelect`、`ProDateTimePicker` 统一 `32px` 高度与 `14px` 正文字号，标签与输入框紧凑对齐），支持超出项折叠展开；
- 右侧放置「查询」（`variant="primary"`）、「重置」（`variant="outline"`）、「展开/收起」（`variant="ghost"`）与 `<AiFilter>` 自然语言筛选入口，按钮统一 `32px` 标准密度（默认 `md`，不在筛选栏或列表主工具栏混用 `size="sm"`）。

### 6.3 ProTable 黄金范式（TanStack Table + TanStack Virtual）

所有列表页优先复用 `components/common/` 封装，视觉结构严格遵循：

1. **工具栏**：左侧「表格标题 + 总记录数（`tabular-nums`）」，右侧「主操作按钮 + 次操作按钮 + 刷新 / 密度切换 / 列设置三联图标按钮」；存在批量勾选时，在工具栏下方展示 `bg-accent-soft` + `border-accent-border` 批量操作提示条。
2. **表头**：`bg-surface-secondary`（亮 `#FAFAFA` / 暗 `#1F1F1F`），`13px font-semibold text-foreground`，列间保留 **`1px × 16px` 经典细竖线**（HeroUI `.table__column::after` 已内置，自建 TanStack Table 同样保留）。
3. **表行与单元格**：标准行高 `44px`，行底 `1px border-separator`（使用 `border-separate border-spacing-0` 确保固定列边框无亚像素渗漏），普通行悬停 `bg-surface-secondary`（不覆盖选中行 `bg-accent-soft` 与拖放目标 `bg-accent-soft-hover` 状态底色）；状态列使用 **`6px` 实心圆点（`rounded-full`）+ 状态文案**；脱敏策略/角色/权限标签使用 **`4px` 微圆角 `<Chip variant="soft">`**；短字段（状态、时间、编码、数字、手机号、单行标签组）统一 `whitespace-nowrap`，长文本列（备注、原因、摘要、目标说明）设置合理 `min-w-[...]` + `max-w-[...]` + `truncate` 并提供 `title` 悬停完整值，避免单元格垂直挤压撑高表行。
4. **操作列右侧固定与单行横排规范（Sticky-Right Actions）**：
   - 全站所有含「操作」列的数据表格（`ProTable` 及自定义表如 `DictionaryItemsTable`）一律将操作列固定在表格右侧（`ProTable` 支持 `fixed?: 'left' | 'right' | false`，`id === 'actions'` 默认 `fixed: 'right'`，业务列显式声明 `fixed: 'right'`）；
   - 操作列内按钮容器严禁 `flex-wrap`，统一采用 `inline-flex flex-nowrap items-center whitespace-nowrap`。`ProRowActions` 在宽度小于 32rem 的表格容器内使用 `gap-1` 和按钮 `px-1`，其余使用 `gap-1.5` 和按钮 `px-2`，单个按钮使用 `shrink-0 whitespace-nowrap` 与 `text-link` / `text-danger`，确保可见操作始终单行排布，不换行撑高表行。
   - 窄屏下固定操作列遮挡数据时，沿用用户管理的「详情 + 更多」模式。视口宽度小于 `40rem` 且该行有三项及以上操作时，保留「详情」，其余已授权操作按原顺序收入 HeroUI `Dropdown` 的「更多」菜单。危险操作保留危险色和原有居中确认弹窗。只有一到两项时直接显示。固定列仍靠右且单行排布。
   - 固定列表头（`sticky right-0 z-20`）与固定列单元格（`sticky right-0 z-10`）在亮暗双模式下必须使用 **100% 不透明语义背景色**（表头 `bg-surface-secondary`，普通行 `bg-surface` + `group-hover/tr:bg-surface-secondary`，选中行 `bg-accent-soft`，危险行 `bg-danger-soft`，停用行 `bg-surface-tertiary`），严禁半透明背景防止底层滚动内容透出；
   - 操作列宽度按该表最多可同时出现的按钮数单行完整显示来设定，不得截断、省略或挤压按钮文字；
   - 表格空状态相对于横向滚动容器的可视区域居中，横向滚动时提示保持可见；
   - 表格横向滚动容器通过 `useTableScrollPing` 实时维护 `data-ping-left` / `data-ping-right`；仅当右侧仍存在未滚到的横向溢出（`data-ping-right="true"`）时，在固定列左侧边缘呈现 `1px var(--separator)` 细分隔线与 Ant Design 5 风格柔和方向投影（`--brand-table-sticky-shadow`），滚动至最右或无横向溢出时自动隐去。
5. **分页器**：位于表格白卡底部，完整展示「共 N 条」、`32px` 每页条数选择器（`ProSelect`、`tabular-nums`）与 `32px` 页码块（`6px` 圆角、静止态 `1px border-border bg-surface text-foreground` 与左侧条数选择器边框重量一致、禁用态弱化为 `border-separator`、`tabular-nums`，悬停与当前页 `border-accent text-link bg-surface`）；全部列表默认服务端分页。
6. **嵌入式变体（`chrome="embedded"`）**：用于分析画布底部结果区等已有外层单行标题栏的场景，去掉独立的 `<Card>` 外框、外阴影与卡片标题栏（密度与列设置由外层单行头承接），直接呈现吸顶表头与紧凑数据行，避免多层嵌套标题挤压数据可视空间。

### 6.5 表单控件与内嵌单位规范（ProSelect / InputGroup）

- **下拉选择防重叠与高度统一**：`ProSelect` 触发器通过 `pe-8`（`md`）/ `pe-7`（`sm`）与 `field.css` 的 `.select__trigger:has(.select__indicator)` 固定为绝对定位箭头预留末端空间，`Select.Value` 使用 `min-w-0 flex-1 truncate` 仅回显纯文本 `label`（附 `title` 悬停提示），长选项与 `clearable` 清除按钮共存时互不重叠。业务表单与弹窗内的 `ProSelect` 默认统一 `32px`（`md`），不随意降为 `size="sm"`（`AnalysisChatPanel` 对话顶栏会话历史下拉 `28px` 为紧凑对话头合理特例）。
- **数值项内嵌单位后缀**：凡带计量单位的数值输入字段（含系统参数、套餐资源配额、公告最短阅读时间、平台 AI 模型输入/输出单价等），标签文本不再用括号重复写单位，一律使用 HeroUI `<InputGroup>` + `<InputGroup.Input className="min-w-0 flex-1 tabular-nums" />` + `<InputGroup.Suffix className="shrink-0 bg-surface-secondary px-2.5 text-xs whitespace-nowrap text-muted select-none">{unit}</InputGroup.Suffix>`，禁止将单位 `<span>` 拆在输入框外部；输入区域随单位宽度自动收缩，长输入绝不覆盖单位。
- **带前缀搜索图标**：带前置搜索图标的输入框统一使用 `<InputGroup>` + `<InputGroup.Prefix className="border-e-0 pe-0">` + `<InputGroup.Input>`，避免手写 `absolute` + `pl-8` 定位。
- **单选组排布**：`ProRadioGroup` 遵循 HeroUI v3 组合结构（`<Radio.Control>` 位于 `<Radio.Content>` 内部与 `<Label>` 横向同行，`<Description>` 位于 `<Radio.Content>` 外部作同级子节点并左缩进与标签对齐），确保单选圆点始终位于标签左侧、首行视觉居中，绝不纵向浮在文字正上方。

### 6.4 全站弹窗统一居中规范（禁止侧边抽屉弹窗）

全站所有按钮触发的业务浮层（新建/编辑表单、详情面板、开通进度、审计明细、高危审批、权限溯源、字典维护、个人资料编辑、导出与二次确认弹窗）**一律采用水平与垂直双向居中的 `Modal` / `AlertDialog`**，**严禁使用左右侧边贴靠或 `100vh` 全高窄条抽屉（`Drawer`）**（注：左侧 `SidebarTreeMenu` 导航栏、右侧 `328px` `AiAssistantSidebar` 以及 ADR 0023 签定的分析画布编辑器右侧持久化上下文列〔属性/AI/问题〕属于持久化布局框架列，非业务弹窗）：

1. **容器定位**：统一使用 `<Modal.Container placement="center">`（或 `<AlertDialog.Container placement="center">`），外层保留 `16px`（移动端 `p-4`）/ `24px`（桌面端 `sm:p-6`）呼吸边距。
2. **四档标准宽度阶梯**（在窄屏下自适应 `w-full`，桌面端按复杂度锁定上限）：
   - **`sm`（`w-full max-w-[480px]`）**：二次确认、重置/临时密码、状态切换与简短操作提示；
   - **`md`（`w-full max-w-[600px]`）**：标准单列表单与紧凑配置弹窗（如部门表单、字典类型/字典项、编辑个人资料、平台 AI 模型表单）；
   - **`lg`（`w-full max-w-[760px]`）**：多字段双列表单与富详情弹窗（如新建/编辑员工、员工详情、开通租户向导、6 步开通进度、审计明细、高危审批详情、用户组详情、权限委托、权限模板、排障限时授权、提示词查阅）；
   - **`xl`（`w-full max-w-[880px]`）**：复杂权限树、矩阵与多域溯源弹窗（如角色表单与权限矩阵、功能套餐表单、有效权限溯源）。
3. **限高与内部滚动**：对话框高度严格限制为 `max-h-[min(85dvh,840px)] flex flex-col overflow-hidden rounded-lg`，严禁撑满 `100vh` / `h-full`；头部（`Modal.Header`，`shrink-0`）与底部操作栏（`Modal.Footer`，`shrink-0`）固定，正文区（`Modal.Body`，`min-h-0 flex-1 overflow-y-auto overscroll-contain`）独立纵向滚动。
4. **底栏与表单操作按钮高度统一**：全站所有 `Modal.Footer`、`AlertDialog.Footer` 的操作按钮（取消、确认、保存、创建、关闭、测试连接等）以及卡片头部/表单内与 `32px` 控件并排的操作按钮，一律使用默认 `32px`（`md`）尺寸，禁止混用 `size="sm"`（标准 28px，紧凑 24px）；`size="sm"` 仅保留给表格行内紧凑操作、顶栏按钮、浮层内部辅助按钮、富文本 28px 工具条等合理紧凑场景。

---

## 7. Ant Design X 风格 AI 助手与页面内 AI 组件

- **全局 AI 助手侧栏**：位于右侧，宽 `328px`，纯白 `bg-surface`，支持随时展开/收起；
  - **顶部语境与脱敏提示条**：以 `bg-surface-secondary` + `border-b border-separator` 展示当前页面上下文（如所在路由、选中记录数）及「已按可外发字段清单自动脱敏」提示；
  - **用户气泡**：使用 `bg-ai-user border border-ai-user-border text-foreground rounded-lg`（浅极客蓝底 + 深字，亮 15.45:1 / 暗 13.40:1）；
  - **ThoughtChain 思考与工具步骤条**：默认可折叠，展示只读工具调用名称、状态圆点（运行中/已完成/失败）与耗时，结果使用精简表格或键值摘要呈现；
  - **8px 白底一次性确认凭证卡片**：写入类工具必须以 `rounded-lg bg-surface border border-separator` 卡片呈现，内部使用 `Descriptions` 双列键值网格清晰列出操作类型与关键参数；底部提供「确认执行」与「取消」，严格遵循「待确认 → 提交中 → 已执行 / 已取消 / 已失效」状态机（提交后端保存成功后再回写 `addToolApprovalResponse`，切换租户或凭证失效时立即置为「已失效」并禁用操作）；
  - **底部 `Sender` 复合输入框**：8px 圆角 `border-border` 容器，聚焦呈现极客蓝焦点环，内含多行输入区、快捷指令提示与右侧主色发送按钮；流式输出使用 `Streamdown` 渲染 Markdown。
- **页面内 AI 组件**：`<AiFilter>`（自然语言回填筛选栏）、`<AiFill>`（智能填充表单供用户核对）、`<AiSummary>`（记录/列表受限摘要），均使用同一套极客蓝软态视觉语言。

---

## 8. 图表、透视表与画布主题同步规范

ECharts、AntV S2、React Flow（`@xyflow/react`）**严禁写死颜色值**，统一通过封装组件读取根节点计算样式（`getComputedStyle(document.documentElement)`）：

| 用途 | 读取 CSS 变量 |
| --- | --- |
| 8 分类系列色 | `--chart-1` 至 `--chart-8`（首色即极客蓝 `--chart-1`） |
| 正向 / 警告 / 负向语义 | `--success`、`--warning`、`--danger` |
| 图表背景 / 提示框背景 | `--surface`、`--overlay` |
| 主文字 / 坐标轴标签 | `--foreground`、`--muted` |
| 网格线 / 坐标轴线 / 边框 | `--chart-grid`（`--separator`）、`--chart-axis`（`--border`） |

监听 `<html>` 的 `data-theme` 变更（`MutationObserver` 或主题状态订阅），切换 `brand-light` / `brand-dark` 时同步刷新所有图表、透视表与画布节点主题。

---

## 9. HeroUI v3 定制与组件覆写规则

修改或新增组件样式前，**必须先检查 `frontend/node_modules/@heroui/styles` 真实源码**（可运行 `node .agents/skills/heroui-theming/scripts/list_component_classes.mjs <component> --css`），严格遵守以下规则：

1. **令牌优先**：能用 `variables.css` 令牌表达的，不写组件 CSS。
2. **严格分层**：令牌在 `layer(theme)`，组件覆写在 `layer(components)`，自定义 `@theme inline` 与 `@custom-variant` 在无层的 `utilities.css`；**严禁无层覆盖组件样式、严禁使用 `!important`**。
3. **成对状态选择器**：覆盖交互态时必须同时保留原生伪类与 React Aria `data-*` 属性（如 `&:hover, &[data-hovered="true"]`、`&:active, &[data-pressed="true"]`、`&:focus-visible, &[data-focus-visible="true"]`）。
4. **保护焦点环与减少动效**：可聚焦组件禁止直接写裸 `box-shadow`（须使用 `@apply shadow-(...)` 组合工具类）；自定义 `transition` 后必须紧跟 `@apply motion-reduce:transition-none;`。
5. **重申被覆盖的修饰符**：块级选择器新增边框或背景时，必须紧随其后重申特例修饰符（如 `.card--transparent`、`.chip--tertiary`、`.modal__dialog--full`、`.tabs--secondary`）。

---

## 10. 无障碍与质量门禁

- **对比度红线**：正文、按钮文字、导航选中项、软态 Tag 文字、链接与辅助说明在亮暗双模式下均须达到 **WCAG 2.2 AA（≥ 4.5:1）**；非文本图标与边框 ≥ 3:1。
- **键盘导航**：全部交互元素必须有清晰焦点环（`focus-ring` / `focus-field-ring`），不得使用 `outline-none` 且不提供替代焦点指示。
- **中文输入法**：所有搜索框、筛选输入与 AI `Sender` 输入框必须正确处理 IME 组合态（`compositionstart` / `compositionend`），拼音输入未上屏时不提前触发请求或提交。
- **双模式自检**：每完成一个页面，必须使用 Playwright 实测 `brand-light` 与 `brand-dark` 渲染效果、无横向溢出且控制台 **0 error**。
- **多视口自检**：界面改动须在真实浏览器里按多个视口宽度检查（含窄屏，以及左侧导航与右侧 AI 助手侧栏同时展开时的最窄工作区），不得出现文字被挤成竖排、按钮或列内容重叠、操作列换行。

---

## 11. Do / Don't 清单

### Do

- 优先使用 HeroUI v3 复合组件（`<Card><Card.Header>...</Card.Header></Card>`）与 `components/common/` 业务封装（表单/筛选控件统一使用 `ProSelect`、`ProDateTimePicker`、`ProMonthPicker`、`ProCheckbox`、`ProRadioGroup`、`ProNumberInput`）；
- 全站统一使用语义类（`bg-background`、`bg-surface`、`text-foreground`、`border-separator`、`bg-accent-soft`）；
- 所有数字列、指标卡、分页统计添加 `tabular-nums`，通过 `lib/format.ts` 格式化；
- 弹窗、下拉、菜单通过 HeroUI Portal 挂载并继承 `<html data-theme="...">`；
- 主题令牌或组件覆写调整后同步更新本 `DESIGN.md`。

### Don't

- 禁止在 `frontend/src/**/*.tsx` 源码中使用原生 `<select>`、`<option>` 或 `type="datetime-local"|"date"|"time"|"month"|"week"|"checkbox"|"radio"|"number"` 浏览器控件（由 ESLint 与静态源码单测双重拦截）；
- 禁止引入 `antd`、shadcn/ui、Radix UI 或任意未批准第三方样式/组件库；
- 禁止写死颜色值（`bg-[#2F54EB]`、`text-[#666]`）或退回裸 Tailwind 灰阶（`bg-gray-100`、`text-slate-600`）；
- 禁止在业务组件上使用 `rounded-xl` / `rounded-2xl` / `rounded-3xl` 大圆角或胶囊按钮；
- 禁止将任何阴影令牌设为 `none`（统一用 `0 0 0 0 transparent`）；
- 禁止在组件代码中按亮暗模式写 `if (isDark)` 颜色分支，一律交由 CSS 语义令牌自动切换；
- 禁止使用侧边贴靠或 `100vh` 全高的 `Drawer` 承载业务表单、详情或确认弹窗，所有按钮触发弹窗必须水平垂直居中并受 `max-h-[min(85dvh,840px)]` 约束；
- 禁止单独通过颜色传达状态，必须配合状态文案、图标或无障碍标签。
