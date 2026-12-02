import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, render, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import OAuthErrorPage from './OAuthErrorPage'
import { errorCopy } from './oauthErrors'

const suppressed = vi.hoisted(() => ({ count: 0 }))
vi.mock('../../utils/analytics', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../utils/analytics')>()
  return { ...actual, suppressSessionRecording: () => { suppressed.count += 1 } }
})

afterEach(cleanup)

function renderAt(search: string) {
  return render(
    <MemoryRouter initialEntries={[`/oauth/error${search}`]}>
      <OAuthErrorPage />
    </MemoryRouter>,
  )
}

describe('OAuthErrorPage', () => {
  it.each([
    ['expired', 'This request expired'],
    ['already_decided', 'This request was already answered'],
    ['browser_mismatch', 'Start again from the app in this browser'],
    ['unknown_client', 'LEM does not know this app'],
    ['redirect_mismatch', 'The return address does not match'],
    ['unsafe_redirect', 'LEM stopped before sending you on'],
  ])('reason=%s explains itself', (reason, title) => {
    renderAt(`?reason=${reason}`)
    const heading = screen.getByRole('heading', { level: 1 })
    expect(heading.textContent).toBe(title)
    // Focus lands on the message so a screen reader announces it.
    expect(document.activeElement).toBe(heading)
  })

  it('an unknown or missing reason reads as the generic message, never echoing the input', () => {
    renderAt('?reason=%3Cb%3Ehi%3C%2Fb%3E')
    expect(screen.getByRole('heading', { level: 1 }).textContent).toBe('Something went wrong connecting the app')
    expect(document.body.textContent).not.toContain('<b>')
    cleanup()
    renderAt('')
    expect(screen.getByRole('heading', { level: 1 }).textContent).toBe('Something went wrong connecting the app')
  })

  it('offers a way back into LEM and stops replay', () => {
    suppressed.count = 0
    renderAt('?reason=expired')
    expect(screen.getByRole('link', { name: 'Go to LEM' }).getAttribute('href')).toBe('/')
    expect(suppressed.count).toBeGreaterThan(0)
  })

  it('a reason naming an Object property is still the generic message', () => {
    expect(errorCopy('toString')).toEqual(errorCopy(null))
    expect(errorCopy('__proto__')).toEqual(errorCopy(null))
  })

  it('every known reason has copy', () => {
    for (const reason of ['not_found', 'session_scope', 'invalid_request', 'rate_limited', 'temporarily_unavailable']) {
      expect(errorCopy(reason).title).not.toBe(errorCopy(null).title)
    }
  })
})
