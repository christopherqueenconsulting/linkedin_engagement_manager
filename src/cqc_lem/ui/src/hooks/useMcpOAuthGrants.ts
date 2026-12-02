import { useQuery, useQueryClient } from '@tanstack/react-query'
import api from '../api/client'
import type { components } from '../api/schema'
import { useAuth } from '../contexts/useAuth'

// The Agents tab's connected apps (issue #2692; the routes are `GET /api/user/mcp-oauth/grants` and
// `POST /api/user/mcp-oauth/grants/revoke` in api/routers/mcp_oauth.py). A connected app is an OAuth
// grant: ChatGPT or claude.ai holding refreshable access to this account until it expires.
//
// The list is answered with the `mcp-oauth` flag OFF too, so a grant made before a rollback stays
// visible and can be cut. A failed read is an error, never an empty list: "nothing is connected"
// must only ever be the server's answer.

export type McpOAuthGrant = {
  grant_id: number
  client_name: string | null
  destination_brand: string | null
  redirect_host: string
  scope: string
  created_at: string | null
  last_used_at: string | null
  expires_at: string | null
  /** Null when the server could not read the counter: unknown, not zero. */
  calls_7d: number | null
  revoked: boolean
  revoked_reason: string | null
  expired: boolean
}

export type McpOAuthGrants = { enabled: boolean; grants: McpOAuthGrant[] }

export const MCP_OAUTH_GRANTS_KEY = 'mcp-oauth-grants'

/** A grant that can still reach LEM. The server's `expired` is the answer; the clock is a fallback. */
export function isLiveGrant(grant: McpOAuthGrant, now: Date = new Date()): boolean {
  if (grant.revoked || grant.expired) return false
  if (!grant.expires_at) return true
  const d = new Date(grant.expires_at)
  return Number.isNaN(d.getTime()) || d > now
}

export function useMcpOAuthGrants({ enabled = true }: { enabled?: boolean } = {}) {
  const { sessionToken } = useAuth()
  const queryClient = useQueryClient()

  const grants = useQuery({
    queryKey: [MCP_OAUTH_GRANTS_KEY, sessionToken],
    queryFn: () =>
      api
        .get<{ detail: McpOAuthGrants }>(
          `/user/mcp-oauth/grants?session_token=${encodeURIComponent(sessionToken!)}`,
        )
        .then((r) => r.data.detail),
    enabled: enabled && !!sessionToken,
    staleTime: 30 * 1000,
    retry: 1,
  })

  const refresh = () => queryClient.invalidateQueries({ queryKey: [MCP_OAUTH_GRANTS_KEY] })

  /** Disconnect one app. Step-up gated server-side, so call it through `guard()`. */
  async function revoke(grantId: number): Promise<void> {
    const payload: components['schemas']['McpOAuthRevokeRequest'] = {
      session_token: sessionToken,
      grant_id: grantId,
    }
    await api.post('/user/mcp-oauth/grants/revoke', payload)
  }

  return { grants, refresh, revoke }
}
