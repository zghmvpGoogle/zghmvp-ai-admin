import { Alert, Button, Modal } from '@heroui/react'
import { Check, Copy, KeyRound } from 'lucide-react'
import { useLayoutEffect, useRef, useState } from 'react'

import { ProChip } from '@/components/common/ProChip'
import { formatDateTime } from '@/lib/format'

export interface OneTimeServiceAccountKeyMeta {
  serviceAccountName: string
  serviceAccountCode: string
  keyId: string
  keyName: string
  keyPrefix: string
  allowedCidrs: readonly string[]
  expiresAt: string | null
}

export interface OneTimeServiceAccountKeyModalProps {
  meta: OneTimeServiceAccountKeyMeta | null
  readRawKey: () => string | null
  onClose: () => void
}

interface OneTimeKeyContentProps {
  meta: OneTimeServiceAccountKeyMeta
  readRawKey: () => string | null
  onClose: () => void
}

function OneTimeServiceAccountKeyModalContent({ meta, readRawKey, onClose }: OneTimeKeyContentProps) {
  const keyCodeRef = useRef<HTMLElement | null>(null)
  const [copied, setCopied] = useState(false)
  const [copyError, setCopyError] = useState(false)

  // 命令式写入 DOM：确保一次性明文密钥绝不进入 React props/state 或 current/alternate Fiber
  useLayoutEffect(() => {
    const node = keyCodeRef.current
    if (node !== null) {
      node.textContent = readRawKey() ?? ''
    }
    return () => {
      if (node !== null) {
        node.textContent = ''
      }
    }
  }, [readRawKey])

  const handleCopy = async () => {
    const secret = readRawKey()
    if (!secret) {
      setCopied(false)
      setCopyError(true)
      return
    }
    setCopyError(false)
    try {
      await navigator.clipboard.writeText(secret)
      setCopied(true)
    } catch {
      setCopied(false)
      setCopyError(true)
    }
  }

  const handleConfirmClose = () => {
    if (keyCodeRef.current !== null) {
      keyCodeRef.current.textContent = ''
    }
    onClose()
  }

  return (
    <>
      <Modal.Header className="shrink-0">
        <Modal.Icon className="bg-warning-soft text-warning-soft-foreground">
          <KeyRound className="size-5" aria-hidden="true" />
        </Modal.Icon>
        <Modal.Heading>API 密钥已签发（仅展示一次）</Modal.Heading>
      </Modal.Header>

      <Modal.Body className="flex min-h-0 flex-1 flex-col gap-3 overflow-y-auto overscroll-contain">
        <Alert status="warning">
          <Alert.Indicator />
          <Alert.Content>
            <Alert.Description>
              请立即复制并妥善保存此 API 密钥。服务端仅保留 SHA-256 哈希摘要，关闭窗口后将无法再次查看明文。
            </Alert.Description>
          </Alert.Content>
        </Alert>

        <div className="flex flex-col gap-2 rounded-md border border-separator bg-surface-secondary p-3 text-xs">
          <div className="flex items-center justify-between gap-3">
            <span className="shrink-0 text-muted">所属服务账号</span>
            <span className="truncate font-medium text-foreground">
              {meta.serviceAccountName}（<span className="font-mono">{meta.serviceAccountCode}</span>）
            </span>
          </div>
          <div className="flex items-center justify-between gap-3">
            <span className="shrink-0 text-muted">密钥名称</span>
            <span className="truncate font-medium text-foreground">{meta.keyName}</span>
          </div>
          <div className="flex items-center justify-between gap-3">
            <span className="shrink-0 text-muted">到期时间</span>
            <span className="text-foreground tabular-nums">
              {meta.expiresAt ? formatDateTime(meta.expiresAt) : '长期有效'}
            </span>
          </div>
          <div className="flex items-start justify-between gap-3">
            <span className="shrink-0 text-muted">允许来源 IP</span>
            <div className="flex flex-wrap justify-end gap-1">
              {meta.allowedCidrs.length === 0 ? (
                <span className="text-foreground">不限来源 IP</span>
              ) : (
                meta.allowedCidrs.map((cidr) => (
                  <ProChip key={cidr} tone="default">
                    <span className="font-mono">{cidr}</span>
                  </ProChip>
                ))
              )}
            </div>
          </div>

          <div className="mt-1 flex flex-col gap-2 border-t border-separator pt-2.5">
            <div className="flex items-center justify-between gap-2">
              <span className="font-medium text-foreground">一次性明文 API 密钥</span>
              <Button
                type="button"
                size="sm"
                variant="outline"
                onPress={() => {
                  void handleCopy()
                }}
              >
                {copied ? (
                  <>
                    <Check className="size-3.5 text-success-soft-foreground" aria-hidden="true" />
                    已复制
                  </>
                ) : (
                  <>
                    <Copy className="size-3.5" aria-hidden="true" />
                    复制密钥
                  </>
                )}
              </Button>
            </div>
            <code
              ref={keyCodeRef}
              data-testid="service-account-one-time-raw-key"
              className="block rounded-md border border-separator bg-surface px-3 py-2 font-mono text-xs break-all text-foreground select-all"
            />
          </div>
        </div>

        {copyError ? (
          <p role="alert" className="text-xs text-danger">
            自动复制失败，请手动选中上方 API 密钥并复制保存。
          </p>
        ) : null}
      </Modal.Body>

      <Modal.Footer className="shrink-0">
        <Button type="button" size="sm" variant="primary" onPress={handleConfirmClose}>
          我已妥善保存密钥，关闭窗口
        </Button>
      </Modal.Footer>
    </>
  )
}

export function OneTimeServiceAccountKeyModal({ meta, readRawKey, onClose }: OneTimeServiceAccountKeyModalProps) {
  return (
    <Modal.Backdrop
      isOpen={meta !== null}
      isDismissable={false}
      isKeyboardDismissDisabled={true}
      onOpenChange={(open) => {
        if (!open) {
          onClose()
        }
      }}
    >
      <Modal.Container placement="center">
        <Modal.Dialog className="flex max-h-[min(85dvh,840px)] w-full max-w-[560px] flex-col overflow-hidden rounded-lg">
          {meta !== null ? (
            <OneTimeServiceAccountKeyModalContent
              key={meta.keyId}
              meta={meta}
              readRawKey={readRawKey}
              onClose={onClose}
            />
          ) : null}
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}
