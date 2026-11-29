/**
 * Settings → AI agents → "Agent identities" (enterprise roles E01-S02/S03/S07).
 *
 * An administrator registers an AI agent for a human sponsor, limited to named projects and permissions, with
 * an expiry; the permissions an agent can never hold are shown disabled with the reason. The sponsor (or an
 * administrator) mints the agent keys: always bound to one project, scoped, expiring; the plaintext is shown
 * once. Revoking asks for a reason in place (no `confirm()`: the app blocks it in some contexts), and
 * "Revoke all agents" is the incident switch. A person who is not an administrator sees the agents they sponsor.
 */
import { useId, useMemo, useState } from 'react'
import useSWR from 'swr'
import toast from 'react-hot-toast'
import { KeyRound, ShieldOff, UserPlus } from 'lucide-react'
import { agentPrincipalsService } from '@/services/agentPrincipalsService'
import { userManagementService, type UserItem } from '@/services/userManagementService'
import { useProjectStore } from '@/store/projectStore'
import { usePermissions } from '@/hooks/usePermissions'
import { AGENT_FORBIDDEN, AGENT_FORBIDDEN_REASON, AGENT_PERMISSION_GROUPS } from '@/content/agentPermissions'
import { formatDay } from '@/utils/formatters'
import { AGENT_KEY_SCOPES, type AgentKeyCreated, type AgentPrincipal } from '@/types/agentPrincipals'

const DEFAULT_AGENT_DAYS = 90
const MAX_AGENT_DAYS = 365
const DEFAULT_KEY_DAYS = 7
const MAX_KEY_DAYS = 30

/** The server's sentence (a string `detail`), else the fallback. */
function errorText(err: unknown, fallback: string): string {
  const detail = (err as { response?: { data?: { detail?: unknown } } } | null)?.response?.data?.detail
  return typeof detail === 'string' && detail.trim() ? detail.trim() : fallback
}

const formatDate = (value: string | null): string => formatDay(value)

function toggle(list: string[], value: string): string[] {
  return list.includes(value) ? list.filter((v) => v !== value) : [...list, value]
}

