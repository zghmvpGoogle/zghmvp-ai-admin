import { Alert, AlertDialog, Button, CloseButton, Input, Modal, TextArea } from '@heroui/react'
import { useQueryClient } from '@tanstack/react-query'
import { Plus, Scale } from 'lucide-react'
import { useMemo, useState } from 'react'
import { useStore } from 'zustand'

import type { SodRuleItem } from '@/api/generated/model'
import { Can, hasPermission } from '@/components/common/Can'
import { FormField } from '@/components/common/FormField'
import { ProChip, ProRowActions, type ProRowActionItem } from '@/components/common/ProChip'
import { ProSelect } from '@/components/common/ProSelect'
import { ProTable, type ProTableColumn } from '@/components/common/ProTable'
import { GRANT_PERMISSIONS, GRANTS_PAGE_SIZE_OPTIONS } from '@/features/grants/constants'
import {
  getListSodRulesQueryKey,
  useCreateSodRule,
  useDeleteSodRule,
  useGrantsEmployeesQuery,
  useGrantsPermissionCatalogQuery,
  useSodRulesQuery,
  useUpdateSodRule,
} from '@/features/grants/hooks'
import { resolveGrantError, type GrantsPagedSearchParams } from '@/features/grants/utils/grant-helpers'
import { EMPTY_DISPLAY, formatDateTime, formatNumber } from '@/lib/format'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export interface SodRulesPageProps {
  search: GrantsPagedSearchParams
  sessionManager?: SessionManager
  onSearchChange: (next: GrantsPagedSearchParams) => void
}

type SodModalTarget = { mode: 'create' } | { mode: 'edit'; rule: SodRuleItem }

