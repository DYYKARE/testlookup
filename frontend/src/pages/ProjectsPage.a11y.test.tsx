/**
 * The project forms must be usable with a screen reader.
 *
 * Found during UAT of the onboarding journey — the first real task a new user
 * performs. Every field in the "New Project" dialog rendered a visible
 * `<label>` ("Project Name *", "Slug *", …) that was **not associated with its
 * control**: no `htmlFor`, no wrapping `<label>`, no `aria-label`. Measured live
 * on the deployment, all five create-dialog inputs reported:
 *
 *     hasIdLabel: false, hasWrappingLabel: false, ariaLabel: null,
 *     ariaLabelledBy: null   // only a placeholder
 *
 * A screen reader therefore announces "edit text, blank" for the required
 * Project Name field, and because placeholders vanish on first keystroke even a
 * sighted user loses the field name while typing. That is WCAG 2.1 **1.3.1
 * Info and Relationships** and **3.3.2 Labels or Instructions**, on the primary
 * onboarding form.
 *
 * These query by accessible name only — `getByLabelText` resolves through the
 * same accessibility tree a screen reader uses, so they fail on unassociated
 * markup and pass once `htmlFor`/`id` are wired.
 */
import { render, screen, waitFor, fireEvent, within } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

vi.mock('@/services/projectsService', () => ({
  projectsService: {
    list: vi.fn(async () => []),
    getAll: vi.fn(async () => []),
    create: vi.fn(async () => ({})),
    update: vi.fn(async () => ({})),
    remove: vi.fn(async () => ({})),
    delete: vi.fn(async () => ({})),
  },
}))

// zustand store: the page calls it with a selector, so the mock must apply one.
const storeState = {
  setActiveProject: vi.fn(),
  refreshProjects: vi.fn(async () => []),   // resolves to the project list
  activeProjectId: null,
  activeProject: null,
  projects: [],
}
vi.mock('@/store/projectStore', () => ({
  useProjectStore: (selector?: (s: typeof storeState) => unknown) =>
    (selector ? selector(storeState) : storeState),
  ALL_PROJECTS_ID: 'all',
}))

vi.mock('@/hooks/usePermissions', () => ({
  usePermissions: () => ({ isAdmin: true, isQaLead: true, canEdit: true, canManageProjects: true }),
}))

vi.mock('react-hot-toast', () => ({
  default: Object.assign(vi.fn(), { success: vi.fn(), error: vi.fn() }),
}))

// D-81: the New Project form reads the effective offline ceiling.
const aiMode = vi.hoisted(() => ({ offline: false }))
vi.mock('@/hooks/useAIConfig', () => ({ useAIConfig: () => ({ data: { ai_offline_mode: aiMode.offline } }) }))

import ProjectsPage from './ProjectsPage'
import { projectsService } from '@/services/projectsService'
import { expectTemplateHeader } from '@/test/expectTemplateHeader'

const REQUIRED = [/project name/i, /slug/i]
const OPTIONAL = [/description/i, /jira project key/i, /ocp namespace/i]

async function openCreateDialog() {
  render(<ProjectsPage />)
  const btn = await screen.findByRole('button', { name: /new project/i })
  btn.focus()
  fireEvent.click(btn)
  await waitFor(() => expect(screen.getByText(/project name/i)).toBeTruthy())
  return btn
}

describe('ProjectsPage accessibility', () => {
  it('gives every create-dialog field an accessible name', async () => {
    await openCreateDialog()
    for (const label of [...REQUIRED, ...OPTIONAL]) {
      const field = screen.getByLabelText(label)
      expect(field).toBeTruthy()
    }
  })

  it('keeps the required fields required once they are labelled', async () => {
    await openCreateDialog()
    for (const label of REQUIRED) {
      expect((screen.getByLabelText(label) as HTMLInputElement).required).toBe(true)
    }
  })

  it('does not rely on placeholder text as the accessible name', async () => {
    await openCreateDialog()
    const name = screen.getByLabelText(/project name/i) as HTMLInputElement
    const id = name.getAttribute('id')
    // A placeholder is a hint, not a name: it disappears on input and several
    // screen readers ignore it entirely.
    expect(id).toBeTruthy()
    expect(document.querySelector(`label[for="${id}"]`)).toBeTruthy()
  })

  // W27b: New Project renders in the page (the in-page keyboard contract replaces the Tab trap): focus moves
  // in on Project Name, Tab from the last control is NOT prevented, Escape closes, focus returns to New Project.
  it('takes focus, does not trap Tab, closes on Escape, and restores the New Project trigger', async () => {
    const trigger = await openCreateDialog()
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    expect(document.querySelector('[aria-modal]')).toBeNull()
    const section = screen.getByRole('region', { name: 'New Project' })
    const focusable = Array.from(section.querySelectorAll<HTMLElement>(
      'button:not([disabled]),textarea:not([disabled]),input:not([disabled]),select:not([disabled])',
    ))
    const first = focusable[0]
    const last = focusable[focusable.length - 1]

    expect(screen.getByLabelText(/project name/i)).toHaveFocus()
    last.focus()
    expect(fireEvent.keyDown(last, { key: 'Tab' }), 'Tab is not trapped').toBe(true)
    expect(last).toHaveFocus()
    first.focus()
    expect(fireEvent.keyDown(first, { key: 'Tab', shiftKey: true }), 'Shift+Tab is not trapped').toBe(true)
    expect(first).toHaveFocus()

    screen.getByLabelText(/project name/i).focus()
    fireEvent.keyDown(screen.getByLabelText(/project name/i), { key: 'Escape' })
    expect(screen.queryByRole('region', { name: 'New Project' })).not.toBeInTheDocument()
    expect(trigger).toHaveFocus()
  })
})

