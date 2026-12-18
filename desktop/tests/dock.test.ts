import assert from 'node:assert/strict'
import test from 'node:test'
import type { Deliverable } from '../src/protocol.ts'
import {
  activateTab, applyBrowserEvent, browserTabId, clampWidth, closeTab, formatSize,
  initialDock, latestPerPath, openArtifactTab, openBrowserTab, openNewTab,
  restoreDock, setDockWidth, updateBrowserTab, validHttpUrl, versionsForPath
} from '../src/dock.ts'

const deliverable = (overrides: Partial<Deliverable> = {}): Deliverable => ({
  id: 'a'.repeat(32),
  session_id: 'session-1',
  run_id: 'run-1',
  name: 'report.md',
  kind: 'text/markdown',
  origin: 'deliverable',
  size: 2048,
  sha256: 'b'.repeat(64),
  created_at: 1,
  workspace_path: 'report.md',
  source_path: 'D:/work/report.md',
  root_kind: 'workspace',
  tool_call_id: 'call-1',
  versions: 1,
  ...overrides
})

test('dock keeps one task tab, deduplicates artifacts and restores focus on close', () => {
  const base = initialDock()
  assert.deepEqual(base.tabs.map(tab => tab.key), ['task'])
  const opened = openArtifactTab(base, deliverable())
  assert.equal(opened.active, 'artifact:report.md')
  assert.equal(opened.tabs.length, 2)
  const refreshed = openArtifactTab(opened, deliverable({ id: 'c'.repeat(32), versions: 2 }))
  assert.equal(refreshed.tabs.length, 2)
  const tab = refreshed.tabs[1]
  assert.equal(tab.kind, 'artifact')
  assert.ok(tab.kind === 'artifact')
  assert.equal(tab.artifactId, 'c'.repeat(32))
  assert.equal(tab.versions, 2)
  assert.equal(closeTab(refreshed, 'task'), refreshed)
  assert.equal(closeTab(refreshed, 'artifact:report.md').active, 'task')
  assert.equal(activateTab(refreshed, 'missing'), refreshed)
  assert.equal(activateTab(refreshed, 'task').active, 'task')
})

test('dock width is clamped and unchanged widths keep identity', () => {
  assert.equal(clampWidth(100), 320)
  assert.equal(clampWidth(999), 720)
  assert.equal(clampWidth('wide'), 360)
  assert.equal(clampWidth(Number.NaN, 400), 400)
  const base = initialDock()
  assert.equal(setDockWidth(base, base.width), base)
  assert.equal(setDockWidth(base, 900).width, 720)
  assert.equal(setDockWidth(base, 50).width, 320)
})

test('browser tabs track navigation events, previews and popup tabs', () => {
  let state = openBrowserTab(initialDock(), 'https://example.com')
  const browser = state.tabs.find(tab => tab.kind === 'browser')
  assert.ok(browser && browser.kind === 'browser')
  assert.equal(browser.title, '浏览器')
  const id = browserTabId(browser)
  assert.match(id, /^[a-z0-9-]+$/)
  state = updateBrowserTab(state, id, { title: 'Example', loading: true })
  let tab = state.tabs.find(item => item.key === browser.key)
  assert.ok(tab && tab.kind === 'browser')
  assert.equal(tab.loading, true)
  state = updateBrowserTab(state, id, { title: '', url: 'https://example.com/a' })
  tab = state.tabs.find(item => item.key === browser.key)
  assert.ok(tab && tab.kind === 'browser')
  assert.equal(tab.title, 'https://example.com/a')
  assert.equal(updateBrowserTab(state, 'missing', { title: 'x' }), state)

  state = applyBrowserEvent(state, {
    tabId: id, type: 'state', url: 'https://example.com/b', title: 'B',
    loading: false, canGoBack: true, canGoForward: false
  })
  tab = state.tabs.find(item => item.key === browser.key)
  assert.ok(tab && tab.kind === 'browser')
  assert.equal(tab.url, 'https://example.com/b')
  assert.equal(tab.title, 'B')
  assert.equal(tab.canGoBack, true)
  assert.equal(tab.loading, false)

  const popped = applyBrowserEvent(state, { tabId: id, type: 'open-tab', url: 'https://example.org' })
  assert.equal(popped.tabs.filter(item => item.kind === 'browser').length, 2)
  assert.equal(popped.active, popped.tabs[popped.tabs.length - 1].key)

  const preview = openBrowserTab(initialDock(), '', {
    path: 'docs/index.html', title: '演示页', mime: 'text/html'
  })
  const previewTab = preview.tabs.find(item => item.kind === 'browser')
  assert.ok(previewTab && previewTab.kind === 'browser')
  assert.equal(previewTab.title, '演示页')
  assert.deepEqual(previewTab.preview, { path: 'docs/index.html', title: '演示页', mime: 'text/html' })

  const newTab = openNewTab(preview)
  const newTabKey = newTab.active
  assert.equal(newTab.tabs.filter(item => item.kind === 'newtab').length, 1)
  assert.equal(openNewTab(newTab).active, newTabKey)
  assert.equal(openNewTab(newTab).tabs.filter(item => item.kind === 'newtab').length, 1)

  let crowded = initialDock()
  for (let index = 0; index < 12; index += 1) {
    crowded = openArtifactTab(crowded, deliverable({
      id: index.toString(16).padStart(32, '0'), name: `file-${index}.md`,
      workspace_path: `file-${index}.md`
    }))
  }
  assert.equal(crowded.tabs.length, 8)
  assert.ok(crowded.tabs.some(item => item.key === 'task'))
})

