import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom'
import OAuthConsentPage from './OAuthConsentPage'
import { browserNavigation, clearConsentRequest } from './consentRequest'
import type { ConsentInfo } from '../../hooks/useOAuthConsent'

const get = vi.fn()
const post = vi.fn()
vi.mock('../../api/client', () => ({
  default: {
    get: (...args: unknown[]) => get(...args),
    post: (...args: unknown[]) => post(...args),
  },
}))
const logout = vi.fn()
vi.mock('../../contexts/useAuth', () => ({ useAuth: () => ({ sessionToken: 'cookie', logout }) }))

// Every analytics call the page can make, so a test can prove no handle, code or host reaches one.
const captured = vi.hoisted(() => [] as unknown[][])
vi.mock('../../utils/analytics', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../utils/analytics')>()
  const spy = (name: string) => (...args: unknown[]) => { captured.push([name, ...args]) }
  return {
    ...actual,
    capture: spy('capture'),
    suppressSessionRecording: spy('suppressSessionRecording'),
    recordMcpOauthConsentShown: spy('consentShown'),
    recordMcpOauthApproved: spy('approved'),
    recordMcpOauthDenied: spy('denied'),
    recordMcpOauthGrantRevoked: spy('grantRevoked'),
  }
})

const HANDLE = 'HANDLE_abcdefghijklmnopqrstuvwxyz012345'
const REDIRECT = 'https://chatgpt.com/connector_platform_oauth_redirect'
const CODE = 'CODE_secret_value_123'

function consentInfo(overrides: Partial<ConsentInfo> = {}): ConsentInfo {
  return {
    client_name: 'ChatGPT',
    client_id: 'client-1',
    redirect_uri: REDIRECT,
    redirect_host: 'chatgpt.com',
    destination_brand: 'ChatGPT',
    name_mismatch: false,
    client_registered_at: '2026-12-01T00:00:00Z',
    outreach_requested: false,
    ttl_options: [7, 30, 90],
    default_ttl: 30,
    account: { display_name: null, email_masked: 'c***@example.com' },
    has_strong_factor: true,
    enabled: true,
    superseded_grant: null,
    at_grant_cap: false,
    live_grants: null,
    ...overrides,
  }
}

let info: ConsentInfo | { response: { status: number; data: { detail: unknown } } } | Error

function refusal(status: number, code: string) {
  return { response: { status, data: { detail: { code, message: code } } } }
}

function stepUpRefusal() {
  return { response: { status: 403, data: { detail: { code: 'step_up_required', methods: ['totp'] } } } }
}

function ShowLocation() {
  const loc = useLocation()
  return <p data-testid="location">{loc.pathname}{loc.search}</p>
}

function harness(url = `/oauth/consent?request=${HANDLE}`) {
  window.history.replaceState({}, '', url)
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={['/oauth/consent']}>
        <Routes>
          <Route path="/oauth/consent" element={<OAuthConsentPage />} />
          <Route path="/oauth/error" element={<ShowLocation />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  )
}

let assign: ReturnType<typeof vi.spyOn>

beforeEach(() => {
  get.mockReset()
  post.mockReset()
  logout.mockReset()
  captured.length = 0
  clearConsentRequest()
  info = consentInfo()
  get.mockImplementation((path: string) => {
    if (path.startsWith('/oauth/consent')) {
      if (info instanceof Error) return Promise.reject(info)
      if ('response' in info) return Promise.reject(info)
      return Promise.resolve({ data: { detail: info } })
    }
    return Promise.reject(new Error(`unexpected GET ${path}`))
  })
  assign = vi.spyOn(browserNavigation, 'assign').mockImplementation(() => {})
})

afterEach(() => {
  cleanup()
  assign.mockRestore()
})

async function ready() {
  await screen.findByRole('heading', { name: 'Connect an app to your LEM account' })
}

function expectNoSecretsInAnalytics() {
  const text = JSON.stringify(captured)
  for (const secret of [HANDLE, CODE, REDIRECT, 'chatgpt.com']) expect(text).not.toContain(secret)
}