function RegisterForm({ onDone, onCancel }: { onDone: () => void; onCancel: () => void }) {
  const ids = useId()
  const projects = useProjectStore((s) => s.projects)
  const { data: users } = useSWR<UserItem[]>(['agent-sponsor-candidates'], () =>
    userManagementService.listUsers({ is_active: true, page_size: 200 }),
  )
  const sponsors = useMemo(
    () => (users ?? []).filter((u) => !u.is_service_account && !u.is_synthetic && !u.is_erased),
    [users],
  )
  const [name, setName] = useState('')
  const [purpose, setPurpose] = useState('')
  const [sponsor, setSponsor] = useState('')
  const [projectIds, setProjectIds] = useState<string[]>([])
  const [permissions, setPermissions] = useState<string[]>([])
  const [days, setDays] = useState(DEFAULT_AGENT_DAYS)
  const [saving, setSaving] = useState(false)
  const ready = name.trim() && purpose.trim() && sponsor && projectIds.length > 0 && days >= 1 && days <= MAX_AGENT_DAYS

  const submit = async () => {
    setSaving(true)
    try {
      await agentPrincipalsService.register({
        name: name.trim(), purpose: purpose.trim(), sponsor_user_id: sponsor, project_ids: projectIds,
        permissions, expires_days: days,
      })
      toast.success('Agent registered')
      onDone()
    } catch (err) {
      toast.error(errorText(err, 'Could not register the agent'))
    } finally {
      setSaving(false)
    }
  }

  return (
    <div className="card space-y-3 p-4" data-testid="agent-register-form">
      <h3 className="text-sm font-semibold m-0">Register an agent</h3>
      <div className="grid gap-3 md:grid-cols-2">
        <label className="text-sm space-y-1" htmlFor={`${ids}-name`}>
          <span>Name</span>
          <input id={`${ids}-name`} className="input w-full text-sm" value={name} maxLength={100}
                 onChange={(e) => setName(e.target.value)} />
        </label>
        <label className="text-sm space-y-1" htmlFor={`${ids}-sponsor`}>
          <span>Sponsor (the person accountable for it)</span>
          <select id={`${ids}-sponsor`} className="input w-full text-sm" value={sponsor}
                  onChange={(e) => setSponsor(e.target.value)}>
            <option value="">Choose a person…</option>
            {sponsors.map((u) => (
              <option key={u.id} value={u.id}>{u.full_name ? `${u.full_name} (${u.username})` : u.username}</option>
            ))}
          </select>
        </label>
      </div>
      <label className="text-sm space-y-1 block" htmlFor={`${ids}-purpose`}>
        <span>Purpose</span>
        <textarea id={`${ids}-purpose`} className="input w-full text-sm" rows={2} value={purpose} maxLength={2000}
                  onChange={(e) => setPurpose(e.target.value)} />
      </label>
      <fieldset className="space-y-1">
        <legend className="text-sm font-medium">Projects</legend>
        <div className="flex flex-wrap gap-x-4 gap-y-1">
          {projects.map((p) => (
            <label key={p.id} className="text-sm inline-flex items-center gap-1.5">
              <input type="checkbox" checked={projectIds.includes(p.id)}
                     onChange={() => setProjectIds((cur) => toggle(cur, p.id))} />
              {p.name}
            </label>
          ))}
        </div>
      </fieldset>
      <fieldset className="space-y-2">
        <legend className="text-sm font-medium">Permissions in those projects</legend>
        <p className="text-xs text-[var(--color-text-muted)] m-0">
          Reads come with the agent role. An agent never gets more than its sponsor holds in each project.
        </p>
        {AGENT_PERMISSION_GROUPS.map((group) => (
          <div key={group.domain}>
            <div className="text-xs font-semibold text-[var(--color-text-secondary)]">{group.domain}</div>
            <div className="flex flex-wrap gap-x-4 gap-y-1">
              {group.options.map((o) => (
                <label key={o.permission} className="text-sm inline-flex items-center gap-1.5">
                  <input type="checkbox" checked={permissions.includes(o.permission)}
                         onChange={() => setPermissions((cur) => toggle(cur, o.permission))} />
                  {o.label}
                  {o.note ? <span className="text-xs text-[var(--color-text-muted)]">({o.note})</span> : null}
                </label>
              ))}
            </div>
          </div>
        ))}
        <details className="text-sm">
          <summary className="cursor-pointer text-[var(--color-text-secondary)]">Never available to an agent</summary>
          <p className="text-xs text-[var(--color-text-muted)] my-1">{AGENT_FORBIDDEN_REASON}</p>
          <div className="flex flex-wrap gap-x-4 gap-y-1" data-testid="agent-forbidden-list">
            {AGENT_FORBIDDEN.map((p) => (
              <label key={p} className="text-xs inline-flex items-center gap-1.5 text-[var(--color-text-muted)]">
                <input type="checkbox" disabled checked={false} readOnly aria-describedby={`${ids}-forbidden`} />
                <code>{p}</code>
              </label>
            ))}
          </div>
          <span id={`${ids}-forbidden`} className="sr-only">{AGENT_FORBIDDEN_REASON}</span>
        </details>
      </fieldset>
      <label className="text-sm space-y-1 inline-block" htmlFor={`${ids}-days`}>
        <span>Stops working after (days, at most {MAX_AGENT_DAYS})</span>
        <input id={`${ids}-days`} type="number" min={1} max={MAX_AGENT_DAYS} className="input text-sm w-28"
               value={days} onChange={(e) => setDays(Number(e.target.value))} />
      </label>
      <div className="flex gap-2">
        <button type="button" className="btn-primary btn-sm" disabled={!ready || saving} onClick={() => void submit()}>
          {saving ? 'Registering…' : 'Register agent'}
        </button>
        <button type="button" className="btn-secondary btn-sm" onClick={onCancel}>Cancel</button>
      </div>
    </div>
  )
}

