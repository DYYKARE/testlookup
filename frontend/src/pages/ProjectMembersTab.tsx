// Project Members Tab component — imported into UserManagementPage
//
// W27b PAN-06: everything opens IN THE PAGE (no modal, no native confirm): Add Member under the tab's top
// row; a member's Remove from project asks in a row under it; Reset QA Lead password asks under the Default
// QA Lead card's footer row, and its answer (a one-time password) is shown once in that card, never in a
// toast, until Done, a project change or unmount (it is still copied to the clipboard, as before).
import { Fragment, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { AlertTriangle, KeyRound, ShieldCheck, UserMinus, UserPlus } from 'lucide-react'
import toast from 'react-hot-toast'
import { useUsersPage, useProjectMembers } from '@/hooks/useUserManagement'
import { userManagementService, type ProjectMember, type UserItem, type UserRole } from '@/services/userManagementService'
import { projectsService } from '@/services/projectsService'
import LoadingSpinner from '@/components/ui/LoadingSpinner'
import InlineConfirm from '@/components/ui/inPage/InlineConfirm'
import InlineFormSection from '@/components/ui/inPage/InlineFormSection'
import InlineRowSection from '@/components/ui/inPage/InlineRowSection'
import { useInlineSlot, type InlineSlot } from '@/components/ui/inPage/useInlineSlot'
import { useSlotCloser } from '@/hooks/useSlotCloser'
import { copyTextToClipboard } from '@/utils/clipboard'
import { formatDay } from '@/utils/formatters'
import type { Project } from '@/types/projects'
import { ADMIN_ONLY_GRANTS, type JobRole } from '@/types/permissions'
import { ExtraRolesPicker } from '@/components/roles/ExtraRolesPicker'
import { jobRolesIn } from '@/lib/roles'
import { PERSON_ROLE_OPTIONS, ROLE_INFO } from '@/content/roles'

/** Project roles a person may hold (enterprise roles E00): the five ranks, then the four job roles. */
const ROLES: UserRole[] = PERSON_ROLE_OPTIONS.map((option) => option.value)
const NEUTRAL_ROLE = 'bg-[var(--color-bg-hover)] text-[var(--color-text)]'
const ROLE_COLORS: Record<UserRole, string> = {
  VIEWER: 'bg-[var(--color-bg-hover)] text-[var(--color-text-secondary)]',
  TESTER: 'bg-[var(--color-bg-secondary)] text-[var(--color-text-secondary)]',
  QA_ENGINEER: 'bg-[var(--status-passed-bg)]/50 text-[var(--status-passed)]',
  QA_LEAD: 'bg-[var(--status-broken-bg)]/50 text-[var(--status-broken)]',
  ADMIN: 'bg-[var(--status-failed-bg)]/50 text-[var(--status-failed)]',
  // Job roles: neutral tokens, never status hues.
  RELEASE_MANAGER: NEUTRAL_ROLE,
  PROJECT_MANAGER: NEUTRAL_ROLE,
  PRODUCT_MANAGER: NEUTRAL_ROLE,
  DEVELOPER: NEUTRAL_ROLE,
  AGENT: 'bg-[var(--color-bg-secondary)] text-[var(--color-text-muted)]',
}

/** The project roles this person may hand out: an administrator all; anyone else not the manager roles (D-17).
 *  A role the member already holds stays in the list, so their row still shows it. */
function grantableRoles(isAdmin: boolean, current?: string): UserRole[] {
  if (isAdmin) return ROLES
  return ROLES.filter((r) => !(ADMIN_ONLY_GRANTS as readonly string[]).includes(r) || r === current)
}

function extrasText(extras: readonly string[] | undefined): string {
  const held = jobRolesIn(extras)
  return held.length ? `+ ${held.map((r) => ROLE_INFO[r].label).join(', ')}` : ''
}

export function ProjectMembersTab({ isAdmin, canManageUsers }: { isAdmin: boolean; canManageUsers: boolean }) {
  const [projects, setProjects] = useState<Project[]>([])
  const [selectedProjectId, setSelectedProjectId] = useState<string>('')
  // W27b: Add Member opens under the top row (one form there); a member's Remove and the QA lead reset ask
  // in a strip at their control; the reset's new password is shown once in the Default QA Lead card.
  const addSlot = useInlineSlot<'add'>()
  const closeAdd = useSlotCloser(addSlot)
  const [confirmingRemove, setConfirmingRemove] = useState<string | null>(null)
  const [confirmingReset, setConfirmingReset] = useState(false)
  const [resetResult, setResetResult] = useState<{ email: string; password: string } | null>(null)
  // The project a reset answer belongs to: an answer for a project no longer selected is not shown.
  const selectedProjectRef = useRef(selectedProjectId)
  useLayoutEffect(() => {
    selectedProjectRef.current = selectedProjectId
  })
  // Pending default-QA-lead selection — committed by the Save button so a
  // mis-click on the picker doesn't immediately fire a PUT.
  const [defaultQaLeadDraft, setDefaultQaLeadDraft] = useState<string>('')
  const [savingDefault, setSavingDefault] = useState(false)
  const [resettingDefaultLead, setResettingDefaultLead] = useState(false)

  // Members come from SWR (keyed on the selected project) rather than a
  // load-on-change effect; local edits below patch the cache via mutate.
  const {
    data: membersData,
    isLoading: loading,
    error: membersError,
    mutate: mutateMembers,
  } = useProjectMembers(selectedProjectId || null)
  const members = useMemo(() => membersData ?? [], [membersData])
  useEffect(() => {
    if (membersError) toast.error('Could not load project members')
  }, [membersError])

  useEffect(() => {
    projectsService.list().then(setProjects).catch(() => {})
  }, [])

  // Reset the draft whenever the selected project changes, seeding from the
  // server value. The dropdown lists only QA_LEAD members of the project +
  // ADMIN users (admin bypass mirrors the backend role-check rule). Synced
  // during render via previous-value tracking rather than a setState-in-effect.
  const selectedProjectObj = projects.find(p => p.id === selectedProjectId)
  const draftSeed = selectedProjectObj?.default_qa_lead_user_id ?? ''
  const draftSeedKey = `${selectedProjectId}|${draftSeed}`
  const [prevDraftSeedKey, setPrevDraftSeedKey] = useState(draftSeedKey)
  if (prevDraftSeedKey !== draftSeedKey) {
    setPrevDraftSeedKey(draftSeedKey)
    setDefaultQaLeadDraft(draftSeed)
  }

  // Candidate list for the Default QA Lead picker. Filter to project members
  // whose role is QA_LEAD — the backend rejects anything else with 400, so
  // surfacing other users in the dropdown would just produce sad clicks.
  const qaLeadCandidates = useMemo(
    () => members.filter(m => m.role === 'QA_LEAD'),
    [members],
  )

  async function handleSaveDefaultQaLead() {
    if (!selectedProjectId) return
    const value = defaultQaLeadDraft || undefined  // backend treats absence as "no change"
    if (!value) {
      toast.error('Pick a QA Lead from the project members.')
      return
    }
    setSavingDefault(true)
    try {
      const updated = await projectsService.update(selectedProjectId, {
        default_qa_lead_user_id: value,
      })
      // Patch the local project list so the seeded draft matches the saved value.
      setProjects(prev => prev.map(p => p.id === updated.id ? updated : p))
      toast.success('Default QA Lead updated')
    } catch (err: unknown) {
      const msg = (err as { response?: { data?: { detail?: string } } })?.response?.data?.detail
      toast.error(msg || 'Failed to update default QA Lead')
    } finally {
      setSavingDefault(false)
    }
  }

  async function handleResetDefaultQaLeadPassword() {
    if (!selectedProjectId) return
    const projectId = selectedProjectId
    setResettingDefaultLead(true)
    try {
      const result = await projectsService.resetDefaultQaLeadPassword(projectId)
      // D-15: the question promises the new password "will be displayed once": it is, in the card (never
      // in a toast), while this project is still the one shown. It is still copied, and a refused copy says
      // so instead of claiming the clipboard holds it.
      const shown = selectedProjectRef.current === projectId
      if (shown) setResetResult({ email: result.email, password: result.password })
      const copied = await copyTextToClipboard(result.password)
      if (copied) {
        toast.success(
          `Password reset for ${result.email}. Copied to clipboard.`,
          { duration: 8000 },
        )
      } else if (shown) {
        toast.success(
          `Password reset for ${result.email}. Copy it below — it is shown once.`,
          { duration: 8000 },
        )
      } else {
        toast.error(`Password reset for ${result.email}, but it could not be copied to the clipboard.`)
      }
    } catch (err: unknown) {
      const msg = (err as { response?: { data?: { detail?: string } } })?.response?.data?.detail
      toast.error(msg || 'Failed to reset password')
    } finally {
      setResettingDefaultLead(false)
    }
  }

  async function handleRemove(userId: string) {
    if (!selectedProjectId) return
    try {
      await userManagementService.removeProjectMember(selectedProjectId, userId)
      toast.success('Member removed')
      mutateMembers(prev => (prev ?? []).filter(m => m.user_id !== userId), { revalidate: false })
    } catch { toast.error('Failed to remove member') }
  }

  async function handleRoleChange(userId: string, role: UserRole) {
    if (!selectedProjectId) return
    try {
      const updated = await userManagementService.updateProjectMemberRole(selectedProjectId, userId, role)
      mutateMembers(
        prev => (prev ?? []).map(m => m.user_id === userId
          ? { ...m, role: updated.role, additional_roles: updated.additional_roles ?? m.additional_roles }
          : m),
        { revalidate: false },
      )
      toast.success('Role updated')
    } catch { toast.error('Failed to update role') }
  }

  // Enterprise roles D-16: a member's extra job roles in this project, edited in a row under theirs.
  const [editingExtrasFor, setEditingExtrasFor] = useState<string | null>(null)
  const [draftExtras, setDraftExtras] = useState<JobRole[]>([])

  function startEditingExtras(member: ProjectMember) {
    setEditingExtrasFor(member.user_id)
    setDraftExtras(jobRolesIn(member.additional_roles))
  }

  async function saveExtras(member: ProjectMember) {
    if (!selectedProjectId) return
    try {
      const updated = await userManagementService.updateProjectMemberRole(
        selectedProjectId, member.user_id, member.role, draftExtras.filter((r) => r !== member.role),
      )
      mutateMembers(
        prev => (prev ?? []).map(m => m.user_id === member.user_id
          ? { ...m, role: updated.role, additional_roles: updated.additional_roles ?? [] }
          : m),
        { revalidate: false },
      )
      setEditingExtrasFor(null)
      toast.success('Extra roles updated')
    } catch (err: unknown) {
      const msg = (err as { response?: { data?: { detail?: string } } })?.response?.data?.detail
      toast.error(msg || 'Failed to update extra roles')
    }
  }

  const selectedProject = selectedProjectObj
  const memberUserIds = new Set(members.map(m => m.user_id))
  const currentDefaultQaLead = members.find(
    m => m.user_id === (selectedProject?.default_qa_lead_user_id ?? ''),
  )

  return (
    <div className="space-y-4">
      <div className="flex items-center gap-3">
        <label htmlFor="member-field-0" className="text-sm text-[var(--color-text-muted)] whitespace-nowrap">Select Project:</label>
        <select id="member-field-0"
          value={selectedProjectId}
          onChange={e => {
            const next = e.target.value
            // The open form, the strips and a shown password belong to the project they were opened for.
            addSlot.guard(() => {
              addSlot.close()
              setConfirmingRemove(null)
              setConfirmingReset(false)
              setResetResult(null)
              setSelectedProjectId(next)
            })
          }}
          className="bg-[var(--color-bg-secondary)] border border-[var(--color-border)] text-[var(--color-text)] text-sm rounded px-3 py-2 focus:outline-none focus:border-[var(--color-border)] flex-1 max-w-xs"
        >
          <option value="">— Pick a project —</option>
          {projects.map(p => <option key={p.id} value={p.id}>{p.name}</option>)}
        </select>
        {selectedProjectId && canManageUsers && (
          <button
            onClick={() => addSlot.open('add')}
            className="btn-primary flex items-center gap-1.5"
          >
            <UserPlus className="h-4 w-4" /> Add Member
          </button>
        )}
      </div>

      {/* W27b: Add Member opens here, under the top row. */}
      {addSlot.openKey === 'add' && selectedProjectId && (
        <AddProjectMemberModal
          slot={addSlot}
          projectId={selectedProjectId}
          projectName={selectedProject?.name ?? ''}
          memberUserIds={memberUserIds}
          isAdmin={isAdmin}
          onClose={() => closeAdd('add')}
          onAdded={member => { mutateMembers(prev => [...(prev ?? []), member], { revalidate: false }); closeAdd('add') }}
        />
      )}

      {/* Default QA Lead card — admin-only edit, everyone can see the current value.
          Hidden until a project is picked + its members have loaded so the
          dropdown options aren't briefly empty on switch. */}
      {selectedProjectId && !loading && (
        <div className="rounded-xl border border-[var(--color-border)] bg-[var(--color-bg-card)] p-4">
          <div className="flex items-start gap-3">
            <span className="inline-flex items-center justify-center rounded-md flex-none mt-0.5"
              style={{ width: 28, height: 28, background: 'color-mix(in srgb, var(--status-broken) 14%, transparent)', color: 'var(--status-broken)' }}
            >
              <ShieldCheck className="h-4 w-4" />
            </span>
            <div className="flex-1 min-w-0">
              <h3 className="text-sm font-semibold text-[var(--color-text)] m-0">Default QA Lead</h3>
              <p className="text-xs text-[var(--color-text-muted)] mt-0.5 leading-snug">
                Every new test suite ingested gets assigned to this user. They become the fallback
                owner when no suite-specific owner is set, and the recipient of auto-assigned failures.
              </p>

              {qaLeadCandidates.length === 0 ? (
                <p className="text-xs text-[var(--status-broken)] bg-[var(--status-broken-bg)]/20 border border-[var(--status-broken-bd)]/30 rounded px-2 py-1.5 mt-2 inline-block">
                  No project members have the QA Lead role yet. Add one below before setting a default.
                </p>
              ) : isAdmin ? (
                <div className="flex items-center gap-2 mt-2 flex-wrap">
                  <select
                    value={defaultQaLeadDraft}
                    onChange={e => setDefaultQaLeadDraft(e.target.value)}
                    className="bg-[var(--color-bg-secondary)] border border-[var(--color-border)] text-[var(--color-text)] text-sm rounded px-3 py-1.5 focus:outline-none focus:border-[var(--color-border)] min-w-[260px]"
                  >
                    <option value="">— Select a QA Lead —</option>
                    {qaLeadCandidates.map(m => (
                      <option key={m.user_id} value={m.user_id}>
                        {m.full_name || m.username} ({m.email})
                      </option>
                    ))}
                  </select>
                  <button
                    onClick={handleSaveDefaultQaLead}
                    disabled={
                      savingDefault
                      || !defaultQaLeadDraft
                      || defaultQaLeadDraft === (selectedProject?.default_qa_lead_user_id ?? '')
                    }
                    className="btn-primary btn-sm flex items-center gap-1.5"
                  >
                    {savingDefault && <LoadingSpinner size="sm" />}
                    {savingDefault ? 'Saving…' : 'Save'}
                  </button>
                </div>
              ) : (
                <p className="text-xs text-[var(--color-text-secondary)] mt-2">
                  Current: {currentDefaultQaLead
                    ? `${currentDefaultQaLead.full_name || currentDefaultQaLead.username} (${currentDefaultQaLead.email})`
                    : 'Not set'}
                  <span className="ml-2 text-[var(--color-text-faint)]">(ADMIN required to change)</span>
                </p>
              )}

              {/* D-82 (owner decision): handing out the shared QA-lead login is an admin's call; the route is ADMIN. */}
              {isAdmin ? (
                <div data-qa-lead-reset-footer="" className="mt-3 pt-3 border-t border-[var(--color-border)]">
                  <div className="flex items-center gap-2 flex-wrap">
                    <button
                      onClick={() => setConfirmingReset(true)}
                      disabled={resettingDefaultLead}
                      className="inline-flex items-center gap-1.5 text-xs px-3 py-1.5 rounded-lg border border-[var(--color-border)] bg-[var(--color-bg-secondary)] text-[var(--color-text-secondary)] hover:bg-[var(--color-bg-hover)] disabled:opacity-50"
                      title="Reset the auto-provisioned default QA Lead user's password"
                    >
                      {resettingDefaultLead ? <LoadingSpinner size="sm" /> : <KeyRound className="h-3.5 w-3.5" />}
                      {resettingDefaultLead ? 'Resetting…' : 'Reset QA Lead password'}
                    </button>
                    <span className="text-2xs text-[var(--color-text-faint)]">
                      New password is copied to your clipboard.
                    </span>
                  </div>
                  <p data-shared-login-note="" className="text-2xs text-[var(--color-text-muted)] mt-1.5 leading-snug">
                    This is a shared login. Whoever has the password signs in as this project&rsquo;s QA lead, and what they
                    do is recorded under that account, not their own name. The reset itself is recorded under yours.
                  </p>
                </div>
              ) : (
                <p data-shared-login-note="" className="mt-3 pt-3 border-t border-[var(--color-border)] text-2xs text-[var(--color-text-muted)] leading-snug">
                  The project&rsquo;s shared QA-lead login is reset by an administrator.
                </p>
              )}
              {isAdmin && confirmingReset && (
                <div className="mt-3">
                  <InlineConfirm
                    message={<>Reset the password of this project’s auto-provisioned QA Lead user? The new password will be displayed once — copy it before closing.</>}
                    confirmLabel="Reset password"
                    tone="danger"
                    onConfirm={() => { setConfirmingReset(false); void handleResetDefaultQaLeadPassword() }}
                    onCancel={() => setConfirmingReset(false)}
                  />
                </div>
              )}
              {/* D-15: the new password, shown once (never in a toast or a status region), until Done. */}
              {resetResult && (
                <div
                  data-qa-lead-reset-result=""
                  className="mt-3 space-y-2 rounded border border-[var(--status-broken-bd)]/50 bg-[var(--color-bg-secondary)] p-3"
                >
                  <p className="m-0 text-xs text-[var(--color-text-muted)]">
                    New password for <strong className="text-[var(--color-text)]">{resetResult.email}</strong>
                  </p>
                  <code className="block break-all text-sm font-bold text-[var(--status-broken)]">{resetResult.password}</code>
                  <div className="flex justify-end gap-2">
                    <button
                      type="button"
                      onClick={async () => {
                        const ok = await copyTextToClipboard(resetResult.password)
                        if (ok) toast.success('Copied!')
                        else toast.error('Clipboard access denied — copy manually')
                      }}
                      className="text-sm text-[var(--color-text)] hover:text-[var(--color-text-secondary)] px-3 py-1.5"
                    >
                      Copy
                    </button>
                    <button
                      type="button"
                      onClick={() => setResetResult(null)}
                      className="bg-[var(--color-bg-hover)] hover:bg-[var(--color-bg-card)] text-[var(--color-text)] text-sm px-4 py-2 rounded"
                    >
                      Done
                    </button>
                  </div>
                </div>
              )}
            </div>
          </div>
        </div>
      )}

      {!selectedProjectId ? (
        <div className="text-center py-16 text-[var(--color-text-muted)] text-sm">
          Select a project to view and manage its members.
        </div>
      ) : loading ? (
        <div className="flex justify-center py-12"><LoadingSpinner size="lg" /></div>
      ) : members.length === 0 ? (
        <div className="text-center py-16 text-[var(--color-text-muted)] text-sm">
          No members assigned to <span className="text-[var(--color-text-secondary)]">{selectedProject?.name}</span> yet.
          {canManageUsers && (
            <button onClick={() => addSlot.open('add')} className="ml-2 text-[var(--color-text)] hover:text-[var(--color-text-secondary)] underline">
              Add the first member
            </button>
          )}
        </div>
      ) : (
        <div className="rounded-xl border border-[var(--color-border)] overflow-hidden">
          <table className="w-full text-sm">
            <thead className="bg-[var(--color-bg-secondary)]/80">
              <tr>
                <th className="px-4 py-3 text-left text-xs font-semibold text-[var(--color-text-muted)] uppercase tracking-wider">User</th>
                <th className="px-4 py-3 text-left text-xs font-semibold text-[var(--color-text-muted)] uppercase tracking-wider">Email</th>
                <th className="px-4 py-3 text-left text-xs font-semibold text-[var(--color-text-muted)] uppercase tracking-wider">Project Role</th>
                <th className="px-4 py-3 text-left text-xs font-semibold text-[var(--color-text-muted)] uppercase tracking-wider">Added</th>
                {isAdmin && <th className="px-4 py-3 text-right text-xs font-semibold text-[var(--color-text-muted)] uppercase tracking-wider">Actions</th>}
              </tr>
            </thead>
            <tbody className="divide-y divide-[var(--color-border)]">
              {members.map(m => (
                <Fragment key={m.id}>
                <tr className="hover:bg-[var(--color-bg-secondary)]/60 transition-colors">
                  <td className="px-4 py-3 text-[var(--color-text)] font-medium">
                    {m.full_name || m.username}
                    {m.source?.startsWith('scim:') && (
                      <span className="ml-2 text-xs font-normal text-[var(--color-text-muted)]" data-testid="member-source">
                        via SCIM group {m.source.slice('scim:'.length)}
                      </span>
                    )}
                  </td>
                  <td className="px-4 py-3 text-[var(--color-text-muted)]">{m.email}</td>
                  <td className="px-4 py-3">
                    {canManageUsers ? (
                      <select
                        value={m.role}
                        onChange={e => handleRoleChange(m.user_id, e.target.value as UserRole)}
                        className="text-xs rounded px-2 py-1 border border-transparent bg-[var(--color-bg-hover)] text-[var(--color-text-secondary)] focus:outline-none"
                      >
                        {grantableRoles(isAdmin, m.role).map(r => <option key={r} value={r} title={ROLE_INFO[r].description}>{r}</option>)}
                      </select>
                    ) : (
                      <span className={`text-xs px-2 py-0.5 rounded font-medium ${ROLE_COLORS[m.role] || 'bg-[var(--color-bg-hover)] text-[var(--color-text-secondary)]'}`}>{m.role}</span>
                    )}
                    {extrasText(m.additional_roles) && (
                      <div data-extra-roles-line="" className="mt-0.5 max-w-[180px] truncate text-2xs text-[var(--color-text-muted)]"
                        title={extrasText(m.additional_roles)}>
                        {extrasText(m.additional_roles)}
                      </div>
                    )}
                    {canManageUsers && m.role !== 'AGENT' && editingExtrasFor !== m.user_id && (
                      <button
                        type="button"
                        data-edit-extra-roles=""
                        onClick={() => startEditingExtras(m)}
                        className="mt-0.5 block text-2xs text-[var(--color-text-muted)] hover:text-[var(--color-text)] underline"
                      >
                        Extra roles
                      </button>
                    )}
                    {editingExtrasFor === m.user_id && (
                      <div className="mt-2 w-[320px] space-y-2" data-extra-roles-editor="">
                        <ExtraRolesPicker
                          idPrefix={`member-extra-${m.user_id}`}
                          value={draftExtras}
                          onChange={setDraftExtras}
                          primary={m.role}
                          exclude={isAdmin ? [] : ADMIN_ONLY_GRANTS}
                          hint="Only in this project. What they may change here is the lower of this and their account roles."
                        />
                        <div className="flex gap-2">
                          <button type="button" onClick={() => void saveExtras(m)}
                            className="text-xs px-2 py-1 rounded bg-[var(--color-bg-hover)] text-[var(--color-text)]">Save</button>
                          <button type="button" onClick={() => setEditingExtrasFor(null)}
                            className="text-xs px-2 py-1 text-[var(--color-text-muted)]">Cancel</button>
                        </div>
                      </div>
                    )}
                  </td>
                  <td className="px-4 py-3 text-[var(--color-text-muted)] text-xs">
                    {formatDay(m.created_at)}
                  </td>
                  {isAdmin && (
                    <td className="px-4 py-3 text-right">
                      <button
                        onClick={() => setConfirmingRemove(m.user_id)}
                        className="text-[var(--status-failed)]/70 hover:text-[var(--status-failed)] p-1 rounded transition-colors"
                        title="Remove from project"
                      >
                        <UserMinus className="h-4 w-4" />
                      </button>
                    </td>
                  )}
                </tr>
                {/* W27b: Remove asks under the member's row (admin only, so the table has its 5 columns). */}
                {confirmingRemove === m.user_id && (
                  <InlineRowSection colSpan={5}>
                    <InlineConfirm
                      message="Remove this user from the project?"
                      confirmLabel="Remove"
                      tone="danger"
                      onConfirm={() => { setConfirmingRemove(null); void handleRemove(m.user_id) }}
                      onCancel={() => setConfirmingRemove(null)}
                    />
                  </InlineRowSection>
                )}
                </Fragment>
              ))}
            </tbody>
          </table>
        </div>
      )}

    </div>
  )
}

interface AddProjectMemberModalProps {
  projectId: string
  projectName: string
  /** Users already in the project: the search leaves them out. */
  memberUserIds: Set<string>
  /** An administrator is offered every role; anyone else not the manager roles (D-17). */
  isAdmin?: boolean
  onClose: () => void
  onAdded: (member: ProjectMember) => void
  /** W27b: the tab's Add Member slot (dirty tracking + the discard question). */
  slot?: InlineSlot
}

/** Add Member, in the page under the tab's top row (W27b; it was a modal dialog). */
function AddProjectMemberModal({ projectId, projectName, memberUserIds, isAdmin = false, onClose, onAdded, slot }: AddProjectMemberModalProps) {
  const [userId, setUserId] = useState('')
  // ADM-03: the picker searches the SERVER (username, email, full name), so a
  // user beyond the first page is found by typing; it used to load one page of
  // 50 and could not offer anyone else.
  const [search, setSearch] = useState('')
  const [query, setQuery] = useState('')
  useEffect(() => {
    const id = setTimeout(() => setQuery(search.trim()), 300)
    return () => clearTimeout(id)
  }, [search])
  const { data: found, isLoading: usersLoading, error: usersError } = useUsersPage({
    is_active: true,
    page_size: 20,
    ...(query ? { q: query } : {}),
  })
  const nonMembers: UserItem[] = (Array.isArray(found?.items) ? found.items : []).filter(
    u => !memberUserIds.has(u.id) && u.is_active,
  )
  const moreThanShown = found?.total != null && found.total > (found.items?.length ?? 0)
  const [role, setRole] = useState<UserRole>('TESTER')
  const [extras, setExtras] = useState<JobRole[]>([])
  const [saving, setSaving] = useState(false)

  async function handleAdd() {
    if (!userId) { toast.error('Select a user'); return }
    setSaving(true)
    try {
      const chosenExtras = extras.filter((r) => r !== role)
      const member = chosenExtras.length
        ? await userManagementService.addProjectMember(projectId, userId, role, chosenExtras)
        : await userManagementService.addProjectMember(projectId, userId, role)
      toast.success('Member added successfully')
      onAdded(member)
    } catch (err: unknown) {
      const msg = (err as { response?: { data?: { detail?: string } } })?.response?.data?.detail
      toast.error(msg || 'Failed to add member')
    } finally {
      setSaving(false)
    }
  }

  return (
    <InlineFormSection
      title={<>Add Member to {projectName}</>}
      titleId="add-member-title"
      description={<p className="m-0 text-xs">Assign a user to this project with a specific role.</p>}
      onClose={onClose}
      canClose={!saving}
      showClose={false}
      slot={slot}
      footer={
        <>
          <button onClick={onClose} className="px-4 py-2 text-sm text-[var(--color-text-muted)] hover:text-[var(--color-text)]">Cancel</button>
          <button
            onClick={handleAdd}
            disabled={saving || !userId}
            className="btn-primary flex items-center gap-2"
          >
            {saving ? <LoadingSpinner size="sm" /> : <UserPlus className="h-4 w-4" />}
            {saving ? 'Adding…' : 'Add Member'}
          </button>
        </>
      }
    >
        <div className="max-w-2xl space-y-3">
          <div>
            <label htmlFor="member-user-search" className="block text-xs text-[var(--color-text-muted)] mb-1">User</label>
            <input
              id="member-user-search"
              type="search"
              placeholder="Search name, username or email"
              value={search}
              maxLength={100}
              onChange={e => { setSearch(e.target.value); setUserId('') }}
              className="mb-2 w-full bg-[var(--color-bg-secondary)] border border-[var(--color-border-light)] rounded-lg px-3 py-2 text-sm text-[var(--color-text)] focus:outline-none focus:border-[var(--color-border)]"
            />
            {usersError ? (
              <p className="flex items-center gap-2 text-xs text-[var(--status-broken)] py-2">
                <AlertTriangle className="h-3.5 w-3.5 shrink-0" />
                Could not load users. Check your permissions (QA Lead or higher required).
              </p>
            ) : usersLoading && !found ? (
              <div className="flex items-center gap-2 text-xs text-[var(--color-text-muted)] py-2">
                <LoadingSpinner size="sm" /> Loading users…
              </div>
            ) : nonMembers.length === 0 ? (
              <p className="text-xs text-[var(--color-text-muted)] py-2">
                {query ? `No user outside this project matches “${query}”.` : 'All users are already members of this project.'}
              </p>
            ) : (
              <select
                value={userId}
                onChange={e => setUserId(e.target.value)}
                className="w-full bg-[var(--color-bg-secondary)] border border-[var(--color-border-light)] rounded-lg px-3 py-2 text-sm text-[var(--color-text)] focus:outline-none focus:border-[var(--color-border)]"
              >
                <option value="">— Select user —</option>
                {nonMembers.map(u => (
                  <option key={u.id} value={u.id}>{u.full_name || u.username} ({u.email})</option>
                ))}
              </select>
            )}
            {moreThanShown && !usersError && (
              <p className="mt-1 text-xs text-[var(--color-text-muted)]">
                Showing the first {found?.items.length} of {found?.total} matches — type more to narrow.
              </p>
            )}
          </div>
          <div>
            <label htmlFor="member-field-1" className="block text-xs text-[var(--color-text-muted)] mb-1">Project Role</label>
            <select id="member-field-1"
              value={role}
              onChange={e => setRole(e.target.value as UserRole)}
              className="w-full bg-[var(--color-bg-secondary)] border border-[var(--color-border-light)] rounded-lg px-3 py-2 text-sm text-[var(--color-text)] focus:outline-none focus:border-[var(--color-border)]"
            >
              {grantableRoles(isAdmin).map(r => <option key={r} value={r} title={ROLE_INFO[r].description}>{r}</option>)}
            </select>
          </div>
        </div>
        <div className="mt-3">
          <ExtraRolesPicker idPrefix="member-add-extra" value={extras} onChange={setExtras} primary={role}
            exclude={isAdmin ? [] : ADMIN_ONLY_GRANTS}
            hint="Only in this project. What they may change here is the lower of this and their account roles." />
        </div>
    </InlineFormSection>
  )
}
