import { useState } from 'react'
import type { Deliverable } from './protocol'
import { formatSize, latestPerPath } from './dock'
import { perform, resourcePath } from './state'
import { downloadResource, requestBytes } from './workspace-api'

function kindLabel(kind: string) {
  if (kind === 'text/markdown') return 'Markdown'
  if (kind === 'text/html') return 'HTML'
  if (kind === 'image/svg+xml') return 'SVG'
  if (kind === 'application/json') return 'JSON'
  if (kind === 'text/csv') return 'CSV'
  if (kind.startsWith('image/')) return '图片'
  return '文本'
}

function rootLabel(root: Deliverable['root_kind']) {
  return root === 'task' ? '任务工作区' : '本地工作区'
}

type CardProps = {
  row: Deliverable
  versions?: number
  onOpen?: () => void
  onOpenBrowser?: () => void
  onAdd?: () => void
  compact?: boolean
}

export function DeliverableCard({ row, versions, onOpen, onOpenBrowser, onAdd, compact }: CardProps) {
  const bridge = typeof window !== 'undefined' ? window.deepHarness : undefined
  const sourcePath = row.source_path || row.workspace_path || row.name
  const html = row.kind === 'text/html' || row.kind === 'image/svg+xml'
  const save = () => void perform(async () => {
    if (bridge?.saveFile) {
      const { data } = await requestBytes(resourcePath(`/artifacts/${row.id}`))
      await bridge.saveFile(row.name, data)
    } else {
      await downloadResource(resourcePath(`/artifacts/${row.id}`), row.name)
    }
  })
  const action = (work: () => void | Promise<void>) => () => void perform(async () => { await work() })
  const canReveal = Boolean(bridge?.revealPath && row.source_path)
  const canOpen = Boolean(bridge?.openPath && row.source_path)
  return (
    <div className={`deliverable-card${compact ? ' compact' : ''}`}>
      <button type="button" className="deliverable-main" onClick={onOpen}
        title={`预览 ${row.workspace_path || row.name}`}>
        <span className="deliverable-icon" aria-hidden="true">{html ? '◇' : '▤'}</span>
        <span className="deliverable-info">
          <strong>{row.name}</strong>
          <small>
            {rootLabel(row.root_kind)} · {formatSize(row.size)} · {kindLabel(row.kind)}
            {versions && versions > 1 ? ` · ${versions} 个版本` : ''}
          </small>
          {!compact && row.workspace_path && <code>{row.workspace_path}</code>}
        </span>
      </button>
      {onOpen && <button type="button" className="deliverable-open" onClick={onOpen}>预览</button>}
      <details className="deliverable-menu">
        <summary aria-label={`${row.name} 的产物操作`}>⋯</summary>
        <div className="deliverable-menu-list" role="menu">
          {onOpen && <button type="button" onClick={onOpen}>预览到侧栏</button>}
          {onOpenBrowser && html && <button type="button" onClick={onOpenBrowser}>在内置浏览器打开</button>}
          {canReveal && <button type="button" onClick={action(() => bridge!.revealPath!(row.source_path!))}>在文件夹中显示</button>}
          {canOpen && <button type="button" onClick={action(() => bridge!.openPath!(row.source_path!))}>在默认应用打开</button>}
          {onAdd && <button type="button" onClick={onAdd}>添加到对话</button>}
          <button type="button" onClick={action(() => navigator.clipboard?.writeText(sourcePath))}>复制路径</button>
          <button type="button" onClick={save}>另存为…</button>
        </div>
      </details>
    </div>
  )
}

export function RunDeliverables({ rows, onOpen, onOpenBrowser, onAdd }: {
  rows: Deliverable[]
  onOpen: (row: Deliverable) => void
  onOpenBrowser?: (row: Deliverable) => void
  onAdd?: (row: Deliverable) => void
}) {
  const latest = latestPerPath(rows)
  if (!latest.length) return null
  return (
    <section className="run-deliverables" aria-label="本次产出文件">
      {latest.map(row => (
        <DeliverableCard key={row.id} row={row} versions={row.versions}
          onOpen={() => onOpen(row)}
          onOpenBrowser={onOpenBrowser ? () => onOpenBrowser(row) : undefined}
          onAdd={onAdd ? () => onAdd(row) : undefined} />
      ))}
    </section>
  )
}

export function SessionDeliverables({ rows, onOpen, onOpenBrowser, onAdd, autoOpen, onToggleAuto }: {
  rows: Deliverable[]
  onOpen: (row: Deliverable) => void
  onOpenBrowser?: (row: Deliverable) => void
  onAdd?: (row: Deliverable) => void
  autoOpen: boolean
  onToggleAuto?: (value: boolean) => void
}) {
  const [open, setOpen] = useState(false)
  const latest = latestPerPath(rows)
  if (!latest.length) return null
  const total = latest.length
  return (
    <section className="session-deliverables">
      <div className="session-deliverables-head">
        <button type="button" aria-expanded={open} onClick={() => setOpen(value => !value)}>
          ▤ 产出文件 ({total}) <span aria-hidden="true">{open ? '▾' : '▸'}</span>
        </button>
        {onToggleAuto && (
          <label className="session-auto-open">
            <input type="checkbox" checked={autoOpen} onChange={event => onToggleAuto(event.target.checked)} />
            新产物自动打开标签
          </label>
        )}
      </div>
      {open && (
        <div className="session-deliverables-list">
          {latest.map(row => (
            <DeliverableCard key={row.id} row={row} versions={row.versions} compact
              onOpen={() => {
                setOpen(false)
                onOpen(row)
              }}
              onOpenBrowser={onOpenBrowser ? () => onOpenBrowser(row) : undefined}
              onAdd={onAdd ? () => onAdd(row) : undefined} />
          ))}
        </div>
      )}
    </section>
  )
}
