import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import type { PointerEvent as ReactPointerEvent } from 'react'
import type { Deliverable } from './protocol'
import type { BrowserTab, DockState } from './dock'
import {
  activateTab, applyBrowserEvent, browserTabId, closeTab, openBrowserTab, openNewTab,
  setDockWidth,
} from './dock'
import { ArtifactPreview, isHtmlMime } from './artifact-preview'
import { BrowserPane, type BrowserInfo } from './browser'
import type { BrowserEvent } from './protocol'
import { DeliverableCard } from './deliverables'
import { TaskInspector } from './task-inspector'

type Props = {
  sessionId: string
  state: DockState
  onChange: (updater: (state: DockState) => DockState) => void
  deliverables: Deliverable[]
  onAddToConversation: (row: Deliverable) => void
  fullscreen: boolean
  onToggleFullscreen: () => void
}

export function DockWindowToggle({ fullscreen, onToggle }: {
  fullscreen: boolean
  onToggle: () => void
}) {
  return (
    <button type="button" className="dock-window-toggle"
      title={fullscreen ? '还原侧栏' : '全屏侧栏'} aria-label={fullscreen ? '还原侧栏' : '全屏侧栏'}
      aria-pressed={fullscreen} onClick={onToggle}>
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8"
        strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
        {fullscreen
          ? <><path d="M4 14h6v6" /><path d="M20 10h-6V4" /><path d="m14 10 7-7" /><path d="m3 21 7-7" /></>
          : <><path d="M15 3h6v6" /><path d="M9 21H3v-6" /><path d="m21 3-7 7" /><path d="m3 21 7-7" /></>}
      </svg>
    </button>
  )
}

function NewTabPage({ url, onOpen }: { url?: string; onOpen: (url: string) => void }) {
  const [value, setValue] = useState(url ?? '')
  return (
    <div className="dock-newtab">
      <div className="dock-newtab-hero">
        <span className="hero-symbol">D<span>✦</span></span>
        <h2>新标签页</h2>
        <p className="muted small">在内置浏览器中打开本地服务或外部网页，或从上方选择产物标签。</p>
      </div>
      <form className="dock-newtab-form" onSubmit={event => {
        event.preventDefault()
        onOpen(value.trim())
      }}>
        <input aria-label="新标签页地址" value={value} placeholder="输入网址或 localhost:3000"
          onChange={event => setValue(event.target.value)} autoFocus />
        <button type="submit" className="primary">打开</button>
      </form>
      <div className="dock-newtab-links">
        {['http://localhost:3000', 'http://127.0.0.1:8000', 'http://localhost:5173'].map(url => (
          <button type="button" key={url} onClick={() => onOpen(url)}>{url}</button>
        ))}
      </div>
    </div>
  )
}

