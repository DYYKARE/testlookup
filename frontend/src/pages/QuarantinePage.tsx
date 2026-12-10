import { useMemo, useState, type ReactNode } from 'react'
import { Link } from 'react-router-dom'
import {
  AlertTriangle,
  ArrowUpCircle,
  Bug,
  Check,
  ExternalLink,
  FileText,
  RotateCcw,
  X,
} from 'lucide-react'
import toast from 'react-hot-toast'
import CreateJiraIssueModal, { jiraUnavailableCopy } from '@/components/defects/CreateJiraIssueModal'
import { useAIConfig } from '@/hooks/useAIConfig'
import LoadingSpinner from '@/components/ui/LoadingSpinner'
import EmptyState from '@/components/ui/EmptyState'
import { InlineRowSection } from '@/components/ui/inPage/InlineRowSection'
import { useInlineSlot } from '@/components/ui/inPage/useInlineSlot'
import { openHelp } from '@/store/helpStore'
import { usePermissions } from '@/hooks/usePermissions'
import { useSlotCloser } from '@/hooks/useSlotCloser'
import { useQuarantineList, useQuarantineStats } from '@/hooks/useFlakyQuarantine'
import { useQuarantinePolicy } from '@/hooks/useQuarantinePolicy'
import {
  flakyQuarantineService,
  type FlakyQuarantineRead,
  type QuarantineStatus,
} from '@/services/flakyQuarantineService'
import { parseQuarantinePolicy } from '@/services/quarantinePolicyService'
import { extractErrorMessage } from '@/services/apiErrors'
import { formatDay } from '@/utils/formatters'
import { isSafeExternalUrl } from '@/utils/safeUrl'
import {
  QUARANTINE_VIEW_STATUSES,
  overCapText,
  quarantineCounts,
  slaDueText,
  type QuarantineView,
} from './flaky/flakyModel'

export type { QuarantineView } from './flaky/flakyModel'

/** The help topic's section on quarantine: the one place the workflow is explained. */
function HowQuarantineWorks() {
  return (
    <button
      type="button"
      onClick={() => openHelp('flaky', 'quarantine-is-a-recommendation-not-an-action')}
      className="text-xs text-[var(--color-accent)] hover:underline"
    >
      How flaky tests are detected and quarantined
    </button>
  )
}

/**
 * One view of the quarantine requests — a table with the row actions of that
 * state (Approve / Reject, Promote out / Release, File Jira). Used by Flaky
 * tests (Proposed · Quarantined · History) and by Inbox › Approvals (the
 * proposals). `primary` marks it as the page's primary content.
 *
 * Non-QA_LEAD users still see the tables (the underlying data is not secret)
 * but every decision button is hidden.
 */
