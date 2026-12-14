import { Button } from '@heroui/react'
import { Check, Copy } from 'lucide-react'
import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import { observeDocumentThemeChange, readChartThemeTokens } from '@/components/charts/chart-theme'

type MonacoEditorApi = typeof import('monaco-editor/editor').editor
type MonacoCodeEditor = ReturnType<MonacoEditorApi['create']>

function rgbToHex(color: string): string | undefined {
  const trimmed = color.trim()
  if (!trimmed) return undefined
  if (/^#[0-9a-f]{6}([0-9a-f]{2})?$/i.test(trimmed)) return trimmed
  const match = /^rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)(?:\s*,\s*([0-9.]+))?\s*\)$/i.exec(trimmed)
  if (!match) return undefined
  const hex = (n: number) => Math.max(0, Math.min(255, n)).toString(16).padStart(2, '0')
  const r = hex(Number(match[1]))
  const g = hex(Number(match[2]))
  const b = hex(Number(match[3]))
  if (match[4] !== undefined) {
    const a = hex(Math.round(Math.max(0, Math.min(1, Number(match[4]))) * 255))
    return `#${r}${g}${b}${a}`
  }
  return `#${r}${g}${b}`
}

function applyMonacoTheme(editor: MonacoEditorApi): string {
  const isDark =
    document.documentElement.dataset.theme === 'brand-dark' || document.documentElement.classList.contains('dark')
  const name = isDark ? 'zghmvp-dark' : 'zghmvp-light'
  const base = isDark ? 'vs-dark' : 'vs'
  const tokens = readChartThemeTokens()
  const colors: Record<string, string> = {}
  const assign = (key: string, value: string) => {
    const hex = rgbToHex(value)
    if (hex) colors[key] = hex
  }
  assign('editor.background', tokens.surface)
  assign('editor.foreground', tokens.foreground)
  assign('editorLineNumber.foreground', tokens.muted)
  assign('editorLineNumber.activeForeground', tokens.foreground)
  assign('editor.lineHighlightBackground', tokens.surfaceSecondary)
  assign('editorWidget.background', tokens.overlay)
  assign('editorWidget.border', tokens.border)
  assign('editorIndentGuide.background1', tokens.separator)
  if (typeof editor.defineTheme === 'function') {
    editor.defineTheme(name, { base, inherit: true, rules: [], colors })
    return name
  }
  return base
}

async function loadEditor(language: 'sql' | 'python') {
  await import('monaco-editor/nls/lang/zh-cn')
  const [{ editor }, { default: Worker }] = await Promise.all([
    import('monaco-editor/editor'),
    import('monaco-editor/editor/editor.worker?worker'),
    language === 'sql'
      ? import('monaco-editor/languages/definitions/sql/register')
      : import('monaco-editor/languages/definitions/python/register'),
  ])
  globalThis.MonacoEnvironment = { getWorker: () => new Worker() }
  return editor
}

type Props = { value: string; onChange: (code: string) => void; readOnly?: boolean; onReady?: () => void }

