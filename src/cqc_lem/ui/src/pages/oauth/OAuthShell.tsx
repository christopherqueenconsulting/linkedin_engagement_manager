import { useEffect } from 'react'
import type { ReactNode } from 'react'
import { suppressSessionRecording } from '../../utils/analytics'

/**
 * Stops session replay for the rest of this page load (issue #2692). A load that STARTS on an OAuth
 * page never records at all (analytics.ts reads the path at init); this covers arriving in-app.
 * Recording is not restarted on the way out: one page load without replay is the cheap side.
 */
function useOAuthPagePrivacy(): void {
  useEffect(() => {
    suppressSessionRecording()
  }, [])
}

/**
 * The chrome around the OAuth pages: no app navigation (the user is mid-way through connecting an
 * app, and a nav bar would invite them away), just the mark and one centred column.
 */
export default function OAuthShell({ children }: { children: ReactNode }) {
  useOAuthPagePrivacy()
  return (
    <div className="lem-app min-h-screen bg-page px-4 py-8 sm:py-12">
      <div className="mx-auto w-full max-w-xl space-y-6">
        <header>
          <img src="/brand/lem-wordmark.png" alt="LinkedIn Engagement Manager" width={286} height={64}
               className="-ml-[5px] h-7 w-auto" />
        </header>
        <main id="main" className="space-y-6">{children}</main>
      </div>
    </div>
  )
}
