import { useEffect, useMemo, useState } from 'react'
import type { Deliverable } from './protocol'
import { Markdown } from './markdown'
import { resourcePath } from './state'
import { requestBytes, requestText } from './workspace-api'
import { versionsForPath } from './dock'

const CSP_META = (interactive: boolean) =>
  `<meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src data: blob:; style-src 'unsafe-inline'; font-src data:; media-src data: blob:; script-src ${interactive ? "'unsafe-inline'" : "'none'"}; connect-src 'none'; form-action 'none'">`

export function sandboxDocument(raw: string, interactive: boolean, mime = 'text/html'): string {
  const csp = CSP_META(interactive)
  if (mime === 'image/svg+xml') {
    return `<!doctype html><html><head><meta charset="utf-8">${csp}<style>html,body{margin:0;background:transparent}svg{max-width:100%;height:auto}</style></head><body>${raw}</body></html>`
  }
  if (/<head\b[^>]*>/i.test(raw)) {
    return raw.replace(/<head\b[^>]*>/i, match => `${match}<meta charset="utf-8">${csp}`)
  }
  if (/<html\b[^>]*>/i.test(raw)) {
    return raw.replace(/<html\b[^>]*>/i, match => `${match}<head>${csp}</head>`)
  }
  if (/^\s*<!doctype/i.test(raw)) {
    return raw.replace(/^\s*<!doctype[^>]*>/i, match => `${match}<html><head>${csp}</head><body>`)
  }
  return `<!doctype html><html><head><meta charset="utf-8">${csp}</head><body>${raw}</body></html>`
}

export function isHtmlMime(mime: string) {
  return mime === 'text/html' || mime === 'image/svg+xml'
}

export function ArtifactPreview({
  artifactId, mime, pathName, rows, onOpenLink, onSelect,
}: {
  artifactId: string
  mime: string
  pathName: string
  rows: Deliverable[]
  onOpenLink: (href: string) => void
  onSelect: (artifactId: string) => void
}) {
  const [text, setText] = useState('')
  const [imageUrl, setImageUrl] = useState('')
  const [error, setError] = useState('')
  const [loading, setLoading] = useState(true)
  const [interactive, setInteractive] = useState(false)
  const [attempt, setAttempt] = useState(0)
  const versions = useMemo(() => versionsForPath(rows, pathName), [rows, pathName])
  const image = mime.startsWith('image/') && mime !== 'image/svg+xml'
  const html = isHtmlMime(mime)

  useEffect(() => {
    setInteractive(false)
  }, [artifactId])

  useEffect(() => {
    let active = true
    setLoading(true)
    setError('')
    setText('')
    setImageUrl('')
    const work = image
      ? requestBytes(resourcePath(`/artifacts/${artifactId}`)).then(result => {
          if (!active) return
          const url = URL.createObjectURL(new Blob([result.data], { type: result.mediaType || mime }))
          setImageUrl(url)
        })
      : requestText(resourcePath(`/deliverables/${artifactId}/raw`)).then(result => {
          if (active) setText(result)
        })
    void work
      .catch(reason => {
        if (active) setError(reason instanceof Error ? reason.message : String(reason))
      })
      .finally(() => {
        if (active) setLoading(false)
      })
    return () => {
      active = false
    }
  }, [artifactId, image, mime, attempt])

  useEffect(() => () => {
    if (imageUrl) URL.revokeObjectURL(imageUrl)
  }, [imageUrl])

  return (
    <div className="artifact-preview">
      <div className="artifact-preview-bar">
        <span className="artifact-path" title={pathName}>{pathName}</span>
        {versions.length > 1 && (
          <label className="artifact-version">
            版本
            <select aria-label="历史版本" value={artifactId} onChange={event => onSelect(event.target.value)}>
              {versions.map((row, index) => (
                <option key={row.id} value={row.id}>
                  v{versions.length - index} · {new Date(row.created_at * 1000).toLocaleString()}
                </option>
              ))}
            </select>
          </label>
        )}
        {html && (
          <button type="button" className={interactive ? 'primary' : ''}
            aria-pressed={interactive} onClick={() => setInteractive(value => !value)}>
            {interactive ? '交互已启用' : '运行交互'}
          </button>
        )}
      </div>
      {loading && <p className="muted small artifact-status">正在读取文件…</p>}
      {error && (
        <div className="notice">
          <p>{error}</p>
          <button type="button" onClick={() => setAttempt(value => value + 1)}>重试</button>
        </div>
      )}
      {!loading && !error && (
        mime === 'text/markdown' || mime === 'text/x-markdown'
          ? <div className="markdown-flow artifact-markdown"><Markdown text={text} openLink={onOpenLink} /></div>
          : image
            ? imageUrl ? <img className="artifact-image" src={imageUrl} alt={pathName} /> : null
            : html
              ? <iframe className="artifact-frame" title={pathName} sandbox={interactive ? 'allow-scripts' : ''}
                  srcDoc={sandboxDocument(text, interactive, mime)} />
              : mime === 'application/pdf'
                ? <p className="muted">PDF 请使用“在默认应用打开”。</p>
                : <pre className="artifact-code">{text}</pre>
      )}
      {html && !interactive && (
        <p className="muted small artifact-note">静态预览：脚本未运行。点击“运行交互”后在无同源权限的沙箱中运行。</p>
      )}
    </div>
  )
}