function KeyForm({ agent, onDone, onCancel }: { agent: AgentPrincipal; onDone: (key: AgentKeyCreated) => void; onCancel: () => void }) {
  const ids = useId()
  const [projectId, setProjectId] = useState(agent.projects[0]?.project_id ?? '')
  const [scopes, setScopes] = useState<string[]>(['project:read'])
  const [days, setDays] = useState(DEFAULT_KEY_DAYS)
  const [saving, setSaving] = useState(false)
  const submit = async () => {
    setSaving(true)
    try {
      const key = await agentPrincipalsService.mintKey(agent.id, {
        project_id: projectId, name: `${agent.name} key`, scopes, expires_days: days,
      })
      onDone(key)
    } catch (err) {
      toast.error(errorText(err, 'Could not create the key'))
    } finally {
      setSaving(false)
    }
  }
  return (
    <div className="mt-2 space-y-2 rounded border border-[var(--color-border)] p-3" data-testid="agent-key-form">
      <div className="flex flex-wrap items-end gap-3">
        <label className="text-sm space-y-1" htmlFor={`${ids}-project`}>
          <span>Project</span>
          <select id={`${ids}-project`} className="input text-sm" value={projectId} onChange={(e) => setProjectId(e.target.value)}>
            {agent.projects.map((p) => <option key={p.project_id} value={p.project_id}>{p.project_name ?? p.project_id}</option>)}
          </select>
        </label>
        <fieldset className="text-sm">
          <legend className="text-sm">Scopes</legend>
          {AGENT_KEY_SCOPES.map((s) => (
            <label key={s} className="mr-3 inline-flex items-center gap-1.5">
              <input type="checkbox" checked={scopes.includes(s)} onChange={() => setScopes((cur) => toggle(cur, s))} />
              <code>{s}</code>
            </label>
          ))}
        </fieldset>
        <label className="text-sm space-y-1" htmlFor={`${ids}-kdays`}>
          <span>Expires after (days, at most {MAX_KEY_DAYS})</span>
          <input id={`${ids}-kdays`} type="number" min={1} max={MAX_KEY_DAYS} className="input text-sm w-24"
                 value={days} onChange={(e) => setDays(Number(e.target.value))} />
        </label>
      </div>
      <div className="flex gap-2">
        <button type="button" className="btn-primary btn-sm"
                disabled={saving || !projectId || scopes.length === 0 || days < 1 || days > MAX_KEY_DAYS}
                onClick={() => void submit()}>
          {saving ? 'Creating…' : 'Create key'}
        </button>
        <button type="button" className="btn-secondary btn-sm" onClick={onCancel}>Cancel</button>
      </div>
    </div>
  )
}

function ReasonForm({ label, action, onConfirm, onCancel }: {
  label: string; action: string; onConfirm: (reason: string) => Promise<void>; onCancel: () => void
}) {
  const ids = useId()
  const [reason, setReason] = useState('')
  const [busy, setBusy] = useState(false)
  return (
    <div className="mt-2 flex flex-wrap items-end gap-2 rounded border border-[var(--color-border)] p-3" role="group" aria-label={label}>
      <label className="text-sm space-y-1 grow" htmlFor={`${ids}-reason`}>
        <span>{label}</span>
        <input id={`${ids}-reason`} className="input w-full text-sm" value={reason} maxLength={500}
               onChange={(e) => setReason(e.target.value)} />
      </label>
      <button type="button" className="btn-primary btn-sm" disabled={!reason.trim() || busy}
              onClick={() => { setBusy(true); void onConfirm(reason.trim()).finally(() => setBusy(false)) }}>
        {action}
      </button>
      <button type="button" className="btn-secondary btn-sm" onClick={onCancel}>Cancel</button>
    </div>
  )
}

function AgentRow({ agent, canKey, onChanged }: { agent: AgentPrincipal; canKey: boolean; onChanged: () => void }) {
  const [open, setOpen] = useState<'key' | 'revoke' | null>(null)
  const [minted, setMinted] = useState<AgentKeyCreated | null>(null)
  return (
    <li className="card p-3 space-y-1" data-testid={`agent-row-${agent.id}`}>
      <div className="flex flex-wrap items-center gap-2">
        <span className="font-medium text-sm">{agent.name}</span>
        <span className={`text-2xs rounded px-1.5 py-px ${agent.is_active ? 'bg-[var(--color-accent-bg-soft)]' : 'bg-[var(--color-bg-secondary)] text-[var(--color-text-muted)]'}`}>
          {agent.is_active ? 'Active' : 'Revoked'}
        </span>
        <span className="text-xs text-[var(--color-text-muted)]">
          Sponsor: {agent.sponsor_username ?? 'unknown'}
          {!agent.sponsor_active ? ' (deactivated: the agent cannot act)' : ''}
        </span>
        <span className="text-xs text-[var(--color-text-muted)]">Expires {formatDate(agent.expires_at)}</span>
        <span className="text-xs text-[var(--color-text-muted)]">
          {agent.active_key_count} active {agent.active_key_count === 1 ? 'key' : 'keys'} · last used {formatDate(agent.last_used_at)}
        </span>
      </div>
      {agent.purpose ? <p className="text-xs text-[var(--color-text-secondary)] m-0">{agent.purpose}</p> : null}
      <ul className="text-xs m-0 pl-4 list-disc">
        {agent.projects.map((p) => (
          <li key={p.project_id}>
            {p.project_name ?? p.project_id}: {p.permissions.length ? p.permissions.join(', ') : 'reads only'}
          </li>
        ))}
      </ul>
      {agent.is_active && canKey ? (
        <div className="flex gap-2 pt-1">
          <button type="button" className="btn-secondary btn-sm inline-flex items-center gap-1" onClick={() => { setMinted(null); setOpen('key') }}>
            <KeyRound className="h-3.5 w-3.5" /> New key
          </button>
          <button type="button" className="btn-ghost btn-sm inline-flex items-center gap-1" onClick={() => setOpen('revoke')}>
            <ShieldOff className="h-3.5 w-3.5" /> Revoke
          </button>
        </div>
      ) : null}
      {open === 'key' ? (
        <KeyForm agent={agent} onCancel={() => setOpen(null)} onDone={(key) => { setMinted(key); setOpen(null); onChanged() }} />
      ) : null}
      {minted ? (
        <div className="mt-2 rounded border border-[var(--gate-conditional-border)] bg-[var(--gate-conditional-bg)] p-3 text-sm" data-testid="agent-key-once">
          <p className="m-0 font-medium">Copy this key now: it is not shown again.</p>
          <code className="break-all">{minted.raw_key}</code>
          <p className="m-0 text-xs">Bound to one project · {minted.scopes.join(', ')} · expires {formatDate(minted.expires_at)}</p>
          <div className="flex gap-2 pt-1">
            <button type="button" className="btn-secondary btn-sm"
                    onClick={() => { void navigator.clipboard?.writeText(minted.raw_key); toast.success('Key copied') }}>
              Copy
            </button>
            <button type="button" className="btn-ghost btn-sm" onClick={() => setMinted(null)}>Done</button>
          </div>
        </div>
      ) : null}
      {open === 'revoke' ? (
        <ReasonForm
          label="Why revoke this agent? It stops at once, with every key."
          action="Revoke agent"
          onCancel={() => setOpen(null)}
          onConfirm={async (reason) => {
            try {
              await agentPrincipalsService.revoke(agent.id, reason)
              toast.success('Agent revoked')
              setOpen(null)
              onChanged()
            } catch (err) {
              toast.error(errorText(err, 'Could not revoke the agent'))
            }
          }}
        />
      ) : null}
    </li>
  )
}

