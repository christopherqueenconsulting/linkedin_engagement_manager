// The one-time authorization-request handle behind `/oauth/consent?request=<handle>` (issue #2692).
//
// The server's authorize step sends the browser here with the handle in the query. The page reads
// it ONCE, keeps it in memory, and takes it out of the address bar straight away, so it is not left
// in history, in a bookmark, in a screenshot or in anything that reads `location`. Nothing here
// logs it or hands it to analytics.
//
// Signing in happens in place (the login modal; no new tab, no reload), so memory is enough to
// carry the handle from the logged-out page to the consent page. sessionStorage is the copy for a
// reload of this tab. It is per tab, and the handle is useless on its own: the server also needs
// the `lem_oauth_txn` cookie set in this browser, a signed-in session and step-up.

const PARAM = 'request'
const STORAGE_KEY = 'lem:oauth-request'
// The server accepts 16..128 characters; `secrets.token_urlsafe` emits only this alphabet.
const HANDLE_PATTERN = /^[A-Za-z0-9_-]{16,128}$/

let held: string | null = null

function readStored(): string | null {
  try {
    return window.sessionStorage.getItem(STORAGE_KEY)
  } catch {
    return null
  }
}

function writeStored(value: string | null): void {
  try {
    if (value === null) window.sessionStorage.removeItem(STORAGE_KEY)
    else window.sessionStorage.setItem(STORAGE_KEY, value)
  } catch {
    // Storage refused (a private window): memory still carries the handle within this page load.
  }
}

/** The address bar without its query string or fragment, keeping the router's history state. */
export function stripQueryFromAddressBar(): void {
  try {
    const { pathname, search, hash } = window.location
    if (!search && !hash) return
    window.history.replaceState(window.history.state, '', pathname)
  } catch {
    // A browser that refuses replaceState keeps the URL; the request still works.
  }
}

function readParam(): string | null {
  try {
    return new URLSearchParams(window.location.search).get(PARAM)
  } catch {
    return null
  }
}

/**
 * The handle for this tab's consent request: from the URL when it carries one (which then leaves
 * the URL), else the one already read. Null when there is none, or the URL's is not a handle.
 */
export function takeConsentRequest(): string | null {
  const fromUrl = readParam()
  stripQueryFromAddressBar()
  if (fromUrl !== null) {
    if (!HANDLE_PATTERN.test(fromUrl)) {
      clearConsentRequest()
      return null
    }
    held = fromUrl
    writeStored(fromUrl)
    return fromUrl
  }
  if (held) return held
  const stored = readStored()
  if (stored && HANDLE_PATTERN.test(stored)) {
    held = stored
    return stored
  }
  return null
}

/** Forget the handle: the request was answered, or the server said it is gone. */
export function clearConsentRequest(): void {
  held = null
  writeStored(null)
}

/**
 * True when `target` is the registered redirect URI plus a query the server added — the ONLY kind
 * of place the consent page will send the browser (design §1.6). Anything else is refused, so a
 * server bug or a tampered response can never turn the page into an open redirect.
 */
export function isSafeRedirect(target: unknown, redirectUri: string): target is string {
  if (typeof target !== 'string' || !redirectUri || !target.startsWith(redirectUri)) return false
  // The server appends to the registered URI byte for byte (`append_query`), so what follows it
  // must continue ITS query: a `?` when it has none, an `&` after a query, and nothing more when
  // it already ends in `?` or `&`. Anything else could change the path or the host.
  const rest = target.slice(redirectUri.length)
  if (!rest || rest.startsWith('#')) return false
  if (!redirectUri.includes('?')) return rest.startsWith('?')
  if (redirectUri.endsWith('?') || redirectUri.endsWith('&')) return !/^[?&]/.test(rest)
  return rest.startsWith('&')
}

/** Leaving LEM for the app. An object so a test can replace `assign` without touching jsdom. */
export const browserNavigation = {
  assign(url: string): void {
    window.location.assign(url)
  },
}

/** The analytics bucket for a destination: never the host, only which known app it is. */
export function destinationKind(brand: string | null | undefined): 'chatgpt' | 'claude' | 'unknown' {
  if (brand === 'ChatGPT') return 'chatgpt'
  if (brand === 'Claude') return 'claude'
  return 'unknown'
}
