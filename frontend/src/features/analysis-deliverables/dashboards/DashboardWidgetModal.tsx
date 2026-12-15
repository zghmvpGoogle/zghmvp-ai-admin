import { Alert, Button, Chip, Input, Label, Modal, TextArea, TextField } from '@heroui/react'
import { X } from 'lucide-react'
import { useMemo, useState } from 'react'

import type { CanvasItem, DashboardWidget } from '@/api/generated/model'
import { ProNumberInput } from '@/components/common/ProNumberInput'
import { ProSelect } from '@/components/common/ProSelect'
import {
  buildWidgetChartConfig,
  DASHBOARD_CARD_VISUAL_OPTIONS,
  isChartVisualType,
  mapVisualTypeToBackendWidgetType,
  resolveVisualTypeFromWidget,
  WIDGET_WIDTH_PRESETS,
  type DashboardCardVisualType,
} from '@/features/analysis-deliverables/dashboards/dashboard-helpers'
import {
  COMMON_PORT_OPTIONS,
  getCanvasNodeOptions,
  getDefaultCanvasNodeId,
  isValidFieldName,
  isValidIdentifier,
  isValidWidgetId,
  sanitizeIdentifier,
} from '@/features/analysis-deliverables/utils/canvas-helpers'

export interface DashboardWidgetModalProps {
  isOpen: boolean
  initialWidget?: DashboardWidget | null
  existingWidgetIds: readonly string[]
  canvases: readonly CanvasItem[]
  onClose: () => void
  onSave: (widget: DashboardWidget) => void
}

function readChartConfigString(widget: DashboardWidget | null | undefined, key: string): string {
  const val = widget?.chart_config?.[key]
  return typeof val === 'string' ? val : ''
}