export function QuarantineBody({
  view,
  projectId,
  primary = false,
}: {
  view: QuarantineView
  projectId: string | null
  primary?: boolean
}) {
  const { canAccessManagement: hasQaLeadAccess, isQaEngineer } = usePermissions()
  // US-6.1: the quarantine row being filed to Jira, its prefilled form UNDER that row (W27 PAN-04:
  // `${row.id}:jira`, one per table; another row's while one has typed input asks first).
  const jiraSlot = useInlineSlot<string>()
  const closeJira = useSlotCloser(jiraSlot)
  // The view counts (Flaky tests' tab labels, the Inbox's Approvals count)
  // come from the stats key and sit beside this table, so every row action
  // refreshes them too.
  const { stats, refresh: refreshStats } = useQuarantineStats(projectId)
  const { requests, isLoading, isError, refresh } = useQuarantineList({
    projectId,
    liveOnly: view !== 'history',
  })
  // W09 FLK-02: the policy's cap (`max_active_quarantined`) has its one
  // consumer here. Read on the Quarantined view only: the other views'
  // request inventories are pinned, and a failed read just omits the line.
  const { policy: read } = useQuarantinePolicy(projectId, view === 'active')
  const policy = parseQuarantinePolicy(read)
  const overCap = view === 'active' ? overCapText(quarantineCounts(stats).active, policy?.max_active_quarantined) : null

  const rows = useMemo(() => {
    const allowed = new Set(QUARANTINE_VIEW_STATUSES[view])
    return requests.filter((r) => allowed.has(r.status))
  }, [requests, view])

  // D-43: offline mode is known before any form opens, from the setting every
  // role may read (the shell already holds it, so this adds no request). It is
  // deployment-wide, so it holds for every row, in every project.
  const { data: aiMode } = useAIConfig()
  const fileJira = fileJiraOffer(aiMode?.ai_offline_mode === true)

  return (
    <section
      data-primary={primary ? '' : undefined}
      // Named (a region) as a page's primary content; inside Inbox › Approvals
      // the source section around it carries the name.
      aria-label={
        !primary
          ? undefined
          : view === 'proposals' ? 'Quarantine proposals' : view === 'active' ? 'Quarantined tests' : 'Quarantine history'
      }
      className="space-y-3"
    >
      {overCap && (
        <p
          data-quarantine-over-cap=""
          className="flex items-center gap-1.5 text-xs text-[var(--status-broken)]"
          title="The cap is the project's quarantine policy (Flaky tests › Policy). It warns; nothing is blocked."
        >
          <AlertTriangle className="h-3.5 w-3.5 shrink-0" aria-hidden />
          {overCap}
        </p>
      )}
      {isLoading && <LoadingSpinner size="lg" />}
      {isError && <EmptyState title="Could not load quarantine requests" />}
      {!isLoading && !isError && rows.length === 0 && (
        <EmptyState
          title="Nothing here"
          description={
            view === 'proposals'
              ? 'No pending quarantine proposals.'
              : view === 'active'
              ? 'No tests are currently quarantined.'
              : 'No historical quarantine decisions yet.'
          }
          action={view === 'proposals' ? <HowQuarantineWorks /> : undefined}
        />
      )}
      {!isLoading && !isError && rows.length > 0 && (
        <div className="overflow-hidden rounded-md border border-[var(--color-border)]">
          <table className="w-full text-sm">
            <thead className="bg-[var(--color-bg-secondary)] text-xs text-[var(--color-text-muted)]">
              <tr>
                <th className="text-left px-3 py-2">Test</th>
                <th className="text-left px-3 py-2">Suite</th>
                <th className="text-left px-3 py-2">Owner</th>
                <th className="text-right px-3 py-2">Flip rate</th>
                <th className="text-right px-3 py-2">Window</th>
                <th className="text-center px-3 py-2">Status</th>
                <th className="text-right px-3 py-2">Updated</th>
                <th className="text-right px-3 py-2"></th>
              </tr>
            </thead>
            <tbody>
              {rows.map((row) => {
                const jiraKey = `${row.id}:jira`
                return (
                  <QuarantineRow
                    key={row.id}
                    row={row}
                    view={view}
                    canAct={hasQaLeadAccess}
                    canFileJira={isQaEngineer}
                    fileJira={fileJira}
                    onFileJira={(r) => jiraSlot.open(`${r.id}:jira`)}
                    // The counts beside the table are a SEPARATE SWR key and are
                    // on screen at the same time, so approving a row updated the
                    // row and left the counts beside it disagreeing until their
                    // own 30s poll landed.
                    onRefresh={() => Promise.all([refresh(), refreshStats()])}
                    below={jiraSlot.openKey === jiraKey ? (
                      <CreateJiraIssueModal
                        projectId={row.project_id}
                        fingerprint={row.test_fingerprint}
                        testName={row.test_name || row.test_fingerprint.slice(0, 16)}
                        onClose={() => closeJira(jiraKey)}
                        onCreated={() => void refresh()}
                        slot={jiraSlot}
                      />
                    ) : null}
                  />
                )
              })}
            </tbody>
          </table>
        </div>
      )}
    </section>
  )
}

