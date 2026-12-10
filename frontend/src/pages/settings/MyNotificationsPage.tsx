/**
 * My notifications (UX redesign P1, split out in P5): the signed-in user's own
 * channels, events and history, for every role.
 *
 * The preference and history endpoints are per-user and open to any active
 * user. Nothing here is the deployment's: the mail server and the shared
 * Slack / Teams channels are the admin page's (`NotificationsPage`, "Email
 * (SMTP) & channels"), and a team's own channel is Team channels'. Until P5
 * the admin page rendered this same body under its SMTP card, so an admin
 * edited their personal preferences on a page named for the server's.
 *
 * W09 NTF-01 / NTF-02: the event labels live in `notificationEventsModel.ts`;
 * "Flaky test detected" is no longer offered (it is "Test newly flaky", and a
 * stored one reads and saves as that); each event carries a hint when the top
 * bar project's notification policy keeps it from being sent there. The
 * policy is read once, at page level, and only with one project selected.
 *
 * W27b PAN-06: a channel card's Remove asks inside the card, under its actions
 * row (`InlineConfirm`), never with the browser's prompt.
 */
import { useId, useState } from 'react'
import { Link } from 'react-router-dom'
import { Bell, Mail, MessageSquare, Users, CheckCircle, XCircle, Send, Trash2, ChevronDown, ChevronUp } from 'lucide-react'
import toast from 'react-hot-toast'
import PageHeader from '@/components/ui/PageHeader'
import LoadingSpinner from '@/components/ui/LoadingSpinner'
import DataUnavailable from '@/components/ui/DataUnavailable'
import InlineConfirm from '@/components/ui/inPage/InlineConfirm'
import { helpTopicParam } from '@/components/help/helpTopics'
import {
  useNotificationPreferences,
  useNotificationHistory,
  invalidateNotifications,
} from '@/hooks/useNotifications'
import { useTransitionPolicy } from '@/hooks/useTransitionPolicy'
import { usePermissions } from '@/hooks/usePermissions'
import { notificationService } from '@/services/notificationService'
import { ALL_PROJECTS_ID, useProjectStore } from '@/store/projectStore'
import {
  parseTransitionPolicy,
  type NotificationChannel,
  type NotificationEventType,
  type NotificationPreference,
  type NotificationPreferencePayload,
  type TransitionPolicy,
} from '@/types/notifications'
import {
  ALL_PROJECTS_POLICY_NOTE,
  EVENT_OPTIONS,
  POLICY_LINK_PATH,
  POLICY_LINK_TEXT,
  normaliseEvents,
  optionSuppression,
  suppressionText,
} from '@/components/notifications/notificationEventsModel'
import { formatCompactDateTime } from '@/utils/formatters'

const HELP_TOPIC = helpTopicParam('/settings/my-notifications')

// ── Config ────────────────────────────────────────────────────

/**
 * What the event list says about the top bar project's policy: hints for one
 * project (`policy` null = not read, or unreadable: no hint, since the
 * dispatcher fails open), or the All Projects line.
 */
interface PolicyContext {
  allProjects: boolean
  policy: TransitionPolicy | null
  projectName: string
  /** QA lead and admin: a link to the policy card after each hint. */
  canChange: boolean
}

const CHANNEL_META: Record<NotificationChannel, { label: string; icon: React.ElementType; colour: string; placeholder: string }> = {
  email: {
    label: 'Email',
    icon: Mail,
    colour: 'text-[var(--color-text)]',
    placeholder: 'Override email (leave blank to use your account email)',
  },
  slack: {
    label: 'Slack',
    icon: MessageSquare,
    colour: 'text-[var(--status-passed)]',
    // Blank is delivered to the deployment's shared webhook, when an admin
    // set one (`manager.preference_webhook`): the admin page lists it.
    placeholder: 'Slack incoming webhook URL (leave blank to use the shared Slack channel)',
  },
  teams: {
    label: 'Microsoft Teams',
    icon: Users,
    colour: 'text-[var(--status-flaky)]',
    placeholder: 'Teams incoming webhook URL (leave blank to use the shared Teams channel)',
  },
}

