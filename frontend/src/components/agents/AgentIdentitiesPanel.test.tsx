/**
 * Settings → AI agents → Agent identities (enterprise roles E01-S02/S03/S07).
 *
 * An administrator lists every agent and registers one for a sponsor (projects, grouped permissions, the
 * never-available permissions shown disabled, an expiry); a key is shown once; revoking asks for a reason in
 * place; "Revoke all agents" is the incident switch. A person who is not an administrator sees only the agents
 * they sponsor and cannot register one.
 */
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { SWRConfig } from 'swr'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import AgentIdentitiesPanel from './AgentIdentitiesPanel'
import type { AgentPrincipal } from '@/types/agentPrincipals'

const fx = vi.hoisted(() => ({
  AGENT: {
    id: 'a1', name: 'Triage bot', username: 'agent-triage-bot-abc123', purpose: 'Triage nightly failures',
    sponsor_user_id: 'u-sponsor', sponsor_username: 'sam', sponsor_active: true, is_active: true,
    expires_at: '2027-02-26T00:00:00Z', created_at: '2026-11-28T00:00:00Z',
    projects: [{ project_id: 'p1', project_name: 'Payments', permissions: ['analysis.trigger'] }],
    active_key_count: 1, last_used_at: null,
  } as AgentPrincipal,
  admin: { value: true },
}))

const svc = vi.hoisted(() => ({
  list: vi.fn(), register: vi.fn(), revoke: vi.fn(), mintKey: vi.fn(), revokeAll: vi.fn(), update: vi.fn(),
}))
vi.mock('@/services/agentPrincipalsService', () => ({ agentPrincipalsService: svc }))
vi.mock('@/services/userManagementService', () => ({
  userManagementService: {
    listUsers: vi.fn().mockResolvedValue([
      { id: 'u-sponsor', username: 'sam', full_name: 'Sam Sponsor', email: 's@x.test', role: 'QA_ENGINEER',
        is_active: true, created_at: '' },
      { id: 'u-svc', username: 'ci', full_name: null, email: 'ci@x.test', role: 'QA_LEAD', is_active: true,
        created_at: '', is_service_account: true },
    ]),
  },
}))
vi.mock('@/store/projectStore', () => ({
  useProjectStore: (select: (s: { projects: { id: string; name: string }[] }) => unknown) =>
    select({ projects: [{ id: 'p1', name: 'Payments' }, { id: 'p2', name: 'Mobile' }] }),
}))
vi.mock('@/hooks/usePermissions', () => ({ usePermissions: () => ({ isAdmin: fx.admin.value }) }))
vi.mock('react-hot-toast', () => ({ default: { error: vi.fn(), success: vi.fn() } }))

function renderPanel() {
  return render(
    <SWRConfig value={{ provider: () => new Map(), dedupingInterval: 0 }}>
      <AgentIdentitiesPanel />
    </SWRConfig>,
  )
}

beforeEach(() => {
  vi.clearAllMocks()
  fx.admin.value = true
  svc.list.mockResolvedValue([fx.AGENT])
  svc.register.mockResolvedValue(fx.AGENT)
  svc.revoke.mockResolvedValue({ ...fx.AGENT, is_active: false })
  svc.revokeAll.mockResolvedValue({ revoked_agents: 1, revoked_keys: 1 })
  svc.mintKey.mockResolvedValue({
    id: 'k1', name: 'Triage bot key', key_hint: 'qai_abcd...', scopes: ['project:read'], project_id: 'p1',
    expires_at: '2026-12-05T00:00:00Z', raw_key: 'qai_the-secret-shown-once',
  })
})