// ── Rows ───────────────────────────────────────────────────────────────────

interface FileJiraOffer {
  label: string
  title: string
  disabled: boolean
}

const DEFAULT_FILE_JIRA: FileJiraOffer = {
  label: 'File Jira',
  title: 'File a pre-filled Jira issue for this flaky test',
  disabled: false,
}

/**
 * D-43: in offline mode the row does not offer "File Jira": it reads "File
 * defect", and its tooltip says why. The form then reads the project's own
 * availability and either sends the defect to the webhook receiver or says why
 * it cannot. Online: as before (the form still gates a Jira that is turned off
 * or not set up).
 */
function fileJiraOffer(offline: boolean): FileJiraOffer {
  if (!offline) return DEFAULT_FILE_JIRA
  return {
    label: 'File defect',
    title: `${jiraUnavailableCopy('offline_mode')} The form sends the defect to your webhook receiver when one is set.`,
    disabled: false,
  }
}

type Decision = 'approve' | 'reject' | 'release'

const DECISION: Record<Decision, { notesLabel: string; confirm: string; success: string }> = {
  approve: { notesLabel: 'Approval notes (optional)', confirm: 'Confirm approve', success: 'Quarantine approved' },
  reject: { notesLabel: 'Rejection reason (optional)', confirm: 'Confirm reject', success: 'Proposal rejected' },
  release: { notesLabel: 'Release notes (optional)', confirm: 'Confirm release', success: 'Quarantine released' },
}