describe('reading the request', () => {
  it('takes the handle out of the address bar and asks the server with it', async () => {
    harness()
    await ready()
    expect(window.location.search).toBe('')
    expect(window.location.pathname).toBe('/oauth/consent')
    expect(String(get.mock.calls[0][0])).toContain(`request=${HANDLE}`)
    expect(captured).toContainEqual(['suppressSessionRecording'])
  })

  it('shows the redirect host large, the full URI, the destination chip and the phishing warning', async () => {
    harness()
    await ready()
    expect(screen.getByTestId('redirect-host').textContent).toBe('chatgpt.com')
    expect(screen.getByText(REDIRECT)).toBeTruthy()
    expect(screen.getByTestId('destination-chip').textContent).toBe('Returns to ChatGPT (chatgpt.com)')
    expect(screen.getByText(/Only approve if you started connecting LEM from this/)).toBeTruthy()
    expect(document.body.textContent).not.toMatch(/verified/i)
    // The client-chosen name is never the headline, and is masked in replay and autocapture.
    expect(screen.getByRole('heading', { level: 1 }).textContent).not.toContain('ChatGPT')
    expect(screen.getByText('“ChatGPT”').getAttribute('data-ph-mask')).toBe('true')
    expect(screen.getByTestId('redirect-host').getAttribute('data-ph-mask')).toBe('true')
    expect(screen.getByText(/c\*\*\*@example.com/)).toBeTruthy()
    expect(captured).toContainEqual(['consentShown', 'chatgpt'])
    expectNoSecretsInAnalytics()
  })

  it('an unknown destination reads as "Unknown app", never verified', async () => {
    info = consentInfo({ destination_brand: null, redirect_host: 'evil.example', client_name: 'Totally ChatGPT',
      redirect_uri: 'https://evil.example/cb', name_mismatch: true })
    harness()
    await ready()
    expect(screen.getByTestId('destination-chip').textContent).toBe('Unknown app')
    const warning = screen.getAllByRole('alert').find((n) => n.textContent?.includes('well-known app'))
    expect(warning?.textContent).toContain('evil.example')
  })

  it('a claude.com callback still reads "Returns to Claude (claude.ai)", with the real host large', async () => {
    info = consentInfo({ client_name: 'Claude', destination_brand: 'Claude', redirect_host: 'claude.com',
      redirect_uri: 'https://claude.com/api/mcp/auth_callback' })
    harness()
    await ready()
    expect(screen.getByTestId('destination-chip').textContent).toBe('Returns to Claude (claude.ai)')
    expect(screen.getByTestId('redirect-host').textContent).toBe('claude.com')
  })

  it('says it is loading while the request is in flight', async () => {
    get.mockImplementation(() => new Promise(() => {}))
    harness()
    const status = await screen.findByRole('status')
    expect(status.textContent).toContain('Loading the connection request')
  })

  it('no handle in the URL goes to the error page without asking the server', async () => {
    harness('/oauth/consent')
    await waitFor(() => expect(screen.getByTestId('location').textContent).toBe('/oauth/error?reason=not_found'))
    expect(get).not.toHaveBeenCalled()
  })

  it.each([
    [refusal(410, 'expired'), 'expired'],
    [refusal(409, 'already_decided'), 'already_decided'],
    [refusal(403, 'consent_browser_mismatch'), 'browser_mismatch'],
    [refusal(403, 'session_scope_forbidden'), 'session_scope'],
    [{ response: { status: 404, data: { detail: { error: 'not_found' } } } }, 'not_found'],
  ])('a terminal refusal lands on the error page (%#)', async (error, reason) => {
    info = error
    harness()
    await waitFor(() => expect(screen.getByTestId('location').textContent).toBe(`/oauth/error?reason=${reason}`))
  })

  it('a network failure offers a retry on the page', async () => {
    info = new Error('Network Error')
    harness()
    await screen.findByRole('heading', { name: 'Could not load this request' })
    info = consentInfo()
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }))
    await ready()
  })
})

