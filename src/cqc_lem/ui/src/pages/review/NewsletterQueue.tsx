import { useEffect, useRef, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import api from '../../api/client'
import { useAuth } from '../../contexts/useAuth'
import NewsletterArticlePreview from '../../components/NewsletterArticlePreview'
import { formatInTimezone, toZonedInputValue, zonedInputToUtcIso } from '../../utils/datetime'
import type { NewsletterDraft, NewsletterEdition, SkippedNewsletterEdition } from '../account/types'
import { maskProps } from '../../utils/analytics'

const STATUS_COLORS: Record<string, string> = {
  draft: 'bg-warning/10 text-warning',
  approved: 'bg-success/10 text-success',
}

// e.g. "case_study" -> "Case Study" for the format/hook badges.
const prettyKey = (k: string) => k.replace(/_/g, ' ').replace(/\b\w/g, (c) => c.toUpperCase())

/** Skipped editions: hidden from the queue, but one click from coming back. Collapsed by default so
 *  a skip still clears the list. Restoring returns the edition to `draft` — never approved — so it
 *  is an ordinary draft again, gated exactly like any other (auto-publish only if the account opted in). */
function SkippedEditions(
  { skipped, userTimezone, sessionToken, onRestored, onRestoreFailed }: {
    skipped: SkippedNewsletterEdition[]
    userTimezone: string
    sessionToken: string | null
    onRestored: (id: number) => void
    onRestoreFailed: (id: number) => void
  },
) {
  const qc = useQueryClient()
  const [open, setOpen] = useState(false)

  const restore = useMutation({
    mutationFn: (id: number) =>
      api.put('/user/newsletter-draft', { session_token: sessionToken, edition_id: id, action: 'restore' }),
    onSuccess: async (_res, id) => {
      await qc.invalidateQueries({ queryKey: ['newsletter-queue'] })
      onRestored(id)
    },
    onError: (_err, id) => onRestoreFailed(id),
  })

  if (skipped.length === 0) return null

  return (
    <section aria-label="Skipped editions" className="space-y-2">
      <button
        type="button"
        onClick={() => setOpen((o) => !o)}
        aria-expanded={open}
        className="min-h-[44px] text-base text-fg-muted hover:text-fg focus:outline-none focus-visible:ring-2 focus-visible:ring-accent rounded-control px-1 transition-colors"
      >
        <span aria-hidden="true">{open ? '▾' : '▸'} </span>Skipped ({skipped.length})
      </button>
      {open && (
        <div className="space-y-2">
          <p className="text-base text-fg-muted">
            Skipped editions are not published. Restore one to put it back in your drafts.
          </p>
          <ul className="space-y-2">
            {skipped.map((e) => (
              <li key={e.id} className="bg-raised rounded-panel border border-hairline p-3 flex items-center justify-between gap-3">
                <div className="min-w-0">
                  <span className="block text-xs text-fg-muted truncate">
                    <span className="font-mono" title="Edition id">#{e.id}</span>
                    {' · '}
                    {e.scheduled_for ? formatInTimezone(e.scheduled_for, userTimezone) : 'Unscheduled'}
                  </span>
                  <span className="block text-base text-fg truncate" title={e.title ?? undefined}>
                    {e.title || 'Untitled edition'}
                  </span>
                </div>
                <button
                  type="button"
                  onClick={() => restore.mutate(e.id)}
                  disabled={restore.isPending}
                  aria-label={`Restore ${e.title || `untitled edition #${e.id}`}`}
                  className="shrink-0 min-h-[44px] px-4 bg-accent/5 text-accent rounded-panel text-base font-semibold hover:bg-accent/10 focus:outline-none focus-visible:ring-2 focus-visible:ring-accent disabled:opacity-50 transition-colors"
                >
                  Restore
                </button>
              </li>
            ))}
          </ul>
        </div>
      )}
    </section>
  )
}

export default function NewsletterQueue(
  { userTimezone, timezoneResolved }: { userTimezone: string; timezoneResolved: boolean },
) {
  const { user, sessionToken } = useAuth()
  const qc = useQueryClient()
  const [selectedId, setSelectedId] = useState<number | null>(null)
  // Only the fields the user has changed, and the edition they belong to. Keyed by id so a
  // background refetch — or switching to another draft — can never apply an edit to the wrong one.
  const [edits, setEdits] = useState<{ id: number; patch: Partial<NewsletterEdition> } | null>(null)
  const [guidance, setGuidance] = useState('')
  // After a regenerate lands, force the editor to re-seed from the freshly fetched edition (same id,
  // new content) — the normal seed effect only fires when the selection is GONE.
  const [reseedId, setReseedId] = useState<number | null>(null)
  const [msg, setMsg] = useState<{ ok: boolean; text: string } | null>(null)
  // Set while an AI cover is being generated — the queue is polled until that edition has one.
  const [coverWaitId, setCoverWaitId] = useState<number | null>(null)
  // The cover URL that edition carried when generation started — the poll waits for a DIFFERENT one.
  const [coverWaitFrom, setCoverWaitFrom] = useState<string | null>(null)
  const coverFileRef = useRef<HTMLInputElement>(null)
  // After a restore, focus moves to the restored draft's heading (the Restore button is gone).
  const focusId = useRef<number | null>(null)
  const headingRef = useRef<HTMLHeadingElement>(null)

  const { data, isLoading, refetch } = useQuery({
    queryKey: ['newsletter-queue', sessionToken],
    queryFn: () =>
      api
        .get(`/user/newsletter-draft?session_token=${encodeURIComponent(sessionToken!)}`)
        .then((r) => r.data.detail as NewsletterDraft),
    enabled: !!sessionToken,
    staleTime: 30 * 1000,
  })

  const editions = data?.editions ?? []
  const skipped = data?.skipped_editions ?? []

  // The editor shows the selected edition — or the soonest one when the selection is gone (initial
  // load, or the draft was approved/skipped away) — with the user's own edits laid over it. Derived
  // at render, so nothing has to be seeded and a refetch cannot wipe an edit in progress.
  const selected = editions.find((e) => e.id === selectedId) ?? editions[0] ?? null
  const draftEdit: NewsletterEdition | null = selected
    ? { ...selected, ...(edits?.id === selected.id ? edits.patch : {}) }
    : null

  const setDe = (patch: Partial<NewsletterEdition>) =>
    setEdits((p) =>
      selected
        ? { id: selected.id, patch: { ...(p?.id === selected.id ? p.patch : {}), ...patch } }
        : p)

  // A cover the server has just re-decided is no longer something the editor may override: the
  // cover fields are written into the edits by `applyCover` for instant feedback, and a later
  // generation would otherwise keep painting the previous URL and the previous review status over
  // the row the API returns — a generated cover reading `approved` is exactly the claim
  // `_approved_cover_path` refuses to act on.
  const dropCoverEdits = (id: number) =>
    setEdits((p) => {
      if (p?.id !== id) return p
      const rest = { ...p.patch }
      delete rest.cover_image_url
      delete rest.cover_image_source
      delete rest.cover_image_status
      return Object.keys(rest).length > 0 ? { id, patch: rest } : null
    })

  const draftMutation = useMutation({
    mutationFn: (action: 'save' | 'approve' | 'skip') =>
      api.put('/user/newsletter-draft', {
        session_token: sessionToken,
        edition_id: draftEdit!.id,
        title: draftEdit!.title,
        subtitle: draftEdit!.subtitle,
        body: draftEdit!.body,
        scheduled_datetime: draftEdit!.scheduled_for || null,
        action,
      }),
    onSuccess: (_res, action) => {
      qc.invalidateQueries({ queryKey: ['newsletter-queue'] })
      // Approving/skipping removes the edition from the queue — move selection off it.
      if (action !== 'save') { setSelectedId(null); setEdits(null) }
      setMsg({ ok: true, text: action === 'skip' ? 'Skipped. You can restore it under Skipped.' : action === 'approve' ? 'Approved.' : 'Saved.' })
      setTimeout(() => setMsg(null), 3000)
    },
    onError: () => {
      setMsg({ ok: false, text: 'Could not save — try again.' })
      setTimeout(() => setMsg(null), 5000)
    },
  })

  const regenerateMutation = useMutation({
    mutationFn: () =>
      api.post('/user/newsletter-draft/regenerate', {
        session_token: sessionToken,
        edition_id: draftEdit!.id,
        guidance: guidance.trim() || null,
      }),
    onSuccess: () => {
      const id = draftEdit!.id
      setGuidance('')
      setReseedId(id)
      setMsg({ ok: true, text: 'Regenerating… this can take a minute.' })
      // The task is async — refetch a couple of times to pick up the rewritten draft, then drop the
      // local edits so the editor shows the rewritten content rather than the text it replaced.
      setTimeout(() => qc.invalidateQueries({ queryKey: ['newsletter-queue'] }), 6000)
      setTimeout(() => {
        qc.invalidateQueries({ queryKey: ['newsletter-queue'] })
        setEdits((p) => (p?.id === id ? null : p))
        setReseedId(null)
        setMsg({ ok: true, text: 'Regenerated draft updated below.' })
        setTimeout(() => setMsg(null), 3000)
      }, 15000)
    },
    onError: () => {
      setMsg({ ok: false, text: 'Could not start regeneration — try again.' })
      setTimeout(() => setMsg(null), 5000)
    },
  })

  type CoverDetail = Pick<NewsletterEdition, 'cover_image_url' | 'cover_image_source' | 'cover_image_status'>
  const applyCover = (d: CoverDetail) =>
    setDe({
      cover_image_url: d.cover_image_url ?? null,
      cover_image_source: d.cover_image_source ?? null,
      cover_image_status: d.cover_image_status ?? null,
    })
  const coverError = (e: unknown, fallback: string) => {
    const detail = (e as { response?: { data?: { detail?: string } } })?.response?.data?.detail
    setMsg({ ok: false, text: typeof detail === 'string' ? detail : fallback })
    setTimeout(() => setMsg(null), 6000)
  }

  const uploadCoverMutation = useMutation({
    mutationFn: (file: File) => {
      const form = new FormData()
      form.append('session_token', sessionToken!)
      form.append('edition_id', String(draftEdit!.id))
      form.append('file', file)
      return api.post('/user/newsletter-draft/cover', form)
    },
    onSuccess: async (res) => {
      const id = draftEdit!.id
      applyCover(res.data.detail as CoverDetail)
      setMsg({ ok: true, text: 'Cover uploaded.' })
      setTimeout(() => setMsg(null), 3000)
      // The override is instant feedback only — hand the cover back to the API row once the
      // refetch carries it, so a later generation is never painted over by this one.
      await qc.invalidateQueries({ queryKey: ['newsletter-queue'] })
      dropCoverEdits(id)
    },
    onError: (e) => coverError(e, 'Could not upload that image — try another file.'),
  })

  // Per-edition avatar choice for AI covers: Auto lets the guardrails + relevance classifier
  // decide; 'with'/'without' override just this generation (never the master avatar switch).
  const [coverAvatarChoice, setCoverAvatarChoice] = useState<'auto' | 'with' | 'without'>('auto')
  // Free-text direction for the IMAGE only (issue #1890) — separate from "Added Guidance" below,
  // which steers the article text and is never sent to cover generation.
  const [coverGuidance, setCoverGuidance] = useState('')

  const generateCoverMutation = useMutation({
    mutationFn: () =>
      api.post('/user/newsletter-draft/cover/generate', {
        session_token: sessionToken,
        edition_id: draftEdit!.id,
        use_avatar: coverAvatarChoice === 'auto' ? null : coverAvatarChoice === 'with',
        guidance: coverGuidance.trim() || null,
      }),
    onSuccess: () => {
      setCoverWaitId(draftEdit!.id)
      // What the edition showed BEFORE this run: re-generating over an existing cover is the
      // normal case, so "has a cover" would be true on the very first poll and we would call the
      // OLD image ready while the new one is still rendering.
      setCoverWaitFrom(draftEdit!.cover_image_url ?? null)
      setMsg({ ok: true, text: 'Generating a cover… this can take a few minutes.' })
    },
    onError: (e) => coverError(e, 'Could not start cover generation — try again.'),
  })

  const coverDecisionMutation = useMutation({
    mutationFn: (action: 'approve' | 'remove') =>
      api.post('/user/newsletter-draft/cover/decision', {
        session_token: sessionToken,
        edition_id: draftEdit!.id,
        action,
      }),
    onSuccess: async (res, action) => {
      const id = draftEdit!.id
      applyCover(res.data.detail as CoverDetail)
      setMsg({ ok: true, text: action === 'remove' ? 'Cover removed.' : 'Cover approved.' })
      setTimeout(() => setMsg(null), 3000)
      await qc.invalidateQueries({ queryKey: ['newsletter-queue'] })
      dropCoverEdits(id)
    },
    onError: (e) => coverError(e, 'Could not update the cover — try again.'),
  })

  // Cover generation is an async task, so poll the queue until the edition carries a NEW cover —
  // one whose URL differs from whatever it had when generation started. The poll is BOUNDED: a
  // generation that failed (or was rejected by the cover gate) never lands a cover, and an
  // unbounded poll would leave the whole panel disabled forever.
  //
  // The bound has to clear the backend's own worst case, not just the common one (issue #1806).
  // Replicate/FLUX renders are bounded at REPLICATE_TIMEOUT_SECONDS (300s) but retried up to 2
  // attempts (docs/image-stack.md), so ONE render can itself take up to 600s — and the vision
  // quality gate can run a full render (including that retry) up to IMAGE_GATE_MAX_ATTEMPTS (2)
  // times. Worst case is therefore ~2 x 600s = 1200s, not the 600s a single doubled attempt would
  // suggest. At the old 120s budget (12 x 10s), and still at a 360s budget, the button silently
  // reverted to idle — showing "working" then never updating — well before a legitimate render
  // (especially one that needed a gate repair round) had a chance to land.
  const COVER_POLL_LIMIT = 120
  useEffect(() => {
    if (coverWaitId == null) return
    let cancelled = false
    let timer: ReturnType<typeof setTimeout>
    let tries = 0

    const stop = () => {
      setCoverWaitId(null)
      setCoverWaitFrom(null)
    }
    const step = async () => {
      if (cancelled) return
      const res = await refetch()
      if (cancelled) return
      const fresh = res.data?.editions.find((e) => e.id === coverWaitId)
      if (fresh?.cover_image_url && fresh.cover_image_url !== coverWaitFrom) {
        dropCoverEdits(coverWaitId)
        stop()
        setMsg({ ok: true, text: 'Cover ready — review it below and approve to publish it.' })
        setTimeout(() => setMsg(null), 5000)
        return
      }
      if (++tries >= COVER_POLL_LIMIT) {
        stop()
        setMsg({
          ok: false,
          text: 'No cover came back yet — it may still land in a bit; reopen this edition to check, or try generating again.',
        })
        setTimeout(() => setMsg(null), 8000)
        return
      }
      timer = setTimeout(step, 10000)
    }

    timer = setTimeout(step, 10000)
    return () => { cancelled = true; clearTimeout(timer) }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [coverWaitId, coverWaitFrom])

  // Runs after every render on purpose: the restored draft only appears once the refetch lands.
  useEffect(() => {
    if (focusId.current != null && draftEdit?.id === focusId.current) {
      headingRef.current?.focus()
      focusId.current = null
    }
  })

  const coverBusy =
    uploadCoverMutation.isPending || generateCoverMutation.isPending ||
    coverDecisionMutation.isPending || coverWaitId != null
  const regenerating = regenerateMutation.isPending || reseedId != null
  const busy = draftMutation.isPending || regenerating

  function selectEdition(e: NewsletterEdition) {
    setSelectedId(e.id)
  }

  if (isLoading) return <p className="text-fg-muted text-sm">Loading drafts…</p>

  // What a restored draft does at its slot depends on the account's own setting (issue #1135), so
  // the confirmation reports it rather than reassuring: an opted-in account still auto-publishes it.
  const restoredText = data?.auto_publish_newsletters
    ? 'Restored to your drafts. It will auto-publish at its slot unless you skip it again.'
    : 'Restored to your drafts. It publishes only once you approve it.'
  const skippedSection = (
    <SkippedEditions skipped={skipped} userTimezone={userTimezone} sessionToken={sessionToken}
      onRestored={(id) => {
        // The restored edition returns to the queue as a draft — open it and move focus there, since
        // the Restore button that had it is gone.
        setSelectedId(id)
        setEdits(null)
        focusId.current = id
        setMsg({ ok: true, text: restoredText })
        setTimeout(() => setMsg(null), 8000)
      }}
      onRestoreFailed={(id) => {
        // Name the edition: the message sits above the queue, far from the row whose button was pressed.
        const title = skipped.find((s) => s.id === id)?.title
        const which = title ? `“${title}”` : `untitled edition #${id}`
        setMsg({ ok: false, text: `Could not restore ${which} — refresh and try again.` })
        setTimeout(() => setMsg(null), 6000)
      }} />
  )
  // ONE live region, mounted in every branch below at the same spot so it exists before its text
  // does (a region inserted together with its text is often not announced), and sticky so a message
  // is still in view when the editor has scrolled.
  const status = (
    <div role="status" className="sticky top-2 z-10">
      {msg && (
        <p className={`text-sm font-medium bg-raised border border-hairline rounded-panel shadow-panel px-3 py-2 ${msg.ok ? 'text-success' : 'text-danger'}`}>
          {msg.text}
        </p>
      )}
    </div>
  )

  if (editions.length === 0) {
    return (
      <div className="space-y-3">
        {status}
        <div className="flex flex-col items-center text-center py-12 px-4 bg-raised rounded-panel border border-hairline">
          <div className="text-4xl mb-4">📰</div>
          <p className="text-fg-muted text-sm mb-2 max-w-sm">No newsletter drafts queued yet.</p>
          <p className="text-fg-muted text-xs max-w-sm">
            Enable your newsletter and set how many drafts to keep ready on the Account page — drafts will
            appear here for you to review, edit and approve.
          </p>
        </div>
        {skippedSection}
      </div>
    )
  }

  return (
    <div className="space-y-3">
    {status}
    <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
      {/* Queue list */}
      <div className="space-y-3">
        {data?.next_publish && (
          <p className="text-xs text-fg-muted">
            Next auto-generated slot: {formatInTimezone(data.next_publish, userTimezone)}
          </p>
        )}
        {editions.map((e) => (
          <div
            key={e.id}
            onClick={() => selectEdition(e)}
            className={`bg-raised rounded-panel border p-4 cursor-pointer hover:border-accent/50 transition-colors ${
              selectedId === e.id ? 'border-accent ring-1 ring-accent' : 'border-hairline'
            }`}
          >
            <div className="flex items-center justify-between mb-1 gap-2">
              {/* The id is how audits, PRs and decision comments name an edition ("edition 14"),
                  so it has to be readable here or those instructions cannot be acted on (#2206). */}
              <span className="text-xs text-fg-muted truncate">
                <span className="font-mono text-fg-muted" title="Edition id">#{e.id}</span>
                {' · '}
                {e.scheduled_for ? formatInTimezone(e.scheduled_for, userTimezone) : 'Unscheduled'}
              </span>
              <span className={`px-2 py-0.5 rounded-full text-xs font-medium ${STATUS_COLORS[e.status] ?? 'bg-page text-fg-muted'}`}>
                {e.status.toUpperCase()}
              </span>
            </div>
            <p className="text-sm font-medium text-fg truncate">{e.title || 'Untitled edition'}</p>
            {e.subtitle && <p className="text-xs text-fg-muted line-clamp-1">{e.subtitle}</p>}
            {/* A pending cover is only approvable inside the editor below, so the LIST has to say
                it exists (issue #1432) — every edition in production shipped cover-less because
                nothing outside the open editor ever mentioned the cover was waiting. The
                "publishes without it" half is conditional (issue #1135): a draft on an opted-out
                account does not reach its slot at all, so that clause would be a false
                reassurance on the very row it is asking the author to open. */}
            {e.cover_image_status === 'pending_review' && (
              <p className="mt-1.5 text-xs font-medium text-warning">
                {e.status === 'approved' || data?.auto_publish_newsletters
                  ? '🖼️ Cover needs your approval — publishes without it otherwise'
                  : '🖼️ Cover needs your approval — approve it along with the edition'}
              </p>
            )}
            {(e.format || e.hook_style) && (
              <div className="flex flex-wrap gap-1 mt-1.5">
                {e.format && (
                  <span className="px-1.5 py-0.5 rounded-control bg-accent/5 text-accent text-xs font-medium">
                    {prettyKey(e.format)}
                  </span>
                )}
                {e.hook_style && (
                  <span className="px-1.5 py-0.5 rounded-control bg-accent/5 text-accent text-xs font-medium">
                    {prettyKey(e.hook_style)} hook
                  </span>
                )}
              </div>
            )}
          </div>
        ))}
        {skippedSection}
      </div>

      {/* Editor + preview */}
      {draftEdit && (
        <div className="sticky top-4 self-start space-y-4 max-h-[calc(100vh-2rem)] overflow-y-auto">
          <div className="bg-raised rounded-panel border border-hairline shadow-panel p-5 space-y-3">
            <div>
              <h3 ref={headingRef} tabIndex={-1} className="mb-1 text-sm font-semibold text-fg focus:outline-none">
                Review draft{' '}
                <span className="font-mono font-normal text-fg-muted" title="Edition id">#{draftEdit.id}</span>
              </h3>
              {/* What happens at the slot depends on the account's own setting (issue #1135), so
                  this reports it rather than asserting one universal truth. An APPROVED edition
                  publishes either way — the toggle only decides whether an untouched draft does. */}
              {draftEdit.scheduled_for && (
                <p className="text-xs text-fg-muted">
                  {draftEdit.status === 'approved' || data?.auto_publish_newsletters
                    ? `Auto-publishes ${formatInTimezone(draftEdit.scheduled_for, userTimezone)} unless you skip it.`
                    : `Scheduled for ${formatInTimezone(draftEdit.scheduled_for, userTimezone)} — it publishes only once you approve it.`}
                </p>
              )}
            </div>
            <div>
              <label className="block text-sm font-medium text-fg mb-1">Title</label>
              <input type="text" value={draftEdit.title || ''} onChange={(e) => setDe({ title: e.target.value })}
                className="w-full border border-field rounded-control px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-accent" />
            </div>
            <div>
              <label className="block text-sm font-medium text-fg mb-1">Subtitle</label>
              <input type="text" value={draftEdit.subtitle || ''} onChange={(e) => setDe({ subtitle: e.target.value })}
                className="w-full border border-field rounded-control px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-accent" />
            </div>
            <div>
              <label className="block text-sm font-medium text-fg mb-1">Body</label>
              <textarea value={draftEdit.body || ''} onChange={(e) => setDe({ body: e.target.value })} rows={10}
                {...maskProps('w-full border border-field rounded-panel px-3 py-2 text-sm font-mono focus:outline-none focus:ring-2 focus:ring-accent')} />
            </div>
            <div>
              <label className="block text-sm font-medium text-fg mb-1">
                Publish date &amp; time{' '}
                <span className="font-normal text-fg-muted">
                  ({timezoneResolved ? userTimezone : 'loading your timezone…'})
                </span>
              </label>
              {/* Locked until the user's own zone has loaded — converting the typed wall clock
                  against the browser's guess would store an instant hours off (issue #774). */}
              <input
                type="datetime-local"
                value={timezoneResolved ? toZonedInputValue(draftEdit.scheduled_for, userTimezone) : ''}
                disabled={!timezoneResolved}
                onChange={(e) =>
                  setDe({ scheduled_for: zonedInputToUtcIso(e.target.value, userTimezone) ?? draftEdit.scheduled_for })
                }
                className="w-full border border-field rounded-control px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-accent disabled:bg-page"
              />
            </div>

            {/* Cover image (issue #893): upload your own, or generate one. A generated cover is
                NOT published until it's approved here — it's a public brand asset. */}
            <div className="border-t border-hairline pt-3 space-y-2">
              <div className="flex items-center justify-between">
                <label className="block text-sm font-medium text-fg">Cover image</label>
                {draftEdit.cover_image_url && (
                  <span
                    className={`px-2 py-0.5 rounded-full text-xs font-medium ${
                      draftEdit.cover_image_status === 'approved'
                        ? 'bg-success/10 text-success'
                        : 'bg-warning/10 text-warning'
                    }`}
                  >
                    {draftEdit.cover_image_status === 'approved' ? 'PUBLISHES WITH THIS EDITION' : 'NEEDS YOUR APPROVAL'}
                  </span>
                )}
              </div>
              {draftEdit.cover_image_url ? (
                <>
                  <img src={draftEdit.cover_image_url} alt="Newsletter cover"
                    className="w-full rounded-panel border border-hairline object-cover" />
                  {/* The consequence clause depends on the account's own publish gate (#1135):
                      for an opted-out draft the edition does NOT reach its slot at all, so
                      promising it "publishes on time" is the reassurance that stops the author
                      acting on the thing this box exists to make them act on. */}
                  {draftEdit.cover_image_status !== 'approved' && (
                    <p className="text-xs text-warning bg-warning/5 border border-warning/25 rounded-panel px-3 py-2">
                      A generated cover is a public brand asset, so it only goes out once you
                      approve it here.{' '}
                      {draftEdit.status === 'approved' || data?.auto_publish_newsletters
                        ? <>If this edition reaches its slot unapproved, it publishes on time <strong>without a cover</strong>.</>
                        : <>This edition also waits on your approval, so approve both in one visit — otherwise it goes out <strong>without a cover</strong> whenever you do.</>}
                    </p>
                  )}
                </>
              ) : (
                <p className="text-xs text-fg-muted">
                  No cover yet. Editions publish fine without one — a cover just makes the article
                  stand out in the feed and in subscriber email.
                </p>
              )}
              <input ref={coverFileRef} type="file" accept="image/png,image/jpeg,image/webp"
                className="hidden"
                onChange={(e) => {
                  const file = e.target.files?.[0]
                  if (file) uploadCoverMutation.mutate(file)
                  e.target.value = ''  // let the same file be re-picked after a rejection
                }} />
              <div>
                <label htmlFor="cover-guidance" className="block text-xs text-fg-muted mb-1">
                  Image guidance <span className="text-fg-muted">(optional — for the cover image, not the article text)</span>
                </label>
                <textarea id="cover-guidance" value={coverGuidance}
                  onChange={(e) => setCoverGuidance(e.target.value)} rows={2}
                  placeholder="Describe what the cover should show or avoid (e.g. brighter colors, no text, a specific scene). Leave blank for the AI's own take."
                  disabled={busy || coverBusy}
                  className="w-full border border-field rounded-control px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-accent disabled:opacity-50" />
              </div>
              <div className="grid grid-cols-2 gap-2">
                <button type="button" onClick={() => coverFileRef.current?.click()} disabled={busy || coverBusy}
                  className="bg-page text-fg py-2 rounded-panel text-sm font-semibold hover:bg-hairline disabled:opacity-50 transition-colors">
                  {uploadCoverMutation.isPending ? 'Uploading…' : 'Upload image'}
                </button>
                <button type="button" onClick={() => generateCoverMutation.mutate()} disabled={busy || coverBusy}
                  className="bg-accent/5 text-accent py-2 rounded-panel text-sm font-semibold hover:bg-accent/10 disabled:opacity-50 transition-colors">
                  {coverWaitId != null ? 'Generating…' : 'Generate with AI'}
                </button>
              </div>
              <div className="flex items-center gap-2">
                <label htmlFor="cover-avatar-choice" className="text-xs text-fg-muted">
                  My avatar in AI covers
                </label>
                <select id="cover-avatar-choice" value={coverAvatarChoice}
                  onChange={(e) => setCoverAvatarChoice(e.target.value as 'auto' | 'with' | 'without')}
                  disabled={busy || coverBusy}
                  className="text-xs border border-field rounded-control px-2 py-1 text-fg bg-raised">
                  <option value="auto">Auto — when the edition is about me</option>
                  <option value="with">Include me</option>
                  <option value="without">Never in this cover</option>
                </select>
              </div>
              {draftEdit.cover_image_url && (
                <div className="grid grid-cols-2 gap-2">
                  {draftEdit.cover_image_status !== 'approved' && (
                    <button type="button" onClick={() => coverDecisionMutation.mutate('approve')}
                      disabled={busy || coverBusy}
                      className="bg-accent text-on-accent py-2 rounded-panel text-sm font-semibold hover:bg-accent/90 disabled:opacity-50 transition-colors">
                      Approve cover
                    </button>
                  )}
                  <button type="button" onClick={() => coverDecisionMutation.mutate('remove')}
                    disabled={busy || coverBusy}
                    className={`text-fg-muted py-2 rounded-panel text-sm font-semibold bg-page hover:bg-hairline disabled:opacity-50 transition-colors ${
                      draftEdit.cover_image_status === 'approved' ? 'col-span-2' : ''
                    }`}>
                    Remove cover
                  </button>
                </div>
              )}
            </div>

            {/* Re-generate: the prominent action. Optional guidance steers the rewrite; empty guidance
                lets the AI pick a fresh, distinct take. */}
            <div className="border-t border-hairline pt-3 space-y-2">
              <label className="block text-sm font-medium text-fg mb-1">
                Added Guidance for article text <span className="font-normal text-fg-muted">(optional)</span>
              </label>
              <textarea value={guidance} onChange={(e) => setGuidance(e.target.value)} rows={2}
                placeholder="What should change and why? You can name a format (e.g. case study, listicle, contrarian). Leave blank for a fresh, distinct take. To guide the cover image instead, use Image guidance above."
                disabled={busy}
                className="w-full border border-field rounded-control px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-accent disabled:opacity-50" />
              <button type="button" onClick={() => regenerateMutation.mutate()} disabled={busy}
                className="w-full bg-accent text-white py-2 rounded-panel text-sm font-semibold hover:bg-accent/90 disabled:opacity-50 transition-colors">
                {regenerating ? 'Regenerating…' : 'Re-generate'}
              </button>
            </div>

            {/* Two separate approvals with near-identical names: this one schedules the EDITION,
                "Approve cover" above releases the image. Say so, or the big blue button reads as
                approving everything on the screen (issue #1432). */}
            {draftEdit.cover_image_url && draftEdit.cover_image_status !== 'approved' && (
              <p className="text-xs text-warning">
                Heads up: this schedules the edition only — the cover above still needs
                <strong> Approve cover</strong>.
              </p>
            )}
            <div className="grid grid-cols-2 gap-2">
              <button type="button" onClick={() => draftMutation.mutate('save')} disabled={busy}
                className="bg-page text-fg py-2 rounded-panel text-sm font-semibold hover:bg-hairline disabled:opacity-50 transition-colors">
                Save Draft
              </button>
              <button type="button" onClick={() => draftMutation.mutate('approve')} disabled={busy}
                className="bg-accent text-white py-2 rounded-panel text-sm font-semibold hover:bg-accent/90 focus-visible:outline-accent! disabled:opacity-50 transition-colors">
                Approve &amp; Schedule
              </button>
            </div>
            {/* Skip stays as a smaller secondary action — not publishing an edition is still useful. */}
            <button type="button" onClick={() => draftMutation.mutate('skip')} disabled={busy}
              className="w-full text-xs text-fg-muted hover:text-fg-muted disabled:opacity-50 transition-colors">
              Skip this edition
            </button>
          </div>

          <NewsletterArticlePreview
            title={draftEdit.title}
            subtitle={draftEdit.subtitle}
            body={draftEdit.body}
            author={(user?.email ?? 'You').split('@')[0]}
          />
        </div>
      )}
    </div>
    </div>
  )
}
