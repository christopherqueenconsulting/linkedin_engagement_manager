import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import type { ReactNode } from 'react'
import App from './App'
import { clearConsentRequest, takeConsentRequest } from './pages/oauth/consentRequest'

// The OAuth routes in App.tsx (issue #2692): routed only while `mcp-oauth` is on, outside both
// layouts, and a logged-out visitor is signed in IN PLACE without losing the request.

const auth = vi.hoisted(() => ({
  user: null as null | { email: string },
  isLoading: false,
  isLoginModalOpen: false,
  openLoginModal: vi.fn(),
  closeLoginModal: vi.fn(),
  logout: vi.fn(),
  sessionToken: null as string | null,
  isAdmin: false,
  enrollmentRequired: false,
}))
vi.mock('./contexts/AuthContext', () => ({
  AuthProvider: ({ children }: { children: ReactNode }) => <>{children}</>,
}))
vi.mock('./contexts/useAuth', () => ({ useAuth: () => auth }))

// `on` is the `system` evaluation, the one the authorization server reads; `userOn` is the
// signed-in user's own value, which the OAuth routes must NOT follow.
const flags = vi.hoisted(() => ({ isLoading: false, on: false, userOn: false }))
vi.mock('./hooks/useFeatureFlags', () => ({
  FLAGS: { mcpOauth: 'mcp-oauth', tutorialVideos: 't', brandShowcase: 'b', mcpServer: 'm', weeklyReport: 'w' },
  useFeatureFlag: () => false,
  useFeatureFlags: () => ({ isLoading: false, data: { flags: { 'mcp-oauth': flags.userOn } } }),
  useSystemFeatureFlags: () => ({
    isLoading: flags.isLoading,
    data: flags.isLoading ? undefined : { flags: { 'mcp-oauth': flags.on } },
  }),
}))

vi.mock('./utils/analytics', async (importOriginal) => {
  const actual = await importOriginal<typeof import('./utils/analytics')>()
  return { ...actual, capture: vi.fn(), capturePageview: vi.fn(), suppressSessionRecording: vi.fn() }
})
vi.mock('./api/client', () => ({
  default: { get: vi.fn(() => new Promise(() => {})), post: vi.fn() },
}))
vi.mock('./hooks/useAppInfo', () => ({ useAppInfo: () => ({ data: undefined }) }))
vi.mock('./components/NewVersionNotice', () => ({ default: () => null }))
vi.mock('./components/DailyAiLimitNotice', () => ({ default: () => null }))
vi.mock('./components/DemoBadge', () => ({ default: () => null }))
vi.mock('./components/LoginModal', () => ({ default: () => <div data-testid="login-modal" /> }))
vi.mock('./components/Layout', async () => {
  const { Outlet } = await import('react-router-dom')
  return { default: () => <div data-testid="app-layout"><Outlet /></div> }
})
vi.mock('./components/marketing/MarketingLayout', async () => {
  const { Outlet } = await import('react-router-dom')
  return { default: () => <div data-testid="marketing-layout"><Outlet /></div> }
})
vi.mock('./pages/Landing', () => ({ default: () => <p>Landing page</p> }))
vi.mock('./pages/Dashboard', () => ({ default: () => <p>Dashboard page</p> }))
vi.mock('./pages/oauth/OAuthConsentPage', () => ({ default: () => <p>Consent page</p> }))

const HANDLE = 'HANDLE_abcdefghijklmnopqrstuvwxyz012345'

beforeEach(() => {
  auth.user = null
  auth.isLoading = false
  auth.openLoginModal.mockReset()
  flags.isLoading = false
  flags.on = false
  flags.userOn = false
  clearConsentRequest()
})
afterEach(() => {
  cleanup()
  window.history.replaceState({}, '', '/')
})

describe('flag off: /oauth/* is an unknown route like any other', () => {
  it('logged out: the usual catch-all sends the visitor to the front page', async () => {
    window.history.replaceState({}, '', `/oauth/consent?request=${HANDLE}`)
    render(<App />)
    await screen.findByText('Landing page')
    expect(window.location.pathname).toBe('/')
    expect(screen.queryByText(/Sign in to connect an app/)).toBeNull()
  })

  it('logged in: nothing renders for it, as for any unknown path', async () => {
    auth.user = { email: 'a@example.com' }
    window.history.replaceState({}, '', '/oauth/error?reason=expired')
    render(<App />)
    await waitFor(() => expect(screen.queryByText('Consent page')).toBeNull())
    expect(screen.queryByText('This request expired')).toBeNull()
    expect(screen.queryByText('Dashboard page')).toBeNull()
  })
})

describe('flag on', () => {
  beforeEach(() => {
    flags.on = true
  })

  it('waits for the flags before routing /oauth/*, so the request is not sent home', () => {
    flags.isLoading = true
    window.history.replaceState({}, '', `/oauth/consent?request=${HANDLE}`)
    const { container } = render(<App />)
    expect(container.querySelector('[aria-busy="true"]')).not.toBeNull()
    expect(window.location.pathname).toBe('/oauth/consent')
  })

  it('logged out: opens the login modal in place and keeps the request', async () => {
    window.history.replaceState({}, '', `/oauth/consent?request=${HANDLE}`)
    render(<App />)
    await screen.findByRole('heading', { name: 'Sign in to connect an app' })
    expect(auth.openLoginModal).toHaveBeenCalledTimes(1)
    expect(window.location.pathname).toBe('/oauth/consent')
    // Out of the address bar, still held for the consent page.
    expect(window.location.search).toBe('')
    expect(takeConsentRequest()).toBe(HANDLE)
    expect(screen.queryByTestId('marketing-layout')).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: 'Sign in' }))
    expect(auth.openLoginModal).toHaveBeenCalledTimes(2)
  })

  it('logged out with no request: the error page, and no login modal', async () => {
    window.history.replaceState({}, '', '/oauth/consent')
    render(<App />)
    await screen.findByRole('heading', { name: 'We could not find this request' })
    expect(auth.openLoginModal).not.toHaveBeenCalled()
  })

  it('logged in: the consent page, outside the app layout', async () => {
    auth.user = { email: 'a@example.com' }
    window.history.replaceState({}, '', `/oauth/consent?request=${HANDLE}`)
    render(<App />)
    await screen.findByText('Consent page')
    expect(screen.queryByTestId('app-layout')).toBeNull()
  })

  it('logged in with the flag off for this user only: still the consent page (Deny only there)', async () => {
    // The authorization server sent this browser here on the `system` value; a blank page would
    // leave the app waiting for an answer that never comes.
    auth.user = { email: 'a@example.com' }
    flags.userOn = false
    window.history.replaceState({}, '', `/oauth/consent?request=${HANDLE}`)
    render(<App />)
    await screen.findByText('Consent page')
  })

  it('a user value of on does not route /oauth/* while system is off', async () => {
    flags.on = false
    flags.userOn = true
    auth.user = { email: 'a@example.com' }
    window.history.replaceState({}, '', '/oauth/error?reason=expired')
    render(<App />)
    await waitFor(() => expect(screen.queryByText('This request expired')).toBeNull())
  })

  it('the error page is reachable logged out', async () => {
    window.history.replaceState({}, '', '/oauth/error?reason=expired')
    render(<App />)
    await screen.findByRole('heading', { name: 'This request expired' })
  })
})