const FIELD_LABEL = 'block text-xs font-medium text-[var(--color-text-muted)] mb-1.5'

// ── Sub-components ────────────────────────────────────────────

function EventCheckboxes({
  selected,
  onChange,
  policyContext,
}: {
  selected: NotificationEventType[]
  onChange: (v: NotificationEventType[]) => void
  policyContext: PolicyContext
}) {
  const hintBase = useId()
  // An option is on when any of its events is (a preference saved through the
  // API may hold one of a pair); toggling it sets or clears all of them.
  const isOn = (events: NotificationEventType[]) => events.some(e => selected.includes(e))
  const toggle = (events: NotificationEventType[]) =>
    onChange(
      isOn(events)
        ? selected.filter(x => !events.includes(x))
        : [...selected, ...events.filter(e => !selected.includes(e))],
    )

  return (
    <div className="grid grid-cols-2 gap-2">
      {EVENT_OPTIONS.map(option => {
        const suppression = policyContext.allProjects ? null : optionSuppression(option.events, policyContext.policy)
        const hintId = `${hintBase}-${option.key}`
        return (
          <label
            key={option.key}
            className={`flex ${suppression ? 'items-start' : 'items-center'} gap-2 cursor-pointer group`}
          >
            <input
              type="checkbox"
              // The option's own name, whatever hint sits in the label beside it.
              aria-label={option.label}
              aria-describedby={suppression ? hintId : undefined}
              className={`w-4 h-4 rounded border-[var(--color-border-light)] bg-[var(--color-bg-secondary)] text-[var(--color-text-secondary)] focus:ring-[var(--color-ring)]${suppression ? ' mt-0.5 shrink-0' : ''}`}
              checked={isOn(option.events)}
              onChange={() => toggle(option.events)}
            />
            <span className="min-w-0">
              <span className="text-sm text-[var(--color-text-secondary)] group-hover:text-[var(--color-text)] transition-colors">
                {option.label}
              </span>
              {suppression && (
                <span id={hintId} data-event-hint={suppression} className="block text-2xs leading-tight text-[var(--color-text-muted)]">
                  {suppressionText(suppression, policyContext.projectName)}
                  {policyContext.canChange && (
                    <>
                      {' · '}
                      <Link to={POLICY_LINK_PATH} className="text-[var(--color-accent)] hover:underline">
                        {POLICY_LINK_TEXT}
                      </Link>
                    </>
                  )}
                </span>
              )}
            </span>
          </label>
        )
      })}
    </div>
  )
}

