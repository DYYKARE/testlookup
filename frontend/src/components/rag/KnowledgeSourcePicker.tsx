import { Check, Database, ExternalLink, FileText, Loader2, RefreshCw } from 'lucide-react'
import { clsx } from 'clsx'
import type { KnowledgeSource } from '@/types/rag-generation'

const SOURCE_ICONS: Record<string, typeof Database> = {
  jira_issue: ExternalLink,
  jira_epic: ExternalLink,
  confluence_page: FileText,
  uploaded_document: FileText,
  internal_url: ExternalLink,
  external_url: ExternalLink,
}

const SYNC_COLORS: Record<string, string> = {
  synced: 'text-[var(--status-passed)]',
  pending: 'text-[var(--status-broken)]',
  syncing: 'text-[var(--color-accent)]',
  failed: 'text-[var(--status-failed)]',
}

interface Props {
  sources: KnowledgeSource[]
  selectedIds: string[]
  onToggle: (id: string) => void
  onSync: (id: string) => void
  loading?: boolean
  disabled?: boolean
}

export default function KnowledgeSourcePicker({ sources, selectedIds, onToggle, onSync, loading, disabled }: Props) {
  if (loading) {
    return (
      <div className="flex items-center gap-2 text-sm text-[var(--color-text-muted)] py-4">
        <Loader2 className="h-4 w-4 animate-spin" />
        Loading knowledge sources...
      </div>
    )
  }

  if (!sources.length) {
    return (
      <div className="text-sm text-[var(--color-text-muted)] py-4">
        No knowledge sources registered for this project. A QA engineer adds them through the knowledge-sources API.
      </div>
    )
  }

  return (
    <div className="space-y-1.5">
      <p className="text-xs font-medium text-[var(--color-text-muted)] uppercase tracking-wider mb-2">
        Select Knowledge Sources
      </p>
      {sources.filter(s => !s.is_archived).map(source => {
        const Icon = SOURCE_ICONS[source.source_type] || Database
        const isSelected = selectedIds.includes(source.id)
        const syncColor = SYNC_COLORS[source.sync_status] || 'text-[var(--color-text-faint)]'

        return (
          <div
            key={source.id}
            className={clsx(
              'flex items-center gap-3 px-3 py-2 rounded-lg border transition-colors',
              isSelected
                ? 'border-[var(--color-accent)]/50 bg-[var(--color-accent-muted)]/10'
                : 'border-[var(--color-border)] hover:border-[var(--color-border-light)]',
            )}
          >
            <button
              type="button"
              className="flex flex-1 min-w-0 items-center gap-3 text-left disabled:opacity-60"
              aria-pressed={isSelected}
              onClick={() => onToggle(source.id)}
              disabled={disabled}
            >
              <span className={clsx(
                'h-5 w-5 rounded border flex items-center justify-center flex-shrink-0',
                isSelected ? 'bg-[var(--color-accent-muted)] border-[var(--color-accent)]' : 'border-[var(--color-border)]',
              )} aria-hidden="true">
                {/* W29a UIX-13: info ink stays legible against the selected tint. */}
                {isSelected && <Check className="h-3 w-3 text-[var(--ui-info-ink)]" />}
              </span>
              <Icon className="h-4 w-4 text-[var(--color-text-muted)] flex-shrink-0" aria-hidden="true" />
              <span className="flex-1 min-w-0">
                <span className="block text-sm text-[var(--color-text)] truncate">{source.title}</span>
                <span className="block text-xs text-[var(--color-text-faint)] truncate">{source.source_type.replace('_', ' ')}</span>
              </span>
            </button>
            <span className={clsx('text-xs', syncColor)}>{source.sync_status}</span>
            {source.sync_status !== 'syncing' && (
              <button
                type="button"
                onClick={() => onSync(source.id)}
                disabled={disabled}
                className="p-1 rounded hover:bg-[var(--color-bg-secondary)] transition-colors"
                title="Sync source"
              >
                <RefreshCw className="h-3 w-3 text-[var(--color-text-muted)]" />
              </button>
            )}
          </div>
        )
      })}
    </div>
  )
}