describe('ProjectsPage — New Project says what is permanent and what is optional (D-81)', () => {
  afterEach(() => { aiMode.offline = false })

  it("says the slug cannot be changed later, as the slug field's description", async () => {
    await openCreateDialog()
    expect(screen.getByLabelText(/slug/i)).toHaveAccessibleDescription('Used in links and API calls. It cannot be changed later.')
  })

  it('puts Jira Project Key and OCP Namespace in a collapsed "Integrations (optional)" group', async () => {
    await openCreateDialog()
    const group = document.querySelector('[data-np-integrations]') as HTMLElement
    expect(group).not.toBeNull()
    const toggle = within(group).getByRole('button', { name: 'Integrations (optional)' })
    expect(toggle).toHaveAttribute('aria-expanded', 'false')
    expect(group).toContainElement(screen.getByLabelText(/jira project key/i))
    expect(group).toContainElement(screen.getByLabelText(/ocp namespace/i))
    expect(screen.getByLabelText(/ocp namespace/i)).not.toBeVisible()
    fireEvent.click(toggle)
    expect(toggle).toHaveAttribute('aria-expanded', 'true')
    expect(screen.getByLabelText(/ocp namespace/i)).toBeVisible()
    expect(document.querySelector('[data-np-offline]')).toBeNull()
  })

  it('offline, the group says the fields are not used', async () => {
    aiMode.offline = true
    await openCreateDialog()
    expect(document.querySelector('[data-np-offline]')).toHaveTextContent('Not used while offline mode is on.')
  })
})

describe('ProjectsPage — the settings page template (UX redesign P5)', () => {
  it('has the compact header with the route help topic; New Project stays its one action', async () => {
    render(<ProjectsPage />)
    const newProject = await screen.findByRole('button', { name: /new project/i })
    expectTemplateHeader('Projects', '/projects')
    expect(newProject.closest('[data-page-header]')).not.toBeNull()
  })
})

// ── W27b PAN-05: the project forms and the Archive question are in the page ──

const LEGACY = { id: 'p-legacy', name: 'Legacy portal', slug: 'legacy-portal', description: '', is_active: true, created_at: '2026-01-07T09:00:00Z', tags: [] }
const OTHER = { id: 'p-other', name: 'Storefront', slug: 'storefront', description: '', is_active: true, created_at: '2026-01-08T09:00:00Z', tags: [] }

async function renderWithCards() {
  storeState.refreshProjects.mockImplementation(async () => [LEGACY, OTHER] as never[])
  render(<ProjectsPage />)
  await screen.findByText(LEGACY.name)
  return {
    card: (name: string) => screen.getByText(name, { selector: 'p' }).closest('.card') as HTMLElement,
  }
}