function ChannelCard({
  channel,
  preference,
  onSaved,
  policyContext,
}: {
  channel: NotificationChannel
  preference?: NotificationPreference
  onSaved: () => void
  policyContext: PolicyContext
}) {
  const meta = CHANNEL_META[channel]
  const Icon = meta.icon
  // One id per card: with two cards open, fixed ids pointed the second card's
  // labels at the first card's inputs.
  const fieldId = useId()

  const [expanded, setExpanded] = useState(!!preference)
  const [enabled, setEnabled] = useState(preference?.enabled ?? true)
  const [events, setEvents] = useState<NotificationEventType[]>(
    // A stored "flaky_test_detected" reads (and saves) as "test.newly_flaky":
    // the server's alias rule, mirrored.
    preference ? normaliseEvents(preference.events) : [
      'run_failed',
      'high_failure_rate',
      // Transition events on by default for new preferences — existing
      // projects never emit them (their transition policy is off), so this
      // only lights up for projects using transition-only notifications.
      'test.newly_failing',
      'test.recovered',
      'test.newly_flaky',
      'test.quarantined',
      'test.unquarantined',
    ],
  )
  const [threshold, setThreshold] = useState(preference?.failure_rate_threshold ?? 80)
  // A saved webhook URL is never sent back by the server: the field starts
  // empty and the page says a webhook is saved, and for which host.
  const [webhookOrEmail, setWebhookOrEmail] = useState(
    channel === 'email' ? (preference?.email_override ?? '') : '',
  )
  const webhookSaved =
    channel === 'slack'
      ? Boolean(preference?.slack_webhook_set)
      : channel === 'teams'
      ? Boolean(preference?.teams_webhook_set)
      : false
  const webhookHost =
    channel === 'slack' ? preference?.slack_webhook_host : channel === 'teams' ? preference?.teams_webhook_host : null
  const [removeSavedWebhook, setRemoveSavedWebhook] = useState(false)
  const [saving, setSaving] = useState(false)
  const [testing, setTesting] = useState(false)
  // Remove asks under the actions row first (W27b).
  const [confirmingRemove, setConfirmingRemove] = useState(false)

  const buildPayload = (): NotificationPreferencePayload => ({
    channel,
    enabled,
    events,
    failure_rate_threshold: threshold,
    project_id: null,
    email_override: channel === 'email' ? webhookOrEmail || null : null,
    slack_webhook_url: channel === 'slack' ? webhookValue() : null,
    teams_webhook_url: channel === 'teams' ? webhookValue() : null,
  })

  // A typed URL replaces the saved one; '' removes it; null keeps it.
  const webhookValue = (): string | null => {
    if (webhookOrEmail) return webhookOrEmail
    return removeSavedWebhook ? '' : null
  }

  const handleSave = async () => {
    setSaving(true)
    try {
      if (preference) {
        await notificationService.updatePreference(preference.id, buildPayload())
      } else {
        await notificationService.upsertPreference(buildPayload())
      }
      await invalidateNotifications()
      toast.success(`${meta.label} notifications saved`)
      onSaved()
    } catch {
      toast.error(`Failed to save ${meta.label} settings`)
    } finally {
      setSaving(false)
    }
  }

  const handleDelete = async () => {
    if (!preference) return
    try {
      await notificationService.deletePreference(preference.id)
      await invalidateNotifications()
      toast.success(`${meta.label} preference removed`)
      onSaved()
    } catch {
      toast.error('Failed to remove preference')
    }
  }

  const handleTest = async () => {
    setTesting(true)
    try {
      await notificationService.sendTest(channel, preference?.id)
      toast.success(`Test ${meta.label} notification sent!`)
    } catch (err: unknown) {
      const axiosErr = err as { response?: { data?: { detail?: string } } }
      toast.error(axiosErr?.response?.data?.detail ?? `Test notification failed`)
    } finally {
      setTesting(false)
    }
  }

  return (
    <div className="card border border-[var(--color-border)] rounded-lg overflow-hidden" data-channel-card={channel}>
      {/* Header row */}
      <button
        className="w-full flex items-center gap-3 p-4 text-left hover:bg-[var(--color-bg-secondary)]/60 transition-colors"
        onClick={() => { setExpanded(v => !v); setConfirmingRemove(false) }}
      >
        <div className={`p-2 rounded-lg bg-[var(--color-bg-secondary)] ${meta.colour}`}>
          <Icon className="w-4 h-4" />
        </div>
        <div className="flex-1">
          <p className="font-semibold text-[var(--color-text)]">{meta.label}</p>
          <p className="text-xs text-[var(--color-text-muted)] mt-0.5">
            {preference
              ? `${normaliseEvents(preference.events).length} event(s) · ${preference.enabled ? 'Active' : 'Paused'}`
              : 'Not configured'}
          </p>
        </div>
        {preference && (
          <span
            className={`text-xs px-2 py-0.5 rounded-full font-medium ${
              preference.enabled
                ? 'bg-[var(--status-passed-bg)]/40 text-[var(--status-passed)]'
                : 'bg-[var(--color-bg-hover)] text-[var(--color-text-muted)]'
            }`}
          >
            {preference.enabled ? 'Active' : 'Paused'}
          </span>
        )}
        {expanded ? (
          <ChevronUp className="w-4 h-4 text-[var(--color-text-muted)]" />
        ) : (
          <ChevronDown className="w-4 h-4 text-[var(--color-text-muted)]" />
        )}
      </button>

      {/* Expanded config */}
      {expanded && (
        <div className="border-t border-[var(--color-border)] p-4 space-y-5">
          {/* Enable toggle */}
          <div className="flex items-center justify-between">
            <span className="text-sm text-[var(--color-text-secondary)]">Enable {meta.label} notifications</span>
            <button
              onClick={() => setEnabled(v => !v)}
              data-toggle-track=""
              className={`relative w-11 h-6 rounded-full transition-colors ${
                enabled ? 'bg-[var(--color-btn-primary-bg)]' : 'bg-[var(--color-bg-hover)]'
              }`}
            >
              <span
                // eslint-disable-next-line no-restricted-syntax -- a toggle knob: white on both track colours in every theme (the track carries the state)
                className={`absolute top-0.5 left-0.5 w-5 h-5 rounded-full bg-white shadow transition-transform ${
                  enabled ? 'translate-x-5' : ''
                }`}
              />
            </button>
          </div>

          {/* Where, and how loud: two columns at >= 1280 px (UX redesign P5 item 4). */}
          <div className="grid grid-cols-1 gap-5 xl:grid-cols-2" data-form-grid="">
            {/* Webhook / Email field */}
            <div>
              <label htmlFor={`${fieldId}-target`} className={FIELD_LABEL}>
                {channel === 'email' ? 'Email address override' : 'Webhook URL'}
              </label>
              <input
                id={`${fieldId}-target`}
                type={channel === 'email' ? 'email' : 'url'}
                value={webhookOrEmail}
                onChange={e => setWebhookOrEmail(e.target.value)}
                placeholder={
                  webhookSaved && !removeSavedWebhook
                    ? 'Enter a new URL to replace the saved webhook'
                    : meta.placeholder
                }
                className="input w-full text-sm"
              />
              {webhookSaved && (
                <p className="text-xs text-[var(--color-text-muted)] mt-1" data-testid={`${channel}-webhook-saved`}>
                  {removeSavedWebhook
                    ? 'The saved webhook will be removed when you save. '
                    : `A webhook is saved${webhookHost ? ` for ${webhookHost}` : ''}. Its address is not shown again. `}
                  <button
                    type="button"
                    className="underline"
                    onClick={() => setRemoveSavedWebhook(current => !current)}
                  >
                    {removeSavedWebhook ? 'Keep it' : 'Remove it'}
                  </button>
                </p>
              )}
              {channel !== 'email' && (
                <p className="text-xs text-[var(--color-text-muted)] mt-1">
                  {channel === 'slack'
                    ? 'Create at: Your Slack App → Incoming Webhooks → Add New Webhook'
                    : 'Create at: Teams channel → Connectors → Incoming Webhook'}
                </p>
              )}
            </div>

            {/* Failure rate threshold */}
            <div>
              <label htmlFor={`${fieldId}-threshold`} className={FIELD_LABEL}>
                High failure rate threshold:{' '}
                <span className="text-[var(--color-text)] font-mono">{threshold}%</span>
              </label>
              <input
                id={`${fieldId}-threshold`}
                type="range"
                min={10}
                max={100}
                step={5}
                value={threshold}
                onChange={e => setThreshold(Number(e.target.value))}
                className="w-full accent-[var(--color-accent)]"
              />
              <div className="flex justify-between text-xs text-[var(--color-text-faint)] mt-1">
                <span>Alert at any failure</span>
                <span>Only at 100% failure</span>
              </div>
              <p className="text-xs text-[var(--color-text-muted)] mt-1">
                "High failure rate" alerts trigger when pass rate drops below {threshold}%
              </p>
            </div>
          </div>

          {/* Event selection: the long list keeps the full width. */}
          <div>
            <p className="block text-xs font-medium text-[var(--color-text-muted)] mb-2">Notify me when</p>
            {policyContext.allProjects && (
              <p data-policy-note="" className="text-2xs text-[var(--color-text-muted)] -mt-1 mb-2">
                {ALL_PROJECTS_POLICY_NOTE}
              </p>
            )}
            <EventCheckboxes selected={events} onChange={setEvents} policyContext={policyContext} />
          </div>

          {/* Actions */}
          <div className="flex items-center gap-2 pt-1">
            <button
              onClick={handleSave}
              disabled={saving}
              className="btn-primary flex items-center gap-2 text-sm px-4 py-2"
            >
              {saving ? <LoadingSpinner size="sm" /> : <CheckCircle className="w-4 h-4" />}
              Save
            </button>

            {preference && (
              <button
                onClick={handleTest}
                disabled={testing}
                className="flex items-center gap-2 text-sm px-4 py-2 rounded-lg border border-[var(--color-border-light)] text-[var(--color-text-secondary)] hover:bg-[var(--color-bg-hover)]/50 transition-colors"
              >
                {testing ? <LoadingSpinner size="sm" /> : <Send className="w-4 h-4" />}
                Send test
              </button>
            )}

            {preference && (
              <button
                onClick={() => setConfirmingRemove(true)}
                className="ml-auto flex items-center gap-1.5 text-sm text-[var(--status-failed)] hover:text-[var(--status-failed)] transition-colors"
              >
                <Trash2 className="w-4 h-4" />
                Remove
              </button>
            )}
          </div>

          {preference && confirmingRemove && (
            <InlineConfirm
              message={`Remove ${meta.label} notification preference?`}
              confirmLabel="Remove"
              tone="danger"
              onConfirm={() => { setConfirmingRemove(false); void handleDelete() }}
              onCancel={() => setConfirmingRemove(false)}
            />
          )}
        </div>
      )}
    </div>
  )
}

