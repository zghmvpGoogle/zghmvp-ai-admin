import { render, screen } from '@testing-library/react'
import { describe, expect, it } from 'vitest'

import { Sparkline } from '@/components/charts/Sparkline'

describe('<Sparkline> 纯 SVG 迷你图', () => {
  it('空数据或全部为 null/NaN 时渲染占位文本且不输出损坏的 SVG', () => {
    const { container, rerender } = render(<Sparkline data={[]} />)
    expect(screen.getByText('—')).toBeInTheDocument()
    expect(container.querySelector('svg')).toBeNull()

    rerender(<Sparkline data={[null, undefined, Number.NaN]} emptyText="暂无" />)
    expect(screen.getByText('暂无')).toBeInTheDocument()
    expect(container.querySelector('svg')).toBeNull()
  })

  it('单点折线数据渲染居中圆点与清晰的中文无障碍描述', () => {
    const { container } = render(<Sparkline data={[88.5]} unit="分" />)
    const svg = screen.getByRole('img', { name: /仅 1 期数据：88\.5 分/ })
    expect(svg.tagName.toLowerCase()).toBe('svg')
    expect(container.querySelectorAll('circle')).toHaveLength(1)
    expect(container.querySelector('path')).toBeNull()
  })

  it('多点折线渲染合法路径、可选面积填充、末点圆点及趋势摘要', () => {
    const { container } = render(<Sparkline data={[76, 80, 84, 91]} unit="分" showArea tone="success" />)
    const svg = screen.getByRole('img', { name: /近 4 期趋势：从 76 分到 91 分，整体上升/ })
    expect(svg).toHaveClass('text-success')

    const paths = container.querySelectorAll('path')
    expect(paths).toHaveLength(2)
    for (const path of paths) {
      const d = path.getAttribute('d') ?? ''
      expect(d.length).toBeGreaterThan(0)
      expect(d).not.toContain('NaN')
    }
    expect(container.querySelectorAll('circle')).toHaveLength(1)
  })

  it('全等值（零方差）与含负值序列不会产生 NaN 坐标', () => {
    const { container, rerender } = render(<Sparkline data={[85, 85, 85, 85]} />)
    const flatSvg = screen.getByRole('img', { name: /持平/ })
    expect(flatSvg).toBeInTheDocument()
    const flatPath = container.querySelector('path')?.getAttribute('d') ?? ''
    expect(flatPath).not.toContain('NaN')

    rerender(<Sparkline data={[-12, -5, 0, -8]} />)
    const negSvg = screen.getByRole('img', { name: /整体上升/ })
    expect(negSvg).toBeInTheDocument()
    const negPath = container.querySelector('path')?.getAttribute('d') ?? ''
    expect(negPath).not.toContain('NaN')
  })

  it('支持 bar、progress 与 bullet 变体及自定义 ariaLabel', () => {
    const { container, rerender } = render(<Sparkline variant="bar" data={[60, 80, 75, 92]} />)
    expect(screen.getByRole('img')).toBeInTheDocument()
    expect(container.querySelectorAll('rect')).toHaveLength(4)

    rerender(<Sparkline variant="progress" value={72} max={100} unit="%" />)
    expect(screen.getByRole('img', { name: /进度：72 \/ 100/ })).toBeInTheDocument()
    expect(container.querySelectorAll('rect')).toHaveLength(2)

    rerender(<Sparkline variant="bullet" value={86} target={90} max={100} unit="分" />)
    expect(screen.getByRole('img', { name: /实际值 86 分，目标值 90 分/ })).toBeInTheDocument()
    expect(container.querySelectorAll('rect')).toHaveLength(2)
    expect(container.querySelectorAll('line')).toHaveLength(1)

    rerender(<Sparkline data={[70, 85]} ariaLabel="张三近 2 月考核得分趋势" />)
    expect(screen.getByRole('img', { name: '张三近 2 月考核得分趋势' })).toBeInTheDocument()
  })
})
