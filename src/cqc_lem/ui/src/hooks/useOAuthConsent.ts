import { useQuery } from '@tanstack/react-query'
import api from '../api/client'
import type { components } from '../api/schema'
import { useAuth } from '../contexts/useAuth'

// The consent page's data (issue #2692; the routes are `GET`/`POST /api/oauth/consent` in
// api/oauth/consent.py). The request BODY comes from the generated schema; the GET answer is a
// plain JSON response there, so its shape is spelled out here, field for field with the route.

export type ConsentDecisionBody = Omit<components['schemas']['OAuthConsentDecision'], 'session_token'>
export type TtlDays = ConsentDecisionBody['ttl_days']

/** A live connected app as the consent page lists it at the connected-app limit. */
export type ConsentLiveGrant = {
  grant_id: number
  client_name: string | null
  redirect_host: string
  destination_brand: string | null
  created_at: string | null
  last_used_at: string | null
}

export type ConsentInfo = {
  client_name: string | null
  client_id: string
  /** The full registered redirect URI the code goes to. */
  redirect_uri: string
  /** Its host, in punycode: what the page shows large. */
  redirect_host: string
  /** "ChatGPT", "Claude" or null — from the redirect alone, never from the app's chosen name. */
  destination_brand: string | null
  name_mismatch: boolean
  client_registered_at: string | null
  outreach_requested: boolean
  ttl_options: number[]
  default_ttl: number
  account: { display_name: string | null; email_masked: string | null }
  has_strong_factor: boolean
  /** Both `mcp-oauth` and `mcp-server-enabled` are on for this account. */
  enabled: boolean
  superseded_grant: { grant_id: number; created_at: string | null; client_name: string | null } | null
  at_grant_cap: boolean
  live_grants: ConsentLiveGrant[] | null
}

export const OAUTH_CONSENT_KEY = 'oauth-consent'

/**
 * Reads the request once. No refetch on focus or mount: the read is the page's whole state, a
 * refetch while the user is reading would only move things under them, and the page refetches
 * itself after the one action that changes it (revoking an app at the limit).
 */
export function useOAuthConsent(handle: string | null) {
  const { sessionToken } = useAuth()
  const query = useQuery({
    queryKey: [OAUTH_CONSENT_KEY, handle],
    queryFn: () =>
      api
        .get<{ detail: ConsentInfo }>(
          `/oauth/consent?request=${encodeURIComponent(handle!)}` +
            `&session_token=${encodeURIComponent(sessionToken ?? '')}`,
        )
        .then((r) => r.data.detail),
    enabled: !!handle && !!sessionToken,
    retry: false,
    staleTime: Infinity,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
  })

  /** Approve or deny. Returns where the server says the browser goes next. */
  async function decide(body: ConsentDecisionBody): Promise<string> {
    const payload: components['schemas']['OAuthConsentDecision'] = { session_token: sessionToken, ...body }
    const r = await api.post<{ detail: { redirect_to: string } }>('/oauth/consent', payload)
    return r.data.detail.redirect_to
  }

  return { ...query, decide }
}
