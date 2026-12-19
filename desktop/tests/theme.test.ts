import assert from 'node:assert/strict'
import test from 'node:test'
import { readFile } from 'node:fs/promises'

const styles = await readFile(new URL('../src/styles.css', import.meta.url), 'utf8')
const panel = await readFile(new URL('../src/dock-panel.tsx', import.meta.url), 'utf8')
const main = await readFile(new URL('../src/main.tsx', import.meta.url), 'utf8')

test('new tab shortcuts inherit themed button colors', () => {
  const rule = styles.match(/\.dock-newtab-links\s+button\s*\{([^}]*)\}/)?.[1]
  assert.ok(rule, 'expected .dock-newtab-links button rule')
  assert.doesNotMatch(
    rule,
    /background\s*:\s*#/,
    'new tab shortcuts must not hardcode a background color'
  )
})

test('light theme overrides button surfaces with semantic tokens', () => {
  assert.match(
    styles,
    /:where\(\[data-theme="light"\]\)\s+button\s*\{[^}]*background:\s*var\(--bg-elev\)/,
    'light theme must map button backgrounds to --bg-elev'
  )
})

test('dock tab bar renders a fullscreen toggle with both states', () => {
  assert.match(panel, /className="dock-tabbar-actions"/)
  assert.match(panel, /<DockWindowToggle\s+fullscreen=\{fullscreen\}\s+onToggle=\{onToggleFullscreen\}/)
  assert.match(panel, /title=\{fullscreen \? '还原侧栏' : '全屏侧栏'\}/)
  assert.match(panel, /M15 3h6v6/)
  assert.match(panel, /M4 14h6v6/)
})

test('fullscreen state is owned by App and hides the left sidebar', () => {
  assert.match(main, /const \[dockFullscreen, setDockFullscreen\] = useState\(false\)/)
  assert.match(main, /dockFullscreen \? ' dock-fullscreen' : ''/)
  assert.match(main, /dockFullscreen=\{dockFullscreen\} onToggleFullscreen=/)
  assert.match(styles, /\.app\.dock-fullscreen\s*\{\s*grid-template-columns:\s*minmax\(0, 1fr\)/)
  assert.match(styles, /\.app\.dock-fullscreen\s+\.sidebar\s*\{\s*display:\s*none/)
  assert.match(styles, /\.workspace\.dock-fullscreen\s*\{[^}]*grid-template-columns:\s*minmax\(0, 1fr\)/)
  assert.match(styles, /\.workspace\.dock-fullscreen\s*>\s*\.chat\s*\{\s*display:\s*none/)
})

test('fullscreen dock expands to full width instead of keeping the fixed width', () => {
  assert.match(panel, /className=\{`dock\$\{fullscreen \? ' fullscreen' : ''\}`\}/)
  assert.match(panel, /style=\{\{ width: fullscreen \? '100%' : state\.width \}\}/)
  assert.match(styles, /\.dock\.fullscreen\s*\{\s*width:\s*100% !important/)
  assert.match(styles, /\.dock\.fullscreen\s+\.dock-resize\s*\{\s*display:\s*none/)
})
