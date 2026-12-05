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
    rules: { 'no-restricted-imports': ['error', { patterns: [parentImport, featureDeepImport()] }] },
  },
  ...featureNames.map((name) => ({
    files: [`src/features/${name}/**/*.{ts,tsx}`],
    rules: { 'no-restricted-imports': ['error', { patterns: [parentImport, featureDeepImport(name)] }] },
  })),
  {
    files: ['src/routes/**/*.{ts,tsx}'],
    ignores: ['src/routes/**/*.test.ts'],
    rules: {
      'no-restricted-imports': ['error', { patterns: [parentImport, featureDeepImport(), routeBusinessImports] }],
      'max-lines': ['error', { max: 80, skipBlankLines: true, skipComments: true }],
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