export function SodRulesPage({ search, sessionManager = defaultSessionManager, onSearchChange }: SodRulesPageProps) {
  const queryClient = useQueryClient()
  const permissions = useStore(sessionManager.store, (state) => state.session?.permissions)
  const canUpdate = hasPermission(permissions, GRANT_PERMISSIONS.sodUpdate)

  const [modalTarget, setModalTarget] = useState<SodModalTarget | null>(null)
  const [deleteTarget, setDeleteTarget] = useState<SodRuleItem | null>(null)
  const [feedback, setFeedback] = useState<{ status: 'success' | 'danger'; message: string } | null>(null)

  const [name, setName] = useState('')
  const [permA, setPermA] = useState('')
  const [permB, setPermB] = useState('')
  const [description, setDescription] = useState('')
  const [modalError, setModalError] = useState<string | null>(null)

  const listQuery = useSodRulesQuery({ page: search.page, page_size: search.page_size }, sessionManager)
  const permCatalogQuery = useGrantsPermissionCatalogQuery(sessionManager, { enabled: modalTarget?.mode === 'create' })
  const employeesQuery = useGrantsEmployeesQuery(sessionManager, { enabled: modalTarget?.mode === 'create' })

  const createMutation = useCreateSodRule()
  const updateMutation = useUpdateSodRule()
  const deleteMutation = useDeleteSodRule()

  const permGroups = useMemo(
    () => (permCatalogQuery.data?.status === 200 ? permCatalogQuery.data.data : []),
    [permCatalogQuery.data],
  )
  const permissionTitleByCode = useMemo(() => {
    const map = new Map<string, string>()
    for (const g of permGroups) {
      for (const p of g.permissions) {
        map.set(p.code, p.title)
      }
    }
    return map
  }, [permGroups])

  const employeeNameById = useMemo(() => {
    const all = employeesQuery.data?.status === 200 ? employeesQuery.data.data.items : []
    return new Map(all.map((e) => [e.employee_id, e.display_name]))
  }, [employeesQuery.data])

  const refreshRules = async () => {
    await queryClient.invalidateQueries({ queryKey: getListSodRulesQueryKey() })
  }

  const openCreate = () => {
    setName('')
    setPermA('')
    setPermB('')
    setDescription('')
    setModalError(null)
    setModalTarget({ mode: 'create' })
  }

  const openEdit = (rule: SodRuleItem) => {
    setName(rule.name)
    setPermA(rule.permission_a.code)
    setPermB(rule.permission_b.code)
    setDescription(rule.description ?? '')
    setModalError(null)
    setModalTarget({ mode: 'edit', rule })
  }

  const handleSave = async () => {
    if (!modalTarget) {
      return
    }
    const trimmedName = name.trim()
    if (!trimmedName || trimmedName.length > 64) {
      setModalError('请输入 1–64 个字符的规则名称')
      return
    }
    if (modalTarget.mode === 'create') {
      if (!permA || !permB) {
        setModalError('请选择两个互斥权限码')
        return
      }
      if (permA === permB) {
        setModalError('互斥权限码不能相同')
        return
      }
    }
    setModalError(null)

    try {
      if (modalTarget.mode === 'create') {
        const res = await createMutation.mutateAsync({
          data: {
            name: trimmedName,
            permission_code_a: permA,
            permission_code_b: permB,
            description: description.trim() || null,
          },
        })
        if (res.status === 201) {
          setModalTarget(null)
          setFeedback({ status: 'success', message: `已创建职责分离规则「${res.data.name}」` })
          void refreshRules()
        }
        return
      }

      const res = await updateMutation.mutateAsync({
        ruleId: modalTarget.rule.rule_id,
        data: {
          name: trimmedName,
          description: description.trim() || null,
          version: modalTarget.rule.version,
        },
      })
      if (res.status === 200) {
        setModalTarget(null)
        setFeedback({ status: 'success', message: `已更新职责分离规则「${res.data.name}」` })
        void refreshRules()
      }
    } catch (error) {
      const resolved = resolveGrantError(error, { permissionTitleByCode, employeeNameById })
      if (resolved !== null) {
        setModalError(resolved.message)
        if (resolved.shouldRefresh) {
          void refreshRules()
        }
      }
    }
  }

  const handleConfirmDelete = async () => {
    if (!deleteTarget) {
      return
    }
    try {
      const res = await deleteMutation.mutateAsync({ ruleId: deleteTarget.rule_id })
      if (res.status === 204) {
        setFeedback({ status: 'success', message: `已删除职责分离规则「${deleteTarget.name}」` })
        setDeleteTarget(null)
        void refreshRules()
      }
    } catch (error) {
      setDeleteTarget(null)
      const resolved = resolveGrantError(error)
      if (resolved !== null) {
        setFeedback({ status: 'danger', message: resolved.message })
      }
      void refreshRules()
    }
  }

  const columns = useMemo<readonly ProTableColumn<SodRuleItem>[]>(
    () => [
      {
        id: 'name',
        header: '规则名称',
        isRowHeader: true,
        cellClassName: 'font-medium whitespace-nowrap text-foreground',
        cell: (rule) => rule.name,
      },
      {
        id: 'pair',
        header: '互斥权限码',
        cellClassName: 'whitespace-nowrap',
        cell: (rule) => (
          <div className="inline-flex flex-nowrap items-center gap-1.5 text-xs whitespace-nowrap">
            <ProChip tone="danger">
              {rule.permission_a.title}（{rule.permission_a.code}）
            </ProChip>
            <span className="text-muted">×</span>
            <ProChip tone="danger">
              {rule.permission_b.title}（{rule.permission_b.code}）
            </ProChip>
          </div>
        ),
      },
      {
        id: 'description',
        header: '说明',
        cellClassName: 'min-w-[180px] max-w-[280px] text-xs text-muted',
        cell: (rule) =>
          rule.description ? (
            <span className="block truncate" title={rule.description}>
              {rule.description}
            </span>
          ) : (
            EMPTY_DISPLAY
          ),
      },
      {
        id: 'updated_at',
        header: '更新时间',
        cellClassName: 'text-xs whitespace-nowrap text-muted tabular-nums',
        cell: (rule) => formatDateTime(rule.updated_at),
      },
      {
        id: 'actions',
        header: '操作',
        fixed: 'right',
        cell: (rule) => {
          const actions: ProRowActionItem[] = []
          if (canUpdate) {
            actions.push(
              {
                key: 'edit',
                label: '编辑',
                onPress: () => {
                  setFeedback(null)
                  openEdit(rule)
                },
              },
              {
                key: 'delete',
                label: '删除',
                tone: 'danger',
                onPress: () => {
                  setFeedback(null)
                  setDeleteTarget(rule)
                },
              },
            )
          }
          return <ProRowActions items={actions} />
        },
      },
    ],
    [canUpdate],
  )

  const listData = listQuery.data?.status === 200 ? listQuery.data.data : undefined
  const isSaving = createMutation.isPending || updateMutation.isPending

  return (
    <div className="flex flex-col gap-3">
      {feedback !== null ? (
        <div role={feedback.status === 'danger' ? 'alert' : 'status'}>
          <Alert status={feedback.status}>
            <Alert.Indicator />
            <Alert.Content>
              <Alert.Title>{feedback.message}</Alert.Title>
            </Alert.Content>
            <CloseButton
              aria-label="关闭职责分离提示"
              onPress={() => {
                setFeedback(null)
              }}
            />
          </Alert>
        </div>
      ) : null}

      <ProTable
        title="职责分离规则（SoD）"
        description="配置互斥权限组合；任何角色分配、组授权、直接授权、委托或模板套用若导致同一非超级管理员同时持有两者将被拦截"
        ariaLabel="职责分离规则列表"
        minTableWidthClassName="min-w-[880px]"
        columns={columns}
        data={listData?.items ?? []}
        getRowId={(rule) => rule.rule_id}
        totalLabel={(count) => `共 ${formatNumber(count)} 条规则`}
        isLoading={listQuery.isPending}
        loadingText="正在加载职责分离规则…"
        isFetching={listQuery.isFetching}
        errorMessage={listQuery.isError ? '加载职责分离规则失败，请重试' : null}
        onRefresh={() => {
          void listQuery.refetch()
        }}
        primaryActions={
          <Can permission={GRANT_PERMISSIONS.sodUpdate}>
            <Button type="button" size="sm" variant="primary" onPress={openCreate}>
              <Plus className="size-3.5" aria-hidden="true" />
              新建规则
            </Button>
          </Can>
        }
        pagination={{
          page: search.page,
          pageSize: listData?.page_size ?? search.page_size,
          total: listData?.total ?? 0,
          pageSizeOptions: GRANTS_PAGE_SIZE_OPTIONS,
          onChange: (next) => {
            onSearchChange({ page: next.page, page_size: next.page_size })
          },
        }}
        emptyState={
          <div className="flex flex-col items-center justify-center gap-2 text-center">
            <Scale className="size-8 text-muted" aria-hidden="true" />
            <p className="text-sm font-medium text-foreground">暂无职责分离规则</p>
          </div>
        }
      />

      <Modal.Backdrop
        isOpen={modalTarget !== null}
        onOpenChange={(open) => {
          if (!open && !isSaving) {
            setModalTarget(null)
          }
        }}
      >
        <Modal.Container placement="center">
          <Modal.Dialog className="w-full max-w-[600px]">
            <Modal.CloseTrigger />
            <Modal.Header>
              <Modal.Icon className="bg-accent-soft text-accent-soft-foreground">
                <Scale className="size-5" aria-hidden="true" />
              </Modal.Icon>
              <Modal.Heading>{modalTarget?.mode === 'create' ? '新建职责分离规则' : '编辑职责分离规则'}</Modal.Heading>
            </Modal.Header>
            <Modal.Body className="flex flex-col gap-3.5">
              {modalError !== null ? (
                <Alert status="danger" role="alert">
                  <Alert.Indicator />
                  <Alert.Content>
                    <Alert.Description>{modalError}</Alert.Description>
                  </Alert.Content>
                </Alert>
              ) : null}

              <FormField label="规则名称" htmlFor="sod-name" required>
                <Input
                  id="sod-name"
                  value={name}
                  disabled={isSaving}
                  placeholder="如：编辑与导出职责分离"
                  onChange={(e) => {
                    setName(e.target.value)
                  }}
                />
              </FormField>

              {modalTarget?.mode === 'create' ? (
                <>
                  <FormField label="互斥权限码 A" htmlFor="sod-perm-a" required>
                    <ProSelect
                      id="sod-perm-a"
                      aria-label="互斥权限码 A"
                      placeholder="请选择权限码 A"
                      value={permA}
                      disabled={isSaving}
                      onChange={(nextValue) => {
                        setPermA(nextValue)
                      }}
                      options={permGroups.flatMap((g) =>
                        g.permissions.map((p) => ({
                          value: p.code,
                          label: `${p.title}（${p.code}）`,
                          description: g.module_title,
                        })),
                      )}
                    />
                  </FormField>
                  <FormField label="互斥权限码 B" htmlFor="sod-perm-b" required>
                    <ProSelect
                      id="sod-perm-b"
                      aria-label="互斥权限码 B"
                      placeholder="请选择权限码 B"
                      value={permB}
                      disabled={isSaving}
                      onChange={(nextValue) => {
                        setPermB(nextValue)
                      }}
                      options={permGroups.flatMap((g) =>
                        g.permissions.map((p) => ({
                          value: p.code,
                          label: `${p.title}（${p.code}）`,
                          description: g.module_title,
                        })),
                      )}
                    />
                  </FormField>
                </>
              ) : modalTarget?.mode === 'edit' ? (
                <div className="rounded-md border border-separator bg-surface-secondary p-3 text-xs">
                  <span className="text-muted">互斥权限对（不可修改，改码请删后新建）：</span>
                  <div className="mt-1.5 flex flex-wrap gap-1.5">
                    <ProChip tone="danger">{modalTarget.rule.permission_a.title}</ProChip>
                    <span className="text-muted">×</span>
                    <ProChip tone="danger">{modalTarget.rule.permission_b.title}</ProChip>
                  </div>
                </div>
              ) : null}

              <FormField label="说明（选填）" htmlFor="sod-desc">
                <TextArea
                  id="sod-desc"
                  rows={2}
                  value={description}
                  disabled={isSaving}
                  placeholder="说明制定该职责分离规则的安全原因"
                  onChange={(e) => {
                    setDescription(e.target.value)
                  }}
                />
              </FormField>
            </Modal.Body>
            <Modal.Footer>
              <Button
                type="button"
                size="sm"
                variant="outline"
                isDisabled={isSaving}
                onPress={() => {
                  setModalTarget(null)
                }}
              >
                取消
              </Button>
              <Button
                type="button"
                size="sm"
                variant="primary"
                isPending={isSaving}
                onPress={() => {
                  void handleSave()
                }}
              >
                {modalTarget?.mode === 'create' ? '创建规则' : '保存修改'}
              </Button>
            </Modal.Footer>
          </Modal.Dialog>
        </Modal.Container>
      </Modal.Backdrop>

      <AlertDialog.Backdrop
        isOpen={deleteTarget !== null}
        onOpenChange={(open) => {
          if (!open && !deleteMutation.isPending) {
            setDeleteTarget(null)
          }
        }}
      >
        <AlertDialog.Container placement="center">
          <AlertDialog.Dialog className="w-full max-w-[480px]">
            <AlertDialog.Header>
              <AlertDialog.Icon status="danger" />
              <AlertDialog.Heading>确认删除职责分离规则</AlertDialog.Heading>
            </AlertDialog.Header>
            <AlertDialog.Body>
              <p className="text-xs leading-5 text-muted">
                确认删除规则「{deleteTarget?.name}」？删除后将不再拦截该互斥权限组合的授予。
              </p>
            </AlertDialog.Body>
            <AlertDialog.Footer>
              <Button
                type="button"
                size="sm"
                variant="outline"
                onPress={() => {
                  setDeleteTarget(null)
                }}
              >
                取消
              </Button>
              <Button
                type="button"
                size="sm"
                variant="danger-soft"
                isPending={deleteMutation.isPending}
                onPress={() => {
                  void handleConfirmDelete()
                }}
              >
                确认删除
              </Button>
            </AlertDialog.Footer>
          </AlertDialog.Dialog>
        </AlertDialog.Container>
      </AlertDialog.Backdrop>
    </div>
  )
}
