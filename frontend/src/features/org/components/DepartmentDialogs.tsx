import { Alert, Button, Input, Modal } from '@heroui/react'
import { AlertTriangle, Building2, FolderSync, Trash2 } from 'lucide-react'
import { useMemo, useState } from 'react'
import { useForm } from 'react-hook-form'

import { ErrorCode, type DepartmentNode, type DepartmentTreeNode } from '@/api/generated/model'
import { applyServerValidationErrors } from '@/components/common/form-validation'
import { FormField } from '@/components/common/FormField'
import { useCreateDepartment, useDeleteDepartment, useMoveDepartment, useUpdateDepartment } from '@/features/org/hooks'
import {
  collectSelfAndDescendantIds,
  flattenDepartmentTree,
  resolveDepartmentActionError,
  type DepartmentReferenceSummaryItem,
  type FlatDepartmentNode,
} from '@/features/org/utils/department-tree'
import { ApiError } from '@/lib/api-client'
import { formatNumber } from '@/lib/format'

export type DepartmentFormTarget =
  { mode: 'create'; parent: DepartmentTreeNode } | { mode: 'edit'; node: DepartmentTreeNode; parentName: string | null }

interface DepartmentFormValues {
  name: string
  sort_order: string
  dingtalk_dept_id: string
}

export interface DepartmentFormDrawerProps {
  target: DepartmentFormTarget | null
  onClose: () => void
  onSuccess: (mode: 'create' | 'edit', saved: DepartmentNode) => void
  onConflictRefresh: (message: string) => void
}

