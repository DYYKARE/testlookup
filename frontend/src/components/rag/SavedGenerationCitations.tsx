import { useId, useState } from 'react'
import useSWR from 'swr'
import { ragService } from '@/services/ragGenerationService'

export default function SavedGenerationCitations({ caseId }: { caseId: string }) {
  const [expanded, setExpanded] = useState(false)
  const citationsId = useId()
  const { data, error, isValidating } = useSWR(
    expanded ? ['case-generation-citations', caseId] : null,
    () => ragService.getCaseCitations(caseId),
    { dedupingInterval: 0, shouldRetryOnError: false },
  )

  return (
    <section className="space-y-2" aria-label="Generation evidence">
      <button
        type="button"
        className="btn-secondary text-sm"
        aria-expanded={expanded}
        aria-controls={citationsId}
        onClick={() => setExpanded(value => !value)}
      >
        Saved citations
      </button>
      <div id={citationsId} hidden={!expanded}>
        {expanded && (
          <>
            {isValidating && <p role="status" className="text-sm">Loading citations…</p>}
            {!isValidating && error && <p role="alert" className="text-sm">Saved citations are unavailable.</p>}
            {!isValidating && !error && data && (
              data.length === 0 ? (
                <p className="text-sm text-[var(--color-text-muted)]">This case has no saved citations.</p>
              ) : (
                <>
                  <p className="mb-2 text-sm text-[var(--color-text-muted)]">
                    These excerpts were saved at generation time. Check the current source before relying on them.
                  </p>
                  <ul className="space-y-2 text-sm">
                    {data.map(citation => (
                      <li
                        key={citation.chunk_vector_id}
                        className="rounded border border-[var(--color-border)] p-2 break-words"
                      >
                        <p className="font-medium">{citation.section_heading || 'Source excerpt'}</p>
                        {citation.is_stale && <p className="text-[var(--ui-warning)]">Source evidence is stale. Recheck before review.</p>}
                        {citation.chunk_text_preview && <p>{citation.chunk_text_preview}</p>}
                      </li>
                    ))}
                  </ul>
                </>
              )
            )}
          </>
        )}
      </div>
    </section>
  )
}
