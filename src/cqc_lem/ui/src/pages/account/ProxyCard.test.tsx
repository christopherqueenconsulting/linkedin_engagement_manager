import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import ProxyCard, { type ProxyDetail, type ProxyTestResult } from './ProxyCard'
import { MASK_ATTRIBUTE } from '../../utils/analytics'

const mocks = vi.hoisted(() => ({
  get: vi.fn(),
  put: vi.fn(),
  post: vi.fn(),
  del: vi.fn(),
  suggestOnly: false,
  appInfo: {
    version: '1', show_version: false,
    proxy_signup_url: 'https://proxies.example.com/',
    proxy_provider_name: 'ExampleProxy',
  } as Record<string, unknown> | undefined,
}))
vi.mock('../../api/client', () => ({
  default: {
    get: (...a: unknown[]) => mocks.get(...a),
    put: (...a: unknown[]) => mocks.put(...a),
    post: (...a: unknown[]) => mocks.post(...a),
    delete: (...a: unknown[]) => mocks.del(...a),
  },
}))
vi.mock('../../contexts/useAuth', () => ({ useAuth: () => ({ sessionToken: 'tok' }) }))
vi.mock('../../hooks/useStepUp', () => ({
  useStepUp: () => ({ guard: (fn: () => unknown) => fn(), stepUpModal: null }),
}))
vi.mock('../../hooks/useEngagementMode', () => ({ useSuggestOnly: () => mocks.suggestOnly }))
vi.mock('../../hooks/useAppInfo', () => ({ useAppInfo: () => ({ data: mocks.appInfo }) }))

const MISSING: ProxyDetail = {
  state: 'missing', configured: false, protocol: null, host: null, port: null,
  verified_at: null, last_check: null,
}
const VERIFIED: ProxyDetail = {
  state: 'set', configured: true, protocol: 'http', host: 'res.example.net', port: 8000,
  verified_at: '2026-11-29T10:00:00', last_check: 'ok',
}

function serve(detail: ProxyDetail) {
  mocks.get.mockImplementation((url: string) => {
    if (url.startsWith('/user/proxy')) return Promise.resolve({ data: { detail } })
    return Promise.reject(new Error(`unexpected GET ${url}`))
  })
}

function harness() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <QueryClientProvider client={client}>
      <ProxyCard />
    </QueryClientProvider>,
  )
}

function fill(label: string, value: string) {
  fireEvent.change(screen.getByLabelText(label), { target: { value } })
}

beforeEach(() => {
  mocks.get.mockReset()
  mocks.put.mockReset()
  mocks.post.mockReset()
  mocks.del.mockReset()
  mocks.suggestOnly = false
  mocks.appInfo = {
    version: '1', show_version: false,
    proxy_signup_url: 'https://proxies.example.com/',
    proxy_provider_name: 'ExampleProxy',
  }
})
afterEach(cleanup)

