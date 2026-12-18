import DOMPurify from 'dompurify'
import mermaid from 'mermaid'

let queue: Promise<unknown> = Promise.resolve()

function serialize<T>(work: () => Promise<T>): Promise<T> {
  const next = queue.then(work, work)
  queue = next.catch(() => undefined)
  return next
}

export function renderDiagram(source: string, id: string, dark: boolean): Promise<string> {
  return serialize(async () => {
    mermaid.initialize({
      startOnLoad: false,
      securityLevel: 'strict',
      htmlLabels: false,
      suppressErrorRendering: true,
      theme: dark ? 'dark' : 'default',
      fontFamily: "Inter, 'Segoe UI', 'Microsoft YaHei', sans-serif",
      themeVariables: dark
        ? {
            background: '#12161b',
            primaryColor: '#253243',
            primaryTextColor: '#e2e8f0',
            primaryBorderColor: '#6f8aaa',
            lineColor: '#93a4b8',
            secondaryColor: '#2c3a2c',
            tertiaryColor: '#1b222c',
            noteBkgColor: '#2a2f24',
            noteTextColor: '#e3ebd7',
            noteBorderColor: '#657455',
            actorBkg: '#253243',
            actorBorder: '#6f8aaa',
            actorTextColor: '#e2e8f0',
            signalColor: '#b9c6d6',
            signalTextColor: '#dce1e8',
            labelBoxBkgColor: '#1b222c',
            labelBoxBorderColor: '#6f8aaa',
            labelTextColor: '#e2e8f0',
            loopTextColor: '#dce1e8',
          }
        : {
            background: '#ffffff',
            primaryColor: '#eef4fb',
            primaryTextColor: '#1d2733',
            primaryBorderColor: '#5e7894',
            lineColor: '#43546a',
            secondaryColor: '#eef6e8',
            tertiaryColor: '#f5f7fa',
            noteBkgColor: '#fff8dc',
            noteTextColor: '#2c2a20',
            noteBorderColor: '#b7a665',
            actorBkg: '#eef4fb',
            actorBorder: '#5e7894',
            actorTextColor: '#1d2733',
            signalColor: '#43546a',
            signalTextColor: '#1d2733',
            labelBoxBkgColor: '#f5f7fa',
            labelBoxBorderColor: '#5e7894',
            labelTextColor: '#1d2733',
            loopTextColor: '#1d2733',
          },
      flowchart: { htmlLabels: false, useMaxWidth: true },
      sequence: { useMaxWidth: true },
    })
    let rendered: { svg: string }
    try {
      rendered = await mermaid.render(id, source)
    } catch (error) {
      for (const leftover of [`d${id}`, id]) {
        document.getElementById(leftover)?.remove()
      }
      throw error
    }
    // Do not customize ALLOWED_URI_REGEXP here: DOMPurify also applies it to SVG geometry
    // attributes (width, height, viewBox, x, y), stripping them and collapsing every diagram.
    // The default regex is sufficient because the page CSP blocks remote images and scripts.
    return DOMPurify.sanitize(rendered.svg, {
      USE_PROFILES: { svg: true, svgFilters: true },
      FORBID_TAGS: ['foreignObject', 'script', 'iframe', 'object', 'embed', 'link', 'meta', 'base'],
      ADD_ATTR: ['marker-end', 'marker-start', 'marker-mid'],
    })
  })
}