function Editor({ language, value, onChange, readOnly = false, onReady }: Props & { language: 'sql' | 'python' }) {
  const host = useRef<HTMLDivElement>(null)
  const instanceRef = useRef<MonacoCodeEditor | null>(null)
  const latestValueRef = useRef(value)
  const latestReadOnlyRef = useRef(readOnly)
  const syncingRef = useRef(false)
  const change = useRef(onChange)
  const ready = useRef(onReady)
  useLayoutEffect(() => {
    latestValueRef.current = value
    latestReadOnlyRef.current = readOnly
    change.current = onChange
    ready.current = onReady
  }, [value, readOnly, onChange, onReady])
  const [failedLanguage, setFailedLanguage] = useState<'sql' | 'python' | null>(null)
  const error = failedLanguage === language
  const [copied, setCopied] = useState(false)
  const copyTimerRef = useRef<number | undefined>(undefined)

  useEffect(() => {
    let disposed = false
    let cleanup: (() => void) | undefined
    void loadEditor(language)
      .then((editor) => {
        if (disposed || !host.current) return
        setFailedLanguage((current) => (current === language ? null : current))
        const themeName = applyMonacoTheme(editor)
        const instance = editor.create(host.current, {
          value: latestValueRef.current,
          language,
          readOnly: latestReadOnlyRef.current,
          theme: themeName,
          ariaLabel: `${language === 'sql' ? 'SQL' : 'Python'} 代码`,
          minimap: { enabled: false },
          automaticLayout: true,
          scrollBeyondLastLine: false,
          wordWrap: 'on',
          fontSize: 14,
          tabSize: 4,
          contextmenu: false,
        })
        instanceRef.current = instance
        // 异步加载期间若外部 value 已更新（例如 AI 填入），立即同步且不触发回环。
        if (instance.getValue() !== latestValueRef.current) {
          syncingRef.current = true
          try {
            instance.setValue(latestValueRef.current)
          } finally {
            syncingRef.current = false
          }
        }
        const subscription = instance.onDidChangeModelContent(() => {
          if (syncingRef.current) return
          change.current(instance.getValue())
        })
        const stop = observeDocumentThemeChange(() => {
          const nextTheme = applyMonacoTheme(editor)
          editor.setTheme(nextTheme)
        })
        cleanup = () => {
          stop()
          subscription.dispose()
          instance.dispose()
          if (instanceRef.current === instance) instanceRef.current = null
        }
        ready.current?.()
      })
      .catch(() => {
        if (!disposed) setFailedLanguage(language)
      })
    return () => {
      disposed = true
      cleanup?.()
    }
  }, [language])

  useEffect(() => {
    const instance = instanceRef.current
    if (!instance || instance.getValue() === value) return
    syncingRef.current = true
    try {
      const position = typeof instance.getPosition === 'function' ? instance.getPosition() : null
      instance.setValue(value)
      if (position && typeof instance.setPosition === 'function') {
        try {
          instance.setPosition(position)
        } catch {
          // 新代码行数少于旧光标位置时忽略还原错误。
        }
      }
    } finally {
      syncingRef.current = false
    }
  }, [value])

  useEffect(() => {
    const instance = instanceRef.current
    if (!instance || typeof instance.updateOptions !== 'function') return
    instance.updateOptions({ readOnly })
  }, [readOnly])

  useEffect(
    () => () => {
      window.clearTimeout(copyTimerRef.current)
    },
    [],
  )

  const handleCopy = () => {
    const text = instanceRef.current?.getValue() ?? value
    const clipboard = navigator.clipboard as Clipboard | undefined
    if (!clipboard || typeof clipboard.writeText !== 'function') return
    void clipboard
      .writeText(text)
      .then(() => {
        setCopied(true)
        window.clearTimeout(copyTimerRef.current)
        copyTimerRef.current = window.setTimeout(() => {
          setCopied(false)
        }, 1800)
      })
      .catch(() => undefined)
  }

  return error ? (
    <p role="alert" className="text-sm text-danger">
      代码编辑器加载失败，请刷新后重试
    </p>
  ) : (
    <div className="grid min-w-0 gap-1.5">
      <div className="flex items-center justify-between gap-2 text-xs text-muted">
        <span>
          {language === 'sql' ? 'SQL 代码' : 'Python 代码'}
          {readOnly ? '（只读，可复制）' : ''}
        </span>
        <Button size="sm" variant="ghost" onPress={handleCopy} isDisabled={!value}>
          {copied ? <Check className="size-3.5" aria-hidden /> : <Copy className="size-3.5" aria-hidden />}
          {copied ? '已复制' : '复制代码'}
        </Button>
      </div>
      <div
        ref={host}
        // React Flow 约定类名（isInputDOMNode），防止画布拦截 Monaco EditContext 的空格与退格键
        // eslint-disable-next-line better-tailwindcss/no-unknown-classes
        className="nokey h-56 min-w-0 shrink-0 overflow-hidden rounded-md border border-border bg-surface"
      />
      <span className="sr-only" aria-live="polite">
        {copied ? '代码已复制到剪贴板' : ''}
      </span>
    </div>
  )
}

export function SqlEditor(props: Props) {
  return <Editor {...props} language="sql" />
}
export function PythonEditor(props: Props) {
  return <Editor {...props} language="python" />
}
