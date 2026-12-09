import { readFileSync } from 'node:fs'
import path from 'node:path'
import { describe, expect, it } from 'vitest'
import { connectOrigin, extraConnectSources, withConnectSources } from './cspConnectSources'

const indexHtml = readFileSync(path.resolve(__dirname, '../../index.html'), 'utf8')

function connectSrc(html: string): string[] {
  const policy = /http-equiv="Content-Security-Policy"\s+content="([^"]*)"/.exec(html)?.[1] ?? ''
  const directive = policy.split(';').map((part) => part.trim()).find((part) => part.startsWith('connect-src')) ?? ''
  return directive.split(/\s+/).slice(1)
}

describe('the page connect-src policy', () => {
  it("is 'self' alone in the shipped page: no scheme without a host", () => {
    expect(connectSrc(indexHtml)).toEqual(["'self'"])
  })

  it('adds nothing for a same-origin build', () => {
    expect(extraConnectSources({})).toEqual([])
    expect(extraConnectSources({ VITE_API_BASE_URL: '', VITE_WS_URL: undefined })).toEqual([])
    expect(withConnectSources(indexHtml, [])).toBe(indexHtml)
  })

  it('adds exactly the API origin and its WebSocket twin', () => {
    const sources = extraConnectSources({ VITE_API_BASE_URL: 'https://api.example.test/base/path' })
    expect(sources).toEqual(['https://api.example.test', 'wss://api.example.test'])
    expect(connectSrc(withConnectSources(indexHtml, sources))).toEqual(["'self'", ...sources])
  })

  it('adds VITE_WS_URL as its own origin, port included', () => {
    expect(extraConnectSources({ VITE_WS_URL: 'ws://live.example.test:8443/ws' })).toEqual(['ws://live.example.test:8443'])
    expect(
      extraConnectSources({ VITE_API_BASE_URL: 'http://api.example.test', VITE_WS_URL: 'ws://api.example.test' }),
    ).toEqual(['http://api.example.test', 'ws://api.example.test'])
  })

  it.each(['/api', 'api.example.test', 'javascript:alert(1)', 'wss:', 'https://*.example.test', 'data:text/plain,x'])(
    'never turns %s into a source',
    (value) => {
      expect(connectOrigin(value)).toBeNull()
      expect(extraConnectSources({ VITE_API_BASE_URL: value, VITE_WS_URL: value })).toEqual([])
    },
  )

  it('fails the build rather than ship a page whose policy it could not extend', () => {
    expect(() => withConnectSources('<html></html>', ['https://api.example.test'])).toThrow(/connect-src/)
  })
})
