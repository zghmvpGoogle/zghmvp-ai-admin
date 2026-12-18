import js from '@eslint/js'
import prettier from 'eslint-config-prettier'
import betterTailwindcss from 'eslint-plugin-better-tailwindcss'
import reactHooks from 'eslint-plugin-react-hooks'
import { defineConfig, globalIgnores } from 'eslint/config'
import globals from 'globals'
import tseslint from 'typescript-eslint'

const parentImport = { regex: '^\\.\\./', message: '跨目录导入改用 @/ 别名，不写 ../ 相对路径。' }

const heavyModules = ['@xyflow/react', 'elkjs', '@antv/s2', 'monaco-editor']
const canvasImports = {
  group: heavyModules.flatMap((name) => [name, `${name}/**`]),
  message: '画布重型依赖只能在封装内动态加载。',
}

const routeBusinessImports = {
  group: ['@/api/generated/**', '@tiptap/*', '@ai-sdk/*', 'echarts/**'],
  message: 'routes/ 只组装页面：数据请求、表单、表格、富文本、AI SDK 和图表写在 features/ 或 components/ 中。',
}

const routeBusinessPaths = ['react-hook-form', '@tanstack/react-table', 'ai', 'streamdown', 'echarts'].map((name) => ({
  name,
  message: 'routes/ 只组装页面：数据请求、表单、表格、富文本、AI SDK 和图表写在 features/ 或 components/ 中。',
}))

// 机器防线：页面级 AI 组件仅允许接入已签定业务页（users 与 announcements 草稿编辑页）
const pageAiRestrictedPaths = [
  '@/features/ai/components/AiFilter',
  '@/features/ai/components/AiSummary',
  '@/features/ai/components/AiFill',
  '@/features/ai/components/AiWritingAssist',
].map((name) => ({
  name,
  message:
    '页面级 AI 组件（AiFilter / AiSummary / AiFill / AiWritingAssist）仅允许已签定的业务页导入，禁止在禁止页面或平台端接入。',
}))

// 机器防线：全局 AI 助手侧栏仅允许在 _tenant 租户布局挂载，严禁出现在 _platform 与 _public
const globalSidebarRestrictedPaths = [
  '@/features/ai/components/AiAssistantSidebar',
  '@/features/ai/components/AiAssistantSidebarPanel',
  '@/features/ai/components/AiAssistantToggleButton',
].map((name) => ({
  name,
  message: '全局 AI 助手侧栏仅允许在 TenantLayout（_tenant 工作区）挂载，严禁在其他页面或平台端导入。',
}))

const PAGE_AI_ALLOWED_FILES = [
  'src/features/users/components/UsersPage.tsx',
  'src/features/users/components/EmployeeDetailModal.tsx',
  'src/features/announcements/components/AnnouncementEditorPage.tsx',
]

const GLOBAL_SIDEBAR_ALLOWED_FILES = ['src/features/session/components/TenantLayout.tsx']