// ── Notification history panel ────────────────────────────────

function HistoryPanel() {
  const [open, setOpen] = useState(false)
  const { data: logs, mutate: refreshLogs } = useNotificationHistory(false)

  const handleMarkAll = async () => {
    await notificationService.markAllRead()
    refreshLogs()
    invalidateNotifications()
  }

  if (!open) {
    return (
      <button
        onClick={() => setOpen(true)}
        className="text-sm text-[var(--color-text)] hover:text-[var(--color-text-secondary)] transition-colors"
      >
        View notification history →
      </button>
    )
  }

  return (
    <div className="card space-y-3">
      <div className="flex items-center justify-between">
        <h3 className="font-semibold text-[var(--color-text)] flex items-center gap-2">
          <Bell className="w-4 h-4" /> Recent Notifications
        </h3>
        <div className="flex items-center gap-3">
          <button onClick={handleMarkAll} className="text-xs text-[var(--color-text)] hover:text-[var(--color-text-secondary)]">
            Mark all read
          </button>
          <button onClick={() => setOpen(false)} className="text-xs text-[var(--color-text-muted)] hover:text-[var(--color-text-secondary)]">
            Hide
          </button>
        </div>
      </div>

      {!logs ? (
        <LoadingSpinner size="sm" />
      ) : logs.length === 0 ? (
        <p className="text-sm text-[var(--color-text-muted)]">No notifications yet.</p>
      ) : (
        <ul className="divide-y divide-[var(--color-border)]">
          {logs.map(log => (
            <li
              key={log.id}
              className={`py-3 flex items-start gap-3 ${log.is_read ? 'opacity-60' : ''}`}
            >
              <span className="mt-0.5">
                {log.status === 'sent' ? (
                  <CheckCircle className="w-4 h-4 text-[var(--status-passed)]" />
                ) : (
                  <XCircle className="w-4 h-4 text-[var(--status-failed)]" />
                )}
              </span>
              <div className="flex-1 min-w-0">
                <p className="text-sm text-[var(--color-text)] font-medium truncate">{log.title}</p>
                <p className="text-xs text-[var(--color-text-muted)] mt-0.5">
                  {log.channel.toUpperCase()} · {log.event_type.replace(/_/g, ' ')} ·{' '}
                  {formatCompactDateTime(log.created_at)}
                </p>
              </div>
              {!log.is_read && (
                <button
                  onClick={async () => {
                    await notificationService.markRead(log.id)
                    // Same fan-out as handleMarkAll above. refreshLogs only
                    // touches ['notifications/history', false]; the unread
                    // badge lives on 'notifications/unread' in TopBar, which is
                    // part of the persistent layout and never unmounts.
                    refreshLogs()
                    await invalidateNotifications()
                  }}
                  className="shrink-0 text-xs text-[var(--color-text-muted)] hover:text-[var(--color-text)]"
                >
                  Dismiss
                </button>
              )}
            </li>
          ))}
        </ul>
      )}
    </div>
  )
}

