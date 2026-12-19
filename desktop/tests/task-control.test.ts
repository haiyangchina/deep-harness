import assert from 'node:assert/strict'
import test from 'node:test'
import { readFile } from 'node:fs/promises'

const composer = await readFile(new URL('../src/task-composer.tsx', import.meta.url), 'utf8')
const main = await readFile(new URL('../src/main.tsx', import.meta.url), 'utf8')
const styles = await readFile(new URL('../src/styles.css', import.meta.url), 'utf8')

test('composer sends stop instead of pause/resume', () => {
  assert.match(composer, /action: 'stop'/)
  assert.doesNotMatch(composer, /action: pauseRequested \? 'resume' : 'pause'/)
  assert.doesNotMatch(composer, /'继续任务'/)
  assert.doesNotMatch(composer, /'正在暂停'/)
})

test('stop button is disabled while busy and shows stopping state', () => {
  assert.match(composer, /disabled=\{busy \|\| !status\?\.pause_supported\}/)
  assert.match(composer, /busy \? '正在停止' : '停止执行'/)
  assert.match(composer, /run-stop-square/)
})

test('send guard no longer checks pause_requested', () => {
  assert.doesNotMatch(main, /status\?\.pause_requested \|\|/)
  assert.match(main, /const stopped = status\?\.latest_admission\?\.status === 'stopped'/)
})

test('stopped notice tells the user to continue with a new message', () => {
  assert.match(main, /本轮任务已停止，已完成步骤已保留/)
  assert.match(main, /发送「继续」或补充新的要求/)
})

test('stop control has a distinct danger surface in both themes', () => {
  assert.match(styles, /\.run-control\.stop-control\s*\{/)
  assert.match(styles, /:where\(\[data-theme="light"\]\) \.run-control\.stop-control/)
})
