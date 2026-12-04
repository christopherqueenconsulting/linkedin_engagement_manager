import { useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import api from '../../api/client'
import { useAuth } from '../../contexts/useAuth'
import { useAppInfo } from '../../hooks/useAppInfo'
import { useSuggestOnly } from '../../hooks/useEngagementMode'
import { useStepUp } from '../../hooks/useStepUp'
import SettingsCard from '../../components/SettingsCard'
import { maskProps } from '../../utils/analytics'

type ProxyProtocol = 'http' | 'https' | 'socks5'

// `GET /user/proxy` (per-user proxy plan, PR 1). The username and password are never in it, so
// the card cannot show them even by mistake: a saved proxy is protocol, host and port only.
export type ProxyDetail = {
  state: 'set' | 'missing' | 'unreadable'
  configured: boolean
  protocol: ProxyProtocol | null
  host: string | null
  port: number | null
  verified_at: string | null
  last_check: string | null
  // Where the last check located the exit: `far` pauses LinkedIn automation until a check reads
  // `near`. Null when no check has located it (no Login Location, or the proxy was just saved).
  geo_state?: 'near' | 'far' | null
  exit_city?: string | null
  exit_km?: number | null
  geo_checked_at?: string | null
}

// `POST /user/proxy/test`. `state` is an egress_probe outcome; the geo fields are null when the
// exit location could not be read, and `near_home` is null whenever the distance is.
export type ProxyTestResult = {
  state: string
  exit_city: string | null
  exit_country: string | null
  distance_km: number | null
  near_home: boolean | null
}

type Msg = { ok: boolean; text: string }

// What each egress_probe outcome means to the person who bought the proxy.
const CHECK_TEXT: Record<string, string> = {
  ok: 'Reachable, and it accepted your username and password.',
  auth_failed: 'The proxy refused the username or password. Check them with your provider.',
  unreachable: 'Could not reach the proxy. Check the host and port.',
  refused: 'The proxy answered but would not connect to LinkedIn.',
  unknown: 'The test could not confirm the proxy carries traffic. Try again in a minute.',
}

const FAILING_CHECKS = new Set(['auth_failed', 'unreachable', 'refused'])

function formatDate(iso: string): string {
  const d = new Date(iso)
  return Number.isNaN(d.getTime())
    ? iso
    : d.toLocaleDateString(undefined, { month: 'short', day: 'numeric', year: 'numeric' })
}

// Only an http(s) link is ever rendered as an href: the URL is server config, but a link that
// opens in a new tab is still no place for a `javascript:` scheme.
function safeHttpUrl(url: string | undefined): string | null {
  if (!url) return null
  try {
    const parsed = new URL(url)
    return parsed.protocol === 'https:' || parsed.protocol === 'http:' ? parsed.href : null
  } catch {
    return null
  }
}

// FastAPI answers a refused write with a string detail, a `{code, message}` object, or a pydantic
// error list. Show the first two as written; anything else gets the fallback.
function errorText(e: unknown, fallback: string): string {
  const detail = (e as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail
  if (typeof detail === 'string') return detail
  if (detail && typeof detail === 'object' && 'message' in detail
      && typeof (detail as { message: unknown }).message === 'string') {
    return (detail as { message: string }).message
  }
  return fallback
}

// "in Boston, about 1,783 km from your Login Location", with whichever parts the check located.
function awayText(proxy: ProxyDetail): string {
  const city = proxy.exit_city ? `in ${proxy.exit_city}` : 'somewhere else'
  const km = typeof proxy.exit_km === 'number'
    ? `, about ${proxy.exit_km.toLocaleString()} km from your Login Location`
    : ' far from your Login Location'
  return `${city}${km}`
}

function statusOf(proxy: ProxyDetail | undefined, loadFailed: boolean): { dot: string; text: string } {
  // A failed read is never "Checking…": that would wait forever on a request already answered.
  if (!proxy && loadFailed) {
    return { dot: 'bg-danger', text: 'Could not load your proxy status.' }
  }
  if (!proxy) return { dot: 'bg-hairline', text: 'Checking…' }
  if (proxy.state === 'missing') return { dot: 'bg-hairline', text: 'Not set' }
  if (proxy.state === 'unreadable') {
    return { dot: 'bg-danger', text: 'Failing: your saved proxy could not be read. Enter it again.' }
  }
  const where = proxy.host ? `${proxy.host}:${proxy.port ?? ''} (${proxy.protocol ?? 'http'})` : 'Saved'
  if (proxy.geo_state === 'far') {
    return { dot: 'bg-danger', text: `Paused: ${where} now exits ${awayText(proxy)}.` }
  }
  if (proxy.last_check === 'ok' && proxy.verified_at) {
    return { dot: 'bg-success', text: `Connected: ${where}, verified ${formatDate(proxy.verified_at)}` }
  }
  if (proxy.last_check && FAILING_CHECKS.has(proxy.last_check)) {
    const last = CHECK_TEXT[proxy.last_check]
    return { dot: 'bg-danger', text: `Failing: ${where}. Last check: ${last}` }
  }
  if (proxy.last_check) {
    const last = CHECK_TEXT[proxy.last_check] ?? 'The last test was inconclusive.'
    return { dot: 'bg-warning', text: `Saved: ${where}. ${last}` }
  }
  return { dot: 'bg-warning', text: `Saved: ${where}. Not tested yet.` }
}

const FIELD = 'w-full min-h-11 border border-field rounded-control px-3 py-2 text-sm '
  + 'focus:outline-none focus:ring-2 focus:ring-accent'
const SHOW_TOGGLE = 'absolute inset-y-0 right-1 flex items-center justify-center px-2 min-w-11 text-xs '
  + 'text-fg-muted hover:text-fg'
const LABEL = 'block text-sm font-medium text-fg mb-1'
const BTN_REMOVE = 'min-h-11 border border-field text-danger rounded-panel text-sm font-semibold '
  + 'hover:bg-danger/5 disabled:opacity-50 transition-colors'
const BTN_PRIMARY = 'w-full min-h-11 bg-accent text-white rounded-panel text-sm font-semibold '
  + 'hover:bg-accent/90 disabled:opacity-50 transition-colors'
const BTN_SECONDARY = 'flex-1 min-h-11 bg-page text-fg border border-field rounded-panel text-sm '
  + 'font-semibold hover:bg-hairline disabled:opacity-50 transition-colors'
const NOTICE_WARNING = 'bg-warning/5 border border-warning/25 rounded-panel p-3 text-sm text-warning'
const REQUIRED_BADGE = 'text-xs font-semibold text-danger bg-danger/5 px-2 py-0.5 rounded-control '
  + 'whitespace-nowrap'

/**
 * The user's own static residential proxy (per-user proxy plan, PR 2), in Settings -> Setup.
 *
 * LinkedIn compares where activity comes from with where the member lives, so every browser
 * session leaves through a proxy the user bought near their Login Location. The card stores one,
 * tests it, and removes it. The stored username and password never come back from the server, so
 * the fields start empty and saving always takes the full set again.
 */
export default function ProxyCard() {
  const { sessionToken } = useAuth()
  const queryClient = useQueryClient()
  const suggestOnly = useSuggestOnly()
  const { data: appInfo } = useAppInfo()
  const { guard, stepUpModal } = useStepUp({
    reason: 'This changes where LinkedIn sees your account connect from, so it needs one more check.',
  })

  const [protocol, setProtocol] = useState<ProxyProtocol>('http')
  const [host, setHost] = useState('')
  const [port, setPort] = useState('')
  const [username, setUsername] = useState('')
  const [password, setPassword] = useState('')
  const [showPassword, setShowPassword] = useState(false)
  const [msg, setMsg] = useState<Msg | null>(null)
  const [testResult, setTestResult] = useState<ProxyTestResult | null>(null)
  const [testError, setTestError] = useState<string | null>(null)

  const {
    data: proxy,
    isError: proxyLoadFailed,
    isFetching: proxyFetching,
    refetch: refetchProxy,
  } = useQuery({
    queryKey: ['user-proxy', sessionToken],
    queryFn: () =>
      api
        .get(`/user/proxy?session_token=${encodeURIComponent(sessionToken!)}`)
        .then((r) => r.data.detail as ProxyDetail),
    enabled: !!sessionToken,
    staleTime: 60 * 1000,
  })

  const refresh = () => {
    queryClient.invalidateQueries({ queryKey: ['user-proxy'] })
    queryClient.invalidateQueries({ queryKey: ['account-readiness'] })
  }

  const flash = (m: Msg) => {
    setMsg(m)
    setTimeout(() => setMsg(null), m.ok ? 4000 : 8000)
  }

  const portNumber = /^\d{1,5}$/.test(port.trim()) ? Number(port.trim()) : NaN
  const portValid = Number.isInteger(portNumber) && portNumber >= 1 && portNumber <= 65535
  const socksWithLogin = protocol === 'socks5' && username.trim() !== ''
  const canSave = host.trim() !== '' && portValid && !socksWithLogin

  const saveMutation = useMutation({
    mutationFn: () =>
      guard(() =>
        api.put('/user/proxy', {
          session_token: sessionToken,
          protocol,
          host: host.trim(),
          port: portNumber,
          username: username.trim() || null,
          password: password || null,
        }),
      ),
    onSuccess: (result) => {
      if (result === null) return
      setPassword('')
      setUsername('')
      setShowPassword(false)
      setTestResult(null)
      setTestError(null)
      refresh()
      flash({ ok: true, text: 'Proxy saved. Run "Test connection" to check it.' })
    },
    onError: (e) => flash({ ok: false, text: errorText(e, 'Could not save the proxy. Please try again.') }),
  })

  const removeMutation = useMutation({
    mutationFn: () =>
      guard(() => api.delete('/user/proxy', { data: { session_token: sessionToken } })),
    onSuccess: (result) => {
      if (result === null) return
      setTestResult(null)
      setTestError(null)
      refresh()
      flash({ ok: true, text: 'Proxy removed.' })
    },
    onError: (e) => flash({ ok: false, text: errorText(e, 'Could not remove the proxy. Please try again.') }),
  })

  const testMutation = useMutation({
    mutationFn: () =>
      api
        .post('/user/proxy/test', { session_token: sessionToken })
        .then((r) => r.data.detail as ProxyTestResult),
    onMutate: () => {
      setTestResult(null)
      setTestError(null)
    },
    onSuccess: (result) => {
      setTestResult(result)
      refresh()
    },
    onError: (e) => setTestError(errorText(e, 'The test could not run. Please try again.')),
  })

  const providerName = appInfo?.proxy_provider_name?.trim() || null
  const signupUrl = safeHttpUrl(appInfo?.proxy_signup_url)
  const status = statusOf(proxy, proxyLoadFailed)
  const configured = proxy?.state === 'set'
  const hasStored = proxy?.state === 'set' || proxy?.state === 'unreadable'

  // A suggest-only account runs no LinkedIn browser, and the server refuses to store a proxy for
  // it. It can still remove one it already holds.
  if (suggestOnly) {
    return (
      <SettingsCard title="Your Proxy">
        {stepUpModal}
        <p data-testid="proxy-not-needed" className="text-sm text-fg-muted">
          Not needed. This account is in suggestion mode, so LEM does not open LinkedIn in a
          browser for it.
        </p>
        {hasStored && (
          <button
            type="button"
            onClick={() => removeMutation.mutate()}
            disabled={removeMutation.isPending}
            className={`w-full ${BTN_REMOVE}`}
          >
            {removeMutation.isPending ? 'Removing…' : 'Remove saved proxy'}
          </button>
        )}
        {msg && (
          <p role="status" className={`text-sm font-medium ${msg.ok ? 'text-success' : 'text-danger'}`}>
            {msg.text}
          </p>
        )}
      </SettingsCard>
    )
  }

  const provider = signupUrl ? (
    <a
      href={signupUrl}
      target="_blank"
      rel="noopener noreferrer"
      data-testid="proxy-signup-link"
      className="font-semibold text-accent underline"
    >
      {providerName ?? 'a proxy provider'}
    </a>
  ) : (
    <span>{providerName ?? 'a proxy provider'}</span>
  )

  return (
    <SettingsCard
      title="Your Proxy"
      headerRight={
        <span className={REQUIRED_BADGE}>
          Required
        </span>
      }
    >
      {stepUpModal}

      <div className="flex items-start gap-3" data-testid="proxy-status">
        <span className={`mt-1 w-3 h-3 rounded-full flex-shrink-0 ${status.dot}`} />
        <span className="text-sm text-fg break-words min-w-0">{status.text}</span>
        {!proxy && proxyLoadFailed && (
          <button
            type="button"
            data-testid="proxy-status-retry"
            onClick={() => void refetchProxy()}
            disabled={proxyFetching}
            className="ml-auto min-h-11 px-2 text-sm text-accent font-medium hover:underline disabled:opacity-50"
          >
            {proxyFetching ? 'Retrying…' : 'Try again'}
          </button>
        )}
      </div>

      {proxy && !configured && (
        <div
          data-testid="proxy-paused-notice"
          className={NOTICE_WARNING}
        >
          LinkedIn automation is paused for this account until a proxy is set.
        </div>
      )}

      {proxy && configured && proxy.geo_state === 'far' && (
        <div
          role="alert"
          data-testid="proxy-away-notice"
          className={NOTICE_WARNING}
        >
          LinkedIn automation is paused: your proxy now exits {awayText(proxy)}. Get an address in
          your city or state from your provider, save it here if the details changed, then click
          Test connection. Automation resumes once a test locates your proxy near home; if the
          test cannot read the location, the pause stays.
        </div>
      )}

      <div className="space-y-2 text-sm text-fg">
        <p>
          LinkedIn checks that your activity comes from where you live. Buy a{' '}
          <strong>static residential</strong> proxy in your city or state from {provider}, then
          enter its details here.
        </p>
        <ol className="list-decimal pl-5 space-y-1 text-fg-muted">
          <li>Choose <strong>static residential</strong>: not rotating, not datacenter.</li>
          <li>Pick the location that matches your Login Location.</li>
          <li>Copy the host, port, username and password your provider gives you.</li>
        </ol>
      </div>

      <form
        className="space-y-3"
        autoComplete="off"
        onSubmit={(e) => {
          e.preventDefault()
          if (canSave) saveMutation.mutate()
        }}
      >
        <div className="grid grid-cols-1 sm:grid-cols-4 gap-3">
          <div className="sm:col-span-1">
            <label htmlFor="proxy-protocol" className={LABEL}>Protocol</label>
            <select
              id="proxy-protocol"
              value={protocol}
              onChange={(e) => setProtocol(e.target.value as ProxyProtocol)}
              className={`${FIELD} bg-raised`}
            >
              <option value="http">http</option>
              <option value="https">https</option>
              <option value="socks5">socks5</option>
            </select>
          </div>
          <div className="sm:col-span-2">
            <label htmlFor="proxy-host" className={LABEL}>Host</label>
            <input
              id="proxy-host"
              type="text"
              value={host}
              onChange={(e) => setHost(e.target.value)}
              placeholder="proxy.example.com"
              autoComplete="off"
              autoCapitalize="none"
              spellCheck={false}
              maxLength={253}
              {...maskProps(FIELD)}
            />
          </div>
          <div className="sm:col-span-1">
            <label htmlFor="proxy-port" className={LABEL}>Port</label>
            <input
              id="proxy-port"
              type="text"
              inputMode="numeric"
              value={port}
              onChange={(e) => setPort(e.target.value.replace(/\D/g, '').slice(0, 5))}
              placeholder="8080"
              autoComplete="off"
              {...maskProps(FIELD)}
            />
          </div>
        </div>

        <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
          <div>
            <label htmlFor="proxy-username" className={LABEL}>Username</label>
            <input
              id="proxy-username"
              type="text"
              value={username}
              onChange={(e) => setUsername(e.target.value)}
              placeholder="Leave empty if your IP is allowlisted"
              autoComplete="off"
              autoCapitalize="none"
              spellCheck={false}
              maxLength={128}
              {...maskProps(FIELD)}
            />
          </div>
          <div>
            <label htmlFor="proxy-password" className={LABEL}>Password</label>
            <div className="relative">
              <input
                id="proxy-password"
                type={showPassword ? 'text' : 'password'}
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                autoComplete="off"
                maxLength={128}
                {...maskProps(`${FIELD} pr-16`)}
              />
              <button
                type="button"
                onClick={() => setShowPassword((v) => !v)}
                aria-label={showPassword ? 'Hide password' : 'Show password'}
                className={SHOW_TOGGLE}
              >
                {showPassword ? 'Hide' : 'Show'}
              </button>
            </div>
          </div>
        </div>

        {socksWithLogin && (
          <p data-testid="proxy-socks-hint" className="text-xs text-warning">
            A socks5 proxy with a username is not supported. Use your provider's http details, or
            an IP-allowlisted socks5 proxy.
          </p>
        )}
        {hasStored && (
          <p className="text-xs text-fg-muted">
            Your saved username and password are never shown. Saving replaces the whole proxy, so
            enter every field again.
          </p>
        )}

        <button
          type="submit"
          disabled={saveMutation.isPending || !canSave}
          className={BTN_PRIMARY}
        >
          {saveMutation.isPending ? 'Saving…' : configured ? 'Replace proxy' : 'Save proxy'}
        </button>
      </form>

      {msg && (
        <p role="status" className={`text-sm font-medium ${msg.ok ? 'text-success' : 'text-danger'}`}>
          {msg.text}
        </p>
      )}

      {configured && (
        <div className="flex flex-col sm:flex-row gap-2">
          <button
            type="button"
            onClick={() => testMutation.mutate()}
            disabled={testMutation.isPending}
            className={BTN_SECONDARY}
          >
            {testMutation.isPending ? 'Testing…' : 'Test connection'}
          </button>
          <button
            type="button"
            onClick={() => removeMutation.mutate()}
            disabled={removeMutation.isPending}
            className={`sm:w-40 ${BTN_REMOVE}`}
          >
            {removeMutation.isPending ? 'Removing…' : 'Remove proxy'}
          </button>
        </div>
      )}
      {!configured && proxy?.state === 'unreadable' && (
        <button
          type="button"
          onClick={() => removeMutation.mutate()}
          disabled={removeMutation.isPending}
          className={`w-full ${BTN_REMOVE}`}
        >
          {removeMutation.isPending ? 'Removing…' : 'Remove saved proxy'}
        </button>
      )}

      {testError && (
        <p role="alert" data-testid="proxy-test-error" className="text-sm font-medium text-danger">{testError}</p>
      )}
      {testResult && <TestResult result={testResult} />}
    </SettingsCard>
  )
}

function TestResult({ result }: { result: ProxyTestResult }) {
  const ok = result.state === 'ok'
  const exit = [result.exit_city, result.exit_country].filter(Boolean).join(', ')
  return (
    <div data-testid="proxy-test-result" role="status" className="space-y-2">
      <p className={`text-sm font-medium ${ok ? 'text-success' : 'text-danger'}`}>
        {CHECK_TEXT[result.state] ?? 'The test was inconclusive.'}
      </p>
      {ok && (
        <p className="text-sm text-fg">
          Exit location: {exit || 'could not be read'}
          {result.distance_km !== null
            && ` (about ${Math.round(result.distance_km)} km from your Login Location)`}
        </p>
      )}
      {ok && result.near_home === false && (
        <p
          data-testid="proxy-far-warning"
          className={NOTICE_WARNING}
        >
          This proxy exits far from your Login Location, so LinkedIn automation is paused until it
          exits near you. Choose a proxy in your city or state.
        </p>
      )}
      {ok && exit && result.distance_km === null && (
        <p className="text-xs text-fg-muted">
          Set your Login Location to check that the proxy is near you.
        </p>
      )}
    </div>
  )
}
