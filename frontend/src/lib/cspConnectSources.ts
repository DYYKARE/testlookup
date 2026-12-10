/**
 * The page's `connect-src` policy.
 *
 * index.html ships `connect-src 'self'`: fetches and the live view's WebSocket
 * go to the page's own origin (browsers match `'self'` for a same-host
 * `ws:`/`wss:` connection). It used to say `'self' ws: wss:`, and a scheme with
 * no host matches every host, so any script on the page could open a WebSocket
 * anywhere.
 *
 * A build that points the app at another origin (`VITE_API_BASE_URL`,
 * `VITE_WS_URL`) needs exactly those origins, never a scheme wildcard. They are
 * added at build time by the plugin in vite.config.ts, which calls this.
 *
 * No DOM and no `import.meta`: vite.config.ts runs it in Node.
 */

const CONNECT_SELF = "connect-src 'self'"

/** `scheme://host[:port]` of `value`, or null when it is not an absolute http(s)/ws(s) URL. */
export function connectOrigin(value: string | undefined): string | null {
  if (!value) return null
  let url: URL
  try {
    url = new URL(value)
  } catch {
    return null
  }
  if (!['http:', 'https:', 'ws:', 'wss:'].includes(url.protocol)) return null
  if (!url.hostname || url.hostname.includes('*')) return null
  return `${url.protocol}//${url.host}`
}

/** The same origin under the matching WebSocket scheme (`https` → `wss`, `http` → `ws`). */
function asWebSocketOrigin(origin: string): string {
  return origin.replace(/^https:/, 'wss:').replace(/^http:/, 'ws:')
}

/**
 * The extra sources a split-origin build needs: the API origin, the WebSocket
 * origin derived from it (the live view's default), and `VITE_WS_URL` when set.
 * Empty for the ordinary same-origin build.
 */
export function extraConnectSources(env: { VITE_API_BASE_URL?: string; VITE_WS_URL?: string }): string[] {
  const sources: string[] = []
  const api = connectOrigin(env.VITE_API_BASE_URL)
  if (api !== null) sources.push(api, asWebSocketOrigin(api))
  const ws = connectOrigin(env.VITE_WS_URL)
  if (ws !== null) sources.push(ws)
  return [...new Set(sources)]
}

/** index.html with the build's extra origins appended to `connect-src 'self'`. */
export function withConnectSources(html: string, sources: string[]): string {
  if (sources.length === 0) return html
  if (!html.includes(CONNECT_SELF)) {
    throw new Error("index.html no longer declares connect-src 'self'; update cspConnectSources.ts")
  }
  return html.replace(CONNECT_SELF, `${CONNECT_SELF} ${sources.join(' ')}`)
}
