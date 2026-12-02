import { afterEach, beforeEach, describe, expect, it } from 'vitest'
import {
  clearConsentRequest,
  destinationKind,
  isSafeRedirect,
  stripQueryFromAddressBar,
  takeConsentRequest,
} from './consentRequest'

const HANDLE = 'abcdefghijklmnopqrstuvwxyz_0123456789-AB'

beforeEach(() => {
  clearConsentRequest()
  window.sessionStorage.clear()
})
afterEach(() => {
  window.history.replaceState({}, '', '/')
})

describe('takeConsentRequest', () => {
  it('reads the handle once and strips it from the address bar', () => {
    window.history.replaceState({ idx: 3 }, '', `/oauth/consent?request=${HANDLE}#frag`)
    expect(takeConsentRequest()).toBe(HANDLE)
    expect(window.location.search).toBe('')
    expect(window.location.hash).toBe('')
    expect(window.location.pathname).toBe('/oauth/consent')
    // The router's history state survives the strip.
    expect(window.history.state).toEqual({ idx: 3 })
  })

  it('carries the handle past the strip: memory first, then this tab\'s sessionStorage', () => {
    window.history.replaceState({}, '', `/oauth/consent?request=${HANDLE}`)
    takeConsentRequest()
    expect(takeConsentRequest()).toBe(HANDLE)
    // A reload loses memory but not the tab's storage.
    clearConsentRequestMemoryOnly()
    expect(takeConsentRequest()).toBe(HANDLE)
  })

  it('refuses a value that is not a handle and forgets any earlier one', () => {
    window.history.replaceState({}, '', `/oauth/consent?request=${HANDLE}`)
    takeConsentRequest()
    window.history.replaceState({}, '', '/oauth/consent?request=<script>')
    expect(takeConsentRequest()).toBeNull()
    expect(takeConsentRequest()).toBeNull()
    expect(window.sessionStorage.length).toBe(0)
  })

  it('is null with nothing in the URL or storage', () => {
    window.history.replaceState({}, '', '/oauth/consent')
    expect(takeConsentRequest()).toBeNull()
  })

  it('clearConsentRequest forgets it everywhere', () => {
    window.history.replaceState({}, '', `/oauth/consent?request=${HANDLE}`)
    takeConsentRequest()
    clearConsentRequest()
    expect(takeConsentRequest()).toBeNull()
  })
})

// The module keeps the handle in a module-level variable; a "reload" is simulated by re-importing.
function clearConsentRequestMemoryOnly() {
  const stored = window.sessionStorage.getItem('lem:oauth-request')
  clearConsentRequest()
  if (stored) window.sessionStorage.setItem('lem:oauth-request', stored)
}

describe('stripQueryFromAddressBar', () => {
  it('leaves a clean URL alone', () => {
    window.history.replaceState({ k: 1 }, '', '/oauth/error')
    stripQueryFromAddressBar()
    expect(window.location.pathname).toBe('/oauth/error')
  })
})

describe('isSafeRedirect', () => {
  const uri = 'https://claude.ai/api/mcp/auth_callback'
  it('accepts only the registered redirect plus a query', () => {
    expect(isSafeRedirect(`${uri}?code=x&state=y`, uri)).toBe(true)
    expect(isSafeRedirect(`https://claude.ai/cb?x=1&code=z`, 'https://claude.ai/cb?x=1')).toBe(true)
  })

  it.each([
    'https://claude.ai.evil.example/api/mcp/auth_callback?code=x',
    `${uri}/../evil?code=x`,
    `${uri}evil?code=x`,
    uri,
    'javascript:alert(1)',
  ])('refuses %s', (target) => {
    expect(isSafeRedirect(target, uri)).toBe(false)
  })

  it.each([
    ['https://x.example/cb?flag', 'https://x.example/cb?flag&code=c1'],
    ['https://x.example/cb?a=b%20c', 'https://x.example/cb?a=b%20c&code=c1'],
    ['https://x.example/cb?a=%7E', 'https://x.example/cb?a=%7E&code=c1'],
    ['https://x.example/cb?', 'https://x.example/cb?code=c1'],
    ['https://x.example/cb?a=1&', 'https://x.example/cb?a=1&code=c1'],
  ])('accepts a registered redirect that already has a query: %s', (registered, target) => {
    expect(isSafeRedirect(target, registered)).toBe(true)
  })

  it.each([
    ['https://x.example/cb?flag', 'https://x.example/cb?flag?code=c1'],
    ['https://x.example/cb?flag', 'https://x.example/cb?flagX=1'],
    ['https://x.example/cb?', 'https://x.example/cb?'],
    ['https://x.example/cb?', 'https://x.example/cb?&code=1'],
    ['https://x.example/cb', 'https://x.example/cb#?code=1'],
  ])('refuses %s followed by anything but a query continuation (%s)', (registered, target) => {
    expect(isSafeRedirect(target, registered)).toBe(false)
  })

  it('refuses a non-string or an empty redirect', () => {
    expect(isSafeRedirect(undefined, uri)).toBe(false)
    expect(isSafeRedirect(`${uri}?code=x`, '')).toBe(false)
  })
})

describe('destinationKind', () => {
  it('buckets the brand and never returns a host', () => {
    expect(destinationKind('ChatGPT')).toBe('chatgpt')
    expect(destinationKind('Claude')).toBe('claude')
    expect(destinationKind(null)).toBe('unknown')
    expect(destinationKind('evil.example')).toBe('unknown')
  })
})