export function DockPanel({ sessionId, state, onChange, deliverables, onAddToConversation,
  fullscreen, onToggleFullscreen }: Props) {
  const [browserInfo, setBrowserInfo] = useState<Record<string, BrowserInfo>>({})
  const previousBrowserIds = useRef<string[]>([])
  const activeTab = state.tabs.find(tab => tab.key === state.active) ?? state.tabs[0]
  const browserIds = useMemo(
    () => state.tabs.filter((tab): tab is BrowserTab => tab.kind === 'browser').map(browserTabId),
    [state.tabs]
  )
  const browserKey = browserIds.join('|')
  const bridge = typeof window !== 'undefined' ? window.deepHarness : undefined

  useEffect(() => {
    if (!bridge?.onBrowserEvent) return
    bridge.onBrowserEvent((event: BrowserEvent) => {
      if (event.type === 'state') {
        setBrowserInfo(previous => ({ ...previous, [event.tabId]: event }))
      }
      onChange(current => applyBrowserEvent(current, event))
    })
  }, [bridge, onChange])

  useEffect(() => {
    if (!bridge?.browser) return
    const removed = previousBrowserIds.current.filter(id => !browserIds.includes(id))
    for (const id of removed) {
      void bridge.browser({ action: 'close', tabId: id }).catch(() => undefined)
    }
    previousBrowserIds.current = browserIds
  }, [browserKey, bridge, browserIds])

  useEffect(() => () => {
    const ids = previousBrowserIds.current
    previousBrowserIds.current = []
    if (!bridge?.browser) return
    for (const id of ids) {
      void bridge.browser({ action: 'close', tabId: id }).catch(() => undefined)
    }
  }, [sessionId, bridge])

  const resize = (event: ReactPointerEvent<HTMLDivElement>) => {
    if (event.button !== 0) return
    event.preventDefault()
    const startX = event.clientX
    const startWidth = state.width
    const move = (moveEvent: PointerEvent) => {
      onChange(current => setDockWidth(current, startWidth + (startX - moveEvent.clientX)))
    }
    const up = () => {
      window.removeEventListener('pointermove', move)
      window.removeEventListener('pointerup', up)
      document.body.classList.remove('resizing-dock')
    }
    document.body.classList.add('resizing-dock')
    window.addEventListener('pointermove', move)
    window.addEventListener('pointerup', up)
  }

  const openBrowser = (url: string, closeKey?: string, preview?: { path: string; title?: string; mime?: string }) => {
    onChange(current => {
      const base = closeKey ? closeTab(current, closeKey) : current
      return openBrowserTab(base, url, preview)
    })
  }
  const openPreview = (path: string, title: string, mime?: string) =>
    openBrowser('', undefined, { path, title, mime })

  const selectVersion = (tabKey: string, artifactId: string) => {
    const row = deliverables.find(item => item.id === artifactId)
    if (!row) return
    onChange(current => ({
      ...current,
      tabs: current.tabs.map(tab => tab.key === tabKey && tab.kind === 'artifact'
        ? { ...tab, artifactId: row.id, mime: row.kind, title: row.name, versions: row.versions }
        : tab),
    }))
  }

  return (
    <aside className={`dock${fullscreen ? ' fullscreen' : ''}`}
      style={{ width: fullscreen ? '100%' : state.width }} aria-label="工作台侧栏">
      <div className="dock-resize" role="separator" aria-orientation="vertical"
        aria-label="拖动调整侧栏宽度" onPointerDown={fullscreen ? undefined : resize} />
      <div className="dock-tabbar">
        <div className="dock-tabs" role="tablist">
          {state.tabs.map(tab => (
            <div key={tab.key} className={`dock-tab${tab.key === state.active ? ' active' : ''}`}>
              <button type="button" role="tab" aria-selected={tab.key === state.active}
                title={tab.kind === 'browser' ? tab.url || tab.title : tab.title}
                onClick={() => onChange(current => activateTab(current, tab.key))}>
                <span className="dock-tab-icon" aria-hidden="true">
                  {tab.kind === 'task' ? '◎' : tab.kind === 'artifact' ? '▤'
                    : tab.kind === 'browser' ? (tab.loading ? '◌' : '◍') : '＋'}
                </span>
                <span className="dock-tab-title">{tab.title}</span>
              </button>
              {tab.key !== 'task' && (
                <button type="button" className="dock-tab-close" aria-label={`关闭 ${tab.title}`}
                  onClick={() => {
                    setBrowserInfo(previous => {
                      if (tab.kind !== 'browser') return previous
                      const next = { ...previous }
                      delete next[browserTabId(tab)]
                      return next
                    })
                    onChange(current => closeTab(current, tab.key))
                  }}>×</button>
              )}
            </div>
          ))}
          <button type="button" className="dock-add" aria-label="新标签页" title="新标签页"
            onClick={() => onChange(openNewTab)}>＋</button>
        </div>
        <div className="dock-tabbar-actions">
          <DockWindowToggle fullscreen={fullscreen} onToggle={onToggleFullscreen} />
        </div>
      </div>
      <div className="dock-body">
        {state.tabs.map(tab => tab.kind === 'browser' ? (
          <div key={tab.key} className="dock-pane" hidden={tab.key !== activeTab?.key}>
            <BrowserPane tab={tab} active={tab.key === activeTab?.key}
              info={browserInfo[browserTabId(tab)]} />
          </div>
        ) : null)}
        {activeTab?.kind === 'task' && (
          <div className="dock-pane" role="tabpanel" aria-label="任务">
            <TaskInspector />
          </div>
        )}
        {activeTab?.kind === 'artifact' && (
          <div className="dock-pane" role="tabpanel" aria-label={activeTab.title}>
            <ArtifactPreview
              key={activeTab.key}
              artifactId={activeTab.artifactId}
              mime={activeTab.mime}
              pathName={activeTab.path}
              rows={deliverables}
              onOpenLink={href => openBrowser(href)}
              onSelect={artifactId => selectVersion(activeTab.key, artifactId)}
            />
          </div>
        )}
        {activeTab?.kind === 'newtab' && (
          <div className="dock-pane" role="tabpanel" aria-label="新标签页">
            <NewTabPage onOpen={url => openBrowser(url, activeTab.key)} />
          </div>
        )}
      </div>
      {activeTab?.kind === 'task' && deliverables.length > 0 && (
        <div className="dock-artifacts-hint">
          <span className="eyebrow">DELIVERABLES</span>
          {deliverables.slice(0, 4).map(row => (
            <DeliverableCard key={row.id} row={row} compact versions={row.versions}
              onOpen={() => onChange(current => {
                const path = row.workspace_path || row.name
                const existing = current.tabs.find(tab => tab.kind === 'artifact' &&
                  tab.path === path && tab.kind === 'artifact')
                if (existing) return activateTab(current, existing.key)
                return {
                  ...current,
                  active: `artifact:${path}`,
                  tabs: [...current.tabs, {
                    key: `artifact:${path}`, kind: 'artifact', title: row.name,
                    artifactId: row.id, path, mime: row.kind, versions: row.versions,
                  }],
                }
              })}
              onAdd={() => onAddToConversation(row)} />
          ))}
        </div>
      )}
      {activeTab?.kind === 'task' && deliverables.length === 0 && (
        <div className="dock-artifacts-hint dock-artifacts-empty">
          <span className="eyebrow">DELIVERABLES</span>
          <p className="muted small">助手把 Markdown、HTML 或 SVG 写入工作区后，会在这里生成可预览、可定位的产物标签。</p>
        </div>
      )}
    </aside>
  )
}

export { isHtmlMime }
