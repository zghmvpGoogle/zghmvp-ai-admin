import { Alert, Button, Input, Label, Modal, TextField } from '@heroui/react'
import { useState } from 'react'

import type { ReportItem } from '@/api/generated/model'

export interface ReportPublishModalProps {
  isOpen: boolean
  report: ReportItem
  parameterSummary?: ReadonlyArray<{ name: string; value: string | number }>
  isSubmitting: boolean
  submitError: string | null
  onClose: () => void
  onConfirmPublish: (publishNote: string | null) => void
}

export function ReportPublishModal({
  isOpen,
  report,
  parameterSummary,
  isSubmitting,
  submitError,
  onClose,
  onConfirmPublish,
}: ReportPublishModalProps) {
  const [publishNote, setPublishNote] = useState('')

  return (
    <Modal.Backdrop
      isOpen={isOpen}
      onOpenChange={(open) => {
        if (!open && !isSubmitting) onClose()
      }}
    >
      <Modal.Container placement="center" className="p-4 sm:p-6">
        <Modal.Dialog className="flex max-h-[min(85dvh,840px)] w-full max-w-[540px] flex-col overflow-hidden rounded-lg">
          <Modal.CloseTrigger />
          <Modal.Header className="shrink-0">
            <Modal.Heading>封版发布静态快照（v{String(report.latest_published_version + 1)}）</Modal.Heading>
            <p className="mt-1 text-xs text-muted">
              系统将实时复核所有画布及数据源权限，计算全部数据块结果并冻结 SHA-256 指纹与来源版本。
            </p>
          </Modal.Header>

          <Modal.Body className="flex min-h-0 flex-1 flex-col gap-3 overflow-y-auto overscroll-contain py-3">
            {submitError ? (
              <Alert status="danger">
                <Alert.Indicator />
                <Alert.Content>
                  <Alert.Title>{submitError}</Alert.Title>
                </Alert.Content>
              </Alert>
            ) : null}

            <div className="rounded-md border border-success-border bg-success-soft p-3 text-xs text-success-soft-foreground">
              <p className="font-medium">不可变定版保障</p>
              <p className="mt-1 leading-relaxed">
                发布后生成只读快照，源画布或底层数据后续变更均不会导致该版本数值漂移；访问与导出仍会实时复核查看者数据权限。
              </p>
            </div>

            {parameterSummary && parameterSummary.length > 0 ? (
              <div className="rounded-md border border-separator bg-surface-secondary p-3 text-xs text-foreground">
                <p className="font-medium">本次冻结的运行参数（将固化至快照复核依据）</p>
                <div className="mt-1.5 flex flex-wrap gap-1.5 font-mono text-[11px] text-muted">
                  {parameterSummary.map((entry) => (
                    <span key={entry.name} className="rounded border border-separator bg-surface px-2 py-0.5">
                      {entry.name}={String(entry.value)}
                    </span>
                  ))}
                </div>
              </div>
            ) : null}

            <TextField value={publishNote} onChange={setPublishNote}>
              <Label>发布说明（publish_note，可选）</Label>
              <Input placeholder="例如：Q4 季度经营评审会最终定稿" maxLength={255} />
            </TextField>
          </Modal.Body>

          <Modal.Footer className="shrink-0">
            <Button type="button" variant="outline" isDisabled={isSubmitting} onPress={onClose}>
              取消
            </Button>
            <Button
              type="button"
              variant="primary"
              isPending={isSubmitting}
              onPress={() => {
                onConfirmPublish(publishNote.trim() || null)
              }}
            >
              确认封版发布
            </Button>
          </Modal.Footer>
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}
