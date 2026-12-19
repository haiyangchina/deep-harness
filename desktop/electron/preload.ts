import { contextBridge, ipcRenderer } from 'electron'
import type { DesktopBridge } from '../src/protocol'

const bridge: DesktopBridge = {
  info: () => ipcRenderer.invoke('deep-harness:info'),
  windowState: () => ipcRenderer.invoke('deep-harness:window-state'),
  windowAction: action => ipcRenderer.invoke('deep-harness:window-action', action),
  onWindowState: listener => {
    ipcRenderer.removeAllListeners('deep-harness:window-state')
    ipcRenderer.on('deep-harness:window-state', (_event, payload) => listener(payload))
  },
  start: settings => ipcRenderer.invoke('deep-harness:start', settings),
  stop: () => ipcRenderer.invoke('deep-harness:stop'),
  openProject: id => ipcRenderer.invoke('deep-harness:project', id),
  choose: kind => ipcRenderer.invoke('deep-harness:choose', kind),
  request: request => ipcRenderer.invoke('deep-harness:request', request),
  openLink: href => ipcRenderer.invoke('deep-harness:open-link', href),
  revealPath: path => ipcRenderer.invoke('deep-harness:reveal-path', path),
  openPath: path => ipcRenderer.invoke('deep-harness:open-path', path),
  saveFile: (name, data) => ipcRenderer.invoke('deep-harness:save-file', { name, data }),
  browser: command => ipcRenderer.invoke('deep-harness:browser', command),
  onBrowserEvent: listener => {
    ipcRenderer.removeAllListeners('deep-harness:browser-event')
    ipcRenderer.on('deep-harness:browser-event', (_event, payload) => listener(payload))
  }
}
contextBridge.exposeInMainWorld('deepHarness', bridge)
