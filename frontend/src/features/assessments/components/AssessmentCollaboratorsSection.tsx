import { Alert, Button, Card, CloseButton, Input } from '@heroui/react'
import { useQueryClient } from '@tanstack/react-query'
import { Plus, RefreshCw, Trash2, Users } from 'lucide-react'
import { useMemo, useState } from 'react'

import {
  ObjectGrantAccessLevel,
  ObjectGrantGranteeType,
  type AssessmentCollaboratorItem,
  type DepartmentTreeNode,
} from '@/api/generated/model'
import { ProCheckbox } from '@/components/common/ProCheckbox'
import { ProChip } from '@/components/common/ProChip'
import { ProSelect } from '@/components/common/ProSelect'
import {
  COLLABORATOR_ACCESS_LEVEL_META,
  COLLABORATOR_ACCESS_LEVEL_OPTIONS,
  COLLABORATOR_GRANTEE_TYPE_LABELS,
  COLLABORATOR_GRANTEE_TYPE_OPTIONS,
} from '@/features/assessments/constants'
import {
  getListAssessmentSchemeCollaboratorsQueryKey,
  useAssessmentSchemeCollaboratorsQuery,
  useUpdateAssessmentSchemeCollaborators,
} from '@/features/assessments/hooks'
import { resolveAssessmentActionError } from '@/features/assessments/utils/assessment-helpers'
import { flattenDepartmentTree } from '@/features/org/utils/department-tree'
import { useEmployeesListQuery } from '@/features/users/hooks'
import { EMPTY_DISPLAY, formatDateTime, formatNumber } from '@/lib/format'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

interface DraftCollaboratorGrant {
  grantee_type: ObjectGrantGranteeType
  grantee_id: string
  grantee_name: string
  include_descendants: boolean
  access_level: ObjectGrantAccessLevel
  granted_at: string | null
}

function serializeDrafts(grants: readonly DraftCollaboratorGrant[]): string {
  return JSON.stringify(
    grants.map((g) => ({
      t: g.grantee_type,
      i: g.grantee_id,
      d: g.grantee_type === ObjectGrantGranteeType.department ? g.include_descendants : false,
      a: g.access_level,
    })),
  )
}

function toDrafts(items: readonly AssessmentCollaboratorItem[]): DraftCollaboratorGrant[] {
  return items.map((item) => ({
    grantee_type: item.grantee_type,
    grantee_id: item.grantee_id,
    grantee_name: item.grantee_name,
    include_descendants: item.include_descendants,
    access_level: item.access_level,
    granted_at: item.granted_at,
  }))
}

export interface AssessmentCollaboratorsSectionProps {
  schemeId: string
  canManageCollaborators: boolean
  canReadDepartments: boolean
  canReadEmployees: boolean
  departmentRoot: DepartmentTreeNode | null
  sessionManager?: SessionManager
}

interface CollaboratorsEditorBodyProps extends AssessmentCollaboratorsSectionProps {
  initialGrants: readonly AssessmentCollaboratorItem[]
  initialVersion: number
  isFetching: boolean
  feedback: { status: 'success' | 'danger'; message: string } | null
  onFeedbackChange: (next: { status: 'success' | 'danger'; message: string } | null) => void
  onRefresh: () => void
}

