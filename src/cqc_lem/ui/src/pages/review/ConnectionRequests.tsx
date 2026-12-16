import { useState } from 'react'
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query'
import api from '../../api/client'
import { useAuth } from '../../contexts/useAuth'
import { formatInTimezone } from '../../utils/datetime'
import { maskProps } from '../../utils/analytics'

// Proactive, human-approved connection requests (issue #398). Add ICP-targeted prospects, approve
// them, and LEM sends the invite (reusing invite_to_connect) on a slow, daily-capped drip that honors
// the rate-limit / kill-switch. Drafts are 'pending'; approving queues them. NO volume prospecting —
// each request is approved by a human and the per-day cap (Account → Max invites/day) is enforced.
const NOTE_MAX = 300

interface ConnectionRequest {
  id: number
  recipient_profile_url: string
  recipient_name: string | null
  message: string | null
  status: string
  created_at: string
  // Targeting provenance (issue #486) — null for hand-added targets. icp_score is null when we have
  // no profile facts to score fit against (issue #623), which is most engagers.
  source: string | null
  icp_score: number | null
  reasons: string | null
  // Why a send failed (issue #623) — e.g. already connected, or no Connect button on the profile.
  failure_reason: string | null
  // Whether an email is stored for this target (issue #1836). The address itself is NEVER sent to
  // the browser — GET /connection_requests returns only this boolean — so the UI can say "on file"
  // without ever rendering a third party's contact detail.
  has_recipient_email?: boolean
}

const SOURCE_LABELS: Record<string, string> = {
  own_post: 'Engaged with your content',
  adjacent_post: 'Engaged with an adjacent author',
  // Issue #1137 — without this the badge falls through to the raw column value.
  profile_viewer: 'Viewed your profile',
  // MCP W2: queued by the user's own coding agent, never by LEM. Read it before approving.
  mcp: 'Agent-created',
}

const STATUS_COLORS: Record<string, string> = {
  pending: 'bg-warning/10 text-warning',
  approved: 'bg-success/10 text-success',
  sending: 'bg-accent/10 text-accent',
  sent: 'bg-accent/10 text-accent',
  failed: 'bg-danger/10 text-danger',
  canceled: 'bg-page text-fg-muted',
}

const STATUSES = ['ALL', 'pending', 'approved', 'sending', 'sent', 'failed', 'canceled']

