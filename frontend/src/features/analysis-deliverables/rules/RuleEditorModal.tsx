import { Alert, Button, Chip, Input, Label, Modal, TextArea, TextField } from '@heroui/react'
import { ArrowDown, ArrowUp, Plus, Trash2, X } from 'lucide-react'
import { useState } from 'react'

import {
  AnalysisRuleKind,
  StandardizationRuleEntryKind,
  StandardizationRuleEntryOperation,
  type AnalysisProjectItem,
  type RuleSetCreate,
  type RuleSetItem,
  type RuleVersionPublish,
  type StandardizationRuleEntry,
} from '@/api/generated/model'
import { ProCheckbox } from '@/components/common/ProCheckbox'
import { ProNumberInput } from '@/components/common/ProNumberInput'
import { ProSelect } from '@/components/common/ProSelect'
import {
  createEmptyDraftRuleEntry,
  ENTRY_KIND_OPTIONS,
  entryToDraft,
  NORMALIZE_OP_OPTIONS,
  RULE_KIND_LABELS,
  RULE_KIND_OPTIONS,
  serializeDraftRuleEntries,
  type DraftRuleEntry,
} from '@/features/analysis-deliverables/rules/rule-helpers'
import { buildProjectAssignmentOptions, SCOPE_STANDALONE } from '@/features/analysis-deliverables/utils/scope'

export interface RuleEditorModalProps {
  mode: 'create' | 'publish'
  isOpen: boolean
  initialRuleSet?: RuleSetItem | null
  /** 可选：来自人工勾选后的 AI 推荐值映射候选（新建时预填，发布新版本时追加在既有规则后）。 */
  prefilledEntries?: readonly StandardizationRuleEntry[]
  prefilledChangeNote?: string
  projects: readonly AnalysisProjectItem[]
  isSubmitting: boolean
  submitError: string | null
  onClose: () => void
  onSubmitCreate: (payload: RuleSetCreate) => void
  onSubmitPublish: (ruleSetId: string, payload: RuleVersionPublish) => void
}

interface SourceTagInputProps {
  sources: readonly string[]
  onChange: (nextSources: string[]) => void
  entryIndex: number
}

function SourceTagInput({ sources, onChange, entryIndex }: SourceTagInputProps) {
  const [pending, setPending] = useState('')

  const commitPending = () => {
    const tokens = pending
      .split(/[,，\n]/)
      .map((item) => item.trim())
      .filter(Boolean)
    if (tokens.length === 0) {
      return
    }
    const merged = [...sources]
    for (const token of tokens) {
      if (!merged.includes(token)) {
        merged.push(token)
      }
    }
    onChange(merged)
    setPending('')
  }

  return (
    <div className="flex flex-col gap-1.5">
      <div className="flex items-center gap-1.5">
        <Input
          aria-label={`第 ${String(entryIndex + 1)} 条规则原始同义来源值`}
          placeholder="输入同义原始值，逗号或回车添加（如 华东大区, 华东区）"
          value={pending}
          onChange={(event) => {
            setPending(event.target.value)
          }}
          onKeyDown={(event) => {
            if (event.key === 'Enter' && !event.nativeEvent.isComposing) {
              event.preventDefault()
              commitPending()
            }
          }}
          className="min-w-0 flex-1"
        />
        <Button type="button" size="sm" variant="outline" onPress={commitPending}>
          添加源值
        </Button>
      </div>
      {sources.length > 0 ? (
        <div className="flex flex-wrap gap-1">
          {sources.map((src) => (
            <Chip key={src} size="sm" variant="soft" color="accent" className="rounded-sm">
              <Chip.Label>{src}</Chip.Label>
              <button
                type="button"
                aria-label={`移除源值 ${src}`}
                onClick={() => {
                  onChange(sources.filter((item) => item !== src))
                }}
                className="ms-1 inline-flex items-center text-accent-soft-foreground hover:opacity-80"
              >
                <X className="size-3" aria-hidden="true" />
              </button>
            </Chip>
          ))}
        </div>
      ) : (
        <p className="text-xs text-muted">尚未添加同义来源值，可一次粘贴多个以逗号分隔。</p>
      )}
    </div>
  )
}

