import { Alert, Button, Input, Label, Modal, TextField } from '@heroui/react'
import { Plus, Trash2 } from 'lucide-react'
import { useState } from 'react'

import { DashboardGlobalFilterKind, type CanvasItem, type DashboardGlobalFilter } from '@/api/generated/model'
import { ProSelect } from '@/components/common/ProSelect'
import { GLOBAL_FILTER_KIND_OPTIONS } from '@/features/analysis-deliverables/dashboards/dashboard-helpers'
import {
  getCanvasParameterOptions,
  isValidIdentifier,
  isValidWidgetId,
  sanitizeIdentifier,
} from '@/features/analysis-deliverables/utils/canvas-helpers'

export interface DashboardFiltersModalProps {
  isOpen: boolean
  initialFilters: readonly DashboardGlobalFilter[]
  canvases: readonly CanvasItem[]
  onClose: () => void
  onSave: (filters: DashboardGlobalFilter[]) => void
}

interface DraftFilterBinding {
  localKey: string
  canvas_id: string
  parameter_name: string
}

interface DraftFilter {
  localKey: string
  filter_id: string
  label: string
  kind: DashboardGlobalFilterKind
  parameter_name: string
  default_value: string
  bindings: DraftFilterBinding[]
}

let filterDraftSeq = 0
function nextKey(prefix: string): string {
  filterDraftSeq += 1
  return `${prefix}-${String(filterDraftSeq)}`
}

function toDraft(item: DashboardGlobalFilter): DraftFilter {
  return {
    localKey: nextKey('flt'),
    filter_id: item.filter_id,
    label: item.label,
    kind: item.kind ?? DashboardGlobalFilterKind.dimension,
    parameter_name: item.parameter_name ?? '',
    default_value: item.default_value === null || item.default_value === undefined ? '' : String(item.default_value),
    bindings: (item.bindings ?? []).map((b) => ({
      localKey: nextKey('bind'),
      canvas_id: b.canvas_id,
      parameter_name: b.parameter_name,
    })),
  }
}