describe('ProxyCard status', () => {
  it('says Not set and that automation is paused when no proxy is saved', async () => {
    serve(MISSING)
    harness()
    await waitFor(() => expect(screen.getByTestId('proxy-status').textContent).toMatch(/Not set/))
    expect(screen.getByTestId('proxy-paused-notice').textContent).toMatch(
      /LinkedIn automation is paused for this account until a proxy is set/,
    )
    expect(screen.queryByText('Test connection')).toBeNull()
    expect(screen.getByText('Save proxy')).toBeTruthy()
  })

  it('says the status could not load, never Checking, and retries on request', async () => {
    mocks.get.mockRejectedValueOnce(Object.assign(new Error('503'), { response: { status: 503 } }))
    harness()
    await waitFor(() =>
      expect(screen.getByTestId('proxy-status').textContent).toMatch(/Could not load your proxy status/),
    )
    expect(screen.getByTestId('proxy-status').textContent).not.toMatch(/Checking/)
    expect(screen.queryByTestId('proxy-paused-notice')).toBeNull()

    serve(MISSING)
    fireEvent.click(screen.getByTestId('proxy-status-retry'))
    await waitFor(() => expect(screen.getByTestId('proxy-status').textContent).toMatch(/Not set/))
    expect(screen.queryByTestId('proxy-status-retry')).toBeNull()
    expect(mocks.get).toHaveBeenCalledTimes(2)
  })

  it('links the configured provider in a new tab without an opener', async () => {
    serve(MISSING)
    harness()
    const link = await screen.findByTestId('proxy-signup-link')
    expect(link.textContent).toBe('ExampleProxy')
    expect(link.getAttribute('href')).toBe('https://proxies.example.com/')
    expect(link.getAttribute('target')).toBe('_blank')
    expect(link.getAttribute('rel')).toBe('noopener noreferrer')
  })

  it('never renders a non-http signup URL as a link', async () => {
    mocks.appInfo = { version: '1', show_version: false, proxy_signup_url: 'javascript:alert(1)' }
    serve(MISSING)
    harness()
    await screen.findByTestId('proxy-status')
    expect(screen.queryByTestId('proxy-signup-link')).toBeNull()
    expect(screen.getByText(/a proxy provider/)).toBeTruthy()
  })

  it('shows Connected with host, port and verified date, and never a credential', async () => {
    serve(VERIFIED)
    harness()
    await waitFor(() => expect(screen.getByTestId('proxy-status').textContent).toMatch(/Connected/))
    const text = screen.getByTestId('proxy-status').textContent ?? ''
    expect(text).toMatch(/res\.example\.net:8000 \(http\)/)
    expect(text).toMatch(/verified/)
    expect(screen.queryByTestId('proxy-paused-notice')).toBeNull()
    expect((screen.getByLabelText('Username') as HTMLInputElement).value).toBe('')
    expect((screen.getByLabelText('Password') as HTMLInputElement).value).toBe('')
    expect(screen.getByText('Replace proxy')).toBeTruthy()
    expect(screen.getByText('Test connection')).toBeTruthy()
  })

  it('says automation is paused, and where the proxy now exits, when it moved away from home', async () => {
    serve({ ...VERIFIED, geo_state: 'far', exit_city: 'Boston', exit_km: 1783 })
    harness()
    await waitFor(() => expect(screen.getByTestId('proxy-status').textContent).toMatch(/Paused/))
    expect(screen.getByTestId('proxy-status').textContent).toMatch(/in Boston, about 1,783 km/)
    expect(screen.getByTestId('proxy-away-notice').textContent).toMatch(/Test connection/)
    expect(screen.queryByTestId('proxy-paused-notice')).toBeNull()
  })

  it('says far from home when the check could not name the city or distance', async () => {
    serve({ ...VERIFIED, geo_state: 'far', exit_city: null, exit_km: null })
    harness()
    await waitFor(() => expect(screen.getByTestId('proxy-away-notice')).toBeTruthy())
    expect(screen.getByTestId('proxy-away-notice').textContent).toMatch(
      /somewhere else far from your Login Location/)
  })

  it('shows no away notice for a proxy last located near home', async () => {
    serve({ ...VERIFIED, geo_state: 'near', exit_city: 'Orlando', exit_km: 8 })
    harness()
    await waitFor(() => expect(screen.getByTestId('proxy-status').textContent).toMatch(/Connected/))
    expect(screen.queryByTestId('proxy-away-notice')).toBeNull()
  })

  it('shows Failing with the last check when the proxy refused the credentials', async () => {
    serve({ ...VERIFIED, verified_at: null, last_check: 'auth_failed' })
    harness()
    await waitFor(() => expect(screen.getByTestId('proxy-status').textContent).toMatch(/Failing/))
    expect(screen.getByTestId('proxy-status').textContent).toMatch(/refused the username or password/)
  })

  it('reads an untested proxy as saved, not connected', async () => {
    serve({ ...VERIFIED, verified_at: null, last_check: null })
    harness()
    await waitFor(() => expect(screen.getByTestId('proxy-status').textContent).toMatch(/Not tested yet/))
  })

  it('reads an inconclusive last check as saved, not failing', async () => {
    serve({ ...VERIFIED, verified_at: null, last_check: 'unknown' })
    harness()
    await waitFor(() => expect(screen.getByTestId('proxy-status').textContent).toMatch(/^Saved/))
  })

  it('says an unreadable proxy is failing and offers to remove it', async () => {
    serve({ ...MISSING, state: 'unreadable' })
    mocks.del.mockResolvedValue({ data: { detail: 'Proxy removed' } })
    harness()
    await waitFor(() => expect(screen.getByTestId('proxy-status').textContent).toMatch(/could not be read/))
    expect(screen.getByTestId('proxy-paused-notice')).toBeTruthy()
    fireEvent.click(screen.getByText('Remove saved proxy'))
    await waitFor(() => expect(mocks.del).toHaveBeenCalledWith('/user/proxy', { data: { session_token: 'tok' } }))
  })
})