export function DashboardWidgetModal({
  isOpen,
  initialWidget,
  existingWidgetIds,
  canvases,
  onClose,
  onSave,
}: DashboardWidgetModalProps) {
  const isEditing = initialWidget != null
  const [visualType, setVisualType] = useState<DashboardCardVisualType>(() =>
    initialWidget ? resolveVisualTypeFromWidget(initialWidget) : 'bar',
  )
  const [widgetId, setWidgetId] = useState(() =>
    initialWidget
      ? initialWidget.widget_id
      : sanitizeIdentifier(`widget_${String(existingWidgetIds.length + 1)}`, 'widget'),
  )
  const [title, setTitle] = useState(() => initialWidget?.title ?? '')
  const [canvasId, setCanvasId] = useState(() => initialWidget?.canvas_id ?? canvases[0]?.id ?? '')
  const [nodeId, setNodeId] = useState(() => {
    if (initialWidget?.node_id) {
      return initialWidget.node_id
    }
    const defaultCanvas = canvases.find((c) => c.id === (initialWidget?.canvas_id ?? canvases[0]?.id))
    return getDefaultCanvasNodeId(defaultCanvas)
  })
  const [port, setPort] = useState(() => initialWidget?.port ?? 'output')
  const [width, setWidth] = useState(() => initialWidget?.position?.w ?? 6)
  const [height, setHeight] = useState(() => initialWidget?.position?.h ?? 4)
  const [posX, setPosX] = useState(() => initialWidget?.position?.x ?? 0)
  const [posY, setPosY] = useState(() => initialWidget?.position?.y ?? 0)
  const [linkageKeys, setLinkageKeys] = useState<string[]>(() => [...(initialWidget?.linkage_keys ?? [])])
  const [pendingLinkageKey, setPendingLinkageKey] = useState('')
  const [metricColumn, setMetricColumn] = useState(() => initialWidget?.metric_column ?? '')
  const [textContent, setTextContent] = useState(() => initialWidget?.text_content ?? '')
  const [xField, setXField] = useState(() => readChartConfigString(initialWidget, 'x_field'))
  const [yField, setYField] = useState(() => readChartConfigString(initialWidget, 'y_field'))
  const [valueField, setValueField] = useState(() => readChartConfigString(initialWidget, 'value_field'))
  const [localError, setLocalError] = useState<string | null>(null)

  const selectedCanvas = useMemo(() => canvases.find((c) => c.id === canvasId), [canvasId, canvases])
  const canvasOptions = useMemo(
    () =>
      canvases.map((c) => ({
        value: c.id,
        label: c.name,
        meta: `v${String(c.version)}`,
      })),
    [canvases],
  )
  const nodeOptions = useMemo(() => getCanvasNodeOptions(selectedCanvas), [selectedCanvas])

  const commitLinkageKey = () => {
    const tokens = pendingLinkageKey
      .split(/[,，\s]+/)
      .map((item) => item.trim())
      .filter(Boolean)
    if (tokens.length === 0) {
      return
    }
    for (const token of tokens) {
      if (!isValidFieldName(token)) {
        setLocalError(`联动维键「${token}」格式无效：仅允许中文、字母、数字与下划线，且须以中文或字母开头`)
        return
      }
    }
    setLocalError(null)
    setLinkageKeys((prev) => [...new Set([...prev, ...tokens])])
    setPendingLinkageKey('')
  }

  const handleCanvasChange = (nextCanvasId: string) => {
    setCanvasId(nextCanvasId)
    const nextCanvas = canvases.find((c) => c.id === nextCanvasId)
    setNodeId(getDefaultCanvasNodeId(nextCanvas))
  }

  const handleSave = () => {
    const cleanId = widgetId.trim()
    const cleanTitle = title.trim()
    const cleanNode = nodeId.trim()
    const cleanPort = port.trim() || 'output'

    if (!isValidWidgetId(cleanId)) {
      setLocalError('组件标识仅允许字母、数字、下划线与连字符（1-64 字符）')
      return
    }
    if (!isEditing && existingWidgetIds.includes(cleanId)) {
      setLocalError(`组件标识「${cleanId}」已存在，请更换其他标识`)
      return
    }
    if (!cleanTitle) {
      setLocalError('请填写组件标题')
      return
    }
    if (visualType !== 'text') {
      if (!canvasId) {
        setLocalError('数据组件必须选择关联的分析画布')
        return
      }
      if (!cleanNode || !isValidIdentifier(cleanNode)) {
        setLocalError('请选择或填写合法的目标节点 ID（以小写字母开头，含小写字母/数字/下划线）')
        return
      }
    } else if ((Boolean(canvasId) && !cleanNode) || (!canvasId && Boolean(cleanNode))) {
      setLocalError('文本组件若绑定溯源节点，须同时提供画布与节点 ID，否则均留空')
      return
    }
    if (!isValidIdentifier(cleanPort)) {
      setLocalError('输出端口名称格式无效（须以小写字母开头，仅含小写字母/数字/下划线）')
      return
    }

    const cleanMetric = metricColumn.trim() || null
    if (cleanMetric && !isValidFieldName(cleanMetric)) {
      setLocalError('指标列名格式无效')
      return
    }

    const backendType = mapVisualTypeToBackendWidgetType(visualType)
    const chartConfig = buildWidgetChartConfig(visualType, { xField, yField, valueField })

    onSave({
      widget_id: cleanId,
      title: cleanTitle,
      widget_type: backendType,
      canvas_id: canvasId || null,
      node_id: cleanNode || null,
      port: cleanPort,
      position: {
        x: Math.max(0, Math.min(24, Math.round(posX))),
        y: Math.max(0, Math.min(500, Math.round(posY))),
        w: Math.max(1, Math.min(12, Math.round(width))),
        h: Math.max(1, Math.min(64, Math.round(height))),
      },
      linkage_keys: linkageKeys,
      metric_column: visualType === 'kpi' ? cleanMetric : null,
      text_content: visualType === 'text' ? textContent.trim() || null : null,
      chart_config: chartConfig,
    })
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
            <Modal.Heading>{isEditing ? '编辑仪表盘组件' : '添加多画布组件卡片'}</Modal.Heading>
            <p className="mt-1 text-xs text-muted">
              将任意可见已保存画布的节点输出绑定为 KPI、表格或多种统计图表，支持配置联动维键。
            </p>
          </Modal.Header>

          <Modal.Body className="flex min-h-0 flex-1 flex-col gap-3.5 overflow-y-auto overscroll-contain py-3">
            {localError ? (
              <Alert status="danger">
                <Alert.Indicator />
                <Alert.Content>
                  <Alert.Title>{localError}</Alert.Title>
                </Alert.Content>
              </Alert>
            ) : null}

            <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
              <ProSelect
                label="卡片形态"
                value={visualType}
                options={DASHBOARD_CARD_VISUAL_OPTIONS}
                onChange={(val) => {
                  setVisualType(val as DashboardCardVisualType)
                }}
              />

              <TextField isRequired value={title} onChange={setTitle}>
                <Label>组件标题</Label>
                <Input placeholder="例如：各区域销售额对比" maxLength={120} />
              </TextField>

              <TextField isRequired value={widgetId} onChange={setWidgetId} isDisabled={isEditing}>
                <Label>组件标识（widget_id）</Label>
                <Input placeholder="例如：region_sales_bar" maxLength={64} className="font-mono" />
              </TextField>

              <div className="flex flex-col gap-1">
                <span className="text-xs font-medium text-foreground">快速设置卡片宽度</span>
                <div className="flex flex-wrap gap-1.5">
                  {WIDGET_WIDTH_PRESETS.map((preset) => (
                    <Button
                      key={preset.w}
                      type="button"
                      size="sm"
                      variant={width === preset.w ? 'secondary' : 'outline'}
                      aria-pressed={width === preset.w}
                      onPress={() => {
                        setWidth(preset.w)
                      }}
                    >
                      {preset.label}
                    </Button>
                  ))}
                </div>
              </div>
            </div>

            <div className="grid grid-cols-2 gap-2.5 sm:grid-cols-4">
              <ProNumberInput
                label="宽度 w（1-12列）"
                value={width}
                min={1}
                max={12}
                onChange={(val) => {
                  setWidth(val ?? 6)
                }}
              />
              <ProNumberInput
                label="高度 h（栅格行）"
                value={height}
                min={1}
                max={64}
                onChange={(val) => {
                  setHeight(val ?? 4)
                }}
              />
              <ProNumberInput
                label="横坐标 x"
                value={posX}
                min={0}
                max={11}
                onChange={(val) => {
                  setPosX(val ?? 0)
                }}
              />
              <ProNumberInput
                label="纵坐标 y"
                value={posY}
                min={0}
                max={500}
                onChange={(val) => {
                  setPosY(val ?? 0)
                }}
              />
            </div>

            {visualType !== 'text' ? (
              <div className="flex flex-col gap-3 rounded-md border border-separator bg-surface-secondary p-3">
                <span className="text-xs font-semibold text-foreground">绑定来源画布与节点输出</span>
                <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                  <ProSelect
                    label="来源分析画布"
                    required
                    value={canvasId}
                    options={canvasOptions}
                    emptyText="暂无可见已保存画布"
                    onChange={handleCanvasChange}
                  />

                  {nodeOptions.length > 0 ? (
                    <ProSelect label="目标节点" required value={nodeId} options={nodeOptions} onChange={setNodeId} />
                  ) : (
                    <TextField isRequired value={nodeId} onChange={setNodeId}>
                      <Label>目标节点 ID</Label>
                      <Input placeholder="例如：agg_region" className="font-mono" />
                    </TextField>
                  )}

                  <ProSelect label="输出端口（port）" value={port} options={COMMON_PORT_OPTIONS} onChange={setPort} />

                  {visualType === 'kpi' ? (
                    <TextField value={metricColumn} onChange={setMetricColumn}>
                      <Label>指标列名（可选，默认取首数值列）</Label>
                      <Input placeholder="例如：total_amount" className="font-mono" />
                    </TextField>
                  ) : null}
                </div>

                {isChartVisualType(visualType) ? (
                  <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-3">
                    <TextField value={xField} onChange={setXField}>
                      <Label>{visualType === 'scatter' ? 'X 轴数值列（可选）' : '横轴 / 分类维列（可选）'}</Label>
                      <Input placeholder="留空自动推导" className="font-mono" />
                    </TextField>
                    <TextField value={yField} onChange={setYField}>
                      <Label>
                        {visualType === 'heatmap'
                          ? '纵轴维列（可选）'
                          : visualType === 'scatter'
                            ? 'Y 轴数值列（可选）'
                            : '主度量列（可选）'}
                      </Label>
                      <Input placeholder="留空自动推导" className="font-mono" />
                    </TextField>
                    <TextField value={valueField} onChange={setValueField}>
                      <Label>{visualType === 'heatmap' ? '热力值数值列（可选）' : '数值度量列（可选）'}</Label>
                      <Input placeholder="留空自动推导" className="font-mono" />
                    </TextField>
                  </div>
                ) : null}

                <div className="flex flex-col gap-1.5">
                  <span className="text-xs font-medium text-foreground">组件联动维键（linkage_keys，可选）</span>
                  <div className="flex items-center gap-1.5">
                    <Input
                      aria-label="新增联动维键"
                      placeholder="输入共享维度列名，回车或点击添加（如 region、dept_name）"
                      value={pendingLinkageKey}
                      onChange={(event) => {
                        setPendingLinkageKey(event.target.value)
                      }}
                      onKeyDown={(event) => {
                        if (event.key === 'Enter' && !event.nativeEvent.isComposing) {
                          event.preventDefault()
                          commitLinkageKey()
                        }
                      }}
                      className="min-w-0 flex-1"
                    />
                    <Button type="button" size="sm" variant="outline" onPress={commitLinkageKey}>
                      添加维键
                    </Button>
                  </div>
                  {linkageKeys.length > 0 ? (
                    <div className="flex flex-wrap gap-1">
                      {linkageKeys.map((key) => (
                        <Chip key={key} size="sm" variant="soft" color="accent" className="rounded-sm">
                          <Chip.Label>{key}</Chip.Label>
                          <button
                            type="button"
                            aria-label={`移除联动维键 ${key}`}
                            onClick={() => {
                              setLinkageKeys((prev) => prev.filter((item) => item !== key))
                            }}
                            className="ms-1 inline-flex items-center"
                          >
                            <X className="size-3" aria-hidden="true" />
                          </button>
                        </Chip>
                      ))}
                    </div>
                  ) : (
                    <p className="text-xs text-muted">
                      配置相同联动维键的多个卡片支持点击数据项互相联动过滤，不影响无权组件隔离。
                    </p>
                  )}
                </div>
              </div>
            ) : (
              <TextField value={textContent} onChange={setTextContent}>
                <Label>文本说明内容</Label>
                <TextArea rows={5} placeholder="填写该看板模块的业务口径说明或分析提示…" maxLength={4000} />
              </TextField>
            )}
          </Modal.Body>

          <Modal.Footer className="shrink-0">
            <Button type="button" variant="outline" onPress={onClose}>
              取消
            </Button>
            <Button type="button" variant="primary" onPress={handleSave}>
              {isEditing ? '确认更新组件' : '添加到看板'}
            </Button>
          </Modal.Footer>
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}
