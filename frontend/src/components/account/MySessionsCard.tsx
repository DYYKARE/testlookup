/**
 * MySessionsCard — "Where you're signed in" on Settings › Profile.
 *
 * Each sign-in is a session the server remembers (when it began, when it was last used, the address and browser it
 * was opened from). The card lists them and ends one: that device cannot refresh again and signs in anew, while the
 * others stay signed in.
 *
 *   - Nothing is requested until the reader asks ("Show my sessions"): the profile page's own reads stay as they were.
 *   - Ending a session asks once, in place; no modal and no native confirm dialog.
 *   - The server does not say which entry is this browser, so none is marked. Ending this browser's own session
 *     leaves it signed in until its current access token runs out, a few minutes at most.
 */
import { useState } from 'react'
import { MonitorSmartphone } from 'lucide-react'
import toast from 'react-hot-toast'

import InlineConfirm from '@/components/ui/inPage/InlineConfirm'
import LoadingSpinner from '@/components/ui/LoadingSpinner'
import { PANEL_TITLE_CLASS } from '@/components/ui/PanelHeader'
import { api } from '@/services/api'
import {
  deviceLabel,
  SESSION_END_FAILED,
  SESSIONS_BODY,
  SESSIONS_LOAD_FAILED,
  SESSIONS_NONE,
  SESSIONS_SHOW,
  SESSIONS_TITLE,
  type SignInSession,
  when,
} from './mySessionsModel'

export default function MySessionsCard() {
  const [sessions, setSessions] = useState<SignInSession[] | null>(null)
  const [loading, setLoading] = useState(false)
  const [failed, setFailed] = useState(false)
  const [confirming, setConfirming] = useState<string | null>(null)
  const [ending, setEnding] = useState<string | null>(null)

  const load = async () => {
    setLoading(true)
    setFailed(false)
    try {
      const res = await api.get<SignInSession[]>('/api/v1/auth/sessions')
      setSessions(res.data)
    } catch {
      setFailed(true)
    } finally {
      setLoading(false)
    }
  }

  const end = async (id: string) => {
    setEnding(id)
    try {
      await api.delete(`/api/v1/auth/sessions/${id}`)
      setSessions(current => (current ?? []).filter(session => session.id !== id))
      toast.success('Session ended')
    } catch {
      toast.error(SESSION_END_FAILED)
    } finally {
      setEnding(null)
      setConfirming(null)
    }
  }

  return (
    <section className="card flex flex-col gap-3" data-testid="my-sessions">
      <h2 className={`${PANEL_TITLE_CLASS} flex items-center gap-2`}>
        <MonitorSmartphone className="h-4 w-4 text-[var(--color-text-muted)]" />
        {SESSIONS_TITLE}
      </h2>
      <p className="text-sm text-[var(--color-text-muted)]">{SESSIONS_BODY}</p>

      {sessions === null && (
        <div>
          <button type="button" className="btn-secondary inline-flex items-center gap-1.5" onClick={load} disabled={loading}>
            {loading && <LoadingSpinner size="sm" />}
            {SESSIONS_SHOW}
          </button>
        </div>
      )}
      {failed && (
        <p role="alert" className="text-sm text-[var(--ui-danger-ink)]">
          {SESSIONS_LOAD_FAILED}
        </p>
      )}

      {sessions !== null && sessions.length === 0 && (
        <p className="text-sm text-[var(--color-text-muted)]">{SESSIONS_NONE}</p>
      )}
      {sessions !== null && sessions.length > 0 && (
        <ul className="flex flex-col divide-y divide-[var(--color-border)]" aria-label="Your sessions">
          {sessions.map(session => (
            <li key={session.id} className="flex flex-wrap items-center justify-between gap-3 py-3">
              <div className="min-w-0">
                <p className="text-sm text-[var(--color-text)] break-words">{deviceLabel(session.user_agent)}</p>
                <p className="text-xs text-[var(--color-text-muted)]">
                  {session.client_address ?? 'Address not recorded'} · signed in {when(session.started_at)} · last used{' '}
                  {when(session.last_used_at)}
                </p>
              </div>
              {confirming === session.id ? (
                <InlineConfirm
                  message="End this session? That device will have to sign in again."
                  confirmLabel="End session"
                  cancelLabel="Keep"
                  tone="danger"
                  busy={ending === session.id}
                  onConfirm={() => end(session.id)}
                  onCancel={() => setConfirming(null)}
                />
              ) : (
                <button type="button" className="btn-secondary" onClick={() => setConfirming(session.id)}>
                  Sign out
                </button>
              )}
            </li>
          ))}
        </ul>
      )}
    </section>
  )
}