describe('AgentIdentitiesPanel', () => {
  it('lists every agent for an administrator, with sponsor, projects and grants', async () => {
    renderPanel()
    const row = await screen.findByTestId('agent-row-a1')
    expect(svc.list).toHaveBeenCalledWith(false)
    expect(within(row).getByText('Triage bot')).toBeInTheDocument()
    expect(within(row).getByText(/Sponsor: sam/)).toBeInTheDocument()
    expect(within(row).getByText('Payments: analysis.trigger')).toBeInTheDocument()
  })

  it('registers an agent: sponsor, projects, permissions and expiry; forbidden ones are disabled', async () => {
    renderPanel()
    fireEvent.click(await screen.findByRole('button', { name: /Register an agent/ }))
    const form = screen.getByTestId('agent-register-form')
    fireEvent.change(within(form).getByLabelText('Name'), { target: { value: 'Triage bot' } })
    fireEvent.change(within(form).getByLabelText('Purpose'), { target: { value: 'Triage nightly failures' } })
    const sponsor = within(form).getByLabelText(/Sponsor/) as HTMLSelectElement
    await waitFor(() => expect(within(sponsor).getByRole('option', { name: 'Sam Sponsor (sam)' })).toBeInTheDocument())
    // A service account is never offered as a sponsor.
    expect(within(sponsor).queryByRole('option', { name: 'ci' })).toBeNull()
    fireEvent.change(sponsor, { target: { value: 'u-sponsor' } })
    fireEvent.click(within(form).getByLabelText('Payments'))
    fireEvent.click(within(form).getByLabelText(/Start AI analysis/))
    const forbidden = within(form).getByTestId('agent-forbidden-list')
    const signoff = within(forbidden).getByText('release.signoff').closest('label')?.querySelector('input')
    expect(signoff).toBeDisabled()
    fireEvent.click(within(form).getByRole('button', { name: 'Register agent' }))
    await waitFor(() => expect(svc.register).toHaveBeenCalledWith({
      name: 'Triage bot', purpose: 'Triage nightly failures', sponsor_user_id: 'u-sponsor', project_ids: ['p1'],
      permissions: ['analysis.trigger'], expires_days: 90,
    }))
  })

  it('shows a new key once, bound to the chosen project and scopes', async () => {
    renderPanel()
    const row = await screen.findByTestId('agent-row-a1')
    fireEvent.click(within(row).getByRole('button', { name: /New key/ }))
    fireEvent.click(within(row).getByRole('button', { name: 'Create key' }))
    await waitFor(() => expect(svc.mintKey).toHaveBeenCalledWith('a1', {
      project_id: 'p1', name: 'Triage bot key', scopes: ['project:read'], expires_days: 7,
    }))
    const once = await within(row).findByTestId('agent-key-once')
    expect(within(once).getByText('qai_the-secret-shown-once')).toBeInTheDocument()
    expect(within(once).getByText(/not shown again/)).toBeInTheDocument()
  })

  it('revokes only with a reason', async () => {
    renderPanel()
    const row = await screen.findByTestId('agent-row-a1')
    fireEvent.click(within(row).getByRole('button', { name: /Revoke/ }))
    const confirm = within(row).getByRole('button', { name: 'Revoke agent' })
    expect(confirm).toBeDisabled()
    fireEvent.change(within(row).getByRole('textbox', { name: /Why revoke this agent/ }), { target: { value: 'replaced' } })
    fireEvent.click(confirm)
    await waitFor(() => expect(svc.revoke).toHaveBeenCalledWith('a1', 'replaced'))
  })

  it('revokes every agent from the incident switch, with a reason', async () => {
    renderPanel()
    fireEvent.click(await screen.findByRole('button', { name: /Revoke all agents/ }))
    const group = screen.getByRole('group', { name: /Incident response/ })
    fireEvent.change(within(group).getByRole('textbox', { name: /Incident response/ }), { target: { value: 'leaked key' } })
    fireEvent.click(within(group).getByRole('button', { name: 'Revoke all agents' }))
    await waitFor(() => expect(svc.revokeAll).toHaveBeenCalledWith('leaked key'))
  })

  it('shows a sponsor only their own agents, and no register button', async () => {
    fx.admin.value = false
    svc.list.mockResolvedValue([])
    renderPanel()
    expect(await screen.findByText('You do not sponsor any agents.')).toBeInTheDocument()
    expect(svc.list).toHaveBeenCalledWith(true)
    expect(screen.queryByRole('button', { name: /Register an agent/ })).toBeNull()
  })
})
