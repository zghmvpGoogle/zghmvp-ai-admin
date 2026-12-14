import { useState } from 'react'
import type { CanvasItem, PythonNode } from '@/api/generated/model'
import { formatNumber } from '@/lib/format'
import { PythonEditor } from './CodeEditor'
import { Dialog } from './Dialogs'
import { needsConfirmation, nodeDisplayName } from './model'
import type { Catalogue } from './schema'

export async function codeDigest(code: string) {
  const bytes = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(code))
  return Array.from(new Uint8Array(bytes), (n) => n.toString(16).padStart(2, '0')).join('')
}

export function PythonConfirmation({
  item,
  node,
  specs,
  author,
  submit,
  close,
  busy,
  error,
}: {
  item: CanvasItem
  node: PythonNode
  specs?: Catalogue
  author: boolean
  submit: () => void
  close: () => void
  busy: boolean
  error?: string
}) {
  const [ready, setReady] = useState(false)
  if (!author || !item.can_edit || !needsConfirmation(node, item)) return null
  const displayName = nodeDisplayName(item.definition, node.id, specs)
  return (
    <Dialog
      title={`确认 ${displayName} 代码`}
      action="确认代码"
      large
      disabled={!ready}
      submit={submit}
      close={close}
      busy={busy}
      error={error}
    >
      <p>
        请核对 {displayName}（版本 {formatNumber(item.version)}）的代码。确认后，获授权的协作者即可运行。
      </p>
      <PythonEditor
        value={node.config.code}
        readOnly
        onChange={() => undefined}
        onReady={() => {
          setReady(true)
        }}
      />
    </Dialog>
  )
}