export function DashboardFiltersModal({
  isOpen,
  initialFilters,
  canvases,
  onClose,
  onSave,
}: DashboardFiltersModalProps) {
  const [filters, setFilters] = useState<DraftFilter[]>(() => initialFilters.map(toDraft))
  const [localError, setLocalError] = useState<string | null>(null)

  const canvasOptions = canvases.map((c) => ({ value: c.id, label: c.name, meta: `v${String(c.version)}` }))

  const updateFilter = (localKey: string, patch: Partial<DraftFilter>) => {
    setFilters((prev) => prev.map((item) => (item.localKey === localKey ? { ...item, ...patch } : item)))
  }

  const handleSave = () => {
    const seenIds = new Set<string>()
    const result: DashboardGlobalFilter[] = []

    for (let i = 0; i < filters.length; i += 1) {
      const f = filters[i]
      if (!f) continue
      const idxLabel = `第 ${String(i + 1)} 个筛选器`
      const cleanId = f.filter_id.trim()
      const cleanLabel = f.label.trim()
      const cleanParam = f.parameter_name.trim() || null

      if (!isValidWidgetId(cleanId)) {
        setLocalError(`${idxLabel}标识格式无效（1-64 位字母/数字/下划线/连字符）`)
        return
      }
      if (seenIds.has(cleanId)) {
        setLocalError(`存在重复的全局筛选器标识：${cleanId}`)
        return
      }
      seenIds.add(cleanId)

      if (!cleanLabel) {
        setLocalError(`${idxLabel}显示名称不能为空`)
        return
      }
      if (cleanParam && !isValidIdentifier(cleanParam)) {
        setLocalError(`${idxLabel}默认参数名无效（须以小写字母开头）`)
        return
      }

      let defaultValue: string | number | null = null
      const rawDefault = f.default_value.trim()
      if (rawDefault !== '') {
        if (f.kind === DashboardGlobalFilterKind.number) {
          const parsed = Number(rawDefault)
          if (!Number.isFinite(parsed)) {
            setLocalError(`${idxLabel}为数值类型，默认值须为有效数字`)
            return
          }
          defaultValue = parsed
        } else {
          defaultValue = rawDefault
        }
      }

      const validBindings = []
      for (const binding of f.bindings) {
        if (!binding.canvas_id || !binding.parameter_name.trim()) {
          continue
        }
        if (!isValidIdentifier(binding.parameter_name.trim())) {
          setLocalError(`${idxLabel}画布参数绑定名「${binding.parameter_name}」格式无效`)
          return
        }
        validBindings.push({
          canvas_id: binding.canvas_id,
          parameter_name: binding.parameter_name.trim(),
          widget_ids: [],
        })
      }

      result.push({
        filter_id: cleanId,
        label: cleanLabel,
        kind: f.kind,
        parameter_name: cleanParam,
        default_value: defaultValue,
        bindings: validBindings,
      })
    }

    setLocalError(null)
    onSave(result)
  }

  return (
    <Modal.Backdrop
      isOpen={isOpen}
      onOpenChange={(open) => {
        if (!open) onClose()
      }}
    >
      <Modal.Container placement="center" className="p-4 sm:p-6">
        <Modal.Dialog className="flex max-h-[min(85dvh,840px)] w-full max-w-[760px] flex-col overflow-hidden rounded-lg">
          <Modal.CloseTrigger />
          <Modal.Header className="shrink-0">
            <Modal.Heading>配置仪表盘全局筛选器</Modal.Heading>
            <p className="mt-1 text-xs text-muted">
              全局筛选器可将筛选值分发到多张画布的同名或指定参数，实时驱动全盘重算。
            </p>
          </Modal.Header>

          <Modal.Body className="flex min-h-0 flex-1 flex-col gap-3 overflow-y-auto overscroll-contain py-3">
            {localError ? (
              <Alert status="danger">
                <Alert.Indicator />
                <Alert.Content>
                  <Alert.Title>{localError}</Alert.Title>
                </Alert.Content>
              </Alert>
            ) : null}

            <div className="flex items-center justify-between">
              <span className="text-xs font-semibold text-foreground tabular-nums">
                已配置 {filters.length} 个全局筛选器（上限 16 个）
              </span>
              <Button
                type="button"
                size="sm"
                variant="outline"
                isDisabled={filters.length >= 16}
                onPress={() => {
                  setFilters((prev) => [
                    ...prev,
                    {
                      localKey: nextKey('flt'),
                      filter_id: sanitizeIdentifier(`filter_${String(prev.length + 1)}`, 'filter'),
                      label: '',
                      kind: DashboardGlobalFilterKind.dimension,
                      parameter_name: '',
                      default_value: '',
                      bindings: [],
                    },
                  ])
                }}
              >
                <Plus className="size-3.5" aria-hidden="true" />
                <span>新增筛选器</span>
              </Button>
            </div>

            {filters.length === 0 ? (
              <div className="rounded-md border border-dashed border-separator bg-surface-secondary p-6 text-center text-xs text-muted">
                尚未配置全局筛选器，点击「新增筛选器」添加跨画布筛选条件。
              </div>
            ) : (
              <div className="flex flex-col gap-3">
                {filters.map((flt, idx) => (
                  <div
                    key={flt.localKey}
                    className="flex flex-col gap-2.5 rounded-md border border-separator bg-surface-secondary p-3"
                  >
                    <div className="flex items-center justify-between border-b border-separator pb-2">
                      <span className="text-xs font-semibold text-foreground tabular-nums">筛选器 #{idx + 1}</span>
                      <Button
                        type="button"
                        isIconOnly
                        size="sm"
                        variant="ghost"
                        aria-label={`删除筛选器 ${String(idx + 1)}`}
                        className="text-danger"
                        onPress={() => {
                          setFilters((prev) => prev.filter((item) => item.localKey !== flt.localKey))
                        }}
                      >
                        <Trash2 className="size-3.5" aria-hidden="true" />
                      </Button>
                    </div>

                    <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2">
                      <TextField
                        isRequired
                        value={flt.label}
                        onChange={(val) => {
                          updateFilter(flt.localKey, { label: val })
                        }}
                      >
                        <Label>显示名称</Label>
                        <Input placeholder="例如：业务大区" maxLength={80} />
                      </TextField>
                      <TextField
                        isRequired
                        value={flt.filter_id}
                        onChange={(val) => {
                          updateFilter(flt.localKey, { filter_id: val })
                        }}
                      >
                        <Label>筛选器标识（filter_id）</Label>
                        <Input placeholder="例如：region_filter" maxLength={64} className="font-mono" />
                      </TextField>
                      <ProSelect
                        label="筛选类型"
                        value={flt.kind}
                        options={GLOBAL_FILTER_KIND_OPTIONS}
                        onChange={(val) => {
                          updateFilter(flt.localKey, { kind: val as DashboardGlobalFilterKind })
                        }}
                      />
                      <TextField
                        value={flt.parameter_name}
                        onChange={(val) => {
                          updateFilter(flt.localKey, { parameter_name: val })
                        }}
                      >
                        <Label>默认匹配画布参数名（可选）</Label>
                        <Input placeholder="例如：region" className="font-mono" />
                      </TextField>
                      <TextField
                        value={flt.default_value}
                        onChange={(val) => {
                          updateFilter(flt.localKey, { default_value: val })
                        }}
                      >
                        <Label>默认值（可选）</Label>
                        <Input placeholder="留空表示默认不限制" />
                      </TextField>
                    </div>

                    <div className="flex flex-col gap-1.5 border-t border-separator pt-2">
                      <div className="flex items-center justify-between">
                        <span className="text-[11px] font-medium text-muted">指定画布参数映射（可选）</span>
                        <Button
                          type="button"
                          size="sm"
                          variant="ghost"
                          onPress={() => {
                            updateFilter(flt.localKey, {
                              bindings: [
                                ...flt.bindings,
                                {
                                  localKey: nextKey('bind'),
                                  canvas_id: canvases[0]?.id ?? '',
                                  parameter_name: flt.parameter_name || '',
                                },
                              ],
                            })
                          }}
                        >
                          <Plus className="size-3" aria-hidden="true" />
                          <span>添加映射</span>
                        </Button>
                      </div>
                      {flt.bindings.map((binding) => {
                        const targetCanvas = canvases.find((c) => c.id === binding.canvas_id)
                        const paramOptions = getCanvasParameterOptions(targetCanvas)
                        return (
                          <div
                            key={binding.localKey}
                            className="grid grid-cols-1 items-end gap-2 sm:grid-cols-[minmax(0,1fr)_minmax(0,1fr)_auto]"
                          >
                            <ProSelect
                              label="目标画布"
                              size="sm"
                              value={binding.canvas_id}
                              options={canvasOptions}
                              onChange={(nextCid) => {
                                updateFilter(flt.localKey, {
                                  bindings: flt.bindings.map((b) =>
                                    b.localKey === binding.localKey ? { ...b, canvas_id: nextCid } : b,
                                  ),
                                })
                              }}
                            />
                            {paramOptions.length > 0 ? (
                              <ProSelect
                                label="画布参数名"
                                size="sm"
                                value={binding.parameter_name}
                                options={paramOptions}
                                onChange={(nextParam) => {
                                  updateFilter(flt.localKey, {
                                    bindings: flt.bindings.map((b) =>
                                      b.localKey === binding.localKey ? { ...b, parameter_name: nextParam } : b,
                                    ),
                                  })
                                }}
                              />
                            ) : (
                              <TextField
                                value={binding.parameter_name}
                                onChange={(nextParam) => {
                                  updateFilter(flt.localKey, {
                                    bindings: flt.bindings.map((b) =>
                                      b.localKey === binding.localKey ? { ...b, parameter_name: nextParam } : b,
                                    ),
                                  })
                                }}
                              >
                                <Label>画布参数名</Label>
                                <Input placeholder="如 target_region" className="font-mono" />
                              </TextField>
                            )}
                            <Button
                              type="button"
                              isIconOnly
                              size="sm"
                              variant="ghost"
                              aria-label="移除画布参数映射"
                              className="text-danger"
                              onPress={() => {
                                updateFilter(flt.localKey, {
                                  bindings: flt.bindings.filter((b) => b.localKey !== binding.localKey),
                                })
                              }}
                            >
                              <Trash2 className="size-3.5" aria-hidden="true" />
                            </Button>
                          </div>
                        )
                      })}
                    </div>
                  </div>
                ))}
              </div>
            )}
          </Modal.Body>

          <Modal.Footer className="shrink-0">
            <Button type="button" variant="outline" onPress={onClose}>
              取消
            </Button>
            <Button type="button" variant="primary" onPress={handleSave}>
              应用筛选器配置
            </Button>
          </Modal.Footer>
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}
