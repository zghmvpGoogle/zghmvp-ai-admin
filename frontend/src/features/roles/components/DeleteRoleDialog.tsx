import { Alert, Button, Modal } from '@heroui/react'
import { AlertTriangle, Trash2 } from 'lucide-react'
import { useState } from 'react'

import type { RoleListItem } from '@/api/generated/model'
import { useDeleteRole } from '@/features/roles/hooks'
import { resolveRoleActionError, type RoleReferenceSummaryItem } from '@/features/roles/utils/role-helpers'
import { formatNumber } from '@/lib/format'

export interface DeleteRoleDialogProps {
  role: RoleListItem | null
  onClose: () => void
  onDeleted: (role: RoleListItem) => void
  onConflictRefresh: (message: string) => void
}

export function DeleteRoleDialog({ role, onClose, onDeleted, onConflictRefresh }: DeleteRoleDialogProps) {
  const deleteMutation = useDeleteRole()
  const [errorMessage, setErrorMessage] = useState<string | null>(null)
  const [references, setReferences] = useState<readonly RoleReferenceSummaryItem[]>([])

  const handleConfirmDelete = async () => {
    if (!role || role.builtin) {
      return
    }
    setErrorMessage(null)
    setReferences([])

    try {
      const res = await deleteMutation.mutateAsync({ roleId: role.role_id })
      if (res.status === 204) {
        onDeleted(role)
      }
    } catch (error) {
      const resolved = resolveRoleActionError(error)
      if (resolved === null) {
        return
      }
      if (resolved.shouldRefreshList) {
        onConflictRefresh(resolved.message)
        return
      }
      setErrorMessage(resolved.message)
      setReferences(resolved.inUseReferences ?? [])
    }
  }

  return (
    <Modal.Backdrop
      isOpen={role !== null}
      onOpenChange={(open) => {
        if (!open && !deleteMutation.isPending) {
          onClose()
        }
      }}
    >
      <Modal.Container placement="center">
        <Modal.Dialog role="alertdialog" className="w-full max-w-[480px]">
          <Modal.CloseTrigger />
          <Modal.Header>
            <Modal.Icon className="bg-danger-soft text-danger-soft-foreground">
              <Trash2 className="size-5" aria-hidden="true" />
            </Modal.Icon>
            <Modal.Heading>确认删除角色</Modal.Heading>
          </Modal.Header>

          <Modal.Body className="flex flex-col gap-3">
            <p className="text-sm text-foreground">
              确定要删除自定义角色「<span className="font-semibold">{role?.name}</span>（
              <span className="font-mono text-xs">{role?.code}</span>）」吗？删除后无法恢复。
            </p>

            {errorMessage !== null ? (
              <Alert status="danger" role="alert">
                <AlertTriangle className="size-4 shrink-0 text-danger" aria-hidden="true" />
                <Alert.Content>
                  <Alert.Title>无法删除角色</Alert.Title>
                  <Alert.Description>{errorMessage}</Alert.Description>
                  {references.length > 0 ? (
                    <ul className="mt-2 flex flex-col gap-1 border-t border-separator pt-2 text-xs">
                      {references.map((item) => (
                        <li key={item.key} className="flex items-center justify-between gap-2 tabular-nums">
                          <span>{item.label}</span>
                          <span className="font-semibold">{formatNumber(item.count)}</span>
                        </li>
                      ))}
                    </ul>
                  ) : null}
                </Alert.Content>
              </Alert>
            ) : null}
          </Modal.Body>

          <Modal.Footer>
            <Button type="button" size="sm" variant="outline" isDisabled={deleteMutation.isPending} onPress={onClose}>
              取消
            </Button>
            <Button
              type="button"
              size="sm"
              variant="danger"
              isPending={deleteMutation.isPending}
              onPress={() => {
                void handleConfirmDelete()
              }}
            >
              确认删除
            </Button>
          </Modal.Footer>
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}