describe('ProjectsPage in the page (W27b)', () => {
  afterEach(() => {
    storeState.refreshProjects.mockImplementation(async () => [])
    vi.mocked(projectsService.delete).mockClear()
    storeState.setActiveProject.mockClear()
    vi.restoreAllMocks()
  })

  it('New Project opens right under the page header, as a region (no dialog)', async () => {
    await renderWithCards()
    fireEvent.click(screen.getByRole('button', { name: 'New Project' }))
    const section = screen.getByRole('region', { name: 'New Project' })
    expect(document.querySelector('[data-page-header]')?.nextElementSibling).toBe(section)
    expect(screen.getByRole('button', { name: 'Close new project dialog' })).toBeInTheDocument()
    expect(screen.queryByRole('dialog')).toBeNull()

    // The header button stays reachable while the form is open (no backdrop): clicking it again keeps what is typed.
    fireEvent.change(screen.getByLabelText('Project Name *'), { target: { value: 'Payment Gateway API' } })
    fireEvent.click(screen.getByRole('button', { name: 'New Project' }))
    expect(screen.getByLabelText('Project Name *')).toHaveValue('Payment Gateway API')
    expect(screen.getByLabelText('Slug *')).toHaveValue('payment-gateway-api')
  })

  it('a card\'s Edit opens Edit Project as a full-width grid row right after that card; one project form at a time', async () => {
    const { card } = await renderWithCards()
    fireEvent.click(within(card(LEGACY.name)).getByTitle('Edit'))
    const section = screen.getByRole('region', { name: 'Edit Project' })
    const row = section.closest('[data-in-page-row]') as HTMLElement
    expect(row).toHaveClass('col-span-full')
    expect(card(LEGACY.name).nextElementSibling).toBe(row)
    expect(within(section).getByLabelText('Project Name *')).toHaveValue(LEGACY.name)
    expect(storeState.setActiveProject, 'opening the form never selects the card').not.toHaveBeenCalled()

    // Clean: New Project replaces it at once.
    fireEvent.click(screen.getByRole('button', { name: 'New Project' }))
    expect(screen.queryByRole('region', { name: 'Edit Project' })).toBeNull()
    expect(screen.getByRole('region', { name: 'New Project' })).toBeInTheDocument()

    // Typed: replacing it asks first, and Keep editing keeps it.
    fireEvent.change(screen.getByLabelText('Project Name *'), { target: { value: 'Typed' } })
    fireEvent.click(within(card(OTHER.name)).getByTitle('Edit'))
    const question = within(screen.getByRole('region', { name: 'New Project' })).getByRole('group')
    expect(question).toHaveTextContent('Discard your changes to "New Project"?')
    fireEvent.click(within(question).getByRole('button', { name: 'Keep editing' }))
    expect(screen.getByLabelText('Project Name *')).toHaveValue('Typed')
    expect(screen.queryByRole('region', { name: 'Edit Project' })).toBeNull()
  })

  // D-66: two icon buttons named only by a title, the second a red bin that read as Delete for an Archive action.
  it('D-66: a card\'s buttons are named "Edit <project>" and "Archive <project>"; none is called Delete or drawn as a bin', async () => {
    const { card } = await renderWithCards()
    const own = card(OTHER.name)
    expect(within(own).getByRole('button', { name: 'Edit Storefront' })).toBeInTheDocument()
    const archive = within(own).getByRole('button', { name: 'Archive Storefront' })
    expect(archive.querySelector('svg.lucide-archive-x')).not.toBeNull()
    expect(own.querySelector('svg.lucide-trash-2, svg.lucide-trash')).toBeNull()
    expect(within(own).queryByRole('button', { name: /delete/i })).toBeNull()
    expect(archive.className).not.toMatch(/(^|\s)text-\[var\(--status-failed\)\]/)
  })

  // D-20's fallback: inside the ≈ 199 px card at 1280 the strip's Cancel + Archive left only 21 px (< 40 px), so it
  // asks in the full-width grid row right after the card, where Edit opens.
  it('Archive asks in the full-width row right after its card; the trigger sends nothing, the strip\'s Archive sends once; no native confirm', async () => {
    const confirmSpy = vi.spyOn(window, 'confirm')
    const { card } = await renderWithCards()
    fireEvent.click(within(card(LEGACY.name)).getByTitle('Archive'))
    const strip = document.querySelector('[data-inline-confirm]') as HTMLElement
    expect(strip, 'the question is asked').not.toBeNull()
    const row = strip.closest('[data-in-page-row]') as HTMLElement
    expect(row).toHaveClass('col-span-full')
    expect(card(LEGACY.name).nextElementSibling, 'right after its card').toBe(row)
    expect(card(LEGACY.name).contains(strip), 'not inside the select-on-click card').toBe(false)
    expect(strip.querySelector('p')?.textContent).toBe('Archive project "Legacy portal"? It will be hidden but not deleted.')
    expect(strip.querySelector('strong')?.textContent).toBe(LEGACY.name)
    expect(projectsService.delete, 'the trigger sends nothing').not.toHaveBeenCalled()

    fireEvent.click(within(strip).getByRole('button', { name: 'Cancel' }))
    expect(document.querySelector('[data-inline-confirm]')).toBeNull()
    expect(projectsService.delete).not.toHaveBeenCalled()

    fireEvent.click(within(card(LEGACY.name)).getByTitle('Archive'))
    const again = document.querySelector('[data-inline-confirm-action]') as HTMLElement
    expect(again).toHaveTextContent('Archive')
    fireEvent.click(again)
    await waitFor(() => expect(projectsService.delete).toHaveBeenCalledTimes(1))
    expect(projectsService.delete).toHaveBeenCalledWith(LEGACY.id)
    expect(confirmSpy).not.toHaveBeenCalled()
    expect(storeState.setActiveProject, 'archiving never selects the card').not.toHaveBeenCalled()
  })
})