export default function AgentIdentitiesPanel() {
  const { isAdmin } = usePermissions()
  const { data, error, isLoading, mutate } = useSWR<AgentPrincipal[]>(
    ['agent-principals', isAdmin ? 'all' : 'mine'],
    () => agentPrincipalsService.list(!isAdmin),
  )
  const [registering, setRegistering] = useState(false)
  const [revokingAll, setRevokingAll] = useState(false)
  const agents = data ?? []
  const refresh = () => void mutate()

  return (
    <section className="space-y-3" aria-label="Agent identities">
      <p className="text-sm text-[var(--color-text-secondary)] m-0">
        Each agent has its own identity, a person accountable for it, and keys bound to one project. It can never
        do more than its sponsor, and its writes wait for a person to approve them.
      </p>
      {isAdmin ? (
        <div className="flex flex-wrap gap-2">
          <button type="button" className="btn-primary btn-sm inline-flex items-center gap-1" onClick={() => setRegistering(true)}>
            <UserPlus className="h-3.5 w-3.5" /> Register an agent
          </button>
          {agents.some((a) => a.is_active) ? (
            <button type="button" className="btn-ghost btn-sm inline-flex items-center gap-1" onClick={() => setRevokingAll(true)}>
              <ShieldOff className="h-3.5 w-3.5" /> Revoke all agents
            </button>
          ) : null}
        </div>
      ) : null}
      {revokingAll ? (
        <ReasonForm
          label="Incident response: every agent and every agent key stops at once. Why?"
          action="Revoke all agents"
          onCancel={() => setRevokingAll(false)}
          onConfirm={async (reason) => {
            try {
              const out = await agentPrincipalsService.revokeAll(reason)
              toast.success(`Revoked ${out.revoked_agents} agents and ${out.revoked_keys} keys`)
              setRevokingAll(false)
              refresh()
            } catch (err) {
              toast.error(errorText(err, 'Could not revoke the agents'))
            }
          }}
        />
      ) : null}
      {registering ? (
        <RegisterForm onCancel={() => setRegistering(false)} onDone={() => { setRegistering(false); refresh() }} />
      ) : null}
      {isLoading ? (
        <p className="text-sm text-[var(--color-text-muted)]">Loading agents…</p>
      ) : error ? (
        <p className="text-sm text-[var(--color-text-muted)]">Could not load the agents.</p>
      ) : agents.length === 0 ? (
        <p className="text-sm text-[var(--color-text-muted)]">
          {isAdmin ? 'No agents are registered yet.' : 'You do not sponsor any agents.'}
        </p>
      ) : (
        <ul className="space-y-2 list-none p-0 m-0">
          {agents.map((a) => <AgentRow key={a.id} agent={a} canKey onChanged={refresh} />)}
        </ul>
      )}
    </section>
  )
}