describe('approving', () => {
  it('sends mcp scope and 30 days by default, then follows the prefix-checked redirect', async () => {
    post.mockResolvedValue({ data: { detail: { redirect_to: `${REDIRECT}?code=${CODE}&state=s&iss=x` } } })
    harness()
    await ready()
    const outreach = screen.getByRole('checkbox', { name: /Also allow outreach and leads/ }) as HTMLInputElement
    expect(outreach.checked).toBe(false)
    expect((screen.getByLabelText(/Connection lasts/) as HTMLSelectElement).value).toBe('30')
    fireEvent.click(screen.getByRole('button', { name: 'Approve and connect chatgpt.com' }))
    await waitFor(() => expect(assign).toHaveBeenCalledWith(`${REDIRECT}?code=${CODE}&state=s&iss=x`))
    expect(post).toHaveBeenCalledWith('/oauth/consent', {
      session_token: 'cookie', request: HANDLE, decision: 'approve', outreach: false, ttl_days: 30,
    })
    expect(screen.getByText(/Returning you to/)).toBeTruthy()
    expect(captured).toContainEqual(['approved', 'mcp', 30, 'chatgpt'])
    expectNoSecretsInAnalytics()
  })

  it('mcp_outreach only when the user ticks it, even when the app asked for it', async () => {
    info = consentInfo({ outreach_requested: true })
    post.mockResolvedValue({ data: { detail: { redirect_to: `${REDIRECT}?code=${CODE}` } } })
    harness()
    await ready()
    const outreach = screen.getByRole('checkbox', { name: /Also allow outreach and leads/ }) as HTMLInputElement
    expect(outreach.checked).toBe(false)
    expect(screen.getByText(/The app asked for this. It stays off unless you tick it./)).toBeTruthy()
    fireEvent.click(outreach)
    fireEvent.change(screen.getByLabelText(/Connection lasts/), { target: { value: '90' } })
    fireEvent.click(screen.getByRole('button', { name: 'Approve and connect chatgpt.com' }))
    await waitFor(() => expect(assign).toHaveBeenCalled())
    expect(post.mock.calls[0][1]).toMatchObject({ outreach: true, ttl_days: 90 })
    expect(captured).toContainEqual(['approved', 'mcp_outreach', 90, 'chatgpt'])
  })

  it('offers only 7, 30 and 90 days', async () => {
    harness()
    await ready()
    const options = within(screen.getByLabelText(/Connection lasts/)).getAllByRole('option')
    expect(options.map((o) => (o as HTMLOptionElement).value)).toEqual(['7', '30', '90'])
  })

  it('runs step-up when the server asks, then re-sends the approval', async () => {
    post.mockImplementation((path: string) => {
      if (path === '/oauth/consent') {
        const calls = post.mock.calls.filter((c) => c[0] === '/oauth/consent').length
        return calls === 1
          ? Promise.reject(stepUpRefusal())
          : Promise.resolve({ data: { detail: { redirect_to: `${REDIRECT}?code=${CODE}` } } })
      }
      if (path === '/user/step-up/verify') return Promise.resolve({ data: { detail: { ok: true } } })
      return Promise.reject(new Error(`unexpected POST ${path}`))
    })
    harness()
    await ready()
    fireEvent.click(screen.getByRole('button', { name: 'Approve and connect chatgpt.com' }))
    const dialog = await screen.findByRole('dialog', { name: "Confirm it's you" })
    expect(dialog.textContent).toContain('Connect chatgpt.com')
    fireEvent.change(screen.getByLabelText('Authenticator code'), { target: { value: '123456' } })
    fireEvent.click(within(dialog).getByRole('button', { name: 'Confirm' }))
    await waitFor(() => expect(assign).toHaveBeenCalledWith(`${REDIRECT}?code=${CODE}`))
    expect(post.mock.calls.filter((c) => c[0] === '/oauth/consent')).toHaveLength(2)
  })

  it('a cancelled step-up connects nothing and leaves nowhere', async () => {
    post.mockRejectedValue(stepUpRefusal())
    harness()
    await ready()
    fireEvent.click(screen.getByRole('button', { name: 'Approve and connect chatgpt.com' }))
    const dialog = await screen.findByRole('dialog', { name: "Confirm it's you" })
    fireEvent.click(within(dialog).getByRole('button', { name: 'Cancel' }))
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
    expect(assign).not.toHaveBeenCalled()
    expect(captured.some((c) => c[0] === 'approved')).toBe(false)
  })

  it('refuses a redirect_to that does not start with the registered redirect', async () => {
    post.mockResolvedValue({ data: { detail: { redirect_to: `https://evil.example/?code=${CODE}` } } })
    harness()
    await ready()
    fireEvent.click(screen.getByRole('button', { name: 'Approve and connect chatgpt.com' }))
    await waitFor(() =>
      expect(screen.getByTestId('location').textContent).toBe('/oauth/error?reason=unsafe_redirect'))
    expect(assign).not.toHaveBeenCalled()
  })

  it('a refusal the user can fix stays on the page', async () => {
    post.mockRejectedValue(refusal(429, 'mcp_mint_rate_limited'))
    harness()
    await ready()
    fireEvent.click(screen.getByRole('button', { name: 'Approve and connect chatgpt.com' }))
    await waitFor(() => expect(screen.getByText(/Too many connections were created/)).toBeTruthy())
    expect(assign).not.toHaveBeenCalled()
  })

  it('without a strong factor there is no Approve, only the enrol hint and Deny', async () => {
    info = consentInfo({ has_strong_factor: false })
    harness()
    await ready()
    expect(screen.queryByRole('button', { name: /Approve/ })).toBeNull()
    expect(screen.getByText('Add a passkey or authenticator first')).toBeTruthy()
    expect(screen.getByRole('link', { name: 'Add one in a new tab' }).getAttribute('href'))
      .toBe('/account?section=billing')
    expect(screen.getByRole('button', { name: 'Deny' })).toBeTruthy()
  })

  it('switched off for the account: Deny only', async () => {
    info = consentInfo({ enabled: false })
    harness()
    await ready()
    expect(screen.queryByRole('button', { name: /Approve/ })).toBeNull()
    expect(screen.getByText(/you can only deny this request/)).toBeTruthy()
  })

  it('warns before superseding an older connection (D6)', async () => {
    info = consentInfo({
      superseded_grant: { grant_id: 4, created_at: '2026-11-01T00:00:00Z', client_name: 'ChatGPT' },
    })
    harness()
    await ready()
    const warning = screen.getByTestId('supersede-warning')
    expect(warning.textContent).toMatch(/Approving replaces your existing connection/)
    expect(warning.textContent).toMatch(/stops working as soon as you approve/)
  })

  it('at the connected-app limit: Approve waits until one is disconnected under step-up', async () => {
    info = consentInfo({ at_grant_cap: true, live_grants: [
      { grant_id: 11, client_name: 'Old app', redirect_host: 'old.example', destination_brand: null,
        created_at: '2026-10-01T00:00:00Z', last_used_at: null },
    ] })
    post.mockImplementation((path: string) => {
      if (path === '/user/mcp-oauth/grants/revoke') {
        info = consentInfo()
        return Promise.resolve({ data: { detail: { grant_id: 11, revoked: true } } })
      }
      return Promise.reject(new Error(`unexpected POST ${path}`))
    })
    harness()
    await ready()
    expect(screen.queryByRole('button', { name: /Approve/ })).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: 'Disconnect old.example' }))
    await screen.findByRole('button', { name: 'Approve and connect chatgpt.com' })
    expect(post).toHaveBeenCalledWith('/user/mcp-oauth/grants/revoke', { session_token: 'cookie', grant_id: 11 })
  })

  it('a disconnect at the limit names the app being disconnected in the step-up', async () => {
    info = consentInfo({ at_grant_cap: true, live_grants: [
      { grant_id: 11, client_name: 'Old app', redirect_host: 'old.example', destination_brand: null,
        created_at: '2026-10-01T00:00:00Z', last_used_at: null },
    ] })
    post.mockRejectedValue(stepUpRefusal())
    harness()
    await ready()
    fireEvent.click(screen.getByRole('button', { name: 'Disconnect old.example' }))
    const dialog = await screen.findByRole('dialog', { name: "Confirm it's you" })
    expect(dialog.textContent).toContain('Disconnect old.example')
    expect(dialog.textContent).not.toContain('Connect chatgpt.com')
  })

  it('grant limit, then a disconnect: the stale banner goes, the confirmation stays, focus lands on Approve',
    async () => {
      post.mockImplementation((path: string) => {
        if (path === '/oauth/consent') {
          info = consentInfo({ at_grant_cap: true, live_grants: [
            { grant_id: 11, client_name: null, redirect_host: 'old.example', destination_brand: null,
              created_at: null, last_used_at: null },
          ] })
          return Promise.reject(refusal(409, 'mcp_oauth_grant_limit'))
        }
        if (path === '/user/mcp-oauth/grants/revoke') {
          info = consentInfo()
          return Promise.resolve({ data: { detail: { grant_id: 11, revoked: true } } })
        }
        return Promise.reject(new Error(`unexpected POST ${path}`))
      })
      harness()
      await ready()
      fireEvent.click(screen.getByRole('button', { name: 'Approve and connect chatgpt.com' }))
      fireEvent.click(await screen.findByRole('button', { name: 'Disconnect old.example' }))
      const approve = await screen.findByRole('button', { name: 'Approve and connect chatgpt.com' })
      await waitFor(() => expect(document.activeElement).toBe(approve))
      expect(screen.queryByText(/Disconnect one below/)).toBeNull()
      expect(screen.getByRole('status').textContent).toBe('Disconnected old.example.')
    })

  it('a 409 grant limit on approve re-reads the request to show the list', async () => {
    post.mockImplementation(() => {
      info = consentInfo({ at_grant_cap: true, live_grants: [
        { grant_id: 11, client_name: null, redirect_host: 'old.example', destination_brand: null,
          created_at: null, last_used_at: null },
      ] })
      return Promise.reject(refusal(409, 'mcp_oauth_grant_limit'))
    })
    harness()
    await ready()
    fireEvent.click(screen.getByRole('button', { name: 'Approve and connect chatgpt.com' }))
    await screen.findByRole('button', { name: 'Disconnect old.example' })
    expect(screen.getByText(/You are at the limit of connected apps. Disconnect one below/)).toBeTruthy()
  })

  it('an approval answered elsewhere lands on the error page', async () => {
    post.mockRejectedValue(refusal(409, 'already_decided'))
    harness()
    await ready()
    fireEvent.click(screen.getByRole('button', { name: 'Approve and connect chatgpt.com' }))
    await waitFor(() =>
      expect(screen.getByTestId('location').textContent).toBe('/oauth/error?reason=already_decided'))
  })
})