// ── W28 TCM-02: Edit Project's "Require review before a test case becomes Active" ──

describe('Edit Project review setting (W28)', () => {
  const REVIEWED = { ...OTHER, require_case_review: true }

  afterEach(() => {
    storeState.refreshProjects.mockImplementation(async () => [])
    vi.mocked(projectsService.update).mockClear()
  })

  async function openEdit(projects: unknown[], name: string) {
    storeState.refreshProjects.mockImplementation(async () => projects as never[])
    render(<ProjectsPage />)
    await screen.findByText(name)
    const card = screen.getByText(name, { selector: 'p' }).closest('.card') as HTMLElement
    fireEvent.click(within(card).getByTitle('Edit'))
    return screen.getByRole('region', { name: 'Edit Project' })
  }

  it('is prefilled from the project, sits after Tags and before Integrations, and is left out of an untouched PUT', async () => {
    const section = await openEdit([LEGACY, REVIEWED], REVIEWED.name)
    const box = within(section).getByLabelText('Require review before a test case becomes Active') as HTMLInputElement
    expect(box.type).toBe('checkbox')
    expect(box.id).toBe('ep-require-review')
    expect(box).toBeChecked()
    expect(within(section).getByText(
      'When on, a test case needs an approved review before it can be made Active. A QA lead or administrator can approve their own case with a reason.',
    )).toBeInTheDocument()
    const order = Array.from(section.querySelectorAll('#ep-tags, #ep-require-review, #ep-jira')).map((el) => el.id)
    expect(order).toEqual(['ep-tags', 'ep-require-review', 'ep-jira'])

    fireEvent.change(within(section).getByLabelText('Description'), { target: { value: 'Payments' } })
    fireEvent.click(within(section).getByRole('button', { name: 'Save Changes' }))
    await waitFor(() => expect(projectsService.update).toHaveBeenCalledTimes(1))
    expect(projectsService.update).toHaveBeenCalledWith(REVIEWED.id, { description: 'Payments' })
  })

  it('a project without the field reads unticked; ticking it sends exactly require_case_review: true', async () => {
    const section = await openEdit([LEGACY, OTHER], LEGACY.name)
    const box = within(section).getByLabelText('Require review before a test case becomes Active')
    expect(box).not.toBeChecked()
    fireEvent.click(box)
    fireEvent.click(within(section).getByRole('button', { name: 'Save Changes' }))
    await waitFor(() => expect(projectsService.update).toHaveBeenCalledTimes(1))
    expect(projectsService.update).toHaveBeenCalledWith(LEGACY.id, { require_case_review: true })
  })

  it('unticking a reviewed project sends require_case_review: false (a false is applied by the PUT)', async () => {
    const section = await openEdit([LEGACY, REVIEWED], REVIEWED.name)
    fireEvent.click(within(section).getByLabelText('Require review before a test case becomes Active'))
    fireEvent.click(within(section).getByRole('button', { name: 'Save Changes' }))
    await waitFor(() => expect(projectsService.update).toHaveBeenCalledTimes(1))
    expect(projectsService.update).toHaveBeenCalledWith(REVIEWED.id, { require_case_review: false })
  })
})

// ── W36 STRAT-03: Edit Project's "Suggest Jira epics for recurring failure clusters" (opt-in, default off) ──

