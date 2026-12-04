import { useState } from 'react'
import SettingsCard from '../../components/SettingsCard'
import { isLiveGrant, useMcpOAuthGrants } from '../../hooks/useMcpOAuthGrants'
import type { McpOAuthGrant } from '../../hooks/useMcpOAuthGrants'
import { maskProps, recordMcpOauthGrantRevoked } from '../../utils/analytics'
import { destinationKind } from '../oauth/consentRequest'

function when(value: string | null): string {
  if (!value) return '—'
  const d = new Date(value)
  return Number.isNaN(d.getTime()) ? '—' : d.toLocaleDateString()
}

function scopeLabel(scope: string): string {
  return scope === 'mcp_outreach' ? 'Content + outreach & leads' : 'Content & analytics'
}

/** Where the connection returns to, from the redirect alone (server-side KNOWN_DESTINATIONS). */
function destinationLabel(grant: McpOAuthGrant): string {
  return grant.destination_brand ? `Returns to ${grant.destination_brand}` : 'Unknown app'
}

const BADGE = 'text-xs font-semibold px-2 py-0.5 rounded-control'

/**
 * The apps connected through OAuth (issue #2692, design §4.3): ChatGPT, claude.ai or anything else
 * a user approved on the consent page. Token-free by construction — the API returns ids, hosts,
 * dates and counts, never a token.
 *
 * Shown while `mcp-oauth` is on, OR whenever a grant exists: a grant made before a rollback must
 * stay visible and revocable with the flag off. With the flag off and nothing connected it renders
 * nothing at all. Revoking is step-up gated server-side, so it runs through the page's `guard()`.
 * A revoked or expired row is kept, without actions, and marked by its "Disconnected" or "Expired"
 * badge and muted text tokens; never by opacity, which would take every piece of text in the row
 * below WCAG AA contrast. Reconnecting is done from the app.
 */
export default function ConnectedAppsCard({
  oauthOn,
  guard,
}: {
  oauthOn: boolean
  guard: <T>(run: () => Promise<T>) => Promise<T | null>
}) {
  const { grants, refresh, revoke } = useMcpOAuthGrants()
  const [busyId, setBusyId] = useState<number | null>(null)
  const [msg, setMsg] = useState<{ ok: boolean; text: string } | null>(null)

  const rows = grants.data?.grants ?? []
  if (!oauthOn && rows.length === 0) return null

  async function onRevoke(grant: McpOAuthGrant) {
    setBusyId(grant.grant_id)
    setMsg(null)
    try {
      const done = await guard(async () => {
        await revoke(grant.grant_id)
        return true
      })
      if (done === null) return // step-up cancelled: nothing changed
      recordMcpOauthGrantRevoked(grant.scope, destinationKind(grant.destination_brand))
      setMsg({ ok: true, text: `Disconnected ${grant.redirect_host}. It can no longer reach LEM.` })
    } catch {
      setMsg({ ok: false, text: 'Could not disconnect that app. Please try again.' })
    } finally {
      setBusyId(null)
      refresh()
    }
  }

  return (
    <SettingsCard
      title="Connected apps"
      subtitle="Apps such as ChatGPT or claude.ai that you approved to reach your account, and until when."
    >
      {grants.isError ? (
        <div role="alert" className="space-y-2">
          <p className="text-sm text-fg">Could not load your connected apps.</p>
          <button type="button" onClick={() => grants.refetch()}
                  className="text-sm font-semibold text-accent hover:underline min-h-11">
            Try again
          </button>
        </div>
      ) : grants.isLoading ? (
        <div className="h-16" aria-busy="true" aria-label="Loading connected apps" />
      ) : rows.length === 0 ? (
        <p className="text-sm text-fg-muted">
          No apps connected yet. Add LEM as a connector in ChatGPT or claude.ai, and approve it when LEM asks.
        </p>
      ) : (
        <ul className="divide-y divide-hairline border border-hairline rounded-panel">
          {rows.map((g) => {
            const live = isLiveGrant(g)
            const busy = busyId === g.grant_id
            return (
              <li
                key={g.grant_id}
                data-testid={`oauth-grant-${g.grant_id}`}
                data-state={live ? 'live' : g.revoked ? 'revoked' : 'expired'}
                className={`flex flex-col sm:flex-row sm:items-center justify-between gap-2 px-3 py-2 ${
                  live ? '' : 'bg-page'}`}
              >
                <div className="min-w-0">
                  <p className={`flex flex-wrap items-center gap-x-2 gap-y-1 text-sm font-medium ${
                    live ? 'text-fg' : 'text-fg-muted'}`}>
                    <span {...maskProps('min-w-0 break-words')}>{g.client_name?.trim() || 'Unnamed app'}</span>
                    <span className={`${BADGE} ${g.destination_brand
                      ? 'text-accent bg-accent/5' : 'text-warning bg-warning/10'}`}>
                      {destinationLabel(g)}
                    </span>
                    <span className={`${BADGE} text-accent bg-accent/5`}>{scopeLabel(g.scope)}</span>
                    {g.revoked ? (
                      <span className={`${BADGE} text-fg bg-raised border border-hairline`}>Disconnected</span>
                    ) : !live ? (
                      <span className={`${BADGE} text-fg bg-raised border border-hairline`}>Expired</span>
                    ) : null}
                  </p>
                  <p {...maskProps(`font-mono text-xs break-all ${live ? 'text-fg' : 'text-fg-muted'}`)}>
                    {g.redirect_host}
                  </p>
                  <p className="text-xs text-fg-muted">
                    {[
                      `Connected ${when(g.created_at)}`,
                      `Last used ${when(g.last_used_at)}`,
                      g.calls_7d === null ? 'Calls this week unknown' : `${g.calls_7d} calls in 7 days`,
                      g.revoked ? null : `${live ? 'Expires' : 'Expired'} ${when(g.expires_at)}`,
                    ].filter(Boolean).join(' · ')}
                  </p>
                </div>
                {live && (
                  <button
                    type="button"
                    onClick={() => onRevoke(g)}
                    disabled={busyId !== null}
                    aria-label={`Disconnect ${g.redirect_host}`}
                    className="text-xs font-semibold text-danger hover:underline disabled:opacity-50
                      whitespace-nowrap min-h-11 px-2 self-start sm:self-auto"
                  >
                    {busy ? 'Disconnecting…' : 'Disconnect'}
                  </button>
                )}
              </li>
            )
          })}
        </ul>
      )}
      {msg && (
        <p role="status" className={`text-sm font-medium ${msg.ok ? 'text-success' : 'text-danger'}`}>
          {msg.text}
        </p>
      )}
    </SettingsCard>
  )
}
