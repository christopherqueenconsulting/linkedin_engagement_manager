import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { cleanup, renderHook, waitFor } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import type { ReactNode } from 'react'
import { useOAuthConsent } from './useOAuthConsent'

const get = vi.fn()
const post = vi.fn()
vi.mock('../api/client', () => ({
  default: {
    get: (...args: unknown[]) => get(...args),
    post: (...args: unknown[]) => post(...args),
  },
}))
vi.mock('../contexts/useAuth', () => ({ useAuth: () => ({ sessionToken: 'cookie' }) }))

const HANDLE = 'HANDLE_abcdefghijklmnopqrstuvwxyz012345'

function wrapper({ children }: { children: ReactNode }) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>
}

beforeEach(() => {
  get.mockReset()
  post.mockReset()
})
afterEach(cleanup)

describe('useOAuthConsent', () => {
  it('reads the request by handle, once', async () => {
    get.mockResolvedValue({ data: { detail: { client_id: 'c', redirect_host: 'chatgpt.com' } } })
    const { result } = renderHook(() => useOAuthConsent(HANDLE), { wrapper })
    await waitFor(() => expect(result.current.data?.client_id).toBe('c'))
    expect(get).toHaveBeenCalledWith(`/oauth/consent?request=${HANDLE}&session_token=cookie`)
    expect(get).toHaveBeenCalledTimes(1)
  })

  it('asks nothing without a handle', () => {
    renderHook(() => useOAuthConsent(null), { wrapper })
    expect(get).not.toHaveBeenCalled()
  })

  it('a refusal surfaces as an error without a retry', async () => {
    get.mockRejectedValue({ response: { status: 410, data: { detail: { code: 'expired' } } } })
    const { result } = renderHook(() => useOAuthConsent(HANDLE), { wrapper })
    await waitFor(() => expect(result.current.isError).toBe(true))
    expect(get).toHaveBeenCalledTimes(1)
  })

  it('decide posts the decision and returns redirect_to', async () => {
    post.mockResolvedValue({ data: { detail: { redirect_to: 'https://claude.ai/api/mcp/auth_callback?code=x' } } })
    const { result } = renderHook(() => useOAuthConsent(null), { wrapper })
    const target = await result.current.decide({ request: HANDLE, decision: 'approve', outreach: false, ttl_days: 7 })
    expect(target).toBe('https://claude.ai/api/mcp/auth_callback?code=x')
    expect(post).toHaveBeenCalledWith('/oauth/consent', {
      session_token: 'cookie', request: HANDLE, decision: 'approve', outreach: false, ttl_days: 7,
    })
  })
})
