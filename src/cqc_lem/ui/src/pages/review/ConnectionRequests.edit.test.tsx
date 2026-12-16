import { describe, expect, it, vi, afterEach, beforeEach } from 'vitest'
import type { ReactNode } from 'react'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import ConnectionRequests from './ConnectionRequests'

// Issue #3030 — a pending connection note can be edited before it is approved.
const get = vi.fn()
const put = vi.fn()

vi.mock('../../api/client', () => ({
  default: {
    get: (...args: unknown[]) => get(...args),
    post: vi.fn(),
    put: (...args: unknown[]) => put(...args),
  },
}))
vi.mock('../../contexts/useAuth', () => ({
  useAuth: () => ({ user: { email: 'test@example.com', userId: 1 }, sessionToken: 'tok' }),
}))
vi.mock('../../utils/analytics', () => ({
  maskProps: (className: string) => ({ className }),
}))

const base = {
  id: 4,
  recipient_profile_url: 'https://www.linkedin.com/in/jane',
  recipient_name: 'Jane Doe',
  message: 'Hi Jane, let us connect.',
  status: 'pending',
  created_at: '2026-09-01T13:00:00+00:00',
  source: null, icp_score: null, reasons: null, failure_reason: null,
}

function harness(ui: ReactNode) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })
  return render(<QueryClientProvider client={client}>{ui}</QueryClientProvider>)
}

beforeEach(() => { get.mockReset(); put.mockReset() })
afterEach(() => { cleanup(); vi.clearAllMocks() })

describe('ConnectionRequests note edit (issue #3030)', () => {
  it('saves an edited note with a field-only PUT — no action, so it approves nothing', async () => {
    get.mockResolvedValue({ data: { detail: { requests: [base], total: 1 } } })
    put.mockResolvedValue({ data: {} })
    harness(<ConnectionRequests userTimezone="UTC" />)

    fireEvent.click(await screen.findByRole('button', { name: 'Edit note' }))
    fireEvent.change(screen.getByLabelText('Connection note for Jane Doe'),
      { target: { value: 'Hello Jane — loved your post.' } })
    fireEvent.click(screen.getByRole('button', { name: 'Save note' }))

    await waitFor(() => expect(put).toHaveBeenCalledTimes(1))
    expect(put).toHaveBeenCalledWith('/connection_request', {
      session_token: 'tok', request_id: 4, message: 'Hello Jane — loved your post.',
    })
  })

  it('offers no edit on a row that is no longer pending', async () => {
    get.mockResolvedValue({ data: { detail: { requests: [{ ...base, status: 'approved' }], total: 1 } } })
    harness(<ConnectionRequests userTimezone="UTC" />)
    await screen.findByText('Hi Jane, let us connect.')
    expect(screen.queryByRole('button', { name: 'Edit note' })).toBeNull()
  })
})