describe('denying', () => {
  it('needs no step-up and returns the browser to the app with the refusal', async () => {
    post.mockResolvedValue({ data: { detail: { redirect_to: `${REDIRECT}?error=access_denied&state=s` } } })
    harness()
    await ready()
    fireEvent.click(screen.getByRole('button', { name: 'Deny' }))
    await waitFor(() => expect(assign).toHaveBeenCalledWith(`${REDIRECT}?error=access_denied&state=s`))
    expect(post).toHaveBeenCalledTimes(1)
    expect(post.mock.calls[0][1]).toMatchObject({ decision: 'deny', request: HANDLE })
    expect(screen.queryByRole('dialog')).toBeNull()
    expect(captured).toContainEqual(['denied', 'chatgpt'])
    expectNoSecretsInAnalytics()
  })

  it('a failed deny stays on the page and says so', async () => {
    post.mockRejectedValue(new Error('Network Error'))
    harness()
    await ready()
    fireEvent.click(screen.getByRole('button', { name: 'Deny' }))
    await waitFor(() => expect(screen.getByText('Could not send your answer. Try again.')).toBeTruthy())
    expect(assign).not.toHaveBeenCalled()
  })
})

describe('the signed-in account', () => {
  it('"Not you? Sign out" signs out in place', async () => {
    harness()
    await ready()
    fireEvent.click(screen.getByRole('button', { name: 'Not you? Sign out' }))
    expect(logout).toHaveBeenCalled()
  })
})