export function DepartmentFormDrawer({ target, onClose, onSuccess, onConflictRefresh }: DepartmentFormDrawerProps) {
  const createMutation = useCreateDepartment()
  const updateMutation = useUpdateDepartment()
  const [submitError, setSubmitError] = useState<string | null>(null)

  const form = useForm<DepartmentFormValues>({
    defaultValues:
      target?.mode === 'edit'
        ? {
            name: target.node.name,
            sort_order: String(target.node.sort_order),
            dingtalk_dept_id: target.node.dingtalk_dept_id ?? '',
          }
        : {
            name: '',
            sort_order: '',
            dingtalk_dept_id: '',
          },
  })

  const isPending = createMutation.isPending || updateMutation.isPending

  const handleSubmit = form.handleSubmit(async (values) => {
    if (target === null) {
      return
    }
    setSubmitError(null)

    const trimmedName = values.name.trim()
    if (trimmedName.length === 0) {
      form.setError('name', { type: 'manual', message: '请输入部门名称' })
      return
    }
    if (trimmedName.length > 64) {
      form.setError('name', { type: 'manual', message: '部门名称不能超过 64 个字符' })
      return
    }

    const rawSort = values.sort_order.trim()
    let parsedSort: number | null = null
    if (rawSort.length > 0) {
      const num = Number(rawSort)
      if (!Number.isInteger(num) || num < 0) {
        form.setError('sort_order', { type: 'manual', message: '同级排序号须为非负整数' })
        return
      }
      parsedSort = num
    } else if (target.mode === 'edit') {
      form.setError('sort_order', { type: 'manual', message: '请输入同级排序号' })
      return
    }

    const trimmedDingtalk = values.dingtalk_dept_id.trim()
    const normalizedDingtalk = trimmedDingtalk.length > 0 ? trimmedDingtalk : null

    try {
      if (target.mode === 'create') {
        const res = await createMutation.mutateAsync({
          data: {
            parent_id: target.parent.department_id,
            name: trimmedName,
            ...(parsedSort !== null ? { sort_order: parsedSort } : {}),
            dingtalk_dept_id: normalizedDingtalk,
          },
        })
        if (res.status === 201) {
          onSuccess('create', res.data)
        }
        return
      }

      const res = await updateMutation.mutateAsync({
        departmentId: target.node.department_id,
        data: {
          name: trimmedName,
          sort_order: parsedSort ?? target.node.sort_order,
          dingtalk_dept_id: normalizedDingtalk,
          version: target.node.version,
        },
      })
      if (res.status === 200) {
        onSuccess('edit', res.data)
      }
    } catch (error) {
      if (error instanceof ApiError && error.code === ErrorCode.VALIDATION_FAILED) {
        const mapped = applyServerValidationErrors(error, form.setError, {
          allowedFields: ['name', 'sort_order', 'dingtalk_dept_id'],
        })
        if (mapped.appliedCount > 0 && mapped.unmatchedMessages.length === 0) {
          return
        }
        if (mapped.unmatchedMessages[0]) {
          setSubmitError(mapped.unmatchedMessages[0])
          return
        }
      }

      const resolved = resolveDepartmentActionError(error)
      if (resolved === null) {
        return
      }
      if (resolved.shouldRefreshTree) {
        onConflictRefresh(resolved.message)
        return
      }
      setSubmitError(resolved.message)
    }
  })

  return (
    <Modal.Backdrop
      isOpen={target !== null}
      onOpenChange={(open) => {
        if (!open && !isPending) {
          onClose()
        }
      }}
    >
      <Modal.Container placement="center">
        <Modal.Dialog className="w-full max-w-[600px]">
          <Modal.CloseTrigger />
          <Modal.Header className="border-b border-separator pb-3">
            <Modal.Heading className="flex items-center gap-2 text-base font-semibold text-foreground">
              <Building2 className="size-4 shrink-0 text-accent" aria-hidden="true" />
              {target?.mode === 'create' ? '新增子部门' : '编辑部门'}
            </Modal.Heading>
          </Modal.Header>

          <Modal.Body className="py-3">
            <form id="department-form" onSubmit={(e) => void handleSubmit(e)} className="flex flex-col gap-4">
              {target ? (
                <div className="rounded-md border border-separator bg-surface-secondary px-3 py-2 text-xs text-muted">
                  {target.mode === 'create'
                    ? `上级部门：${target.parent.name}`
                    : `上级部门：${target.parentName ?? '无（根部门）'}`}
                </div>
              ) : null}

              {submitError !== null ? (
                <Alert status="danger" role="alert">
                  <Alert.Indicator />
                  <Alert.Content>
                    <Alert.Description>{submitError}</Alert.Description>
                  </Alert.Content>
                </Alert>
              ) : null}

              <FormField label="部门名称" htmlFor="dept-name" required error={form.formState.errors.name?.message}>
                <Input
                  id="dept-name"
                  placeholder="请输入部门名称（1–64 个字符）"
                  disabled={isPending}
                  aria-invalid={Boolean(form.formState.errors.name) || undefined}
                  {...form.register('name')}
                />
              </FormField>

              <FormField
                label="同级排序号"
                htmlFor="dept-sort-order"
                required={target?.mode === 'edit'}
                description={target?.mode === 'create' ? '越小越靠前；留空则自动排在同级末尾' : '非负整数，越小越靠前'}
                error={form.formState.errors.sort_order?.message}
              >
                <Input
                  id="dept-sort-order"
                  inputMode="numeric"
                  placeholder={target?.mode === 'create' ? '选填，如 10' : '如 10'}
                  disabled={isPending}
                  aria-invalid={Boolean(form.formState.errors.sort_order) || undefined}
                  {...form.register('sort_order')}
                />
              </FormField>

              <FormField
                label="钉钉部门 ID"
                htmlFor="dept-dingtalk-id"
                description="预留外部组织架构唯一标识，选填"
                error={form.formState.errors.dingtalk_dept_id?.message}
              >
                <Input
                  id="dept-dingtalk-id"
                  placeholder="选填，留空表示未绑定"
                  disabled={isPending}
                  aria-invalid={Boolean(form.formState.errors.dingtalk_dept_id) || undefined}
                  {...form.register('dingtalk_dept_id')}
                />
              </FormField>
            </form>
          </Modal.Body>

          <Modal.Footer className="flex justify-end gap-2 border-t border-separator pt-3">
            <Button type="button" size="sm" variant="outline" isDisabled={isPending} onPress={onClose}>
              取消
            </Button>
            <Button type="submit" form="department-form" size="sm" variant="primary" isPending={isPending}>
              {target?.mode === 'create' ? '确认新增' : '保存修改'}
            </Button>
          </Modal.Footer>
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}

export interface MoveDepartmentModalProps {
  root: DepartmentTreeNode | null
  target: FlatDepartmentNode | null
  onClose: () => void
  onSuccess: (moved: DepartmentNode) => void
  onConflictRefresh: (message: string) => void
}

export function MoveDepartmentModal({ root, target, onClose, onSuccess, onConflictRefresh }: MoveDepartmentModalProps) {
  const moveMutation = useMoveDepartment()
  const [selectedParentId, setSelectedParentId] = useState<string>(() => target?.parentId ?? '')
  const [submitError, setSubmitError] = useState<string | null>(null)

  const flatNodes = useMemo(() => (root ? flattenDepartmentTree(root) : []), [root])
  const disabledIds = useMemo(
    () => (root && target ? collectSelfAndDescendantIds(root, target.node.department_id) : new Set<string>()),
    [root, target],
  )

  const handleConfirmMove = async () => {
    if (!target) {
      return
    }
    if (!selectedParentId) {
      setSubmitError('请选择新的上级部门')
      return
    }
    if (disabledIds.has(selectedParentId)) {
      setSubmitError('不能选择自身或下级部门作为新上级')
      return
    }

    setSubmitError(null)
    try {
      const res = await moveMutation.mutateAsync({
        departmentId: target.node.department_id,
        data: {
          new_parent_id: selectedParentId,
          version: target.node.version,
        },
      })
      if (res.status === 200) {
        onSuccess(res.data)
      }
    } catch (error) {
      const resolved = resolveDepartmentActionError(error)
      if (resolved === null) {
        return
      }
      if (resolved.shouldRefreshTree) {
        onConflictRefresh(resolved.message)
        return
      }
      setSubmitError(resolved.message)
    }
  }

  return (
    <Modal.Backdrop
      isOpen={target !== null}
      onOpenChange={(open) => {
        if (!open && !moveMutation.isPending) {
          onClose()
        }
      }}
    >
      <Modal.Container placement="center">
        <Modal.Dialog className="w-full max-w-[600px]">
          <Modal.CloseTrigger />
          <Modal.Header>
            <Modal.Icon className="bg-accent-soft text-accent-soft-foreground">
              <FolderSync className="size-5" aria-hidden="true" />
            </Modal.Icon>
            <Modal.Heading>移动部门</Modal.Heading>
          </Modal.Header>

          <Modal.Body className="flex flex-col gap-3">
            {target ? (
              <p className="text-xs text-muted">
                为部门「<span className="font-medium text-foreground">{target.node.name}</span>
                」选择新的上级部门（自身及所有下级部门不可选）：
              </p>
            ) : null}

            {submitError !== null ? (
              <Alert status="danger" role="alert">
                <Alert.Indicator />
                <Alert.Content>
                  <Alert.Description>{submitError}</Alert.Description>
                </Alert.Content>
              </Alert>
            ) : null}

            <div
              role="listbox"
              aria-label="选择新上级部门"
              className="flex max-h-72 flex-col gap-1 overflow-y-auto overscroll-contain rounded-md border border-separator bg-surface p-2"
            >
              {flatNodes.map((item) => {
                const isBlocked = disabledIds.has(item.node.department_id)
                const isSelected = selectedParentId === item.node.department_id
                return (
                  <button
                    key={item.node.department_id}
                    type="button"
                    role="option"
                    aria-selected={isSelected}
                    aria-disabled={isBlocked || undefined}
                    disabled={isBlocked || moveMutation.isPending}
                    style={{ paddingLeft: `${String(item.depth * 16 + 10)}px` }}
                    onClick={() => {
                      if (!isBlocked) {
                        setSelectedParentId(item.node.department_id)
                      }
                    }}
                    className={`flex w-full items-center justify-between gap-2 rounded-md py-1.5 pr-2.5 text-left text-xs transition-colors focus-visible:outline-2 focus-visible:outline-accent motion-reduce:transition-none ${
                      isBlocked
                        ? 'cursor-not-allowed text-muted opacity-50'
                        : isSelected
                          ? 'bg-accent-soft font-semibold text-accent-soft-foreground'
                          : 'text-foreground hover:bg-surface-secondary'
                    }`}
                  >
                    <span className="truncate">{item.node.name}</span>
                    {isBlocked ? (
                      <span className="shrink-0 text-[11px] text-muted">自身或下级不可选</span>
                    ) : target?.parentId === item.node.department_id ? (
                      <span className="shrink-0 text-[11px] text-muted">当前上级</span>
                    ) : null}
                  </button>
                )
              })}
            </div>
          </Modal.Body>

          <Modal.Footer>
            <Button type="button" size="sm" variant="outline" isDisabled={moveMutation.isPending} onPress={onClose}>
              取消
            </Button>
            <Button
              type="button"
              size="sm"
              variant="primary"
              isPending={moveMutation.isPending}
              isDisabled={!selectedParentId || disabledIds.has(selectedParentId)}
              onPress={() => {
                void handleConfirmMove()
              }}
            >
              确认移动
            </Button>
          </Modal.Footer>
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}

export interface DeleteDepartmentDialogProps {
  target: DepartmentTreeNode | null
  onClose: () => void
  onDeleted: (deletedId: string, deletedName: string) => void
  onConflictRefresh: (message: string) => void
}

export function DeleteDepartmentDialog({ target, onClose, onDeleted, onConflictRefresh }: DeleteDepartmentDialogProps) {
  const deleteMutation = useDeleteDepartment()
  const [errorMessage, setErrorMessage] = useState<string | null>(null)
  const [references, setReferences] = useState<readonly DepartmentReferenceSummaryItem[]>([])

  const handleConfirmDelete = async () => {
    if (!target) {
      return
    }
    setErrorMessage(null)
    setReferences([])

    try {
      const res = await deleteMutation.mutateAsync({ departmentId: target.department_id })
      if (res.status === 204) {
        onDeleted(target.department_id, target.name)
      }
    } catch (error) {
      const resolved = resolveDepartmentActionError(error)
      if (resolved === null) {
        return
      }
      if (resolved.shouldRefreshTree) {
        onConflictRefresh(resolved.message)
        return
      }
      setErrorMessage(resolved.message)
      setReferences(resolved.inUseReferences ?? [])
    }
  }

  return (
    <Modal.Backdrop
      isOpen={target !== null}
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
            <Modal.Heading>确认删除部门</Modal.Heading>
          </Modal.Header>

          <Modal.Body className="flex flex-col gap-3">
            <p className="text-sm text-foreground">
              确定要删除部门「<span className="font-semibold">{target?.name}</span>
              」吗？仅无下级部门且无关联员工、角色分配等引用的空叶子部门允许删除。
            </p>

            {errorMessage !== null ? (
              <Alert status="danger" role="alert">
                <AlertTriangle className="size-4 shrink-0 text-danger" aria-hidden="true" />
                <Alert.Content>
                  <Alert.Title>无法删除该部门</Alert.Title>
                  <Alert.Description>{errorMessage}</Alert.Description>
                  {references.length > 0 ? (
                    <ul className="mt-2 flex flex-col gap-1 border-t border-separator pt-2 text-xs">
                      {references.map((refItem) => (
                        <li key={refItem.key} className="flex items-center justify-between gap-2 tabular-nums">
                          <span>{refItem.label}</span>
                          <span className="font-semibold">{formatNumber(refItem.count)}</span>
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