// ── Page ──────────────────────────────────────────────────────

const CHANNELS: NotificationChannel[] = ['email', 'slack', 'teams']

export default function MyNotificationsPage() {
  const { data: preferences, mutate: reload, isLoading, error } = useNotificationPreferences()
  const activeProjectId = useProjectStore(s => s.activeProjectId)
  const activeProject = useProjectStore(s => s.activeProject)
  const { canAccessManagement } = usePermissions()

  // One read for the page, only with one project selected (never in All Projects).
  const policyProjectId = activeProjectId && activeProjectId !== ALL_PROJECTS_ID ? activeProjectId : null
  const { policy: rawPolicy } = useTransitionPolicy(policyProjectId)
  const policyContext: PolicyContext = {
    allProjects: policyProjectId === null,
    // Parsed again here: the hints never trust a shape they did not check.
    policy: parseTransitionPolicy(rawPolicy),
    projectName: activeProject?.name ?? 'this project',
    canChange: canAccessManagement,
  }

  const prefByChannel = (ch: NotificationChannel) =>
    preferences?.find(p => p.channel === ch && p.project_id === null)

  return (
    <div className="space-y-4">
      <PageHeader
        compact
        title="My notifications"
        subtitle="Where TestLookup alerts you about test results, and about what"
        helpTopic={HELP_TOPIC}
      />
      {isLoading ? (
        <div className="flex justify-center py-12">
          <LoadingSpinner size="lg" />
        </div>
      ) : error && !preferences ? (
        // A failed read is not "nothing set up": three empty channel cards
        // would invite someone to re-enter what they already have.
        <DataUnavailable error={error} onRetry={() => void reload()} testId="my-notifications-unavailable" />
      ) : (
        <>
          <div className="space-y-3">
            {CHANNELS.map(ch => (
              <ChannelCard
                key={ch}
                channel={ch}
                preference={prefByChannel(ch)}
                onSaved={reload}
                policyContext={policyContext}
              />
            ))}
          </div>

          <div className="card bg-[var(--color-bg-card)]/50 border border-[var(--color-border)]">
            <h4 className="font-medium text-[var(--color-text-secondary)] text-sm mb-2 flex items-center gap-2">
              <Bell className="w-4 h-4 text-[var(--color-text-muted)]" /> Global defaults
            </h4>
            <p className="text-xs text-[var(--color-text-muted)] leading-relaxed">
              Preferences with <em>no project selected</em> apply to all projects.
              You can add project-specific overrides via the API (
              <code className="font-mono bg-[var(--color-bg-secondary)] px-1 rounded">POST /api/v1/notifications/preferences</code>
              {' '}with a <code className="font-mono bg-[var(--color-bg-secondary)] px-1 rounded">project_id</code>).
            </p>
          </div>

          <HistoryPanel />
        </>
      )}
    </div>
  )
}