function CollaboratorsEditorBody({
  schemeId,
  canManageCollaborators,
  canReadDepartments,
  canReadEmployees,
  departmentRoot,
  sessionManager = defaultSessionManager,
  initialGrants,
  initialVersion,
  isFetching,
  feedback,
  onFeedbackChange,
  onRefresh,
}: CollaboratorsEditorBodyProps) {
  const queryClient = useQueryClient()
  const [grants, setGrants] = useState<DraftCollaboratorGrant[]>(() => toDrafts(initialGrants))
  const [savedSignature, setSavedSignature] = useState<string>(() => serializeDrafts(toDrafts(initialGrants)))
  // 协作者清单乐观锁版本号：整表替换时提交，服务端不一致返回 OBJECT_VERSION_CONFLICT
  const [collaboratorsVersion, setCollaboratorsVersion] = useState(initialVersion)
  const [granteeType, setGranteeType] = useState<ObjectGrantGranteeType>(ObjectGrantGranteeType.employee)
  const [defaultAccessLevel, setDefaultAccessLevel] = useState<ObjectGrantAccessLevel>(ObjectGrantAccessLevel.edit)
  const [defaultIncludeDescendants, setDefaultIncludeDescendants] = useState(true)
  const [keyword, setKeyword] = useState('')
  const [committedKeyword, setCommittedKeyword] = useState('')
  const [isComposing, setIsComposing] = useState(false)

  const updateMutation = useUpdateAssessmentSchemeCollaborators()

  const trimmedKeyword = committedKeyword.trim()
  const employeesQuery = useEmployeesListQuery(
    {
      ...(trimmedKeyword ? { keyword: trimmedKeyword } : {}),
      page: 1,
      page_size: 20,
    },
    sessionManager,
    {
      enabled: canManageCollaborators && canReadEmployees && granteeType === ObjectGrantGranteeType.employee,
      retry: false,
    },
  )

  const employeeCandidates = useMemo(
    () => (employeesQuery.data?.status === 200 ? employeesQuery.data.data.items : []),
    [employeesQuery.data],
  )

  const flatDepartments = useMemo(() => (departmentRoot ? flattenDepartmentTree(departmentRoot) : []), [departmentRoot])

  const filteredDepartments = useMemo(() => {
    if (!trimmedKeyword) {
      return flatDepartments
    }
    const lower = trimmedKeyword.toLowerCase()
    return flatDepartments.filter(
      (entry) =>
        entry.node.name.toLowerCase().includes(lower) || entry.pathNames.join(' / ').toLowerCase().includes(lower),
    )
  }, [flatDepartments, trimmedKeyword])

  const isDirty = useMemo(() => serializeDrafts(grants) !== savedSignature, [grants, savedSignature])

  const handleAddGrant = (item: { id: string; name: string }) => {
    onFeedbackChange(null)
    if (grants.some((g) => g.grantee_type === granteeType && g.grantee_id === item.id)) {
      return
    }
    setGrants((prev) => [
      ...prev,
      {
        grantee_type: granteeType,
        grantee_id: item.id,
        grantee_name: item.name,
        include_descendants: granteeType === ObjectGrantGranteeType.department ? defaultIncludeDescendants : false,
        access_level: defaultAccessLevel,
        granted_at: null,
      },
    ])
  }

  const handleRemoveGrant = (target: DraftCollaboratorGrant) => {
    onFeedbackChange(null)
    setGrants((prev) =>
      prev.filter((item) => !(item.grantee_type === target.grantee_type && item.grantee_id === target.grantee_id)),
    )
  }

  const handleSave = async () => {
    onFeedbackChange(null)
    try {
      const response = await updateMutation.mutateAsync({
        schemeId,
        data: {
          expected_collaborators_version: collaboratorsVersion,
          grants: grants.map((g) => ({
            grantee_type: g.grantee_type,
            grantee_id: g.grantee_id,
            include_descendants: g.grantee_type === ObjectGrantGranteeType.department ? g.include_descendants : false,
            access_level: g.access_level,
          })),
        },
      })
      if (response.status === 200) {
        const synced = toDrafts(response.data.grants)
        setGrants(synced)
        setSavedSignature(serializeDrafts(synced))
        setCollaboratorsVersion(response.data.collaborators_version)
        onFeedbackChange({ status: 'success', message: '协作者授权已保存' })
        await queryClient.invalidateQueries({
          queryKey: getListAssessmentSchemeCollaboratorsQueryKey(schemeId),
        })
      }
    } catch (error) {
      const resolved = resolveAssessmentActionError(error, {
        context: 'collaborators',
        expectedVersion: collaboratorsVersion,
      })
      if (resolved) {
        onFeedbackChange({ status: 'danger', message: resolved.message })
      }
    }
  }

  const handleDiscard = () => {
    const resetDrafts = toDrafts(initialGrants)
    setGrants(resetDrafts)
    setSavedSignature(serializeDrafts(resetDrafts))
    onFeedbackChange(null)
  }

  return (
    <Card className="rounded-lg border border-separator bg-surface p-0">
      <Card.Header className="flex flex-row flex-wrap items-center justify-between gap-2 border-b border-separator px-4 py-3">
        <div className="flex flex-wrap items-center gap-2">
          <Card.Title className="text-sm font-semibold text-foreground">协作者授权清单</Card.Title>
          <ProChip tone="default" className="tabular-nums">
            共 {formatNumber(grants.length)} 项
          </ProChip>
          {canManageCollaborators && isDirty ? <ProChip tone="warning">有未保存更改</ProChip> : null}
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <Button
            type="button"
            size="sm"
            variant="outline"
            isPending={isFetching}
            isDisabled={updateMutation.isPending}
            onPress={onRefresh}
          >
            <RefreshCw className="size-3.5" aria-hidden="true" />
            刷新
          </Button>
          {canManageCollaborators ? (
            <>
              {isDirty ? (
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  isDisabled={updateMutation.isPending}
                  onPress={handleDiscard}
                >
                  放弃更改
                </Button>
              ) : null}
              <Button
                type="button"
                size="sm"
                variant="primary"
                isPending={updateMutation.isPending}
                onPress={() => {
                  void handleSave()
                }}
              >
                保存协作者
              </Button>
            </>
          ) : null}
        </div>
      </Card.Header>

      <Card.Content className="flex flex-col gap-4 p-4">
        {feedback !== null ? (
          <div role={feedback.status === 'danger' ? 'alert' : 'status'}>
            <Alert status={feedback.status}>
              <Alert.Indicator />
              <Alert.Content>
                <Alert.Title>{feedback.message}</Alert.Title>
              </Alert.Content>
              <CloseButton
                aria-label="关闭协作者操作提示"
                onPress={() => {
                  onFeedbackChange(null)
                }}
              />
            </Alert>
          </div>
        ) : null}

        {!canManageCollaborators ? (
          <p className="rounded-md border border-separator bg-surface-secondary px-3 py-2 text-xs text-muted">
            当前为只读视图。仅考核方案负责人或具备目标部门域方案管理权限的管理员可增删协作者授权。
          </p>
        ) : (
          <div className="flex flex-col gap-3 rounded-lg border border-separator bg-surface-secondary p-3.5">
            <div className="flex flex-col gap-2 sm:flex-row sm:flex-wrap sm:items-center">
              <ProSelect
                aria-label="协作者类型"
                size="sm"
                fullWidth={false}
                className="w-full sm:w-28"
                value={granteeType}
                options={COLLABORATOR_GRANTEE_TYPE_OPTIONS}
                onChange={(nextValue) => {
                  if (
                    nextValue === ObjectGrantGranteeType.employee ||
                    nextValue === ObjectGrantGranteeType.department
                  ) {
                    setGranteeType(nextValue)
                    setKeyword('')
                    setCommittedKeyword('')
                  }
                }}
              />
              <ProSelect
                aria-label="默认协作权限"
                size="sm"
                fullWidth={false}
                className="w-full sm:w-28"
                value={defaultAccessLevel}
                options={COLLABORATOR_ACCESS_LEVEL_OPTIONS}
                onChange={(nextValue) => {
                  if (nextValue === ObjectGrantAccessLevel.read || nextValue === ObjectGrantAccessLevel.edit) {
                    setDefaultAccessLevel(nextValue)
                  }
                }}
              />
              <div className="min-w-0 flex-1">
                <Input
                  aria-label="搜索协作者"
                  value={keyword}
                  placeholder={
                    granteeType === ObjectGrantGranteeType.employee ? '输入员工姓名或工号搜索…' : '输入部门名称搜索…'
                  }
                  className="h-8 text-xs"
                  onCompositionStart={() => {
                    setIsComposing(true)
                  }}
                  onCompositionEnd={(event) => {
                    setIsComposing(false)
                    setCommittedKeyword(event.currentTarget.value)
                  }}
                  onChange={(event) => {
                    const next = event.target.value
                    setKeyword(next)
                    if (!isComposing) {
                      setCommittedKeyword(next)
                    }
                  }}
                />
              </div>
              {granteeType === ObjectGrantGranteeType.department ? (
                <ProCheckbox
                  checked={defaultIncludeDescendants}
                  onChange={setDefaultIncludeDescendants}
                  label="包含下级部门"
                />
              ) : null}
            </div>

            {granteeType === ObjectGrantGranteeType.employee ? (
              !canReadEmployees ? (
                <p className="text-xs text-muted">
                  当前账号缺少员工查看权限（user:employee:read），暂无法按员工目录检索添加协作者。
                </p>
              ) : employeesQuery.isPending ? (
                <p className="text-xs text-muted" role="status">
                  正在加载可选员工…
                </p>
              ) : employeeCandidates.length === 0 ? (
                <p className="text-xs text-muted">未找到匹配的员工记录。</p>
              ) : (
                <div className="max-h-44 overflow-y-auto overscroll-contain rounded-md border border-separator bg-surface">
                  <ul className="divide-y divide-separator">
                    {employeeCandidates.slice(0, 12).map((emp) => {
                      const alreadyAdded = grants.some(
                        (g) => g.grantee_type === ObjectGrantGranteeType.employee && g.grantee_id === emp.employee_id,
                      )
                      return (
                        <li key={emp.employee_id} className="flex items-center justify-between gap-2 px-3 py-2 text-xs">
                          <div className="min-w-0">
                            <span className="font-medium text-foreground">{emp.display_name}</span>
                            <span className="ml-2 font-mono text-muted">{emp.employee_no}</span>
                            <span className="ml-2 text-muted">{emp.primary_department.name}</span>
                          </div>
                          <Button
                            type="button"
                            size="sm"
                            variant="ghost"
                            isDisabled={alreadyAdded}
                            className="shrink-0 text-link"
                            onPress={() => {
                              handleAddGrant({ id: emp.employee_id, name: emp.display_name })
                            }}
                          >
                            <Plus className="size-3.5" aria-hidden="true" />
                            {alreadyAdded ? '已添加' : '添加'}
                          </Button>
                        </li>
                      )
                    })}
                  </ul>
                </div>
              )
            ) : !canReadDepartments ? (
              <p className="text-xs text-muted">
                当前账号缺少部门树查看权限（org:department:read），暂无法按部门目录检索添加协作者。
              </p>
            ) : filteredDepartments.length === 0 ? (
              <p className="text-xs text-muted">未找到匹配的部门。</p>
            ) : (
              <div className="max-h-44 overflow-y-auto overscroll-contain rounded-md border border-separator bg-surface">
                <ul className="divide-y divide-separator">
                  {filteredDepartments.slice(0, 15).map((entry) => {
                    const deptId = entry.node.department_id
                    const alreadyAdded = grants.some(
                      (g) => g.grantee_type === ObjectGrantGranteeType.department && g.grantee_id === deptId,
                    )
                    const fullPath = entry.pathNames.join(' / ')
                    return (
                      <li key={deptId} className="flex items-center justify-between gap-2 px-3 py-2 text-xs">
                        <div className="min-w-0">
                          <span className="font-medium text-foreground">{entry.node.name}</span>
                          {entry.depth > 0 ? (
                            <span className="ml-2 truncate text-muted" title={fullPath}>
                              {fullPath}
                            </span>
                          ) : null}
                        </div>
                        <Button
                          type="button"
                          size="sm"
                          variant="ghost"
                          isDisabled={alreadyAdded}
                          className="shrink-0 text-link"
                          onPress={() => {
                            handleAddGrant({ id: deptId, name: entry.node.name })
                          }}
                        >
                          <Plus className="size-3.5" aria-hidden="true" />
                          {alreadyAdded ? '已添加' : '添加'}
                        </Button>
                      </li>
                    )
                  })}
                </ul>
              </div>
            )}
          </div>
        )}

        {grants.length === 0 ? (
          <div className="flex flex-col items-center justify-center gap-2 py-8 text-center">
            <Users className="size-8 text-muted" aria-hidden="true" />
            <p className="text-sm font-medium text-foreground">暂未配置协作者</p>
            <p className="max-w-md text-xs leading-relaxed text-muted">
              当前仅考核方案负责人与具备目标部门域管理权限的管理员可访问与维护本方案。
              {canManageCollaborators ? '可通过上方按员工或按部门添加对象级协作者。' : ''}
            </p>
          </div>
        ) : (
          <ul className="flex flex-col gap-2" aria-label="已配置的考核方案协作者">
            {grants.map((grant) => {
              const levelMeta = COLLABORATOR_ACCESS_LEVEL_META[grant.access_level]
              return (
                <li
                  key={`${grant.grantee_type}:${grant.grantee_id}`}
                  className="flex flex-col gap-2 rounded-md border border-separator bg-surface-secondary px-3 py-2.5 sm:flex-row sm:items-center sm:justify-between"
                >
                  <div className="flex min-w-0 flex-wrap items-center gap-2">
                    <ProChip tone="default">{COLLABORATOR_GRANTEE_TYPE_LABELS[grant.grantee_type]}</ProChip>
                    <span className="text-sm font-medium break-words text-foreground">{grant.grantee_name}</span>
                    {grant.grantee_type === ObjectGrantGranteeType.department && !canManageCollaborators ? (
                      <ProChip tone="accent">{grant.include_descendants ? '含下级部门' : '仅本部门'}</ProChip>
                    ) : null}
                    {grant.granted_at ? (
                      <span className="text-xs whitespace-nowrap text-muted tabular-nums">
                        授权于 {formatDateTime(grant.granted_at, { emptyText: EMPTY_DISPLAY })}
                      </span>
                    ) : (
                      <ProChip tone="warning">待保存</ProChip>
                    )}
                  </div>

                  <div className="flex shrink-0 flex-wrap items-center gap-2">
                    {canManageCollaborators && grant.grantee_type === ObjectGrantGranteeType.department ? (
                      <ProCheckbox
                        aria-label={`${grant.grantee_name} 包含下级部门`}
                        checked={grant.include_descendants}
                        label="含下级部门"
                        onChange={(checked) => {
                          onFeedbackChange(null)
                          setGrants((prev) =>
                            prev.map((item) =>
                              item.grantee_type === grant.grantee_type && item.grantee_id === grant.grantee_id
                                ? { ...item, include_descendants: checked }
                                : item,
                            ),
                          )
                        }}
                      />
                    ) : null}

                    {canManageCollaborators ? (
                      <>
                        <ProSelect
                          aria-label={`设置 ${grant.grantee_name} 的协作权限`}
                          size="sm"
                          fullWidth={false}
                          className="w-24"
                          value={grant.access_level}
                          options={COLLABORATOR_ACCESS_LEVEL_OPTIONS}
                          onChange={(nextValue) => {
                            if (
                              nextValue === ObjectGrantAccessLevel.read ||
                              nextValue === ObjectGrantAccessLevel.edit
                            ) {
                              onFeedbackChange(null)
                              setGrants((prev) =>
                                prev.map((item) =>
                                  item.grantee_type === grant.grantee_type && item.grantee_id === grant.grantee_id
                                    ? { ...item, access_level: nextValue }
                                    : item,
                                ),
                              )
                            }
                          }}
                        />
                        <Button
                          type="button"
                          isIconOnly
                          size="sm"
                          variant="ghost"
                          aria-label={`移除协作者 ${grant.grantee_name}`}
                          onPress={() => {
                            handleRemoveGrant(grant)
                          }}
                        >
                          <Trash2 className="size-3.5 text-danger" aria-hidden="true" />
                        </Button>
                      </>
                    ) : (
                      <ProChip tone={levelMeta.tone}>{levelMeta.label}</ProChip>
                    )}
                  </div>
                </li>
              )
            })}
          </ul>
        )}
      </Card.Content>
    </Card>
  )
}

