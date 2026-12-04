export default {
  '*.{ts,tsx,js}': ['prettier --write', 'eslint --fix'],
  '*.{css,json,md,html,yaml}': ['prettier --write'],
  // 类型检查针对整个项目，不传入文件列表
  '*.{ts,tsx}': () => 'tsc -b',
}