function QuarantineRow({
  row,
  view,
  canAct,
  canFileJira,
  fileJira = DEFAULT_FILE_JIRA,
  onFileJira,
  onRefresh,
  below,
}: {
  row: FlakyQuarantineRead
  view: QuarantineView
  canAct: boolean
  /** QA_ENGINEER+ — matches the backend guard on the one-click endpoint. */
  canFileJira: boolean
  /** D-43: the action's label, tooltip and whether it can be used, from the Jira availability probe. */
  fileJira?: FileJiraOffer
  onFileJira: (row: FlakyQuarantineRead) => void
  onRefresh: () => Promise<unknown>
  /** W27 PAN-04: this row's open form from the table (File Jira), in a full-width row under it. */
  below?: ReactNode
}) {
  const [busy, setBusy] = useState(false)
  // The decision being recorded, with its notes (an inline form under the row;
  // it was a `window.prompt`).
  const [decision, setDecision] = useState<Decision | null>(null)
  const [notes, setNotes] = useState('')
  const slaDue = slaDueText(row.stale_at)

  async function doAction(fn: () => Promise<unknown>, successMsg: string) {
    if (busy) return
    setBusy(true)
    try {
      await fn()
      await onRefresh()
      toast.success(successMsg)
      setDecision(null)
      setNotes('')
    } catch (err) {
      // S-E-4: the shared client has already toasted the server's own sentence
      // (a 409's "This request is quarantined now, ..."); a second toast would
      // add the HTTP client's "Request failed with status code 409". Only what
      // the client keeps quiet (401, 404) is said here, in the server's words.
      // The client's rule (`shouldToastError` in services/apiErrors) said inline: importing it here made
      // the eager bundle export one more name.
      const failure = err as { response?: { status?: number; data?: { detail?: unknown } } }
      const status = failure?.response?.status
      if (status === 401 || status === 404) {
        toast.error(extractErrorMessage(failure?.response?.data?.detail, 'The action could not be saved. Refresh the list and try again.'))
      }
    } finally {
      setBusy(false)
    }
  }

  function confirmDecision() {
    if (!decision) return
    const payload = { notes: notes.trim() || undefined }
    const call =
      decision === 'approve'
        ? () => flakyQuarantineService.approve(row.id, payload)
        : decision === 'reject'
        ? () => flakyQuarantineService.reject(row.id, payload)
        : () => flakyQuarantineService.release(row.id, payload)
    void doAction(call, DECISION[decision].success)
  }

  return (
    <>
      <tr className="border-t border-[var(--color-border)]" data-testid="quarantine-row" data-quarantine-id={row.id}>
        <td className="px-3 py-2 text-[var(--color-text)] font-mono text-xs truncate max-w-[240px]">
          {row.test_name || row.test_fingerprint.slice(0, 16)}
          {view === 'proposals' && (
            <span data-quarantine-proposer="" className="block font-sans text-2xs text-[var(--color-text-muted)] truncate">
              {proposerLine(row)}
            </span>
          )}
        </td>
        <td className="px-3 py-2 text-xs text-[var(--color-text-muted)] truncate max-w-[200px]">
          {row.suite_name || '—'}
        </td>
        <td className="px-3 py-2 text-xs text-[var(--color-text-muted)] whitespace-nowrap">
          <span className="inline-flex items-center gap-1.5">
            {row.owner_name || '—'}
            {row.defect_id && !row.defect_jira_key && (
              <Link
                to="/defects"
                title="Internal defect record auto-created for this quarantine"
                className="text-[var(--color-accent)] hover:opacity-80"
              >
                <Bug className="h-3 w-3" />
              </Link>
            )}
            {row.defect_jira_key && (
              // US-6.1/US-6.2: Jira link + mirrored status badge. The
              // conflict badge fires when Jira reports Done-category while
              // the signature still failed recently.
              <span className="inline-flex items-center gap-1">
                {isSafeExternalUrl(row.defect_jira_url) ? (
                  <a
                    href={row.defect_jira_url}
                    target="_blank"
                    rel="noreferrer"
                    title={`Linked Jira issue ${row.defect_jira_key}`}
                    className="inline-flex items-center gap-0.5 text-[var(--color-accent)] hover:underline"
                  >
                    {row.defect_jira_key}
                    <ExternalLink className="h-2.5 w-2.5" />
                  </a>
                ) : (
                  // A stored address that is not a plain web address is not linked.
                  <span title={`Linked Jira issue ${row.defect_jira_key}`}>{row.defect_jira_key}</span>
                )}
                {row.defect_external_status && (
                  <span
                    className="text-2xs px-1.5 py-0.5 rounded border border-[var(--color-border)] text-[var(--color-text-muted)]"
                    title="Jira status (mirrored every ~15 min)"
                  >
                    {row.defect_external_status}
                  </span>
                )}
                {row.defect_external_status_conflict && (
                  <span
                    className="inline-flex items-center gap-0.5 text-2xs px-1.5 py-0.5 rounded border border-[var(--status-broken-bd)]/40 text-[var(--status-broken)] bg-[var(--status-broken-bg)]/10"
                    title="Jira reports this issue as done, but the test still failed within the last 7 days."
                  >
                    <AlertTriangle className="h-2.5 w-2.5" />
                    closed in Jira but still failing
                  </span>
                )}
              </span>
            )}
          </span>
        </td>
        <td className="px-3 py-2 text-right text-xs text-[var(--color-text)]">
          {row.flip_rate != null ? `${(row.flip_rate * 100).toFixed(0)}%` : <NotMeasured />}
        </td>
        <td className="px-3 py-2 text-right text-xs text-[var(--color-text-muted)]">
          {row.flip_window_size ?? <NotMeasured />}
        </td>
        <td className="px-3 py-2 text-center">
          <div className="inline-flex flex-col items-center gap-1">
            <StatusPill status={row.status} />
            {row.stale && (
              <span
                className="text-2xs px-2 py-0.5 rounded border border-[var(--status-failed-bd)]/40 text-[var(--status-failed)] bg-[var(--status-failed-bg)]/10"
                title={row.sla_days != null ? `SLA: ${row.sla_days} days` : undefined}
              >
                stale — {daysOverSla(row.stale_at)}d over SLA
              </span>
            )}
            {view === 'active' && !row.stale && slaDue && (
              // W09 FLK-02: when the policy's SLA runs out for this quarantine.
              <span
                data-quarantine-sla-due=""
                className="text-2xs text-[var(--color-text-muted)] whitespace-nowrap"
                title={row.sla_days != null ? `SLA: ${row.sla_days} days` : undefined}
              >
                {slaDue}
              </span>
            )}
            {row.ready_to_promote && (
              <span
                className="text-2xs px-2 py-0.5 rounded border border-[var(--status-passed-bd)]/40 text-[var(--status-passed)] bg-[var(--status-passed-bg)]/10"
                title={`${row.consecutive_passes} consecutive passing runs since quarantine`}
              >
                Ready to promote
              </span>
            )}
          </div>
        </td>
        <td className="px-3 py-2 text-right text-2xs text-[var(--color-text-faint)]">
          {formatDay(row.updated_at)}
        </td>
        <td className="px-3 py-2 text-right whitespace-nowrap">
          {canAct && view === 'proposals' && decision === null && (
            <div className="inline-flex items-center gap-1">
              <button
                type="button"
                disabled={busy}
                data-testid="quarantine-approve"
                onClick={() => setDecision('approve')}
                className="text-xs text-[var(--status-passed)] hover:underline flex items-center gap-0.5"
              >
                <Check className="h-3 w-3" /> Approve
              </button>
              <span className="text-[var(--color-text-faint)]">·</span>
              <button
                type="button"
                disabled={busy}
                data-testid="quarantine-reject"
                onClick={() => setDecision('reject')}
                className="text-xs text-[var(--status-failed)] hover:underline flex items-center gap-0.5"
              >
                <X className="h-3 w-3" /> Reject
              </button>
            </div>
          )}
          {canAct && view === 'active' && decision === null && (
            <div className="inline-flex items-center gap-1">
              {row.ready_to_promote && (
                <>
                  <button
                    type="button"
                    disabled={busy}
                    onClick={() =>
                      void doAction(
                        // One-click release — the pass streak already proved
                        // stability, no notes needed.
                        () =>
                          flakyQuarantineService.release(row.id, {
                            notes: `Promoted out of quarantine after ${row.consecutive_passes} consecutive passing runs`,
                          }),
                        'Quarantine released',
                      )
                    }
                    className="text-xs text-[var(--status-passed)] hover:underline flex items-center gap-0.5 font-medium"
                  >
                    <ArrowUpCircle className="h-3 w-3" /> Promote out
                  </button>
                  <span className="text-[var(--color-text-faint)]">·</span>
                </>
              )}
              <button
                type="button"
                disabled={busy}
                data-testid="quarantine-release"
                onClick={() => setDecision('release')}
                className="text-xs text-[var(--color-accent)] hover:underline flex items-center gap-0.5"
              >
                <RotateCcw className="h-3 w-3" /> Release
              </button>
            </div>
          )}
          {canFileJira && view !== 'history' && !row.defect_jira_key && (
            // US-6.1: one-click Jira issue for quarantined tests that don't
            // have a linked defect yet. Opens the prefilled review form under the row —
            // the backend dedups against open defects for the fingerprint.
            <button
              type="button"
              disabled={busy || fileJira.disabled}
              onClick={() => onFileJira(row)}
              title={fileJira.title}
              className="text-xs text-[var(--color-accent)] hover:underline inline-flex items-center gap-0.5 ml-2 disabled:opacity-50 disabled:cursor-not-allowed disabled:no-underline"
            >
              <Bug className="h-3 w-3" /> {fileJira.label}
            </button>
          )}
          {view === 'history' && row.reviewer_notes && (
            <span
              className="text-xs text-[var(--color-text-muted)]"
              title={row.reviewer_notes}
            >
              <FileText className="h-3 w-3 inline" />
            </span>
          )}
        </td>
      </tr>
      {/* Across all eight columns; its content can never widen the table (InlineRowSection). */}
      {below ? <InlineRowSection colSpan={8}>{below}</InlineRowSection> : null}
      {decision !== null && (
        <tr data-testid="quarantine-decision-form">
          <td colSpan={8} className="px-3 pb-3">
            <div className="flex flex-wrap items-end gap-2 rounded-md bg-[var(--color-bg-secondary)] p-3">
              <label className="flex min-w-[260px] flex-1 flex-col gap-1 text-xs text-[var(--color-text-muted)]">
                {DECISION[decision].notesLabel}
                <input
                  data-testid="quarantine-notes"
                  value={notes}
                  maxLength={2000}
                  onChange={(e) => setNotes(e.target.value)}
                  className="input text-sm"
                />
              </label>
              <button
                type="button"
                data-testid="quarantine-confirm"
                disabled={busy}
                onClick={confirmDecision}
                className="btn-primary text-xs disabled:opacity-40"
              >
                {DECISION[decision].confirm}
              </button>
              <button
                type="button"
                disabled={busy}
                onClick={() => {
                  setDecision(null)
                  setNotes('')
                }}
                className="btn-ghost text-xs"
              >
                Cancel
              </button>
            </div>
          </td>
        </tr>
      )}
    </>
  )
}

