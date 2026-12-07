import { readdirSync } from 'node:fs'

import js from '@eslint/js'
import prettier from 'eslint-config-prettier'
import betterTailwindcss from 'eslint-plugin-better-tailwindcss'
import reactHooks from 'eslint-plugin-react-hooks'
import { defineConfig, globalIgnores } from 'eslint/config'
import globals from 'globals'
import tseslint from 'typescript-eslint'

const featureNames = readdirSync(new URL('./src/features', import.meta.url), { withFileTypes: true })
  .filter((entry) => entry.isDirectory())
  .map((entry) => entry.name)

const parentImport = { regex: '^\\.\\./', message: '跨目录导入改用 @/ 别名，不写 ../ 相对路径。' }

const featureDeepImport = (self) => ({
  regex: self ? `^@/features/(?!${self}/)[^/]+/` : '^@/features/[^/]+/',
  message: '只能从 @/features/<模块> 的 index.ts 导入，不得深导入其他模块的内部文件。',
})

const routeBusinessImports = {
  group: ['@/api/generated/**', 'react-hook-form', '@tanstack/react-table', 'echarts', 'echarts/**'],
  message: 'routes/ 只组装页面：数据请求、表单、表格和图表写在 features/ 中。',
}

// 机器防线：页面级 AI 组件仅允许接入已签定业务页（users 与 announcements 草稿编辑页）
const pageAiRestrictedPath = {
  name: '@/features/ai',
  importNames: ['AiFilter', 'AiSummary', 'AiFill', 'AiWritingAssist'],
  message:
    '页面级 AI 组件（AiFilter / AiSummary / AiFill / AiWritingAssist）仅允许已签定的业务页导入，禁止在禁止页面或平台端接入。',
}

// 机器防线：全局 AI 助手侧栏仅允许在 _tenant 租户布局挂载，严禁出现在 _platform 与 _public
const globalSidebarRestrictedPath = {
  name: '@/features/ai',
  importNames: ['AiAssistantSidebar', 'AiAssistantToggleButton'],
  message: '全局 AI 助手侧栏仅允许在 TenantLayout（_tenant 工作区）挂载，严禁在其他页面或平台端导入。',
}

const PAGE_AI_ALLOWED_FILES = [
  'src/features/users/components/UsersPage.tsx',
  'src/features/users/components/EmployeeDetailDrawer.tsx',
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
          paths: [pageAiRestrictedPath, globalSidebarRestrictedPath],
          patterns: [parentImport, featureDeepImport()],
        },
      ],
    },
  },
  ...featureNames.map((name) => ({
    files: [`src/features/${name}/**/*.{ts,tsx}`],
    rules: {
      'no-restricted-imports': [
        'error',
        {
          paths: name === 'ai' ? [] : [pageAiRestrictedPath, globalSidebarRestrictedPath],
          patterns: [parentImport, featureDeepImport(name)],
        },
      ],
    },
  })),
  ...PAGE_AI_ALLOWED_FILES.map((filePath) => {
    const ownerFeature = filePath.split('/')[2]
    return {
      files: [filePath],
      rules: {
        'no-restricted-imports': [
          'error',
          {
            paths: [globalSidebarRestrictedPath],
            patterns: [parentImport, featureDeepImport(ownerFeature)],
          },
        ],
      },
    }
  }),
  ...GLOBAL_SIDEBAR_ALLOWED_FILES.map((filePath) => {
    const ownerFeature = filePath.split('/')[2]
    return {
      files: [filePath],
      rules: {
        'no-restricted-imports': [
          'error',
          {
            paths: [pageAiRestrictedPath],
            patterns: [parentImport, featureDeepImport(ownerFeature)],
          },
        ],
      },
    }
  }),
  ...featureNames.map((name) => ({
    files: [`src/features/${name}/**/*.test.{ts,tsx}`],
    rules: {
      'no-restricted-imports': [
        'error',
        {
          paths: [],
          patterns: [parentImport, featureDeepImport(name)],
        },
      ],
    },
  })),
  {
    files: ['src/routes/**/*.{ts,tsx}'],
    ignores: ['src/routes/**/*.test.ts'],
    rules: {
      'no-restricted-imports': [
        'error',
        {
          paths: [pageAiRestrictedPath, globalSidebarRestrictedPath],
          patterns: [parentImport, featureDeepImport(), routeBusinessImports],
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