export default defineConfig([
  globalIgnores([
    'dist',
    'coverage',
    'playwright-report',
    'test-results',
    'e2e-diagnostics',
    'src/routeTree.gen.ts',
    'src/api/generated',
  ]),
  {
    files: ['**/*.{ts,tsx}'],
    extends: [js.configs.recommended, tseslint.configs.strictTypeChecked, reactHooks.configs.flat.recommended],
    languageOptions: {
      ecmaVersion: 2023,
      globals: globals.browser,
      parserOptions: {
        projectService: true,
        tsconfigRootDir: import.meta.dirname,
      },
    },
  },
  {
    files: ['src/**/*.{ts,tsx}'],
    extends: [betterTailwindcss.configs['correctness-error']],
    settings: {
      'better-tailwindcss': { entryPoint: 'src/styles/index.css' },
    },
    rules: {
      // 只用语义类，禁止任意色值（见 DESIGN.md 与 AGENTS.md）
      'better-tailwindcss/no-restricted-classes': [
        'error',
        {
          restrict: [
            {
              pattern:
                '^(?:.*:)?(?:bg|text|border(?:-[trblxy])?|ring|ring-offset|outline|fill|stroke|from|via|to|decoration|divide|shadow|accent|caret|placeholder)-\\[(?:#|rgb|hsl|oklch|oklab|lab|lch|hwb|color)',
              message: '不要写死颜色值，改用语义类（bg-background、text-foreground 等）或主题令牌。',
            },
          ],
        },
      ],
    },
  },
  {
    files: ['src/**/*.{ts,tsx}'],
    rules: {
      'no-restricted-imports': [
        'error',
        {
          paths: [...pageAiRestrictedPaths, ...globalSidebarRestrictedPaths],
          patterns: [parentImport, canvasImports],
        },
      ],
    },
  },
  {
    files: ['src/features/ai/**/*.{ts,tsx}'],
    rules: {
      'no-restricted-imports': [
        'error',
        {
          paths: [],
          patterns: [parentImport, canvasImports],
        },
      ],
    },
  },
  ...PAGE_AI_ALLOWED_FILES.map((filePath) => ({
    files: [filePath],
    rules: {
      'no-restricted-imports': [
        'error',
        {
          paths: globalSidebarRestrictedPaths,
          patterns: [parentImport, canvasImports],
        },
      ],
    },
  })),
  ...GLOBAL_SIDEBAR_ALLOWED_FILES.map((filePath) => ({
    files: [filePath],
    rules: {
      'no-restricted-imports': [
        'error',
        {
          paths: pageAiRestrictedPaths,
          patterns: [parentImport, canvasImports],
        },
      ],
    },
  })),
  {
    files: ['src/features/**/*.test.{ts,tsx}'],
    rules: {
      'no-restricted-imports': [
        'error',
        {
          paths: [],
          patterns: [parentImport],
        },
      ],
    },
  },
  {
    files: ['src/routes/**/*.{ts,tsx}'],
    ignores: ['src/routes/**/*.test.ts'],
    rules: {
      'no-restricted-imports': [
        'error',
        {
          paths: [...pageAiRestrictedPaths, ...globalSidebarRestrictedPaths, ...routeBusinessPaths],
          patterns: [parentImport, canvasImports, routeBusinessImports],
        },
      ],
      'max-lines': ['error', { max: 80, skipBlankLines: true, skipComments: true }],
    },
  },
  {
    files: ['src/**/*.tsx'],
    ignores: ['src/**/__tests__/**', 'src/**/*.test.tsx'],
    rules: {
      'no-restricted-syntax': [
        'error',
        {
          selector:
            "JSXOpeningElement[name.name=/^(Button|ToggleButton|Input|InputGroup)$/] > JSXAttribute[name.name='className'][value.value=/(^| )(h|min-h|size)-[678]( |$)/]",
          message: '通用控件高度由主题密度管理，请使用组件 size 或公共尺寸令牌。',
        },
        {
          selector: "JSXOpeningElement[name.name='select']",
          message: '禁止使用原生 <select>，请改用 @/components/common 的 ProSelect。',
        },
        {
          selector: "JSXOpeningElement[name.name='option']",
          message: '禁止使用原生 <option>，请改用 @/components/common 的 ProSelect。',
        },
        {
          selector:
            "JSXOpeningElement[name.name=/^(?:input|Input)$/] > JSXAttribute[name.name='type'][value.value=/^(?:datetime-local|date|time|month|week|checkbox|radio|number)$/]",
          message:
            '禁止使用原生日期/时间/复选/单选/数字控件，请改用 @/components/common 的 ProDateTimePicker / ProMonthPicker / ProCheckbox / ProRadioGroup / ProNumberInput。',
        },
        {
          selector:
            "JSXOpeningElement[name.name=/^(?:input|Input)$/] > JSXAttribute[name.name='type'] > JSXExpressionContainer > Literal[value=/^(?:datetime-local|date|time|month|week|checkbox|radio|number)$/]",
          message:
            '禁止使用原生日期/时间/复选/单选/数字控件，请改用 @/components/common 的 ProDateTimePicker / ProMonthPicker / ProCheckbox / ProRadioGroup / ProNumberInput。',
        },
      ],
    },
  },
  {
    files: ['**/*.{js,ts,tsx}'],
    rules: { 'no-warning-comments': ['error', { terms: ['todo', 'fixme', 'xxx', 'hack'] }] },
  },
  {
    files: ['*.config.{ts,js}', 'scripts/**/*.ts', 'e2e/**/*.ts'],
    languageOptions: { globals: globals.node },
  },
  prettier,
])
