import { useEffect, useRef, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { useAuth } from '../../contexts/useAuth'
import { errorCode, errorStatus } from '../../hooks/useMcpCredentials'
import { useMcpOAuthGrants } from '../../hooks/useMcpOAuthGrants'
import { useOAuthConsent } from '../../hooks/useOAuthConsent'
import type { ConsentInfo, ConsentLiveGrant, TtlDays } from '../../hooks/useOAuthConsent'
import { useStepUp } from '../../hooks/useStepUp'
import {
  maskProps,
  recordMcpOauthApproved,
  recordMcpOauthConsentShown,
  recordMcpOauthDenied,
  recordMcpOauthGrantRevoked,
} from '../../utils/analytics'
import type { OAuthErrorReason } from './oauthErrors'
import OAuthShell from './OAuthShell'
import {
  browserNavigation,
  clearConsentRequest,
  destinationKind,
  isSafeRedirect,
  takeConsentRequest,
} from './consentRequest'

/**
 * The MCP OAuth consent page (issue #2692, design §4.2; owner rulings D2, D3, D6, D7).
 *
 * An app (ChatGPT, claude.ai, or anything that registered itself) asked for access to this LEM
 * account, and this is where the person says yes or no. What the page leans on is WHERE the code
 * goes (the redirect host, large, in punycode), never the name the app chose for itself: anyone can
 * start a flow in their own ChatGPT and send the link to someone else, so the page never says
 * "verified" and always says "only approve if you started this".
 *
 * Approving is a mint (D2): the server checks for a passkey or authenticator, then asks for step-up
 * (`guard()` re-runs the call after it), then emails the account. Denying needs none of that.
 * The browser only follows `redirect_to` when it starts with the registered redirect URI.
 */

const TTL_CHOICES: TtlDays[] = [7, 30, 90]
const DEFAULT_TTL: TtlDays = 30
const ENROL_PATH = '/account?section=billing'

const PRIMARY =
  'inline-flex items-center justify-center min-h-11 px-5 rounded-control bg-accent text-on-accent text-sm ' +
  'font-semibold hover:bg-accent/90 disabled:opacity-50 disabled:cursor-not-allowed focus:outline-none ' +
  'focus-visible:ring-2 focus-visible:ring-accent focus-visible:ring-offset-2'
const SECONDARY =
  'inline-flex items-center justify-center min-h-11 px-5 rounded-control border border-field bg-raised text-fg ' +
  'text-sm font-semibold hover:bg-page disabled:opacity-50 focus:outline-none focus-visible:ring-2 ' +
  'focus-visible:ring-accent focus-visible:ring-offset-2'
const LINK = 'text-accent underline font-medium hover:no-underline focus:outline-none focus-visible:ring-2 ' +
  'focus-visible:ring-accent rounded-control'
const CARD = 'bg-raised rounded-panel shadow-panel border border-hairline p-6 space-y-4'

/** The server's refusal for a request that cannot be answered here, as an error-page reason. */
function terminalReason(error: unknown): OAuthErrorReason | null {
  const status = errorStatus(error)
  const code = errorCode(error)
  if (status === 410 || code === 'expired') return 'expired'
  if (code === 'already_decided') return 'already_decided'
  if (code === 'consent_browser_mismatch') return 'browser_mismatch'
  if (code === 'session_scope_forbidden') return 'session_scope'
  if (status === 404) return 'not_found'
  if (status === 409 && code !== 'mcp_oauth_grant_limit') return 'already_decided'
  return null
}

function decisionMessage(error: unknown): string {
  const code = errorCode(error)
  const status = errorStatus(error)
  if (code === 'mcp_needs_strong_factor') return 'Add a passkey or an authenticator app first, then approve.'
  if (code === 'mcp_disabled') return 'Connecting apps is not switched on for your account yet.'
  if (code === 'mcp_disabled_by_operator') return 'The LEM MCP server is switched off right now. Nothing was connected.'
  if (code === 'mcp_mint_rate_limited' || status === 429) {
    return 'Too many connections were created in the last hour. Try again later.'
  }
  return 'That did not go through. Nothing was connected. Try again.'
}

function shortDate(value: string | null | undefined): string {
  if (!value) return 'an earlier date'
  const d = new Date(value)
  return Number.isNaN(d.getTime()) ? 'an earlier date' : d.toLocaleDateString()
}

// The chip names each known app by ONE host (design §4.2), whichever of its accepted callback hosts
// the redirect uses: a claude.com callback still reads "Returns to Claude (claude.ai)", which is the
// exact text the Agents tab and the install guide tell the user to check for. The real host is the
// large line below the chip, so nothing about where the code goes is hidden.
const BRAND_HOSTS: Record<string, string> = { ChatGPT: 'chatgpt.com', Claude: 'claude.ai' }

/** "Returns to ChatGPT (chatgpt.com)": from the redirect alone (server-side KNOWN_DESTINATIONS). */
function destinationLabel(info: Pick<ConsentInfo, 'destination_brand' | 'redirect_host'>): string {
  if (!info.destination_brand) return 'Unknown app'
  return `Returns to ${info.destination_brand} (${BRAND_HOSTS[info.destination_brand] ?? info.redirect_host})`
}

const GRANT_LIMIT_MESSAGE = 'You are at the limit of connected apps. Disconnect one below, then approve.'

/** The placeholder while the request loads or the page is on its way to the error page. */
function Loading({ text }: { text: string }) {
  return (
    <section className={CARD}>
      <p role="status" className="flex items-center gap-3 text-base text-fg">
        <span aria-hidden="true"
              className="h-4 w-4 rounded-full border-2 border-hairline border-t-accent motion-safe:animate-spin" />
        {text}
      </p>
    </section>
  )
}

export default function OAuthConsentPage() {
  const navigate = useNavigate()
  // Read once, then gone from the address bar. `useState` with an initialiser so a re-render never
  // reads the (now stripped) URL again.
  const [handle] = useState<string | null>(() => takeConsentRequest())
  const consent = useOAuthConsent(handle)

  const fail = (reason: OAuthErrorReason) => {
    clearConsentRequest()
    navigate(`/oauth/error?reason=${reason}`, { replace: true })
  }

  useEffect(() => {
    if (!handle) {
      clearConsentRequest()
      navigate('/oauth/error?reason=not_found', { replace: true })
    }
  }, [handle, navigate])

  const terminal = consent.isError ? terminalReason(consent.error) : null
  useEffect(() => {
    if (terminal) {
      clearConsentRequest()
      navigate(`/oauth/error?reason=${terminal}`, { replace: true })
    }
  }, [terminal, navigate])

  if (!handle || terminal) return <OAuthShell><Loading text="Opening the request…" /></OAuthShell>

  if (consent.isError) {
    return (
      <OAuthShell>
        <section className={CARD} role="alert" aria-labelledby="consent-load-error">
          <h1 id="consent-load-error" className="text-section font-semibold text-fg">
            Could not load this request
          </h1>
          <p className="text-base text-fg">Check your connection and try again. Nothing has been connected.</p>
          <button type="button" className={PRIMARY} onClick={() => consent.refetch()}>Try again</button>
        </section>
      </OAuthShell>
    )
  }

  if (!consent.data) {
    return <OAuthShell><Loading text="Loading the connection request…" /></OAuthShell>
  }

  return (
    <OAuthShell>
      <ConsentForm
        handle={handle}
        info={consent.data}
        decide={consent.decide}
        reload={() => consent.refetch()}
        fail={fail}
      />
    </OAuthShell>
  )
}

function ConsentForm({
  info,
  decide,
  reload,
  fail,
  handle,
}: {
  handle: string
  info: ConsentInfo
  decide: ReturnType<typeof useOAuthConsent>['decide']
  reload: () => void
  fail: (reason: OAuthErrorReason) => void
}) {
  const { logout } = useAuth()
  const host = info.redirect_host
  const { guard, stepUpModal } = useStepUp({
    reason: `Connect ${host}: this app will be able to read your LEM account, so approving needs one more check.`,
  })
  const [outreach, setOutreach] = useState(false)
  const ttlOptions = TTL_CHOICES.filter((d) => info.ttl_options.length === 0 || info.ttl_options.includes(d))
  const [ttlDays, setTtlDays] = useState<TtlDays>(
    TTL_CHOICES.includes(info.default_ttl as TtlDays) ? (info.default_ttl as TtlDays) : DEFAULT_TTL,
  )
  const [busy, setBusy] = useState<'approve' | 'deny' | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [leaving, setLeaving] = useState(false)
  const destination = destinationKind(info.destination_brand)
  const shownRecorded = useRef(false)
  const statusRef = useRef<HTMLParagraphElement>(null)
  const approveRef = useRef<HTMLButtonElement>(null)
  const revokedRef = useRef<HTMLParagraphElement>(null)
  // Lives here, not in AtCapList: the list unmounts on the reload that a disconnect triggers, and
  // the confirmation must outlive it to be announced.
  const [revokedMsg, setRevokedMsg] = useState<string | null>(null)
  const focusApprove = useRef(false)

  useEffect(() => {
    if (shownRecorded.current) return
    shownRecorded.current = true
    recordMcpOauthConsentShown(destination)
  }, [destination])

  useEffect(() => {
    if (leaving) statusRef.current?.focus()
  }, [leaving])

  // Out from under the cap after a disconnect: focus goes to the Approve button that just appeared
  // rather than dropping to the top of the page.
  useEffect(() => {
    if (info.at_grant_cap || !focusApprove.current) return
    focusApprove.current = false
    approveRef.current?.focus()
  }, [info.at_grant_cap])

  function onCapRevoked(host: string) {
    setError((current) => (current === GRANT_LIMIT_MESSAGE ? null : current))
    setRevokedMsg(`Disconnected ${host}.`)
    focusApprove.current = true
    // The Disconnect button that had focus is about to go; hold focus on the confirmation until
    // the reload decides whether Approve comes back.
    window.setTimeout(() => revokedRef.current?.focus(), 0)
    reload()
  }

  function leave(target: string) {
    if (!isSafeRedirect(target, info.redirect_uri)) {
      fail('unsafe_redirect')
      return
    }
    clearConsentRequest()
    setLeaving(true)
    browserNavigation.assign(target)
  }

  async function onApprove() {
    setBusy('approve')
    setError(null)
    try {
      const target = await guard(() => decide({ request: handle, decision: 'approve', outreach, ttl_days: ttlDays }))
      if (target === null) return // step-up cancelled: nothing was connected
      recordMcpOauthApproved(outreach ? 'mcp_outreach' : 'mcp', ttlDays, destination)
      leave(target)
    } catch (e) {
      const reason = terminalReason(e)
      if (reason) {
        fail(reason)
        return
      }
      if (errorCode(e) === 'mcp_oauth_grant_limit') {
        setError(GRANT_LIMIT_MESSAGE)
        reload()
        return
      }
      if (errorCode(e) === 'mcp_needs_strong_factor') reload()
      setError(decisionMessage(e))
    } finally {
      setBusy(null)
    }
  }

  async function onDeny() {
    setBusy('deny')
    setError(null)
    try {
      const target = await decide({ request: handle, decision: 'deny', outreach: false, ttl_days: DEFAULT_TTL })
      recordMcpOauthDenied(destination)
      leave(target)
    } catch (e) {
      const reason = terminalReason(e)
      if (reason) {
        fail(reason)
        return
      }
      setError('Could not send your answer. Try again.')
    } finally {
      setBusy(null)
    }
  }

  if (leaving) {
    return (
      <section className={CARD} aria-live="polite">
        <p ref={statusRef} tabIndex={-1} className="text-base text-fg focus:outline-none">
          Returning you to <span className="font-mono font-semibold">{host}</span>…
        </p>
      </section>
    )
  }

  const canApprove = info.enabled && info.has_strong_factor && !info.at_grant_cap
  // The limit banner says "disconnect one below"; once the server says there is room, it is stale.
  const shownError = error === GRANT_LIMIT_MESSAGE && !info.at_grant_cap ? null : error

  return (
    <>
      {stepUpModal}
      <section className={CARD} aria-labelledby="consent-title">
        <div className="space-y-2">
          <h1 id="consent-title" className="text-section font-semibold text-fg">
            Connect an app to your LEM account
          </h1>
          <p className="text-base text-fg">
            An app calling itself{' '}
            {info.client_name ? (
              <span {...maskProps('font-semibold break-words')}>&ldquo;{info.client_name}&rdquo;</span>
            ) : (
              <span className="font-semibold">(no name given)</span>
            )}{' '}
            wants to connect to LEM.
          </p>
          <p>
            <span
              data-testid="destination-chip"
              className={`inline-flex items-center px-2 py-0.5 rounded-control text-xs font-semibold ${
                info.destination_brand ? 'bg-accent/10 text-accent' : 'bg-warning/10 text-warning'}`}
            >
              {destinationLabel(info)}
            </span>
          </p>
        </div>

        <div className="rounded-panel border border-warning/50 bg-warning/5 px-4 py-3 text-sm text-fg" role="note">
          <span className="font-semibold text-warning">Only approve if you started connecting LEM from this
          app yourself, just now.</span>{' '}
          A link someone sent you can connect <em>their</em> account to your LEM data.
        </div>

        {info.name_mismatch && (
          <div className="rounded-panel border border-danger/50 bg-danger/5 px-4 py-3 text-sm text-danger" role="alert">
            This app&rsquo;s name mentions a well-known app, but it returns to{' '}
            <span className="font-mono font-semibold">{host}</span>, which is not that app. Deny it unless you
            are sure.
          </div>
        )}

        <div className="space-y-1">
          <p className="text-sm font-medium text-fg" id="consent-destination-label">
            After you approve, you&rsquo;ll be sent to:
          </p>
          <p
            aria-labelledby="consent-destination-label"
            data-testid="redirect-host"
            {...maskProps('font-mono text-2xl sm:text-3xl font-semibold text-fg break-all')}
          >
            {host}
          </p>
          <p {...maskProps('font-mono text-xs text-fg-muted break-all')}>{info.redirect_uri}</p>
        </div>

        <p className="text-sm text-fg">
          Signed in as{' '}
          <span className="font-semibold">
            {info.account.display_name
              ? `${info.account.display_name}${info.account.email_masked ? ` (${info.account.email_masked})` : ''}`
              : info.account.email_masked ?? 'your LEM account'}
          </span>
          .{' '}
          <button type="button" className={LINK} onClick={() => { void logout() }}>
            Not you? Sign out
          </button>
        </p>

        {info.superseded_grant && (
          <div className="rounded-panel border border-warning/50 bg-warning/5 px-4 py-3 text-sm text-warning"
               role="status" data-testid="supersede-warning">
            Approving replaces your existing connection
            {info.superseded_grant.client_name ? (
              <> <span {...maskProps('font-semibold')}>&ldquo;{info.superseded_grant.client_name}&rdquo;</span></>
            ) : null}{' '}
            from {shortDate(info.superseded_grant.created_at)}. It stops working as soon as you approve.
          </div>
        )}
      </section>

      <section className={CARD} aria-labelledby="consent-access-title">
        <h2 id="consent-access-title" className="text-base font-semibold text-fg">What it can do</h2>
        <ul className="list-disc pl-5 space-y-1 text-sm text-fg">
          <li>Read your content, content plan, schedule and results.</li>
          <li>Create drafts and queue items for your approval.</li>
          <li>It can never approve or send on a standard account.</li>
        </ul>

        <label className="flex items-start gap-3 text-sm text-fg min-h-11">
          <input
            type="checkbox"
            checked={outreach}
            onChange={(e) => setOutreach(e.target.checked)}
            aria-describedby="consent-outreach-help"
            className="mt-1 h-4 w-4 accent-accent"
          />
          <span>
            Also allow outreach and leads (PII)
            <span id="consent-outreach-help" className="block text-xs text-fg-muted">
              Lets the app read your DMs, connection requests, leads and the messages people sent you.
              {info.outreach_requested
                ? ' The app asked for this. It stays off unless you tick it.'
                : ' Leave this off unless the app needs them.'}
            </span>
          </span>
        </label>

        <label className="block text-sm font-medium text-fg">
          Connection lasts
          <select
            value={ttlDays}
            onChange={(e) => setTtlDays(Number(e.target.value) as TtlDays)}
            aria-describedby="consent-ttl-help"
            className="mt-1 block w-full sm:w-48 border border-field rounded-control px-3 py-2 text-sm bg-raised
              min-h-11 focus:outline-none focus:ring-2 focus:ring-accent"
          >
            {ttlOptions.map((d) => (
              <option key={d} value={d}>{d} days</option>
            ))}
          </select>
          <span id="consent-ttl-help" className="block text-xs text-fg-muted font-normal mt-1">
            After that the app stops working until you connect it again.
          </span>
        </label>
      </section>

      {info.at_grant_cap && (
        <AtCapList grants={info.live_grants ?? []} onRevoked={onCapRevoked} />
      )}

      <section className={CARD} aria-label="Your answer">
        {!info.enabled ? (
          <p className="text-sm text-fg" role="status">
            Connecting apps is not switched on for your account yet, so you can only deny this request.
          </p>
        ) : !info.has_strong_factor ? (
          <div className="space-y-2 text-sm text-fg" role="status">
            <p className="font-semibold">Add a passkey or authenticator first</p>
            <p>
              Connecting an app needs a passkey or an authenticator app on your account; an emailed code is
              not enough.{' '}
              <a href={ENROL_PATH} target="_blank" rel="noreferrer" className={LINK}>
                Add one in a new tab
              </a>
              , then{' '}
              <button type="button" className={LINK} onClick={reload}>check again</button>.
            </p>
          </div>
        ) : null}

        {revokedMsg && (
          <p ref={revokedRef} tabIndex={-1} role="status"
             className="text-sm font-medium text-success focus:outline-none">
            {revokedMsg}
          </p>
        )}
        {shownError && <p className="text-sm text-danger" role="alert">{shownError}</p>}

        <div className="flex flex-col-reverse sm:flex-row gap-3">
          {canApprove && (
            <button ref={approveRef} type="button" className={PRIMARY} onClick={onApprove}
                    disabled={busy !== null}>
              {busy === 'approve' ? 'Approving…' : `Approve and connect ${host}`}
            </button>
          )}
          <button type="button" className={SECONDARY} onClick={onDeny} disabled={busy !== null}>
            {busy === 'deny' ? 'Denying…' : 'Deny'}
          </button>
        </div>
        {info.at_grant_cap && info.enabled && info.has_strong_factor && (
          <p className="text-xs text-fg-muted">Approve comes back once you are under the limit.</p>
        )}
      </section>
    </>
  )
}

/**
 * At the connected-app limit: the live apps, each disconnectable under step-up (design §4.2).
 * Its own step-up, so the "Confirm it's you" line names the app being DISCONNECTED, not the one the
 * page is connecting.
 */
function AtCapList({
  grants,
  onRevoked,
}: {
  grants: ConsentLiveGrant[]
  onRevoked: (host: string) => void
}) {
  const { revoke } = useMcpOAuthGrants({ enabled: false })
  const [busyId, setBusyId] = useState<number | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [target, setTarget] = useState<string>('')
  const { guard, stepUpModal } = useStepUp({
    reason: `Disconnect ${target || 'this app'}: it will no longer reach your LEM account, so this needs one more check.`,
  })

  async function onRevoke(grant: ConsentLiveGrant) {
    setBusyId(grant.grant_id)
    setTarget(grant.redirect_host)
    setError(null)
    try {
      const done = await guard(async () => {
        await revoke(grant.grant_id)
        return true
      })
      if (done === null) return
      recordMcpOauthGrantRevoked('unknown', destinationKind(grant.destination_brand))
      onRevoked(grant.redirect_host)
    } catch {
      setError('Could not disconnect that app. Try again.')
    } finally {
      setBusyId(null)
    }
  }

  return (
    <section className={CARD} aria-labelledby="consent-cap-title">
      {stepUpModal}
      <h2 id="consent-cap-title" className="text-base font-semibold text-fg">You are at the limit of connected apps</h2>
      <p className="text-sm text-fg">Disconnect one to make room for this app.</p>
      <ul className="divide-y divide-hairline border border-hairline rounded-panel">
        {grants.map((g) => (
          <li key={g.grant_id} className="flex flex-col sm:flex-row sm:items-center justify-between gap-2 px-3 py-2">
            <div className="min-w-0 text-sm">
              <p className="font-mono font-semibold text-fg break-all">{g.redirect_host}</p>
              <p className="text-xs text-fg-muted">
                {g.client_name ? <span {...maskProps()}>&ldquo;{g.client_name}&rdquo; · </span> : null}
                connected {shortDate(g.created_at)}
                {g.last_used_at ? ` · last used ${shortDate(g.last_used_at)}` : ''}
              </p>
            </div>
            <button
              type="button"
              className="text-sm font-semibold text-danger hover:underline min-h-11 px-2 disabled:opacity-50"
              onClick={() => onRevoke(g)}
              disabled={busyId !== null}
              aria-label={`Disconnect ${g.redirect_host}`}
            >
              {busyId === g.grant_id ? 'Disconnecting…' : 'Disconnect'}
            </button>
          </li>
        ))}
      </ul>
      {error && <p role="alert" className="text-sm font-medium text-danger">{error}</p>}
    </section>
  )
}
