import { app, BrowserWindow, dialog, ipcMain, shell, WebContentsView } from 'electron'
import { readFile, writeFile, mkdir, realpath, rename, rm, stat } from 'node:fs/promises'
import { randomUUID } from 'node:crypto'
import path from 'node:path'
import { pathToFileURL } from 'node:url'
import type { DesktopProject, Settings } from '../src/protocol'
import { LocalRuntime } from './runtime'
import { validateSettings } from './settings'
import { webLink } from '../src/web-link'

const newRuntime = () => new LocalRuntime({
  electron: process.execPath,
  bundle: app.isPackaged ? path.join(process.resourcesPath, 'pi-search', 'search.cjs') : undefined
})
let runtime = newRuntime()
const runtimes = new Map<string, LocalRuntime>()
const runtimeKey = (value: Settings) => JSON.stringify([value.stateDir, value.profile, value.workspace])
let projects: DesktopProject[] = []
let projectId = ''
let changing = false
let settings: Settings
let closing = false
const page = pathToFileURL(path.join(__dirname, 'index.html')).href
const dataOption = process.argv.indexOf('--desktop-data')
if (dataOption >= 0) {
  const directory = process.argv[dataOption + 1]
  if (!directory || !path.isAbsolute(directory)) throw new Error('--desktop-data requires an absolute path')
  app.setPath('userData', directory)
}

