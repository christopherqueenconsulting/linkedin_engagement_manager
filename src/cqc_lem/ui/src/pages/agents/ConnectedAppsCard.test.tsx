import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import ConnectedAppsCard from './ConnectedAppsCard'
import type { McpOAuthGrant } from '../../hooks/useMcpOAuthGrants'

const get = vi.fn()
const post = vi.fn()
vi.mock('../../api/client', () => ({
  default: {
    get: (...args: unknown[]) => get(...args),
    post: (...args: unknown[]) => post(...args),
  },
}))
vi.mock('../../contexts/useAuth', () => ({ useAuth: () => ({ sessionToken: 'cookie' }) }))

const captured = vi.hoisted(() => [] as unknown[][])
vi.mock('../../utils/analytics', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../utils/analytics')>()
  return {
    ...actual,
    recordMcpOauthGrantRevoked: (...args: unknown[]) => { captured.push(['grantRevoked', ...args]) },
  }
})

function grant(overrides: Partial<McpOAuthGrant> = {}): McpOAuthGrant {
  return {
    grant_id: 3,
    client_name: 'ChatGPT',
    destination_brand: 'ChatGPT',
    redirect_host: 'chatgpt.com',
    scope: 'mcp',
    created_at: '2026-11-01T00:00:00Z',
    last_used_at: '2026-11-20T00:00:00Z',
    expires_at: '2099-01-01T00:00:00Z',
    calls_7d: 12,
    revoked: false,
    revoked_reason: null,
    expired: false,
    ...overrides,
  }
}

let listed: McpOAuthGrant[] | Error = []
const passthrough = vi.fn(<T,>(run: () => Promise<T>) => run())

function harness(oauthOn: boolean, guard = passthrough as <T>(run: () => Promise<T>) => Promise<T | null>) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <QueryClientProvider client={client}>
      <ConnectedAppsCard oauthOn={oauthOn} guard={guard} />
    </QueryClientProvider>,
  )
}

beforeEach(() => {
  get.mockReset()
  post.mockReset()
  passthrough.mockClear()
  captured.length = 0
  listed = []
  get.mockImplementation(() =>
    listed instanceof Error
      ? Promise.reject(listed)
      : Promise.resolve({ data: { detail: { enabled: true, grants: listed } } }))
})
afterEach(cleanup)

describe('ConnectedAppsCard', () => {
  it('flag off with nothing connected renders nothing', async () => {
    const { container } = harness(false)
    await waitFor(() => expect(get).toHaveBeenCalled())
    await new Promise((r) => setTimeout(r, 0))
    expect(container.innerHTML).toBe('')
  })

  it('flag off with a grant still lists it, revocable', async () => {
    listed = [grant()]
    harness(false)
    await screen.findByTestId('oauth-grant-3')
    expect(screen.getByRole('button', { name: 'Disconnect chatgpt.com' })).toBeTruthy()
  })

  it('flag on with nothing connected says how to connect', async () => {
    harness(true)
    await screen.findByText(/No apps connected yet/)
  })

  it('shows destination, host, scope, dates, calls and expiry; dead rows greyed without actions', async () => {
    listed = [
      grant(),
      grant({ grant_id: 4, destination_brand: null, redirect_host: 'other.example', client_name: null,
        scope: 'mcp_outreach', revoked: true, calls_7d: null }),
      grant({ grant_id: 5, expired: true }),
    ]
    harness(true)
    const live = await screen.findByTestId('oauth-grant-3')
    expect(live.textContent).toContain('Returns to ChatGPT')
    expect(live.textContent).toContain('chatgpt.com')
    expect(live.textContent).toContain('Content & analytics')
    expect(live.textContent).toContain('12 calls in 7 days')
    expect(live.textContent).toContain('Expires')
    expect(live.getAttribute('data-state')).toBe('live')
    expect(live.className).not.toContain('opacity')
    expect(within(live).getByText('ChatGPT').getAttribute('data-ph-mask')).toBe('true')

    const revoked = screen.getByTestId('oauth-grant-4')
    expect(revoked.textContent).toContain('Unknown app')
    expect(revoked.textContent).toContain('Unnamed app')
    expect(revoked.textContent).toContain('Disconnected')
    expect(revoked.textContent).toContain('Calls this week unknown')
    // Dead rows are marked by state and badge, never by opacity (WCAG 1.4.3 contrast).
    expect(revoked.getAttribute('data-state')).toBe('revoked')
    expect(revoked.className).not.toContain('opacity')
    expect(within(revoked).queryByRole('button')).toBeNull()

    const expired = screen.getByTestId('oauth-grant-5')
    expect(expired.textContent).toContain('Expired')
    expect(within(expired).queryByRole('button')).toBeNull()
    expect(document.body.textContent).not.toMatch(/verified/i)
  })

  it('revokes through the step-up guard, then re-reads the list', async () => {
    listed = [grant()]
    post.mockImplementation(() => {
      listed = [grant({ revoked: true, revoked_reason: 'user' })]
      return Promise.resolve({ data: { detail: { grant_id: 3, revoked: true } } })
    })
    harness(true)
    fireEvent.click(await screen.findByRole('button', { name: 'Disconnect chatgpt.com' }))
    await screen.findByText(/Disconnected chatgpt.com. It can no longer reach LEM./)
    expect(passthrough).toHaveBeenCalledTimes(1)
    expect(post).toHaveBeenCalledWith('/user/mcp-oauth/grants/revoke', { session_token: 'cookie', grant_id: 3 })
    await waitFor(() => expect(screen.queryByRole('button', { name: 'Disconnect chatgpt.com' })).toBeNull())
    expect(captured).toEqual([['grantRevoked', 'mcp', 'chatgpt']])
  })

  it('a cancelled step-up changes nothing', async () => {
    listed = [grant()]
    harness(true, (async () => null) as <T>(run: () => Promise<T>) => Promise<T | null>)
    fireEvent.click(await screen.findByRole('button', { name: 'Disconnect chatgpt.com' }))
    await waitFor(() => expect(screen.getByRole('button', { name: 'Disconnect chatgpt.com' })).toBeTruthy())
    expect(post).not.toHaveBeenCalled()
    expect(captured).toEqual([])
    expect(screen.queryByRole('status')).toBeNull()
  })

  it('a failed revoke says so', async () => {
    listed = [grant()]
    post.mockRejectedValue(new Error('boom'))
    harness(true)
    fireEvent.click(await screen.findByRole('button', { name: 'Disconnect chatgpt.com' }))
    await screen.findByText('Could not disconnect that app. Please try again.')
  })

  it('flag on and a failed read: an error with a retry, never "no apps"', async () => {
    listed = new Error('503')
    harness(true)
    await screen.findByText('Could not load your connected apps.', {}, { timeout: 4000 })
    expect(screen.queryByText(/No apps connected yet/)).toBeNull()
    listed = [grant()]
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }))
    await screen.findByTestId('oauth-grant-3')
  })
})
