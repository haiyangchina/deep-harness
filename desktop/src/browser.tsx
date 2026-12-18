import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import type { BrowserTab } from './dock'
import { browserTabId } from './dock'
import type { BrowserEvent } from './protocol'

export type BrowserInfo = Extract<BrowserEvent, { type: 'state' }>

export function BrowserPane({ tab, active, info }: {
  tab: BrowserTab
  active: boolean
  info?: BrowserInfo
}) {
  const tabId = browserTabId(tab)
  const bridge = window.deepHarness
  const available = Boolean(bridge?.browser)
  const viewport = useRef<HTMLDivElement>(null)
  const started = useRef(false)
  const [address, setAddress] = useState('')
  const [localError, setLocalError] = useState('')
  const [navigating, setNavigating] = useState(false)
  const displayUrl = info?.url || tab.url || ''
  const hasPreview = Boolean(tab.preview)
  const running = Boolean(info?.loading || navigating)

  useEffect(() => {
    setAddress(displayUrl)
  }, [displayUrl])

  useEffect(() => {
    if (!available || started.current) return
    if (!tab.url && !tab.preview) return
    started.current = true
    setNavigating(true)
    const command = tab.preview
      ? bridge!.browser!({
          action: 'preview', tabId, path: tab.preview.path,
          mime: tab.preview.mime, title: tab.preview.title,
        })
      : bridge!.browser!({ action: 'open', tabId, url: tab.url })
    void command
      .catch(reason => setLocalError(reason instanceof Error ? reason.message : String(reason)))
      .finally(() => setNavigating(false))
    // The tab identity is fixed for the lifetime of this pane.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [tab.key])

  useLayoutEffect(() => {
    if (!available) return
    const node = viewport.current
    if (!node) return
    let frame = 0
    const report = () => {
      frame = 0
      if (!active) {
        void bridge!.browser!({ action: 'bounds', tabId, bounds: null }).catch(() => undefined)
        return
      }
      const rect = node.getBoundingClientRect()
      if (rect.width < 4 || rect.height < 4) {
        void bridge!.browser!({ action: 'bounds', tabId, bounds: null }).catch(() => undefined)
        return
      }
      void bridge!.browser!({
        action: 'bounds', tabId,
        bounds: { x: rect.left, y: rect.top, width: rect.width, height: rect.height },
      }).catch(() => undefined)
    }
    const schedule = () => {
      if (!frame) frame = window.requestAnimationFrame(report)
    }
    schedule()
    const observer = new ResizeObserver(schedule)
    observer.observe(node)
    window.addEventListener('resize', schedule)
    return () => {
      if (frame) window.cancelAnimationFrame(frame)
      observer.disconnect()
      window.removeEventListener('resize', schedule)
      void bridge!.browser!({ action: 'bounds', tabId, bounds: null }).catch(() => undefined)
    }
  }, [active, available, bridge, tabId])

  const navigate = (raw: string) => {
    const value = raw.trim()
    if (!value || !available) return
    setLocalError('')
    setNavigating(true)
    const command = started.current
      ? bridge!.browser!({ action: 'navigate', tabId, url: value })
      : (started.current = true, bridge!.browser!({ action: 'open', tabId, url: value }))
    void command
      .catch(reason => setLocalError(reason instanceof Error ? reason.message : String(reason)))
      .finally(() => setNavigating(false))
  }
  const control = (action: 'back' | 'forward' | 'reload' | 'external') => {
    if (!available) return
    const target = action === 'external' ? tab.url || info?.url : undefined
    void bridge!.browser!(target
      ? { action: 'external', tabId }
      : { action, tabId }).catch(reason => setLocalError(reason instanceof Error ? reason.message : String(reason)))
  }

  if (!available) {
    return <div className="dock-empty"><p className="muted">内置浏览器仅在桌面客户端可用。</p></div>
  }
  const message = localError || info?.error
  const empty = !displayUrl && !tab.preview
  return (
    <div className="browser-pane">
      <form className="browser-toolbar" onSubmit={event => {
        event.preventDefault()
        navigate(address)
      }}>
        <button type="button" aria-label="后退" disabled={!info?.canGoBack}
          onClick={() => control('back')}>←</button>
        <button type="button" aria-label="前进" disabled={!info?.canGoForward}
          onClick={() => control('forward')}>→</button>
        <button type="button" aria-label="刷新" disabled={empty || !displayUrl && !hasPreview}
          onClick={() => control('reload')}>{running ? '…' : '⟳'}</button>
        <input aria-label="地址栏" value={address} placeholder="输入网址，例如 localhost:3000"
          onChange={event => setAddress(event.target.value)} spellCheck={false} />
        <button type="submit" disabled={!address.trim()}>打开</button>
        <button type="button" aria-label="在系统浏览器打开" disabled={!displayUrl}
          onClick={() => control('external')}>↗</button>
      </form>
      {message && <div className="browser-error">{message}</div>}
      {empty && !message && (
        <div className="browser-empty">
          <p>输入 http/https 地址后在此打开网页。</p>
          <p className="muted small">内置浏览器使用独立会话，不携带工作台登录状态。</p>
          <div className="browser-suggestions">
            {['http://localhost:3000', 'http://127.0.0.1:8000', 'https://example.com'].map(url => (
              <button type="button" key={url} onClick={() => {
                setAddress(url)
                navigate(url)
              }}>{url}</button>
            ))}
          </div>
        </div>
      )}
      <div className="browser-viewport" ref={viewport} />
    </div>
  )
}
