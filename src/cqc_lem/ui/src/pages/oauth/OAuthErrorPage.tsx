import { useEffect, useRef } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import OAuthShell from './OAuthShell'
import { errorCopy } from './oauthErrors'

/**
 * Where a connection attempt ends when it cannot go on (issue #2692). The copy and the reason codes
 * live in `oauthErrors.ts`.
 */
export default function OAuthErrorPage() {
  const [params] = useSearchParams()
  const { title, body } = errorCopy(params.get('reason'))
  const heading = useRef<HTMLHeadingElement>(null)

  // Land focus on the message, so a screen reader announces why the flow stopped.
  useEffect(() => {
    heading.current?.focus()
  }, [title])

  return (
    <OAuthShell>
      <section className="bg-raised rounded-panel shadow-panel border border-hairline p-6 space-y-4"
               aria-labelledby="oauth-error-title">
        <h1 id="oauth-error-title" ref={heading} tabIndex={-1}
            className="text-section font-semibold text-fg focus:outline-none">
          {title}
        </h1>
        <p className="text-base text-fg">{body}</p>
        <Link
          to="/"
          className="inline-flex items-center min-h-11 px-4 rounded-control bg-accent text-on-accent text-sm
            font-semibold hover:bg-accent/90 focus:outline-none focus-visible:ring-2 focus-visible:ring-accent
            focus-visible:ring-offset-2"
        >
          Go to LEM
        </Link>
      </section>
    </OAuthShell>
  )
}
