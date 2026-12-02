import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { cleanup, renderHook, waitFor } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import type { ReactNode } from 'react'
import { isLiveGrant, useMcpOAuthGrants } from './useMcpOAuthGrants'
import type { McpOAuthGrant } from './useMcpOAuthGrants'

const get = vi.fn()
const post = vi.fn()
vi.mock('../api/client', () => ({
  default: {
    get: (...args: unknown[]) => get(...args),
    post: (...args: unknown[]) => post(...args),
  },
}))
vi.mock('../contexts/useAuth', () => ({ useAuth: () => ({ sessionToken: 'cookie' }) }))

function grant(overrides: Partial<McpOAuthGrant> = {}): McpOAuthGrant {
  return {
    grant_id: 3,
    client_name: 'ChatGPT',
    destination_brand: 'ChatGPT',
    redirect_host: 'chatgpt.com',
    scope: 'mcp',
    created_at: '2026-11-01T00:00:00Z',
    last_used_at: null,
    expires_at: '2099-01-01T00:00:00Z',
    calls_7d: 4,
    revoked: false,
    revoked_reason: null,
    expired: false,
    ...overrides,
  }
}

function wrapper({ children }: { children: ReactNode }) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>
}

beforeEach(() => {
  get.mockReset()
  post.mockReset()
})
afterEach(cleanup)

describe('useMcpOAuthGrants', () => {
  it('lists the account\'s connected apps', async () => {
    get.mockResolvedValue({ data: { detail: { enabled: true, grants: [grant()] } } })
    const { result } = renderHook(() => useMcpOAuthGrants(), { wrapper })
    await waitFor(() => expect(result.current.grants.data?.grants).toHaveLength(1))
    expect(get).toHaveBeenCalledWith('/user/mcp-oauth/grants?session_token=cookie')
  })

  it('a failed read is an error, never an empty list', async () => {
    get.mockRejectedValue({ response: { status: 503 } })
    const { result } = renderHook(() => useMcpOAuthGrants(), { wrapper })
    await waitFor(() => expect(result.current.grants.isError).toBe(true), { timeout: 4000 })
    expect(result.current.grants.data).toBeUndefined()
  })

  it('does not read when disabled', () => {
    renderHook(() => useMcpOAuthGrants({ enabled: false }), { wrapper })
    expect(get).not.toHaveBeenCalled()
  })

  it('revokes one grant by id', async () => {
    post.mockResolvedValue({ data: { detail: { grant_id: 3, revoked: true } } })
    const { result } = renderHook(() => useMcpOAuthGrants({ enabled: false }), { wrapper })
    await result.current.revoke(3)
    expect(post).toHaveBeenCalledWith('/user/mcp-oauth/grants/revoke', { session_token: 'cookie', grant_id: 3 })
  })
})

describe('isLiveGrant', () => {
  const now = new Date('2026-12-02T00:00:00Z')
  it('is live until revoked or expired', () => {
    expect(isLiveGrant(grant(), now)).toBe(true)
    expect(isLiveGrant(grant({ revoked: true }), now)).toBe(false)
    expect(isLiveGrant(grant({ expired: true }), now)).toBe(false)
    expect(isLiveGrant(grant({ expires_at: '2026-12-01T00:00:00Z' }), now)).toBe(false)
    expect(isLiveGrant(grant({ expires_at: null }), now)).toBe(true)
    expect(isLiveGrant(grant({ expires_at: 'not a date' }), now)).toBe(true)
  })
})