async function boot() {
  const configPath = path.join(app.getPath('userData'), 'settings.json')
  const conda = process.env.CONDA_PREFIX
  settings = {
    python: conda && path.basename(conda) === 'deep-harness' ? path.join(conda, 'python.exe') : '',
    workspace: app.isPackaged ? '' : path.resolve(__dirname, '../..'),
    stateDir: path.join(app.getPath('userData'), 'agent-state'),
    profile: 'default',
    configFile: '',
    diagnostic: false
  }
  try {
    const saved = JSON.parse(await readFile(configPath, 'utf8'))
    const { projects: savedProjects, projectId: savedId, ...savedSettings } = saved
    settings = { ...settings, ...savedSettings }
    if (Array.isArray(savedProjects)) projects = savedProjects
    projectId = typeof savedId === 'string' ? savedId : ''
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code !== 'ENOENT') runtime.error = '桌面配置读取失败，请重新选择运行环境。'
  }
  function remember(value: Settings) {
    if (!value.workspace) return
    const current = projects.find(row => row.workspace === value.workspace && row.profile === value.profile)
    const project = current ?? {
      id: randomUUID(), name: path.basename(value.workspace) || value.workspace,
      workspace: value.workspace, profile: value.profile
    }
    if (!current) projects = [...projects, project]
    projectId = project.id
  }
  remember(settings)
  runtimes.set(runtimeKey(settings), runtime)
  async function persist(value: Settings) {
    await mkdir(path.dirname(configPath), { recursive: true })
    const temporary = configPath + '.' + randomUUID()
    try {
      await writeFile(temporary, JSON.stringify({ ...value, projects, projectId }, null, 2), 'utf8')
      await rename(temporary, configPath)
    } finally {
      await rm(temporary, { force: true })
    }
  }
  const window = new BrowserWindow({
    title: 'deep-harness',
    width: 1440,
    height: 920,
    minWidth: 960,
    minHeight: 680,
    frame: false,
    backgroundColor: '#ffffff',
    autoHideMenuBar: true,
    webPreferences: {
      preload: path.join(__dirname, 'preload.cjs'),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true
    }
  })
  window.webContents.setWindowOpenHandler(() => ({ action: 'deny' }))
  window.webContents.on('will-navigate', (event, url) => {
    if (url !== page) event.preventDefault()
  })
  const OPENABLE_EXTENSIONS = new Set([
    '.md', '.markdown', '.txt', '.html', '.htm', '.svg', '.json', '.csv',
    '.png', '.jpg', '.jpeg', '.webp', '.pdf'
  ])
  const BROWSER_PREVIEW_EXTENSIONS = new Set(['.html', '.htm', '.svg'])
  async function allowedPath(value: unknown): Promise<string> {
    if (typeof value !== 'string' || !path.isAbsolute(value) || value.includes('\0'))
      throw new Error('无效的文件路径')
    const target = await realpath(value)
    const roots = [...projects.map(row => row.workspace), settings.stateDir].filter(Boolean)
    let inside = false
    for (const root of roots) {
      try {
        const real = await realpath(root)
        const relative = path.relative(real, target)
        if (relative && !relative.startsWith('..') && !path.isAbsolute(relative)) {
          inside = true
          break
        }
      } catch {
        /* A project directory that no longer exists cannot own files. */
      }
    }
    if (!inside) throw new Error('只能操作项目工作区内的文件')
    if (!(await stat(target)).isFile()) throw new Error('只能操作普通文件')
    return target
  }
  function normalizeHttpUrl(raw: unknown): string {
    if (typeof raw !== 'string') throw new Error('无效的网址')
    let value = raw.trim()
    if (!value || value.length > 4096 || /[\s\u0000-\u001f]/.test(value)) throw new Error('无效的网址')
    if (/^[a-z][a-z0-9+.-]*:/i.test(value) && !/^https?:\/\//i.test(value) &&
        !/^[^/?#\s]+:\d+(?:[/?#]|$)/.test(value)) {
      throw new Error('仅支持打开 http/https 网页')
    }
    if (!/^[a-z][a-z0-9+.-]*:\/\//i.test(value)) value = 'http://' + value
    let parsed: URL
    try {
      parsed = new URL(value)
    } catch {
      throw new Error('无效的网址')
    }
    if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:')
      throw new Error('仅支持打开 http/https 网页')
    return parsed.href
  }
  const browserViews = new Map<string, WebContentsView>()
  let browserSessionReady = false
  const browserTabId = (value: unknown) => {
    if (typeof value !== 'string' || !/^[a-z0-9:-]{1,120}$/i.test(value))
      throw new Error('无效的浏览器标签')
    return value
  }
  const sendBrowser = (tabId: string, event: Record<string, unknown>) => {
    if (window.isDestroyed() || window.webContents.isDestroyed()) return
    window.webContents.send('deep-harness:browser-event', { tabId, ...event })
  }
  const emitBrowserState = (tabId: string, view: WebContentsView, failure?: string) => {
    const contents = view.webContents
    if (contents.isDestroyed()) return
    const current = contents.getURL()
    const url = /^https?:\/\//i.test(current) ? current : ''
    sendBrowser(tabId, {
      type: 'state',
      url,
      title: contents.getTitle() || '浏览器',
      loading: contents.isLoading(),
      canGoBack: contents.navigationHistory.canGoBack(),
      canGoForward: contents.navigationHistory.canGoForward(),
      ...(failure ? { error: failure } : {})
    })
  }
  function browserView(tabId: string): WebContentsView {
    const existing = browserViews.get(tabId)
    if (existing) return existing
    const view = new WebContentsView({
      webPreferences: {
        sandbox: true,
        contextIsolation: true,
        nodeIntegration: false,
        webviewTag: false,
        partition: 'persist:harness-browser'
      }
    })
    view.setBackgroundColor('#ffffff')
    view.setBounds({ x: 0, y: 0, width: 0, height: 0 })
    view.setVisible(false)
    const contents = view.webContents
    if (!browserSessionReady) {
      browserSessionReady = true
      contents.session.setPermissionRequestHandler((_webContents, _permission, callback) => callback(false))
      contents.session.on('will-download', event => event.preventDefault())
    }
    contents.setWindowOpenHandler(({ url }) => {
      try {
        sendBrowser(tabId, { type: 'open-tab', url: normalizeHttpUrl(url) })
      } catch {
        /* Popups outside http/https are dropped. */
      }
      return { action: 'deny' }
    })
    contents.on('will-navigate', (event, url) => {
      if (!/^https?:\/\//i.test(url)) event.preventDefault()
    })
    const emit = () => emitBrowserState(tabId, view)
    contents.on('did-navigate', emit)
    contents.on('did-navigate-in-page', (_event, _url, isMainFrame) => {
      if (isMainFrame) emit()
    })
    contents.on('did-start-loading', emit)
    contents.on('did-stop-loading', emit)
    contents.on('page-title-updated', emit)
    contents.on('did-fail-load', (_event, code, description, _url, isMainFrame) => {
      if (isMainFrame !== false && code !== -3)
        emitBrowserState(tabId, view, description || `加载失败 (${code})`)
    })
    contents.on('destroyed', () => {
      if (browserViews.get(tabId) === view) browserViews.delete(tabId)
    })
    window.contentView.addChildView(view)
    browserViews.set(tabId, view)
    return view
  }
  async function loadBrowserUrl(view: WebContentsView, url: string) {
    try {
      await view.webContents.loadURL(url)
    } catch {
      /* Navigation failures are reported through did-fail-load. */
    }
  }
  window.on('closed', () => {
    for (const view of browserViews.values()) {
      if (!view.webContents.isDestroyed()) view.webContents.close()
    }
    browserViews.clear()
  })
  const emitWindowState = () => {
    if (!window.isDestroyed() && !window.webContents.isDestroyed())
      window.webContents.send('deep-harness:window-state', { maximized: window.isMaximized() })
  }
  window.on('maximize', emitWindowState)
  window.on('unmaximize', emitWindowState)
  const info = () => ({ ready: runtime.ready, settings, error: runtime.error, projects, projectId })
  const handlers: Record<string, (value: any) => unknown> = {
    info,
    'window-state': () => ({ maximized: window.isMaximized() }),
    'window-action': value => {
      if (value === 'minimize') window.minimize()
      else if (value === 'maximize') window.isMaximized() ? window.unmaximize() : window.maximize()
      else if (value === 'close') window.close()
      else throw new Error('Unsupported window action')
    },
    request: value => runtime.request(value),
    'open-link': value => {
      const href = webLink(value)
      if (!href) throw new Error('Unsupported link')
      return shell.openExternal(href)
    },
    stop: async () => {
      const result = await dialog.showMessageBox(window, {
        type: 'question',
        buttons: ['保留运行', '停止并修改配置'],
        defaultId: 0,
        cancelId: 0,
        message: '停止本机 Agent 后端？',
        detail: '所有已打开项目的运行任务会排空或取消；结果不确定的操作仍需核对。'
      })
      if (result.response === 1) await Promise.all([...runtimes.values()].map(item => item.stop()))
      return info()
    },
    choose: async value => {
      if (!['python', 'workspace', 'stateDir', 'configFile'].includes(value)) throw new Error('Invalid picker')
      const result = await dialog.showOpenDialog(window, {
        properties: value === 'workspace' || value === 'stateDir' ? ['openDirectory', 'createDirectory'] : ['openFile']
      })
      return result.canceled ? null : result.filePaths[0]
    },
    start: async value => {
      const candidate = validateSettings(value)
      await runtime.start(candidate)
      settings = candidate
      for (const [key, item] of runtimes) if (item === runtime) runtimes.delete(key)
      runtimes.set(runtimeKey(settings), runtime)
      remember(settings)
      await persist(settings)
      return info()
    },
    project: async id => {
      if (changing) throw new Error('正在打开项目。')
      changing = true
      try {
        return await openProject(id)
      } finally {
        changing = false
      }
    },
    'reveal-path': async value => {
      const target = await allowedPath(value)
      shell.showItemInFolder(target)
    },
    'open-path': async value => {
      const target = await allowedPath(value)
      if (!OPENABLE_EXTENSIONS.has(path.extname(target).toLowerCase()))
        throw new Error('不支持在默认应用中打开该文件类型')
      const failure = await shell.openPath(target)
      if (failure) throw new Error(failure)
    },
    'save-file': async value => {
      const rawName = value && typeof value === 'object' && typeof value.name === 'string'
        ? value.name : ''
      const name = path.basename(rawName).replace(/[<>:"/\\|?*\u0000-\u001f]/g, '_').slice(0, 120)
      if (!name || name === '.' || name === '..') throw new Error('无效的文件名')
      const data = value?.data
      const bytes = data instanceof ArrayBuffer
        ? Buffer.from(data)
        : ArrayBuffer.isView(data)
          ? Buffer.from(data.buffer, data.byteOffset, data.byteLength)
          : null
      if (!bytes || bytes.byteLength > 8 * 1024 * 1024)
        throw new Error('保存内容无效或超过 8MB')
      const result = await dialog.showSaveDialog(window, {
        defaultPath: path.join(app.getPath('documents'), name)
      })
      if (result.canceled || !result.filePath) return false
      await writeFile(result.filePath, bytes)
      return true
    },
    browser: async value => {
      if (!value || typeof value !== 'object') throw new Error('无效的浏览器操作')
      const tabId = browserTabId(value.tabId)
      const action = value.action
      if (action === 'bounds') {
        const view = browserViews.get(tabId)
        if (!view) return
        const bounds = value.bounds
        if (!bounds || typeof bounds !== 'object') {
          view.setVisible(false)
          return
        }
        const numbers = [bounds.x, bounds.y, bounds.width, bounds.height]
        if (!numbers.every(item => typeof item === 'number' && Number.isFinite(item)))
          throw new Error('无效的浏览器区域')
        const width = Math.max(0, Math.round(bounds.width))
        const height = Math.max(0, Math.round(bounds.height))
        if (width < 1 || height < 1) {
          view.setVisible(false)
          return
        }
        view.setBounds({
          x: Math.round(bounds.x), y: Math.round(bounds.y), width, height
        })
        view.setVisible(true)
        return
      }
      if (action === 'close') {
        const view = browserViews.get(tabId)
        if (!view) return
        browserViews.delete(tabId)
        window.contentView.removeChildView(view)
        if (!view.webContents.isDestroyed()) view.webContents.close()
        return
      }
      if (action === 'external') {
        const view = browserViews.get(tabId)
        const current = view && !view.webContents.isDestroyed() ? view.webContents.getURL() : ''
        if (!/^https?:\/\//i.test(current)) throw new Error('当前页面不是网页链接')
        await shell.openExternal(current)
        return
      }
      if (action === 'open' || action === 'navigate') {
        const url = normalizeHttpUrl(value.url)
        const view = browserView(tabId)
        await loadBrowserUrl(view, url)
        return
      }
      if (action === 'preview') {
        const target = await allowedPath(value.path)
        if (!BROWSER_PREVIEW_EXTENSIONS.has(path.extname(target).toLowerCase()))
          throw new Error('内置浏览器仅预览 HTML/SVG 文件')
        const view = browserView(tabId)
        try {
          await view.webContents.loadFile(target)
        } catch {
          /* Load failures are reported through did-fail-load. */
        }
        return
      }
      const view = browserViews.get(tabId)
      if (!view) throw new Error('浏览器标签尚未打开')
      const contents = view.webContents
      if (action === 'back') {
        if (contents.navigationHistory.canGoBack()) contents.navigationHistory.goBack()
      } else if (action === 'forward') {
        if (contents.navigationHistory.canGoForward()) contents.navigationHistory.goForward()
      } else if (action === 'reload') {
        contents.reload()
      } else {
        throw new Error('不支持的浏览器操作')
      }
    }
  }
  async function openProject(id: unknown) {
    let project = projects.find(row => row.id === id)
    if (id === null) {
      const chosen = await dialog.showOpenDialog(window, {
        title: '选择项目目录', properties: ['openDirectory'], defaultPath: settings.workspace || undefined
      })
      if (chosen.canceled) return info()
      const workspace = await realpath(chosen.filePaths[0])
      project = projects.find(row => row.workspace === workspace)
      if (!project) {
        const projectKey = randomUUID()
        project = { id: projectKey, workspace, name: path.basename(workspace) || workspace,
          profile: 'project-' + projectKey }
      }
    }
    if (!project) throw new Error('找不到所选项目。')
    const candidate = { ...settings, workspace: project.workspace, profile: project.profile }
    const key = runtimeKey(candidate)
    const next = runtimes.get(key) ?? newRuntime()
    const started = Boolean(candidate.python && !next.ready && (runtime.ready || settings.python))
    if (started) await next.start(validateSettings(candidate))
    const previousProjects = projects
    const previousId = projectId
    if (!projects.some(row => row.id === project.id)) projects = [...projects, project]
    projectId = project.id
    try {
      await persist(candidate)
    } catch (error) {
      projects = previousProjects
      projectId = previousId
      if (started) await next.stop()
      throw error
    }
    runtimes.set(key, next)
    runtime = next
    settings = candidate
    return info()
  }
  for (const [name, handle] of Object.entries(handlers)) {
    ipcMain.handle(`deep-harness:${name}`, (event, value) => {
      if (event.sender !== window.webContents || event.senderFrame?.url !== page)
        throw new Error('Untrusted desktop caller')
      return handle(value)
    })
  }
  if (settings.python && settings.workspace) {
    try {
      await runtime.start(settings)
    } catch (error) {
      runtime.error = (error as Error).message
    }
  }
  await window.loadFile(path.join(__dirname, 'index.html'))
  console.log(`[deep-harness] Desktop ready; local backend ${runtime.ready ? 'connected' : 'awaiting configuration'}`)
}

if (!app.requestSingleInstanceLock()) app.quit()
else {
  app.on('second-instance', () => {
    const window = BrowserWindow.getAllWindows()[0]
    window?.restore()
    window?.focus()
  })
  app
    .whenReady()
    .then(boot)
    .catch(error => {
      dialog.showErrorBox('deep-harness 启动失败', String(error))
      app.quit()
    })
  app.on('window-all-closed', () => app.quit())
  app.on('before-quit', event => {
    if (closing) return
    event.preventDefault()
    closing = true
    void Promise.allSettled([...runtimes.values()].map(item => item.stop())).finally(() => app.quit())
  })
}