describe('ProxyCard form', () => {
  it('masks every field for analytics and keeps autofill off', async () => {
    serve(MISSING)
    harness()
    await screen.findByTestId('proxy-status')
    for (const label of ['Host', 'Port', 'Username', 'Password']) {
      const input = screen.getByLabelText(label)
      expect(input.getAttribute(MASK_ATTRIBUTE)).toBe('true')
      expect(input.className).toMatch(/ph-no-capture/)
      expect(input.getAttribute('autocomplete')).toBe('off')
    }
  })

  it('hides the password until Show is pressed', async () => {
    serve(MISSING)
    harness()
    const password = (await screen.findByLabelText('Password')) as HTMLInputElement
    expect(password.type).toBe('password')
    fireEvent.click(screen.getByRole('button', { name: 'Show password' }))
    expect(password.type).toBe('text')
    fireEvent.click(screen.getByRole('button', { name: 'Hide password' }))
    expect(password.type).toBe('password')
  })

  it('saves the fields and clears the secret afterwards', async () => {
    serve(MISSING)
    mocks.put.mockResolvedValue({ data: { detail: VERIFIED } })
    harness()
    await screen.findByTestId('proxy-status')
    const save = screen.getByText('Save proxy') as HTMLButtonElement
    expect(save.disabled).toBe(true)
    fill('Host', ' res.example.net ')
    fill('Port', '80a00')
    fill('Username', 'alice')
    fill('Password', 'pw')
    expect(save.disabled).toBe(false)
    fireEvent.click(save)
    await waitFor(() => expect(mocks.put).toHaveBeenCalledWith('/user/proxy', {
      session_token: 'tok', protocol: 'http', host: 'res.example.net', port: 8000,
      username: 'alice', password: 'pw',
    }))
    await waitFor(() => expect(screen.getByText(/Proxy saved/)).toBeTruthy())
    expect((screen.getByLabelText('Password') as HTMLInputElement).value).toBe('')
    expect((screen.getByLabelText('Username') as HTMLInputElement).value).toBe('')
  })

  it('sends null credentials for an IP-allowlisted proxy', async () => {
    serve(MISSING)
    mocks.put.mockResolvedValue({ data: { detail: VERIFIED } })
    harness()
    await screen.findByTestId('proxy-status')
    fireEvent.change(screen.getByLabelText('Protocol'), { target: { value: 'socks5' } })
    fill('Host', 'res.example.net')
    fill('Port', '1080')
    fireEvent.click(screen.getByText('Save proxy'))
    await waitFor(() => expect(mocks.put).toHaveBeenCalledWith('/user/proxy', {
      session_token: 'tok', protocol: 'socks5', host: 'res.example.net', port: 1080,
      username: null, password: null,
    }))
  })

  it('refuses socks5 with a username before the server does', async () => {
    serve(MISSING)
    harness()
    await screen.findByTestId('proxy-status')
    fireEvent.change(screen.getByLabelText('Protocol'), { target: { value: 'socks5' } })
    fill('Host', 'res.example.net')
    fill('Port', '1080')
    fill('Username', 'alice')
    expect(screen.getByTestId('proxy-socks-hint')).toBeTruthy()
    expect((screen.getByText('Save proxy') as HTMLButtonElement).disabled).toBe(true)
  })

  it('keeps Save disabled for a port out of range', async () => {
    serve(MISSING)
    harness()
    await screen.findByTestId('proxy-status')
    fill('Host', 'res.example.net')
    fill('Port', '70000')
    expect((screen.getByText('Save proxy') as HTMLButtonElement).disabled).toBe(true)
  })

  it('shows the server reason when a save is refused', async () => {
    serve(MISSING)
    mocks.put.mockRejectedValue({ response: { status: 422, data: { detail: 'The proxy host must be public.' } } })
    harness()
    await screen.findByTestId('proxy-status')
    fill('Host', 'res.example.net')
    fill('Port', '8000')
    fireEvent.click(screen.getByText('Save proxy'))
    await waitFor(() => expect(screen.getByText('The proxy host must be public.')).toBeTruthy())
  })

  it('shows a refusal message from a {code, message} detail', async () => {
    serve(MISSING)
    mocks.put.mockRejectedValue({ response: { status: 403, data: { detail: { code: 'x', message: 'Not for you.' } } } })
    harness()
    await screen.findByTestId('proxy-status')
    fill('Host', 'res.example.net')
    fill('Port', '8000')
    fireEvent.click(screen.getByText('Save proxy'))
    await waitFor(() => expect(screen.getByText('Not for you.')).toBeTruthy())
  })

  it('does nothing more when the step-up is cancelled', async () => {
    serve(VERIFIED)
    mocks.del.mockResolvedValue(null)
    harness()
    fireEvent.click(await screen.findByText('Remove proxy'))
    await waitFor(() => expect(mocks.del).toHaveBeenCalled())
    expect(screen.queryByText('Proxy removed.')).toBeNull()
  })

  it('removes a saved proxy', async () => {
    serve(VERIFIED)
    mocks.del.mockResolvedValue({ data: { detail: 'Proxy removed' } })
    harness()
    fireEvent.click(await screen.findByText('Remove proxy'))
    await waitFor(() => expect(screen.getByText('Proxy removed.')).toBeTruthy())
  })
})