export default function ConnectionRequests({ userTimezone }: { userTimezone: string }) {
  const { sessionToken } = useAuth()
  const qc = useQueryClient()
  const [filter, setFilter] = useState('ALL')
  const [msg, setMsg] = useState<{ ok: boolean; text: string } | null>(null)

  // New-target form
  const [url, setUrl] = useState('')
  const [name, setName] = useState('')
  const [note, setNote] = useState('')
  const [email, setEmail] = useState('')

  // Per-row email attach (issue #1836). Which row's input is open, and what has been typed into it.
  // A value only ever exists because a human typed it against ONE row — nothing derives an address
  // from contact data LEM already holds, by explicit decision.
  const [emailRowId, setEmailRowId] = useState<number | null>(null)
  const [rowEmail, setRowEmail] = useState('')

  const queryKey = ['connection-requests', sessionToken, filter]
  const { data, isLoading } = useQuery({
    queryKey,
    queryFn: () => {
      const p = new URLSearchParams({ session_token: sessionToken!, page: '1', page_size: '50' })
      if (filter !== 'ALL') p.set('status_filter', filter)
      return api
        .get(`/connection_requests?${p.toString()}`)
        .then((r) => r.data.detail as { requests: ConnectionRequest[]; total: number })
    },
    enabled: !!sessionToken,
  })
  const requests = data?.requests ?? []

  const flash = (ok: boolean, text: string) => { setMsg({ ok, text }); setTimeout(() => setMsg(null), 4000) }
  const invalidate = () => qc.invalidateQueries({ queryKey: ['connection-requests'] })

  // No status is sent — the server applies the account's Connection approval mode (auto-approve queues
  // it immediately; pre-review holds it as a draft here for approval).
  const createMutation = useMutation({
    mutationFn: () =>
      api.post('/connection_request', {
        session_token: sessionToken,
        recipient_profile_url: url.trim(),
        recipient_name: name.trim() || null,
        message: note.trim() || null,
        recipient_email: email.trim() || null,
      }),
    onSuccess: () => {
      invalidate(); setUrl(''); setName(''); setNote(''); setEmail('')
      flash(true, 'Target added.')
    },
    onError: () => flash(false, 'Could not add — check the fields and try again.'),
  })

  const actionMutation = useMutation({
    mutationFn: (v: { id: number; action: 'approve' | 'cancel' | 'retry' }) =>
      api.put('/connection_request', { session_token: sessionToken, request_id: v.id, action: v.action }),
    onSuccess: () => invalidate(),
    onError: () => flash(false, 'Could not update — please try again.'),
  })

  // A field-only PUT: no `action`, so this saves the address and nothing else. It cannot approve or
  // retry anything — those are separate actions on the same route, and the server refuses them for
  // an agent-scoped token while leaving a field-only save alone.
  const emailMutation = useMutation({
    mutationFn: (v: { id: number; email: string }) =>
      api.put('/connection_request', {
        session_token: sessionToken, request_id: v.id, recipient_email: v.email,
      }),
    onSuccess: () => {
      setEmailRowId(null); setRowEmail(''); invalidate()
      flash(true, 'Email saved for this target.')
    },
    onError: () => flash(false, 'Could not save that email — check the address and try again.'),
  })

  // Edit the note on a pending draft (issue #3030). A field-only PUT with `message` and no `action`:
  // it saves the text and approves nothing, so the human still approves the edited note explicitly.
  const [editRowId, setEditRowId] = useState<number | null>(null)
  const [editNote, setEditNote] = useState('')
  const noteMutation = useMutation({
    mutationFn: (v: { id: number; message: string }) =>
      api.put('/connection_request', {
        session_token: sessionToken, request_id: v.id, message: v.message,
      }),
    onSuccess: () => {
      setEditRowId(null); setEditNote(''); invalidate()
      flash(true, 'Connection note saved.')
    },
    onError: () => flash(false, 'Could not save the note — please try again.'),
  })

  const canSubmit = !!url.trim()

  return (
    <div className="space-y-4">
      {msg && <p className={`text-sm font-medium ${msg.ok ? 'text-success' : 'text-danger'}`}>{msg.text}</p>}

      {/* New connection-request target */}
      <div className="bg-raised rounded-panel border border-hairline shadow-panel p-5 space-y-3">
        <h3 className="font-semibold text-fg">Add a connection target</h3>
        <p className="text-xs text-fg-muted">
          Add an ICP-fit prospect to invite. New targets follow your account's Connection approval mode
          (Account → Connection approval): <strong>auto-approve</strong> queues them for a slow,
          daily-capped drip immediately, while <strong>pre-review</strong> holds them here as drafts for
          you to approve first. Sends honor your combined Max invites/day cap and pause automatically
          when LinkedIn throttles. This is not volume prospecting.
        </p>
        <p className="text-xs text-fg-muted">
          <strong>Recipient email</strong> is optional and almost always left blank. For a few
          profiles LinkedIn refuses the invite until you confirm their email address. LEM never
          guesses one and never fills one in from anything it already knows — it is only ever the
          address you type here, for this one person, and it is discarded once the invite is done.
        </p>
        <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
          <input type="url" value={url} onChange={(e) => setUrl(e.target.value)} maxLength={512}
            placeholder="Profile URL (https://www.linkedin.com/in/…)"
            className="w-full border border-field rounded-control px-3 py-2 text-sm" />
          <input type="text" value={name} onChange={(e) => setName(e.target.value)} maxLength={255}
            placeholder="Name (optional)"
            className="w-full border border-field rounded-control px-3 py-2 text-sm" />
        </div>
        <input type="email" value={email} onChange={(e) => setEmail(e.target.value)} maxLength={255}
          aria-label="Recipient email (optional)"
          placeholder="Recipient email (optional — only used if LinkedIn asks to verify you know them)"
          {...maskProps('w-full border border-field rounded-panel px-3 py-2 text-sm')} />
        <textarea value={note} onChange={(e) => setNote(e.target.value)} rows={2} maxLength={NOTE_MAX}
          placeholder="Connection note (optional, ≤300 chars)"
          {...maskProps('w-full border border-field rounded-panel px-3 py-2 text-sm')} />
        <div className="flex flex-wrap items-center gap-3">
          <button onClick={() => createMutation.mutate()} disabled={!canSubmit || createMutation.isPending}
            className="px-4 py-2 bg-accent text-white rounded-control text-sm font-semibold hover:bg-accent/90 disabled:opacity-50">
            {createMutation.isPending ? 'Adding…' : 'Add target'}
          </button>
        </div>
      </div>

      {/* Status filter */}
      <div className="flex gap-2 flex-wrap">
        {STATUSES.map((s) => (
          <button key={s} onClick={() => setFilter(s)}
            className={`px-3 py-1.5 rounded-full text-xs font-semibold transition-colors ${
              filter === s ? 'bg-accent text-white' : 'bg-raised text-fg-muted border border-field hover:border-accent/50'
            }`}>
            {s.toUpperCase()}
          </button>
        ))}
      </div>

      {isLoading && <p className="text-fg-muted text-sm">Loading connection requests…</p>}
      {!isLoading && requests.length === 0 && (
        <div className="text-center py-10 bg-raised rounded-panel border border-hairline text-sm text-fg-muted">
          No connection requests yet.
        </div>
      )}

      <div className="space-y-3">
        {requests.map((req) => (
          <div key={req.id} className="bg-raised rounded-panel border border-hairline p-4">
            <div className="flex items-center justify-between gap-2 mb-1">
              <a href={req.recipient_profile_url} target="_blank" rel="noopener noreferrer"
                className="text-sm font-medium text-accent truncate hover:underline">
                {req.recipient_name || req.recipient_profile_url}
              </a>
              <div className="flex items-center gap-2 shrink-0">
                <span className="text-xs text-fg-muted">{formatInTimezone(req.created_at, userTimezone)}</span>
                <span className={`px-2 py-0.5 rounded-full text-xs font-medium ${STATUS_COLORS[req.status] ?? 'bg-page text-fg-muted'}`}>
                  {req.status.toUpperCase()}
                </span>
              </div>
            </div>
            {(req.source || req.reasons) && (
              <div className="flex flex-wrap items-center gap-2 mb-1">
                {req.source && (
                  <span className="px-2 py-0.5 rounded-full bg-accent/5 text-accent text-xs font-medium">
                    {SOURCE_LABELS[req.source] ?? req.source}
                  </span>
                )}
                {req.icp_score != null ? (
                  <span className="text-xs text-fg-muted">ICP fit {req.icp_score}/100</span>
                ) : (
                  req.source && <span className="text-xs text-fg-muted">ICP fit unverified</span>
                )}
                {req.reasons && <span className="text-xs text-fg-muted truncate">· {req.reasons}</span>}
              </div>
            )}
            {req.status === 'pending' && req.failure_reason && (
              <p className="text-xs text-warning mb-1">Held: {req.failure_reason}</p>
            )}
            {req.status === 'failed' && (
              <p className="text-xs text-danger mb-1">
                {req.failure_reason ? `Why it failed: ${req.failure_reason}. ` : ''}
                LEM never automatically retries a failed invite — click Retry below to send it again.
              </p>
            )}
            {editRowId === req.id ? (
              <div className="space-y-2">
                <textarea value={editNote} onChange={(e) => setEditNote(e.target.value)} rows={3}
                  maxLength={NOTE_MAX} aria-label={`Connection note for ${req.recipient_name || req.recipient_profile_url}`}
                  {...maskProps('w-full border border-field rounded-panel px-3 py-2 text-sm')} />
                <div className="flex gap-2">
                  <button onClick={() => noteMutation.mutate({ id: req.id, message: editNote.trim() })}
                    disabled={!editNote.trim() || noteMutation.isPending}
                    className="px-3 py-1 bg-accent text-white rounded-control text-xs font-semibold hover:bg-accent/90 disabled:opacity-50">
                    Save note
                  </button>
                  <button onClick={() => { setEditRowId(null); setEditNote('') }}
                    className="px-3 py-1 border border-field text-fg-muted rounded-control text-xs font-semibold hover:bg-page">
                    Discard
                  </button>
                </div>
              </div>
            ) : (
              <>
                {req.message && <p className="text-sm text-fg whitespace-pre-wrap line-clamp-3">{req.message}</p>}
                {req.status === 'pending' && (
                  <button onClick={() => { setEditRowId(req.id); setEditNote(req.message ?? '') }}
                    className="mt-1 text-xs font-semibold text-accent hover:underline">
                    {req.message ? 'Edit note' : 'Add note'}
                  </button>
                )}
              </>
            )}
            {/* Email attach (issue #1836). Only on rows that can still be dispatched — LEM clears a
                stored address once a row goes terminal, so offering it on a sent/canceled row would
                promise something that cannot happen. */}
            {['pending', 'approved', 'failed'].includes(req.status) && (
              <div className="mt-2">
                {emailRowId === req.id ? (
                  <div className="flex flex-wrap items-center gap-2">
                    <input type="email" value={rowEmail} onChange={(e) => setRowEmail(e.target.value)}
                      maxLength={255} aria-label={`Recipient email for ${req.recipient_name || req.recipient_profile_url}`}
                      placeholder="name@company.com"
                      {...maskProps('flex-1 min-w-[12rem] border border-field rounded-control px-2 py-1 text-xs')} />
                    <button onClick={() => emailMutation.mutate({ id: req.id, email: rowEmail.trim() })}
                      disabled={!rowEmail.trim() || emailMutation.isPending}
                      className="px-3 py-1 bg-accent text-white rounded-control text-xs font-semibold hover:bg-accent/90 disabled:opacity-50">
                      Save email
                    </button>
                    <button onClick={() => { setEmailRowId(null); setRowEmail('') }}
                      className="px-3 py-1 border border-field text-fg-muted rounded-control text-xs font-semibold hover:bg-page">
                      Cancel
                    </button>
                  </div>
                ) : (
                  <div className="flex flex-wrap items-center gap-2">
                    {req.has_recipient_email && (
                      <span className="px-2 py-0.5 rounded-full bg-page text-fg-muted text-xs font-medium">
                        Email on file
                      </span>
                    )}
                    <button onClick={() => { setEmailRowId(req.id); setRowEmail('') }}
                      className="text-xs font-semibold text-accent hover:underline">
                      {req.has_recipient_email ? 'Replace email' : 'Add email'}
                    </button>
                  </div>
                )}
              </div>
            )}
            {['pending', 'approved', 'sending', 'failed'].includes(req.status) && (
              <div className="flex gap-2 mt-2">
                {req.status === 'pending' && (
                  <button onClick={() => actionMutation.mutate({ id: req.id, action: 'approve' })}
                    disabled={actionMutation.isPending}
                    className="px-3 py-1 bg-accent text-on-accent rounded-control text-xs font-semibold hover:bg-accent/90 disabled:opacity-50">
                    Approve
                  </button>
                )}
                {req.status === 'failed' && (
                  <button onClick={() => actionMutation.mutate({ id: req.id, action: 'retry' })}
                    disabled={actionMutation.isPending}
                    className="px-3 py-1 bg-accent text-on-accent rounded-control text-xs font-semibold hover:bg-accent/90 disabled:opacity-50">
                    Retry
                  </button>
                )}
                {req.status !== 'failed' && (
                  <button onClick={() => actionMutation.mutate({ id: req.id, action: 'cancel' })}
                    disabled={actionMutation.isPending}
                    className="px-3 py-1 border border-field text-fg-muted rounded-control text-xs font-semibold hover:bg-page disabled:opacity-50">
                    Cancel
                  </button>
                )}
              </div>
            )}
          </div>
        ))}
      </div>
    </div>
  )
}