describe('Edit Project cluster epic opt-in (W36)', () => {
  const LABEL = 'Suggest Jira epics for recurring failure clusters'
  const OPTED_IN = { ...OTHER, cluster_epic_suggestions: true }

  afterEach(() => {
    storeState.refreshProjects.mockImplementation(async () => [])
    vi.mocked(projectsService.update).mockClear()
  })

  async function openEdit(projects: unknown[], name: string) {
    storeState.refreshProjects.mockImplementation(async () => projects as never[])
    render(<ProjectsPage />)
    await screen.findByText(name)
    const card = screen.getByText(name, { selector: 'p' }).closest('.card') as HTMLElement
    fireEvent.click(within(card).getByTitle('Edit'))
    return screen.getByRole('region', { name: 'Edit Project' })
  }

  it('sits right after "Require review", says what it does, and is left out of an untouched PUT', async () => {
    const section = await openEdit([LEGACY, OPTED_IN], OPTED_IN.name)
    const box = within(section).getByLabelText(LABEL) as HTMLInputElement
    expect(box.type).toBe('checkbox')
    expect(box).toBeChecked()
    expect(box).toHaveAccessibleDescription(
      "Shows a 'Create epic' action on failure clusters that recur in 3 or more runs. Nothing is filed until someone clicks it.",
    )
    const order = Array.from(section.querySelectorAll('#ep-require-review, #ep-cluster-epics, #ep-jira')).map((el) => el.id)
    expect(order).toEqual(['ep-require-review', 'ep-cluster-epics', 'ep-jira'])

    fireEvent.change(within(section).getByLabelText('Description'), { target: { value: 'Payments' } })
    fireEvent.click(within(section).getByRole('button', { name: 'Save Changes' }))
    await waitFor(() => expect(projectsService.update).toHaveBeenCalledTimes(1))
    expect(projectsService.update).toHaveBeenCalledWith(OPTED_IN.id, { description: 'Payments' })
  })

  it('a project without the field reads unticked (default off); ticking it sends exactly cluster_epic_suggestions: true', async () => {
    const section = await openEdit([LEGACY, OTHER], LEGACY.name)
    const box = within(section).getByLabelText(LABEL)
    expect(box).not.toBeChecked()
    fireEvent.click(box)
    fireEvent.click(within(section).getByRole('button', { name: 'Save Changes' }))
    await waitFor(() => expect(projectsService.update).toHaveBeenCalledTimes(1))
    expect(projectsService.update).toHaveBeenCalledWith(LEGACY.id, { cluster_epic_suggestions: true })
  })

  it('unticking an opted-in project sends cluster_epic_suggestions: false', async () => {
    const section = await openEdit([LEGACY, OPTED_IN], OPTED_IN.name)
    fireEvent.click(within(section).getByLabelText(LABEL))
    fireEvent.click(within(section).getByRole('button', { name: 'Save Changes' }))
    await waitFor(() => expect(projectsService.update).toHaveBeenCalledTimes(1))
    expect(projectsService.update).toHaveBeenCalledWith(OPTED_IN.id, { cluster_epic_suggestions: false })
  })
})

// ── Edit Project's "Do not keep uploaded report files" (migration 0272; opt-in, default off) ──

describe('Edit Project raw-upload opt-out', () => {
  const LABEL = 'Do not keep uploaded report files'
  const OPTED_OUT = { ...OTHER, discard_raw_uploads: true }

  afterEach(() => {
    storeState.refreshProjects.mockImplementation(async () => [])
    vi.mocked(projectsService.update).mockClear()
  })

  async function openEdit(projects: unknown[], name: string) {
    storeState.refreshProjects.mockImplementation(async () => projects as never[])
    render(<ProjectsPage />)
    await screen.findByText(name)
    const card = screen.getByText(name, { selector: 'p' }).closest('.card') as HTMLElement
    fireEvent.click(within(card).getByTitle('Edit'))
    return screen.getByRole('region', { name: 'Edit Project' })
  }

  it('says what is lost, reads the saved choice, and is left out of an untouched PUT', async () => {
    const section = await openEdit([LEGACY, OPTED_OUT], OPTED_OUT.name)
    const box = within(section).getByLabelText(LABEL) as HTMLInputElement
    expect(box.type).toBe('checkbox')
    expect(box).toBeChecked()
    expect(box).toHaveAccessibleDescription(expect.stringContaining('the original file is not'))

    fireEvent.change(within(section).getByLabelText('Description'), { target: { value: 'Payments' } })
    fireEvent.click(within(section).getByRole('button', { name: 'Save Changes' }))
    await waitFor(() => expect(projectsService.update).toHaveBeenCalledTimes(1))
    expect(projectsService.update).toHaveBeenCalledWith(OPTED_OUT.id, { description: 'Payments' })
  })

  it('a project without the field reads unticked; ticking it sends exactly discard_raw_uploads: true', async () => {
    const section = await openEdit([LEGACY, OTHER], LEGACY.name)
    const box = within(section).getByLabelText(LABEL)
    expect(box).not.toBeChecked()
    fireEvent.click(box)
    fireEvent.click(within(section).getByRole('button', { name: 'Save Changes' }))
    await waitFor(() => expect(projectsService.update).toHaveBeenCalledTimes(1))
    expect(projectsService.update).toHaveBeenCalledWith(LEGACY.id, { discard_raw_uploads: true })
  })
})