describe('ProxyCard test connection', () => {
  async function runTest(result: ProxyTestResult) {
    serve(VERIFIED)
    mocks.post.mockResolvedValue({ data: { detail: result } })
    harness()
    fireEvent.click(await screen.findByText('Test connection'))
    await waitFor(() => expect(mocks.post).toHaveBeenCalledWith('/user/proxy/test', { session_token: 'tok' }))
    return screen.findByTestId('proxy-test-result')
  }

  it('shows the exit city and warns when it is far from Login Location', async () => {
    const box = await runTest({
      state: 'ok', exit_city: 'Denver', exit_country: 'US', distance_km: 1450.2, near_home: false,
    })
    expect(box.textContent).toMatch(/Reachable/)
    expect(box.textContent).toMatch(/Denver, US/)
    expect(box.textContent).toMatch(/about 1450 km/)
    expect(screen.getByTestId('proxy-far-warning')).toBeTruthy()
  })

  it('does not warn when the exit is near home', async () => {
    await runTest({ state: 'ok', exit_city: 'Austin', exit_country: 'US', distance_km: 12, near_home: true })
    expect(screen.queryByTestId('proxy-far-warning')).toBeNull()
  })

  it('asks for a Login Location when the distance is unknown', async () => {
    const box = await runTest({
      state: 'ok', exit_city: 'Austin', exit_country: 'US', distance_km: null, near_home: null,
    })
    expect(box.textContent).toMatch(/Set your Login Location/)
  })

  it('explains a failed test without exit details', async () => {
    const box = await runTest({
      state: 'unreachable', exit_city: null, exit_country: null, distance_km: null, near_home: null,
    })
    expect(box.textContent).toMatch(/Could not reach the proxy/)
    expect(box.textContent).not.toMatch(/Exit location/)
  })

  it('shows the rate-limit message when tests are throttled', async () => {
    serve(VERIFIED)
    mocks.post.mockRejectedValue({
      response: {
        status: 429,
        data: { detail: { code: 'proxy_test_rate_limited', message: 'Too many proxy tests.' } },
      },
    })
    harness()
    fireEvent.click(await screen.findByText('Test connection'))
    await waitFor(() => expect(screen.getByTestId('proxy-test-error').textContent).toBe('Too many proxy tests.'))
  })

  it('falls back to a generic message for an unreadable error', async () => {
    serve(VERIFIED)
    mocks.post.mockRejectedValue(new Error('network'))
    harness()
    fireEvent.click(await screen.findByText('Test connection'))
    await waitFor(() => expect(screen.getByTestId('proxy-test-error').textContent).toMatch(/could not run/))
  })
})

describe('ProxyCard suggest-only account', () => {
  it('says no proxy is needed and offers no form', async () => {
    mocks.suggestOnly = true
    serve(MISSING)
    harness()
    expect(screen.getByTestId('proxy-not-needed')).toBeTruthy()
    expect(screen.queryByLabelText('Host')).toBeNull()
    expect(screen.queryByText('Remove saved proxy')).toBeNull()
  })

  it('still lets the account remove a proxy it holds', async () => {
    mocks.suggestOnly = true
    serve(VERIFIED)
    mocks.del.mockResolvedValue({ data: { detail: 'Proxy removed' } })
    harness()
    fireEvent.click(await screen.findByText('Remove saved proxy'))
    await waitFor(() => expect(screen.getByText('Proxy removed.')).toBeTruthy())
  })
})
