import { useEffect, useRef, useState } from 'react'
import { observeDocumentThemeChange } from '@/components/charts/chart-theme'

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
  const initial = useRef(value)
  const change = useRef(onChange)
  const ready = useRef(onReady)
  useEffect(() => {
    change.current = onChange
    ready.current = onReady
  }, [onChange, onReady])
  const [error, setError] = useState(false)
  useEffect(() => {
    let disposed = false,
      cleanup: (() => void) | undefined
    void loadEditor(language)
      .then((editor) => {
        if (disposed || !host.current) return
        const theme = () => (document.documentElement.dataset.theme === 'brand-dark' ? 'vs-dark' : 'vs')
        const instance = editor.create(host.current, {
          value: initial.current,
          language,
          readOnly,
          theme: theme(),
          ariaLabel: `${language === 'sql' ? 'SQL' : 'Python'} 代码`,
          minimap: { enabled: false },
          automaticLayout: true,
          scrollBeyondLastLine: false,
          wordWrap: 'on',
          fontSize: 14,
          tabSize: 4,
          contextmenu: false,
        })
        const subscription = instance.onDidChangeModelContent(() => {
          change.current(instance.getValue())
        })
        const stop = observeDocumentThemeChange(() => {
          editor.setTheme(theme())
        })
        cleanup = () => {
          stop()
          subscription.dispose()
          instance.dispose()
        }
        ready.current?.()
      })
      .catch(() => {
        if (!disposed) setError(true)
      })
    return () => {
      disposed = true
      cleanup?.()
    }
  }, [language, readOnly])
  return error ? (
    <p role="alert">代码编辑器加载失败，请刷新后重试</p>
  ) : (
    <div ref={host} className="h-56 min-w-0 shrink-0 overflow-hidden rounded-md border border-border" />
  )
}
export function SqlEditor(props: Props) {
  return <Editor {...props} language="sql" />
}
export function PythonEditor(props: Props) {
  return <Editor {...props} language="python" />
}
