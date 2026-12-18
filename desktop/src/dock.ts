import type { BrowserEvent, Deliverable } from './protocol'

export type ArtifactTab = {
  key: string
  kind: 'artifact'
  title: string
  artifactId: string
  path: string
  mime: string
  versions: number
}
export type BrowserTab = {
  key: string
  kind: 'browser'
  title: string
  url: string
  loading?: boolean
  canGoBack?: boolean
  canGoForward?: boolean
  error?: string
  preview?: { path: string; title: string; mime?: string }
}
export type TaskTab = { key: 'task'; kind: 'task'; title: string }
export type NewTab = { key: string; kind: 'newtab'; title: string }
export type DockTab = TaskTab | ArtifactTab | BrowserTab | NewTab

export interface DockState {
  width: number
  active: string
  tabs: DockTab[]
}

const MIN_WIDTH = 320
const MAX_WIDTH = 720
const MAX_TABS = 8
let sequence = 0

export function clampWidth(value: unknown, fallback = 360): number {
  const width = typeof value === 'number' && Number.isFinite(value) ? value : fallback
  return Math.min(MAX_WIDTH, Math.max(MIN_WIDTH, Math.round(width)))
}

export function initialDock(): DockState {
  return { width: 360, active: 'task', tabs: [{ key: 'task', kind: 'task', title: '任务' }] }
}

function freshKey(prefix: string): string {
  sequence += 1
  return `${prefix}:${Date.now().toString(36)}-${sequence.toString(36)}`
}

function ensureTask(tabs: DockTab[]): DockTab[] {
  return tabs.some(tab => tab.kind === 'task')
    ? tabs
    : [{ key: 'task', kind: 'task', title: '任务' }, ...tabs]
}

function pushTab(state: DockState, tab: DockTab): DockState {
  let tabs = ensureTask([...state.tabs, tab])
  while (tabs.length > MAX_TABS) {
    const index = tabs.findIndex(item => item.key !== 'task' && item.key !== tab.key)
    if (index < 0) break
    tabs = tabs.filter((_, position) => position !== index)
  }
  return { ...state, tabs, active: tab.key }
}

export function activateTab(state: DockState, key: string): DockState {
  if (!state.tabs.some(tab => tab.key === key) || state.active === key) return state
  return { ...state, active: key }
}

export function closeTab(state: DockState, key: string): DockState {
  if (key === 'task') return state
  const index = state.tabs.findIndex(tab => tab.key === key)
  if (index < 0) return state
  const tabs = state.tabs.filter(tab => tab.key !== key)
  const next = ensureTask(tabs)
  if (state.active !== key) return { ...state, tabs: next }
  const neighbor = next[Math.min(index, next.length - 1)] ?? next[0]
  return { ...state, tabs: next, active: neighbor.key }
}

export function setDockWidth(state: DockState, width: number): DockState {
  const next = clampWidth(width, state.width)
  return next === state.width ? state : { ...state, width: next }
}

export function openArtifactTab(state: DockState, deliverable: Deliverable): DockState {
  const path = deliverable.workspace_path || deliverable.name
  const key = `artifact:${path}`
  const title = deliverable.name
  const existing = state.tabs.find(tab => tab.key === key && tab.kind === 'artifact') as
    | ArtifactTab
    | undefined
  const tab: ArtifactTab = {
    key,
    kind: 'artifact',
    title,
    artifactId: deliverable.id,
    path,
    mime: deliverable.kind,
    versions: deliverable.versions ?? 1,
  }
  if (existing) {
    return {
      ...state,
      active: key,
      tabs: state.tabs.map(item => item.key === key ? tab : item),
    }
  }
  return pushTab(state, tab)
}

export function openBrowserTab(
  state: DockState,
  url = '',
  preview?: { path: string; title?: string; mime?: string }
): DockState {
  const key = freshKey('browser')
  const tab: BrowserTab = {
    key,
    kind: 'browser',
    title: preview?.title || (url ? '浏览器' : '新标签页'),
    url,
    ...(preview ? { preview: { path: preview.path, title: preview.title || '预览', mime: preview.mime } } : {}),
  }
  return pushTab(state, tab)
}

export function openNewTab(state: DockState): DockState {
  const existing = state.tabs.find(tab => tab.kind === 'newtab')
  if (existing) return { ...state, active: existing.key }
  return pushTab(state, { key: freshKey('newtab'), kind: 'newtab', title: '新标签页' })
}

