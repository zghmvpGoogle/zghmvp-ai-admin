import { Button } from '@heroui/react'
import {
  hasConfirmedDepartmentDimension,
  isDepartmentProposalQuestion,
  type AssistantContext,
} from '@/features/canvas/assistant'
import type { ProposalEditor } from '@/features/canvas/proposal'

interface GuideProps {
  context: AssistantContext
  editor?: ProposalEditor
  locateNode?: (nodeId: string) => void
  canAsk: boolean
  disabled: boolean
  choose: (question: string) => void
}

export function AnalysisGuide({ context, editor, locateNode, canAsk, disabled, choose }: GuideProps) {
  const { explanation, title, diagnosis, next, proposal, failedNode } = context
  const suggestedProposal =
    editor?.dataset &&
    proposal &&
    (!isDepartmentProposalQuestion(proposal) || hasConfirmedDepartmentDimension(editor.dataset))
      ? proposal
      : undefined
  const questions = [
    ...(canAsk ? ['解读本次汇总结果', '诊断本次汇总异常', 'M1 占比'] : []),
    ...(suggestedProposal ? [suggestedProposal] : []),
  ]
  return (
    <section
      aria-label="当前节点助手"
      tabIndex={-1}
      className="grid min-w-0 shrink-0 gap-1.5 rounded-md border border-separator bg-surface p-3 text-xs leading-relaxed wrap-anywhere focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-accent"
    >
      <h3 className="font-semibold text-foreground">{title}</h3>
      <p>{explanation}</p>
      {diagnosis && <p>{diagnosis}</p>}
      <p className="text-muted">{next}</p>
      {context.approved && !canAsk && (
        <p className="text-muted">缺少有效汇总凭据。请重新运行，或检查分组和指标是否过多。</p>
      )}
      {canAsk && <p className="text-muted">可用完整组名提问，如「组名」的 M1 是多少。</p>}
      <div className="flex flex-wrap gap-1.5">
        {failedNode && (locateNode || editor) && (
          <Button
            size="sm"
            variant="outline"
            isDisabled={disabled || Boolean(editor?.blocked)}
            onPress={() => {
              if (locateNode) locateNode(failedNode)
              else editor?.store.getState().select(failedNode)
            }}
          >
            定位失败节点
          </Button>
        )}
        {questions.map((question) => (
          <Button
            key={question}
            size="sm"
            variant="secondary"
            isDisabled={disabled || (question === proposal && editor?.blocked)}
            onPress={() => {
              choose(question)
            }}
          >
            {question}
          </Button>
        ))}
      </div>
    </section>
  )
}