/**
 * D-53: who asked for the quarantine, on the Proposed tab. A null proposer on a
 * manual row is a proposal made before the proposer was recorded: it was a
 * person, so it never reads "Detected automatically".
 */
function proposerLine(row: Pick<FlakyQuarantineRead, 'proposed_by_name' | 'detection_method'>): string {
  // An agent action is proposed by the agent and approved by a person in one step: the person approved it
  // (and owns the row), so it never reads "Proposed by <approver>" (older rows recorded the approver here).
  if (row.detection_method === 'agent_action') return 'Proposed by an agent'
  if (row.proposed_by_name) return `Proposed by ${row.proposed_by_name}`
  return row.detection_method === 'manual' ? 'Proposed manually' : 'Detected automatically'
}

/** D-52: a flip figure nobody measured reads so, with the reason, never a bare dash. */
const NOT_MEASURED_FLIP_TITLE = 'No pass or fail result of this test was recorded when it was proposed'

function NotMeasured() {
  return (
    <span data-not-measured="" className="text-[var(--color-text-muted)]" title={NOT_MEASURED_FLIP_TITLE}>
      not measured
    </span>
  )
}

/** Whole days elapsed since the SLA deadline (US-5.4 "stale — N days over SLA"). */
function daysOverSla(staleAt: string | null): number {
  if (!staleAt) return 0
  const over = Date.now() - new Date(staleAt).getTime()
  return Math.max(0, Math.floor(over / 86_400_000))
}

function StatusPill({ status }: { status: QuarantineStatus }) {
  const toneClass =
    status === 'QUARANTINED' || status === 'RE_QUARANTINED'
      ? 'border-[var(--status-broken-bd)]/40 text-[var(--status-broken)] bg-[var(--status-broken-bg)]/10'
      : status === 'RECHECK_SCHEDULED' || status === 'APPROVED'
      ? 'border-[var(--color-accent)]/40 text-[var(--color-accent)] bg-[var(--color-accent)]/10'
      : status === 'PROPOSED' || status === 'DETECTED'
      ? 'border-[var(--status-broken-bd)]/40 text-[var(--status-broken)]'
      : status === 'RELEASED'
      ? 'border-[var(--status-passed-bd)]/40 text-[var(--status-passed)] bg-[var(--status-passed-bg)]/10'
      : status === 'REJECTED' || status === 'EXPIRED'
      ? 'border-[var(--status-failed-bd)]/40 text-[var(--status-failed)] bg-[var(--status-failed-bg)]/10'
      : 'border-[var(--color-border)] text-[var(--color-text-muted)]'
  return (
    <span className={`text-2xs px-2 py-0.5 rounded border ${toneClass}`}>
      {status.replace(/_/g, ' ')}
    </span>
  )
}