export function updateBrowserTab(
  state: DockState,
  tabId: string,
  patch: Partial<Omit<BrowserTab, 'key' | 'kind'>>
): DockState {
  const key = `browser:${tabId}`
  let changed = false
  const tabs = state.tabs.map(tab => {
    if (tab.key !== key || tab.kind !== 'browser') return tab
    changed = true
    const next: BrowserTab = { ...tab, ...patch }
    if (!next.title) next.title = patch.url || tab.title || '浏览器'
    return next
  })
  return changed ? { ...state, tabs } : state
}

export function applyBrowserEvent(state: DockState, event: BrowserEvent): DockState {
  if (event.type === 'open-tab') {
    return openBrowserTab(state, event.url)
  }
  return updateBrowserTab(state, event.tabId, {
    url: event.url,
    title: event.title || event.url || '浏览器',
    loading: event.loading,
    canGoBack: event.canGoBack,
    canGoForward: event.canGoForward,
    error: event.error,
  })
}

export function browserTabId(tab: BrowserTab): string {
  return tab.key.slice('browser:'.length)
}

export function restoreDock(
  raw: string | null,
  validateUrl: (value: string) => boolean = value => /^https?:\/\//i.test(value)
): DockState {
  if (!raw) return initialDock()
  let parsed: unknown
  try {
    parsed = JSON.parse(raw)
  } catch {
    return initialDock()
  }
  if (!parsed || typeof parsed !== 'object') return initialDock()
  const source = parsed as { width?: unknown; active?: unknown; tabs?: unknown }
  const tabs: DockTab[] = [{ key: 'task', kind: 'task', title: '任务' }]
  const seen = new Set<string>(['task'])
  if (Array.isArray(source.tabs)) {
    for (const item of source.tabs) {
      if (!item || typeof item !== 'object' || tabs.length >= MAX_TABS) continue
      const row = item as Record<string, unknown>
      if (row.kind === 'task') continue
      if (typeof row.key !== 'string' || !row.key || seen.has(row.key)) continue
      if (row.kind === 'artifact' &&
          typeof row.artifactId === 'string' && typeof row.path === 'string' &&
          typeof row.mime === 'string' && typeof row.title === 'string') {
        seen.add(row.key)
        tabs.push({
          key: row.key,
          kind: 'artifact',
          title: row.title,
          artifactId: row.artifactId,
          path: row.path,
          mime: row.mime,
          versions: typeof row.versions === 'number' ? row.versions : 1,
        })
      } else if (row.kind === 'browser' && row.key.startsWith('browser:')) {
        const preview = row.preview && typeof row.preview === 'object'
          ? row.preview as Record<string, unknown>
          : null
        const previewPath = preview && typeof preview.path === 'string' ? preview.path : null
        const url = typeof row.url === 'string' && validateUrl(row.url) ? row.url : null
        if (preview && previewPath) {
          seen.add(row.key)
          tabs.push({
            key: row.key,
            kind: 'browser',
            title: typeof row.title === 'string' && row.title ? row.title : '预览',
            url: url || '',
            preview: {
              path: previewPath,
              title: typeof preview.title === 'string' ? preview.title : '预览',
              ...(typeof preview.mime === 'string' ? { mime: preview.mime } : {}),
            },
          })
        } else if (url) {
          seen.add(row.key)
          tabs.push({
            key: row.key,
            kind: 'browser',
            title: typeof row.title === 'string' && row.title ? row.title : '浏览器',
            url,
          })
        }
      } else if (row.kind === 'newtab' && row.key.startsWith('newtab:')) {
        seen.add(row.key)
        tabs.push({ key: row.key, kind: 'newtab', title: '新标签页' })
      }
    }
  }
  const active = typeof source.active === 'string' && tabs.some(tab => tab.key === source.active)
    ? source.active
    : 'task'
  return { width: clampWidth(source.width), active, tabs }
}

export function formatSize(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes < 0) return '—'
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`
}

export function latestPerPath(rows: Deliverable[]): Deliverable[] {
  const seen = new Set<string>()
  const result: Deliverable[] = []
  for (const row of rows) {
    const key = row.workspace_path || row.name
    if (seen.has(key)) continue
    seen.add(key)
    result.push(row)
  }
  return result
}

export function versionsForPath(rows: Deliverable[], path: string): Deliverable[] {
  return rows.filter(row => (row.workspace_path || row.name) === path)
}

export function validHttpUrl(value: string): string | null {
  try {
    const url = new URL(value)
    if ((url.protocol === 'http:' || url.protocol === 'https:') && !url.username && !url.password) {
      return url.href
    }
  } catch {
    return null
  }
  return null
}