export function AssessmentCollaboratorsSection(props: AssessmentCollaboratorsSectionProps) {
  const { schemeId, sessionManager = defaultSessionManager } = props
  const [feedback, setFeedback] = useState<{ status: 'success' | 'danger'; message: string } | null>(null)
  const [refreshToken, setRefreshToken] = useState(0)
  const collaboratorsQuery = useAssessmentSchemeCollaboratorsQuery(schemeId, sessionManager)

  if (collaboratorsQuery.isPending) {
    return (
      <Card className="rounded-lg border border-separator bg-surface p-8">
        <div className="text-center text-sm text-muted" role="status">
          正在加载协作者清单…
        </div>
      </Card>
    )
  }

  if (collaboratorsQuery.isError) {
    const resolved = resolveAssessmentActionError(collaboratorsQuery.error, { context: 'collaborators' })
    return (
      <div role="alert">
        <Alert status="danger">
          <Alert.Indicator />
          <Alert.Content>
            <Alert.Title>{resolved?.message ?? '加载协作者列表失败，请重试'}</Alert.Title>
          </Alert.Content>
          <Button
            type="button"
            size="sm"
            variant="outline"
            onPress={() => {
              void collaboratorsQuery.refetch()
            }}
          >
            重试
          </Button>
        </Alert>
      </div>
    )
  }

  if (collaboratorsQuery.data.status !== 200) {
    throw new Error(`加载协作者列表返回了非预期的状态码 ${String(collaboratorsQuery.data.status)}`)
  }
  const serverGrants = collaboratorsQuery.data.data.grants
  const serverVersion = collaboratorsQuery.data.data.collaborators_version
  const resetKey = `${schemeId}:${String(refreshToken)}`

  return (
    <CollaboratorsEditorBody
      key={resetKey}
      {...props}
      initialGrants={serverGrants}
      initialVersion={serverVersion}
      isFetching={collaboratorsQuery.isFetching}
      feedback={feedback}
      onFeedbackChange={setFeedback}
      onRefresh={() => {
        setFeedback(null)
        void collaboratorsQuery.refetch().then(() => {
          setRefreshToken((prev) => prev + 1)
        })
      }}
    />
  )
}
