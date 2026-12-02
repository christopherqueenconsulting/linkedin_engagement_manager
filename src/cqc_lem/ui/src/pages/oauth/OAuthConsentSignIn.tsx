import { useEffect, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { useAuth } from '../../contexts/useAuth'
import OAuthShell from './OAuthShell'
import { takeConsentRequest } from './consentRequest'

/**
 * `/oauth/consent` for a visitor who is not signed in (issue #2692, design §4.1).
 *
 * It takes the request handle out of the URL into memory, opens the login modal IN PLACE and stays
 * on `/oauth/consent`. The modal signs in without a reload or a new tab, so once it does the router
 * swaps this for the consent page, which picks the same handle back up. Deliberately not
 * `ProtectedRoute`: that sends a logged-out visitor to `/` and the request would be lost.
 */
export default function OAuthConsentSignIn() {
  const { openLoginModal } = useAuth()
  const navigate = useNavigate()
  const [handle] = useState<string | null>(() => takeConsentRequest())

  useEffect(() => {
    if (!handle) {
      navigate('/oauth/error?reason=not_found', { replace: true })
      return
    }
    openLoginModal()
    // Open once on arrival; the button below re-opens it after a dismissal.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [handle])

  return (
    <OAuthShell>
      <section className="bg-raised rounded-panel shadow-panel border border-hairline p-6 space-y-4"
               aria-labelledby="oauth-signin-title">
        <h1 id="oauth-signin-title" className="text-section font-semibold text-fg">
          Sign in to connect an app
        </h1>
        <p className="text-base text-fg">
          An app is asking to connect to a LEM account. Sign in first, and you will see what it is asking
          for before anything is connected.
        </p>
        <button
          type="button"
          onClick={openLoginModal}
          disabled={!handle}
          className="inline-flex items-center min-h-11 px-5 rounded-control bg-accent text-on-accent text-sm
            font-semibold hover:bg-accent/90 disabled:opacity-50 focus:outline-none focus-visible:ring-2
            focus-visible:ring-accent focus-visible:ring-offset-2"
        >
          Sign in
        </button>
      </section>
    </OAuthShell>
  )
}
