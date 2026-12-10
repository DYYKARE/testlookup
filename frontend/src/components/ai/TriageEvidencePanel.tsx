import { useEffect, useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import { aiService } from '@/services/aiService'
import type { TriageEvidence } from '@/types/ai'
import { formatDateTime } from '@/utils/formatters'

const HISTORY_MESSAGES: Record<TriageEvidence['history_status'], string> = {
  available: 'Review the retained sources before acting.',
  insufficient: 'No retained classification history is available for this test.',
  conflicting: 'Recorded classifications differ. Review the sources before drawing a conclusion.',
  unavailable: 'Classification history is temporarily unavailable. The current result is shown below.',
}

/** Access to the test was refused or the test is gone: nothing loaded earlier may stay on screen. */
function accessWithdrawn(error: unknown) {
  const status = (error as { response?: { status?: number } } | null)?.response?.status
  return status === 401 || status === 403 || status === 404
}

function categoryLabel(category: string) {
  return category.replace(/_/g, ' ').toLowerCase()
}

export default function TriageEvidencePanel({ testCaseId }: { testCaseId: string }) {
  const [evidence, setEvidence] = useState<TriageEvidence | null>(null)
  const [loading, setLoading] = useState(false)
  const [failed, setFailed] = useState(false)
  const [loadedAt, setLoadedAt] = useState<string | null>(null)
  const request = useRef<AbortController | null>(null)

  useEffect(() => () => request.current?.abort(), [])

  async function loadEvidence() {
    if (request.current) return
    const controller = new AbortController()
    request.current = controller
    setFailed(false)
    setLoading(true)
    try {
      const data = await aiService.getTriageEvidence(testCaseId, controller.signal)
      if (!controller.signal.aborted) {
        setEvidence(data)
        setLoadedAt(new Date().toISOString())
      }
    } catch (error) {
      if (!controller.signal.aborted) {
        // A failed refresh keeps the stored evidence already on screen, unless
        // the server refused the read: then it is no longer this reader's to see.
        if (accessWithdrawn(error)) {
          setEvidence(null)
          setLoadedAt(null)
        }
        setFailed(true)
      }
    } finally {
      request.current = null
      if (!controller.signal.aborted) setLoading(false)
    }
  }

  return (
    <section className="card space-y-3" aria-label="Triage evidence">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h3 className="text-sm font-semibold">Triage evidence</h3>
        <button type="button" className="btn-secondary text-sm" onClick={loadEvidence} disabled={loading}>
          {loading ? 'Loading evidence…' : evidence || failed ? 'Refresh evidence' : 'Review evidence'}
        </button>
      </div>
      {failed && (
        <p role="alert" className="text-sm text-[var(--color-text-secondary)]">
          {evidence && loadedAt
            ? <>Unable to refresh triage evidence. Showing the evidence loaded at <time dateTime={loadedAt}>{formatDateTime(loadedAt)}</time>.</>
            : 'Unable to load triage evidence. Review the current test result or try again.'}
        </p>
      )}
      {evidence && (
        <div className="space-y-3 text-sm text-[var(--color-text-secondary)]">
          <p role="status">{HISTORY_MESSAGES[evidence.history_status]}</p>
          <div>
            <p className="font-medium">Current result</p>
            <p>Build {evidence.build_number} · {evidence.status.toLowerCase()}</p>
            {evidence.current_category && (
              <p>
                Recorded classification: {categoryLabel(evidence.current_category)}
                {' '}({evidence.classification_source ?? 'source unknown'})
              </p>
            )}
          </div>
          {evidence.sources.length > 0 && (
            <div>
              <p className="font-medium">Retained sources</p>
              <ul className="mt-1 space-y-2">
                {evidence.sources.map(source => (
                  <li key={source.source_id}>
                    <p>
                      {source.kind === 'human_correction' ? 'Human correction' : 'Prior analysis'}
                      {' · '}{categoryLabel(source.category)}{' · '}
                      <time dateTime={source.recorded_at}>{formatDateTime(source.recorded_at)}</time>
                    </p>
                    <Link
                      to={`/runs/${source.run_id}/tests/${source.test_case_id}`}
                      className="text-[var(--color-accent)] hover:underline"
                    >
                      Open result from build {source.build_number}
                    </Link>
                  </li>
                ))}
              </ul>
            </div>
          )}
        </div>
      )}
    </section>
  )
}