export function RuleEditorModal({
  mode,
  isOpen,
  initialRuleSet,
  prefilledEntries,
  prefilledChangeNote,
  projects,
  isSubmitting,
  submitError,
  onClose,
  onSubmitCreate,
  onSubmitPublish,
}: RuleEditorModalProps) {
  const isPublish = mode === 'publish' && initialRuleSet != null

  const [name, setName] = useState(() => (isPublish ? initialRuleSet.name : ''))
  const [description, setDescription] = useState(() => (isPublish ? (initialRuleSet.description ?? '') : ''))
  const [projectChoice, setProjectChoice] = useState(() =>
    isPublish ? (initialRuleSet.project_id ?? SCOPE_STANDALONE) : SCOPE_STANDALONE,
  )
  const [ruleKind, setRuleKind] = useState<AnalysisRuleKind>(() =>
    isPublish ? initialRuleSet.rule_kind : AnalysisRuleKind.value_mapping,
  )
  const [changeNote, setChangeNote] = useState(() => prefilledChangeNote ?? '')
  const [entries, setEntries] = useState<DraftRuleEntry[]>(() => {
    const extraDrafts = (prefilledEntries ?? []).map((entry) =>
      entryToDraft(entry, isPublish ? initialRuleSet.rule_kind : AnalysisRuleKind.value_mapping),
    )
    if (isPublish) {
      const existingDrafts = (initialRuleSet.latest_rules ?? []).map((entry) =>
        entryToDraft(entry, initialRuleSet.rule_kind),
      )
      const combined = [...existingDrafts, ...extraDrafts]
      return combined.length > 0 ? combined : [createEmptyDraftRuleEntry(initialRuleSet.rule_kind)]
    }
    return extraDrafts.length > 0 ? extraDrafts : [createEmptyDraftRuleEntry(AnalysisRuleKind.value_mapping)]
  })
  const [localError, setLocalError] = useState<string | null>(null)

  const projectOptions = buildProjectAssignmentOptions(projects)

  const handleRuleKindChange = (nextRaw: string) => {
    const nextKind = nextRaw as AnalysisRuleKind
    setRuleKind(nextKind)
    if (nextKind !== AnalysisRuleKind.composite) {
      setEntries((prev) =>
        prev.map((item) => ({
          ...item,
          kind: nextKind,
        })),
      )
    }
  }

  const updateEntry = (localKey: string, patch: Partial<DraftRuleEntry>) => {
    setEntries((prev) => prev.map((item) => (item.localKey === localKey ? { ...item, ...patch } : item)))
  }

  const moveEntry = (index: number, delta: -1 | 1) => {
    const target = index + delta
    if (target < 0 || target >= entries.length) {
      return
    }
    setEntries((prev) => {
      const copy = [...prev]
      const current = copy[index]
      const swap = copy[target]
      if (!current || !swap) {
        return prev
      }
      copy[index] = swap
      copy[target] = current
      return copy
    })
  }

  const handleSubmit = () => {
    const trimmedName = name.trim()
    if (!trimmedName) {
      setLocalError('请填写规则集名称')
      return
    }
    if (trimmedName.length > 80) {
      setLocalError('规则集名称不能超过 80 个字符')
      return
    }
    const serialized = serializeDraftRuleEntries(entries, ruleKind)
    if (!serialized.ok) {
      setLocalError(serialized.error)
      return
    }
    setLocalError(null)

    const cleanedDescription = description.trim() || null
    const cleanedNote = changeNote.trim() || null

    if (isPublish) {
      onSubmitPublish(initialRuleSet.id, {
        expected_version: initialRuleSet.version,
        name: trimmedName,
        description: cleanedDescription,
        rules: serialized.entries,
        change_note: cleanedNote,
      })
      return
    }

    onSubmitCreate({
      name: trimmedName,
      description: cleanedDescription,
      project_id: projectChoice === SCOPE_STANDALONE ? null : projectChoice,
      rule_kind: ruleKind,
      rules: serialized.entries,
      change_note: cleanedNote,
    })
  }

  const displayError = localError ?? submitError

  return (
    <Modal.Backdrop
      isOpen={isOpen}
      onOpenChange={(open) => {
        if (!open) onClose()
      }}
    >
      <Modal.Container placement="center" className="p-4 sm:p-6">
        <Modal.Dialog className="flex max-h-[min(85dvh,840px)] w-full max-w-[880px] flex-col overflow-hidden rounded-lg">
          <Modal.CloseTrigger />
          <Modal.Header className="shrink-0">
            <Modal.Heading>
              {isPublish
                ? `发布规则集新版本（当前 v${String(initialRuleSet.latest_version)} → v${String(initialRuleSet.latest_version + 1)}）`
                : '新建业务标准化规则集（发布 v1）'}
            </Modal.Heading>
            <p className="mt-1 text-xs text-muted">
              {isPublish
                ? '每次发布会生成不可变历史版本，已固定旧版本的画布与报告不会被动漂移。'
                : '创建后即刻发布不可变 v1 版本，供画布「规则标准化」节点与项目复用。'}
            </p>
          </Modal.Header>

          <Modal.Body className="flex min-h-0 flex-1 flex-col gap-4 overflow-y-auto overscroll-contain py-3">
            {displayError ? (
              <Alert status="danger">
                <Alert.Indicator />
                <Alert.Content>
                  <Alert.Title>{displayError}</Alert.Title>
                </Alert.Content>
              </Alert>
            ) : null}

            <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
              <TextField isRequired value={name} onChange={setName}>
                <Label>规则集名称</Label>
                <Input placeholder="例如：区域标准名称映射表" maxLength={80} />
              </TextField>

              {isPublish ? (
                <div className="flex flex-col gap-1">
                  <span className="text-xs font-medium text-foreground">规则集类型（不可变更）</span>
                  <div className="flex h-8 items-center rounded-md border border-separator bg-surface-secondary px-2.5 text-sm text-muted">
                    {RULE_KIND_LABELS[ruleKind]}
                  </div>
                </div>
              ) : (
                <ProSelect
                  label="规则集类型"
                  value={ruleKind}
                  options={RULE_KIND_OPTIONS}
                  onChange={handleRuleKindChange}
                />
              )}

              {!isPublish ? (
                <ProSelect
                  label="归属范围"
                  value={projectChoice}
                  options={projectOptions}
                  onChange={setProjectChoice}
                />
              ) : null}

              <TextField value={changeNote} onChange={setChangeNote}>
                <Label>{isPublish ? '本次发版变更说明（change_note）' : '初始 v1 发布说明'}</Label>
                <Input placeholder="说明业务口径调整原因，便于版本差异审查" maxLength={255} />
              </TextField>
            </div>

            <TextField value={description} onChange={setDescription}>
              <Label>业务口径概述（可选）</Label>
              <TextArea rows={2} placeholder="描述该规则集适用的业务字段与统一标准…" maxLength={500} />
            </TextField>

            <div className="flex flex-col gap-2.5">
              <div className="flex items-center justify-between gap-2">
                <div>
                  <h3 className="text-sm font-semibold text-foreground">
                    规则条目清单（共 <span className="tabular-nums">{entries.length}</span> 条）
                  </h3>
                  <p className="text-xs text-muted">填写稳定 rule_id 可在跨版本差异对比中精确配对修改前后口径。</p>
                </div>
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  onPress={() => {
                    setEntries((prev) => [...prev, createEmptyDraftRuleEntry(ruleKind)])
                  }}
                >
                  <Plus className="size-3.5" aria-hidden="true" />
                  <span>新增规则条目</span>
                </Button>
              </div>

              <div className="flex flex-col gap-2.5">
                {entries.map((entry, idx) => {
                  const effectiveKind = ruleKind === AnalysisRuleKind.composite ? entry.kind : ruleKind
                  return (
                    <div
                      key={entry.localKey}
                      className="flex flex-col gap-2.5 rounded-md border border-separator bg-surface-secondary p-3"
                    >
                      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-separator pb-2">
                        <span className="text-xs font-semibold text-foreground tabular-nums">条目 #{idx + 1}</span>
                        <div className="flex items-center gap-1">
                          <Button
                            type="button"
                            isIconOnly
                            size="sm"
                            variant="ghost"
                            aria-label={`上移条目 ${String(idx + 1)}`}
                            isDisabled={idx === 0}
                            onPress={() => {
                              moveEntry(idx, -1)
                            }}
                          >
                            <ArrowUp className="size-3.5" aria-hidden="true" />
                          </Button>
                          <Button
                            type="button"
                            isIconOnly
                            size="sm"
                            variant="ghost"
                            aria-label={`下移条目 ${String(idx + 1)}`}
                            isDisabled={idx === entries.length - 1}
                            onPress={() => {
                              moveEntry(idx, 1)
                            }}
                          >
                            <ArrowDown className="size-3.5" aria-hidden="true" />
                          </Button>
                          <Button
                            type="button"
                            isIconOnly
                            size="sm"
                            variant="ghost"
                            aria-label={`删除条目 ${String(idx + 1)}`}
                            isDisabled={entries.length <= 1}
                            className="text-danger"
                            onPress={() => {
                              setEntries((prev) => prev.filter((item) => item.localKey !== entry.localKey))
                            }}
                          >
                            <Trash2 className="size-3.5" aria-hidden="true" />
                          </Button>
                        </div>
                      </div>

                      <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-3">
                        <TextField
                          value={entry.rule_id}
                          onChange={(val) => {
                            updateEntry(entry.localKey, { rule_id: val })
                          }}
                        >
                          <Label>规则标识 rule_id（可选）</Label>
                          <Input placeholder="例如：region_east" maxLength={64} />
                        </TextField>

                        {ruleKind === AnalysisRuleKind.composite ? (
                          <ProSelect
                            label="条目类型"
                            value={entry.kind}
                            options={ENTRY_KIND_OPTIONS}
                            onChange={(val) => {
                              updateEntry(entry.localKey, {
                                kind: val as NonNullable<StandardizationRuleEntryKind>,
                              })
                            }}
                          />
                        ) : null}

                        <ProNumberInput
                          label="执行优先级（0-10000）"
                          value={entry.priority}
                          min={0}
                          max={10000}
                          onChange={(val) => {
                            updateEntry(entry.localKey, { priority: val ?? 0 })
                          }}
                        />

                        <div className="flex items-end pb-1">
                          <ProCheckbox
                            checked={entry.case_sensitive}
                            onChange={(checked) => {
                              updateEntry(entry.localKey, { case_sensitive: checked })
                            }}
                            label="区分大小写"
                          />
                        </div>
                      </div>

                      {effectiveKind === StandardizationRuleEntryKind.value_mapping ? (
                        <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2">
                          <div className="flex flex-col gap-1">
                            <span className="text-xs font-medium text-foreground">同义原始取值（sources）</span>
                            <SourceTagInput
                              sources={entry.sources}
                              entryIndex={idx}
                              onChange={(nextSources) => {
                                updateEntry(entry.localKey, { sources: nextSources })
                              }}
                            />
                          </div>
                          <TextField
                            isRequired
                            value={entry.target}
                            onChange={(val) => {
                              updateEntry(entry.localKey, { target: val })
                            }}
                          >
                            <Label>目标标准值（target）</Label>
                            <Input placeholder="例如：华东" maxLength={256} />
                          </TextField>
                        </div>
                      ) : effectiveKind === StandardizationRuleEntryKind.regex_replace ? (
                        <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2">
                          <TextField
                            isRequired
                            value={entry.pattern}
                            onChange={(val) => {
                              updateEntry(entry.localKey, { pattern: val })
                            }}
                          >
                            <Label>匹配正则表达式（pattern）</Label>
                            <Input placeholder="例如：^SH-(\\d+)$" maxLength={256} className="font-mono" />
                          </TextField>
                          <TextField
                            value={entry.replacement}
                            onChange={(val) => {
                              updateEntry(entry.localKey, { replacement: val })
                            }}
                          >
                            <Label>替换输出文本（replacement）</Label>
                            <Input placeholder="例如：上海-$1" maxLength={256} className="font-mono" />
                          </TextField>
                        </div>
                      ) : (
                        <ProSelect
                          label="文本归一化算子（operation）"
                          value={entry.operation}
                          options={NORMALIZE_OP_OPTIONS}
                          onChange={(val) => {
                            updateEntry(entry.localKey, {
                              operation: val as NonNullable<StandardizationRuleEntryOperation>,
                            })
                          }}
                        />
                      )}

                      <TextField
                        value={entry.note}
                        onChange={(val) => {
                          updateEntry(entry.localKey, { note: val })
                        }}
                      >
                        <Label>业务口径说明（note，可选）</Label>
                        <Input placeholder="说明该条目归并或清洗的业务背景" maxLength={255} />
                      </TextField>
                    </div>
                  )
                })}
              </div>
            </div>
          </Modal.Body>

          <Modal.Footer className="shrink-0">
            <Button type="button" variant="outline" isDisabled={isSubmitting} onPress={onClose}>
              取消
            </Button>
            <Button type="button" variant="primary" isPending={isSubmitting} onPress={handleSubmit}>
              {isPublish ? '发布新版本' : '创建并发布 v1'}
            </Button>
          </Modal.Footer>
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}
