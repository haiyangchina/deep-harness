import { createElement, useEffect, useId, useState } from 'react'

type DiagramModule = { renderDiagram(source: string, id: string, dark: boolean): Promise<string> }

type PurifyModule = { default: { sanitize(source: string, options?: object): string } }

let loader: Promise<DiagramModule> | null = null
let purifyLoader: Promise<PurifyModule> | null = null
const cache = new Map<string, string>()

function loadDiagram(): Promise<DiagramModule> {
  if (!loader) {
    const chunk = './diagram.js'
    loader = import(chunk) as Promise<DiagramModule>
  }
  return loader
}

function loadPurify(): Promise<PurifyModule> {
  if (!purifyLoader) {
    purifyLoader = import('dompurify') as Promise<PurifyModule>
  }
  return purifyLoader
}

export function diagramCacheKey(source: string, dark: boolean) {
  return `${dark ? 'dark' : 'light'}:${source}`
}

export function MermaidDiagram({ source, onRepair }: {
  source: string
  onRepair?: (prompt: string) => void
}) {
  const rawId = useId()
  const id = `mmd-${rawId.replace(/[^a-zA-Z0-9_-]/g, '')}`
  const [svg, setSvg] = useState('')
  const [error, setError] = useState('')
  const [loading, setLoading] = useState(true)
  const [attempt, setAttempt] = useState(0)
  const dark = true

  useEffect(() => {
    let active = true
    const key = diagramCacheKey(source, dark)
    const cached = cache.get(key)
    if (cached) {
      setSvg(cached)
      setError('')
      setLoading(false)
      return
    }
    setLoading(true)
    setError('')
    const timer = window.setTimeout(() => {
      void loadDiagram()
        .then(module => module.renderDiagram(source, `${id}-${attempt}`, dark))
        .then(result => {
          if (!active) return
          if (cache.size > 80) cache.clear()
          cache.set(key, result)
          setSvg(result)
          setLoading(false)
        })
        .catch(reason => {
          if (!active) return
          setSvg('')
          setError(reason instanceof Error ? reason.message : String(reason))
          setLoading(false)
        })
    }, 300)
    return () => {
      active = false
      window.clearTimeout(timer)
    }
  }, [source, dark, id, attempt])

  const repair = () => {
    const prompt = `请修复这个 Mermaid 图的语法错误并重新输出：\n\n\`\`\`mermaid\n${source}\n\`\`\`\n\n错误：${error}`
    if (onRepair) onRepair(prompt)
    else window.dispatchEvent(new CustomEvent('deep-harness:repair-diagram', { detail: prompt }))
  }

  const download = (extension: 'svg' | 'mmd') => {
    const content = extension === 'svg' ? svg : source
    if (!content) return
    const type = extension === 'svg' ? 'image/svg+xml' : 'text/plain;charset=utf-8'
    const url = URL.createObjectURL(new Blob([content], { type }))
    const link = document.createElement('a')
    link.href = url
    link.download = `diagram.${extension}`
    link.click()
    setTimeout(() => URL.revokeObjectURL(url), 1000)
  }

  return createElement('figure', { className: 'mermaid-card' },
    createElement('figcaption', null,
      createElement('span', null, 'Mermaid 图表'),
      createElement('span', { className: 'mermaid-actions' },
        createElement('button', {
          type: 'button',
          onClick: () => void navigator.clipboard?.writeText(source)
        }, '复制源码'),
        createElement('button', {
          type: 'button', disabled: !svg, onClick: () => download('svg')
        }, '下载 SVG'),
        createElement('button', {
          type: 'button', disabled: !svg, onClick: () => download('mmd')
        }, '下载 .mmd')
      )
    ),
    svg ? createElement('div', {
      className: 'mermaid-diagram',
      dangerouslySetInnerHTML: { __html: svg }
    }) : null,
    loading && !svg
      ? createElement('p', { className: 'mermaid-status' }, '正在渲染图表…')
      : null,
    error
      ? createElement('div', { className: 'mermaid-error' },
          createElement('p', null, createElement('strong', null, '图表语法未能解析')),
          createElement('pre', null, source),
          createElement('p', { className: 'muted small' }, error),
          createElement('button', { type: 'button', onClick: repair }, '让助手修复此图'),
          createElement('button', {
            type: 'button', onClick: () => setAttempt(value => value + 1)
          }, '重试渲染')
        )
      : null
  )
}

export function SvgDiagram({ source }: { source: string }) {
  const [clean, setClean] = useState('')
  const [ready, setReady] = useState(false)

  useEffect(() => {
    let active = true
    void loadPurify()
      .then(module => {
        const sanitized = module.default.sanitize(source, {
          USE_PROFILES: { svg: true, svgFilters: true },
          FORBID_TAGS: ['script', 'iframe', 'object', 'embed', 'link', 'meta', 'base'],
        })
        if (active) {
          setClean(sanitized)
          setReady(true)
        }
      })
      .catch(() => {
        if (active) setReady(true)
      })
    return () => { active = false }
  }, [source])

  const hasContent = clean.replace(/<[^>]*>/g, '').trim().length > 0

  const download = () => {
    if (!clean) return
    const url = URL.createObjectURL(new Blob([clean], { type: 'image/svg+xml' }))
    const link = document.createElement('a')
    link.href = url
    link.download = 'diagram.svg'
    link.click()
    setTimeout(() => URL.revokeObjectURL(url), 1000)
  }

  return createElement('figure', { className: 'mermaid-card' },
    createElement('figcaption', null,
      createElement('span', null, 'SVG 图表'),
      createElement('span', { className: 'mermaid-actions' },
        createElement('button', {
          type: 'button',
          onClick: () => void navigator.clipboard?.writeText(source)
        }, '复制源码'),
        createElement('button', {
          type: 'button', disabled: !hasContent, onClick: download
        }, '下载 SVG')
      )
    ),
    ready && hasContent
      ? createElement('div', {
          className: 'mermaid-diagram',
          dangerouslySetInnerHTML: { __html: clean }
        })
      : ready
        ? createElement('div', { className: 'mermaid-error' },
            createElement('p', null, createElement('strong', null, 'SVG 内容为空')),
            createElement('pre', null, source)
          )
        : createElement('p', { className: 'mermaid-status' }, '正在渲染图表…')
  )
}