test('persisted dock restores only valid tabs and bounded dimensions', () => {
  const restored = restoreDock(JSON.stringify({
    width: 999,
    active: 'artifact:report.md',
    tabs: [
      { key: 'task', kind: 'task' },
      {
        key: 'artifact:report.md', kind: 'artifact', title: 'report.md',
        artifactId: 'a'.repeat(32), path: 'report.md', mime: 'text/markdown', versions: 3
      },
      {
        key: 'browser:preview-1', kind: 'browser', title: '预览', url: '',
        preview: { path: 'index.html', title: '演示', mime: 'text/html' }
      },
      { key: 'browser:bad-url', kind: 'browser', title: '坏链接', url: 'javascript:alert(1)' },
      { key: 'newtab:n-1', kind: 'newtab', title: '新标签页' },
      { key: 'artifact:broken', kind: 'artifact', title: '缺少字段' },
      { key: 'newtab:n-1', kind: 'newtab', title: '重复键' }
    ]
  }))
  assert.equal(restored.width, 720)
  assert.equal(restored.active, 'artifact:report.md')
  assert.deepEqual(restored.tabs.map(tab => tab.key), [
    'task', 'artifact:report.md', 'browser:preview-1', 'newtab:n-1'
  ])
  const artifact = restored.tabs[1]
  assert.ok(artifact.kind === 'artifact')
  assert.equal(artifact.versions, 3)
  const preview = restored.tabs[2]
  assert.ok(preview.kind === 'browser')
  assert.equal(preview.preview?.path, 'index.html')
  assert.equal(preview.title, '预览')

  const fallback = restoreDock('{broken', value => /^https?:\/\//.test(value))
  assert.deepEqual(fallback, initialDock())
  const missingActive = restoreDock(JSON.stringify({
    width: 480, active: 'missing', tabs: [{ key: 'task', kind: 'task' }]
  }))
  assert.equal(missingActive.width, 480)
  assert.equal(missingActive.active, 'task')
})

test('deliverable helpers summarise versions and sizes', () => {
  const first = deliverable({ id: '1'.repeat(32), created_at: 1 })
  const second = deliverable({ id: '2'.repeat(32), created_at: 2, versions: 2 })
  const other = deliverable({
    id: '3'.repeat(32), name: 'index.html', kind: 'text/html',
    workspace_path: 'index.html', source_path: 'D:/work/index.html'
  })
  const rows = [second, first, other]
  assert.deepEqual(latestPerPath(rows).map(row => row.id), [second.id, other.id])
  assert.deepEqual(versionsForPath(rows, 'report.md').map(row => row.id), [second.id, first.id])
  assert.deepEqual(versionsForPath(rows, 'missing.md'), [])
  assert.equal(formatSize(512), '512 B')
  assert.equal(formatSize(2048), '2.0 KB')
  assert.equal(formatSize(3 * 1024 * 1024), '3.0 MB')
  assert.equal(formatSize(-1), '—')
  assert.equal(validHttpUrl('https://example.com/a'), 'https://example.com/a')
  assert.equal(validHttpUrl('javascript:alert(1)'), null)
  assert.equal(validHttpUrl('file:///C:/Windows/win.ini'), null)
  assert.equal(validHttpUrl('https://user:pass@example.com/'), null)
})
