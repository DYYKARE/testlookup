import { render, screen, fireEvent, waitFor, within } from '@testing-library/react'
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import FailureAnalysisPage, {
  buildFailuresCsv,
  failureTimelineCells,
  failureTimelineLabel,
  RUN_STRIP_DAYS,
  runStripCells,
  runStripLabel,
  TIMELINE_MAX_CELLS,
} from './FailureAnalysisPage'
import { shiftDayIso, utcDayIso } from '@/utils/calendarDay'
import { DEFAULT_TIME_WINDOW_DAYS, useTimeWindowStore } from '@/store/timeWindowStore'
import { useAuthStore } from '@/store/authStore'
import toast from 'react-hot-toast'

// Correct and Classify are QA engineer and above (E2E 2026-10-10): the suites
// below act as one; the viewer test at the end sets its own role.
beforeEach(() => {
  useAuthStore.setState({ user: { id: 'eng', role: 'QA_ENGINEER' } as never })
})

// P1: the header's Views menu reads this page's saved views (none here).
vi.mock('@/services/savedViewsService', () => ({
  listSavedViews: vi.fn(async () => []),
  createSavedView: vi.fn(),
  updateSavedView: vi.fn(),
  deleteSavedView: vi.fn(),
}))
vi.mock('@/hooks/useMetrics', () => ({
  useFlakyTests: vi.fn(),
  useFailureCategories: vi.fn(),
  useTopFailing: vi.fn(),
  useTrendData: vi.fn(),
  // AI-4: consumed by the kind badge's evidence popover (lazy — the page
  // itself never triggers a fetch until a badge is clicked).
  useKindEvidence: vi.fn(() => ({ data: undefined, isLoading: false })),
}))

// W07 FAIL-02: the measured time to fix (its own hook module, beside useMetrics).
// Default: the server answered "not measured" (below the floor of fixes).
const fixTime = vi.hoisted(() => ({
  notMeasured: {
    measured: false, reason: 'Fewer than 5 tests were fixed in the last 30 days (2 fixed).',
    median_hours: null, mean_hours: null, fixed: 2, open: 1, excluded_flaky_tests: 0,
    excluded_oscillating_tests: 0, min_fixes: 5, window_days: 30,
  },
}))
vi.mock('@/hooks/useFailureInsights', () => ({
  TIME_TO_FIX_KEY: 'analytics-time-to-fix',
  useTimeToFix: vi.fn(() => ({ data: fixTime.notMeasured, isLoading: false, error: undefined })),
}))
// W07 FAIL-10: the hints dialog's reads (asked only once a QA lead opens it).
vi.mock('@/hooks/useClassificationHints', () => ({
  PREVIEW_MIN_CHARS: 3,
  useClassificationHints: vi.fn(() => ({ data: { items: [], total: 0, max_hints: 50 }, error: undefined, isLoading: false, mutate: vi.fn() })),
  useClassificationHintPreview: vi.fn(() => ({ data: undefined, error: undefined })),
}))

const flags = vi.hoisted(() => ({ quarantineOn: true as boolean | undefined }))
vi.mock('@/hooks/useFeatureFlags', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/hooks/useFeatureFlags')>(),
  useFeatureFlagStatus: (key: string) => (key === 'flaky_auto_quarantine' ? flags.quarantineOn : undefined),
}))

vi.mock('@/hooks/useRuns', () => ({
  useRuns: vi.fn(),
}))

vi.mock('@/store/projectStore', () => ({
  ALL_PROJECTS_ID: '__ALL__',
  useProjectStore: vi.fn((selector: (state: { activeProjectId: string; activeProject: { id: string; name: string } | null }) => unknown) =>
    selector({ activeProjectId: 'proj-1', activeProject: { id: 'proj-1', name: 'Project One' } })),
}))

// US-2.4 wiring — the page posts quarantine proposals + classification
// corrections through these services and resolves analysis ids via the
// lookup hook. Mocked so the tests exercise the page's behavior only.
vi.mock('@/services/flakyQuarantineService', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/services/flakyQuarantineService')>(),
  flakyQuarantineService: {
    propose: vi.fn(),
  },
}))

vi.mock('@/services/aiFeedbackService', () => ({
  aiFeedbackService: {
    submitFeedback: vi.fn(),
  },
}))

// The page probes Jira availability on mount. Unmocked, it was a real request to
// jsdom's origin (localhost:3000): wherever something listens there (a container
// published on :3000 answered 401), the client's refresh-then-logout path cleared
// the QA engineer mid-test and the Classify/Correct actions vanished (2026-10-10).
vi.mock('@/hooks/useJiraDefects', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/hooks/useJiraDefects')>(),
  useJiraDefectMetadata: vi.fn(() => ({ metadata: undefined, isLoading: false, isError: false })),
}))

vi.mock('@/hooks/useAnalysisLookup', () => ({
  useAnalysisLookup: vi.fn(() => ({ lookup: undefined, isLoading: true, isError: false })),
}))

// Wave 3 (VIZ-504 and friends), UX redesign P3: the three catalogue sections,
// each in its own tab (lazy chunks). Their own behaviour is their tests'; here,
// only which one the page mounts, and with which window and suite scope.
const sections = vi.hoisted(() => ({ mounts: [] as { name: string; props: unknown }[] }))
vi.mock('@/components/reports/catalogue/FailureGroupsSection', () => ({
  default: (props: unknown) => {
    sections.mounts.push({ name: 'groups', props })
    return <div data-testid="section-groups" />
  },
}))
vi.mock('@/components/reports/catalogue/FailuresDrill', () => ({
  default: (props: unknown) => {
    sections.mounts.push({ name: 'drill', props })
    return <div data-testid="section-drill" />
  },
}))
vi.mock('@/components/reports/catalogue/ScatterSection', () => ({
  default: (props: unknown) => {
    sections.mounts.push({ name: 'scatter', props })
    return <div data-testid="section-scatter" />
  },
}))

// The Suspects side panel's ranking (Epic 8 US-8.2): no SWR fetch in a unit test.
vi.mock('@/hooks/useCommitAttribution', () => ({
  useSuspects: vi.fn(() => ({
    ranking: { source: 'unavailable' },
    suspects: [],
    available: false,
    caveat: '',
    hasLocationSignal: false,
    isLoading: false,
    isError: false,
    refresh: vi.fn(),
  })),
}))

// W23b FAIL-12: the narrowing block inside the Suspects section — no SWR fetch in a unit test
// (the network guard); a narrowed answer from the shared mocks.
// D-11: by default the narrowing's first failure IS the requested run (a streak of one), so the suspects
// stay on the row's last failure; the D-11 test scripts a first failure in an earlier run.
vi.mock('@/hooks/useBisectNarrowing', async () => {
  const { narrowing, runRef } = await import('@/test/bisectDriftMocks')
  return {
    bisectKey: vi.fn(() => null),
    useBisectNarrowing: vi.fn((runId: string) => ({
      data: narrowing({ run_id: runId, bad: runRef({ run_id: runId }) }),
      error: undefined,
      isLoading: false,
      retry: vi.fn(),
    })),
  }
})

/** The router's current query string, for the tab-URL tests. */
function LocationProbe() {
  const location = useLocation()
  return <output data-testid="location">{location.search}</output>
}

/** Render the page at `/failure-analysis<search>`, with the location probe beside it. */
function renderFailures(search = '') {
  return render(
    <MemoryRouter initialEntries={[`/failure-analysis${search}`]}>
      <Routes>
        <Route path="/failure-analysis" element={<><FailureAnalysisPage /><LocationProbe /></>} />
      </Routes>
    </MemoryRouter>,
  )
}

/** Open a header ⋯ item (Export, Notify owner, Classify). */
async function overflowItem(name: RegExp | string) {
  fireEvent.click(await screen.findByRole('button', { name: 'More actions' }))
  return screen.findByRole('menuitem', { name })
}

/** Open a Disclosure by its title (they render nothing while closed). */
async function openDisclosure(title: string) {
  fireEvent.click(await screen.findByRole('button', { name: new RegExp(title) }))
}

describe('FailureAnalysisPage', () => {
  beforeEach(() => {
    // The page reads its window from the shared ``useTimeWindowStore``
    // (Zustand). Reset to the documented default so each test starts
    // from a known state — picking 30d in one test would otherwise
    // leak into the next via Zustand-persist's localStorage hydration.
    try { localStorage.removeItem('testlookup-time-window') } catch { /* ignore */ }
    useTimeWindowStore.setState({ days: DEFAULT_TIME_WINDOW_DAYS })
  })

  it('renders the heading and KPI row with no decorative workflow ribbon (P2)', async () => {
    const { useFlakyTests, useFailureCategories, useTopFailing, useTrendData } = await import('@/hooks/useMetrics')
    const { useRuns } = await import('@/hooks/useRuns')

    ;(useFlakyTests as ReturnType<typeof vi.fn>).mockReturnValue({
      data: { items: [{ test_name: 'test A', failure_rate_pct: 42 }] },
      isLoading: false,
    })
    ;(useFailureCategories as ReturnType<typeof vi.fn>).mockReturnValue({
      data: { items: [{ category: 'INFRA_FAILURE', count: 4 }] },
      isLoading: false,
    })
    ;(useTopFailing as ReturnType<typeof vi.fn>).mockReturnValue({
      data: { items: [{ test_name: 'test A', fail_count: 4 }] },
      isLoading: false,
    })
    ;(useTrendData as ReturnType<typeof vi.fn>).mockReturnValue({
      data: { data: [{ date: '2026-04-01', passed: 10, failed: 2, skipped: 0, broken: 0, pass_rate: 83 }] },
      isLoading: false,
    })
    ;(useRuns as ReturnType<typeof vi.fn>).mockReturnValue({ data: { items: [] }, isLoading: false })

    render(
      <MemoryRouter initialEntries={['/failure-analysis']}>
        <Routes>
          <Route path="/failure-analysis" element={<FailureAnalysisPage />} />
        </Routes>
      </MemoryRouter>,
    )

    expect(await screen.findByRole('heading', { name: 'Failure Analysis' })).toBeInTheDocument()
    expect(screen.getByRole('region', { name: 'Failure metrics' })).toBeInTheDocument()
    // The ribbon showed four invented stages with a fabricated "1 evidence" each.
    expect(screen.queryByText(/Failure analysis workflow/i)).toBeNull()
    expect(screen.queryByText(/Flaky Detection/i)).toBeNull()
    expect(screen.queryByText(/evidence item/i)).toBeNull()
    expect(screen.queryByRole('button', { name: /^Stage \d/ })).toBeNull()
  })

  // UX redesign P3 (§2): the primary content — the Top failing table — comes
  // before every secondary tab bar and every Disclosure, and below one banner
  // and one KPI strip (no verdict card, no second KPI grid). The two-column
  // body grid of X3 is gone with the cards it held.
  it('puts the Top failing table first: before the section tabs and every Disclosure (P3 template)', async () => {
    const { useFlakyTests, useFailureCategories, useTopFailing, useTrendData } = await import('@/hooks/useMetrics')
    const { useRuns } = await import('@/hooks/useRuns')
    ;(useFlakyTests as ReturnType<typeof vi.fn>).mockReturnValue({ data: { items: [] }, isLoading: false })
    ;(useFailureCategories as ReturnType<typeof vi.fn>).mockReturnValue({ data: { items: [] }, isLoading: false })
    ;(useTopFailing as ReturnType<typeof vi.fn>).mockReturnValue({
      data: { items: [{ test_name: 'test A', fail_count: 4, test_fingerprint: 'fp-a' }] },
      isLoading: false,
    })
    ;(useTrendData as ReturnType<typeof vi.fn>).mockReturnValue({
      data: { data: [{ date: '2026-04-01', passed: 10, failed: 2, skipped: 0, broken: 0, pass_rate: 83 }] },
      isLoading: false,
    })
    ;(useRuns as ReturnType<typeof vi.fn>).mockReturnValue({ data: { items: [] }, isLoading: false })
    const { container } = renderFailures()
    await screen.findByRole('heading', { name: 'Failure Analysis' })

    const primaries = container.querySelectorAll('[data-primary]')
    expect(primaries).toHaveLength(1)
    const primary = primaries[0]
    expect(within(primary as HTMLElement).getByRole('table', { name: 'Top failing tests' })).toBeInTheDocument()
    // Every tab bar outside the primary content (the section tabs live in the shell, not here) and every Disclosure follows it.
    const after = [
      ...Array.from(container.querySelectorAll('[role="tablist"]')).filter((el) => !primary.contains(el)),
      ...Array.from(container.querySelectorAll('[data-disclosure]')),
    ]
    expect(after.length).toBeGreaterThanOrEqual(3)
    for (const el of after) {
      expect(primary.compareDocumentPosition(el) & Node.DOCUMENT_POSITION_FOLLOWING, el.outerHTML.slice(0, 80)).toBeTruthy()
    }
    // Above it: ONE banner (the "Failure verdict" landmark) and ONE KPI strip, in that order.
    const banner = screen.getByRole('region', { name: 'Failure verdict' })
    const kpis = screen.getByRole('region', { name: 'Failure metrics' })
    expect(banner.querySelectorAll('[data-status-banner]')).toHaveLength(1)
    expect(kpis.querySelectorAll('[data-kpi-strip]')).toHaveLength(1)
    expect(banner.compareDocumentPosition(kpis) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
    expect(kpis.compareDocumentPosition(primary) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
    expect(container.querySelectorAll('[data-status-banner]')).toHaveLength(1)
    expect(container.querySelectorAll('[data-kpi-strip]')).toHaveLength(1)
    // The gauge and its dimensions are not above the fold any more: they are in the closed Disclosure.
    expect(screen.queryByRole('meter', { name: 'Stability score' })).toBeNull()
    // The page header is the shared one, compact, with the help **?** and the ⋯ menu.
    const header = container.querySelector('[data-page-header]') as HTMLElement
    expect(header).toHaveAttribute('data-compact', 'true')
    expect(within(header).getByRole('button', { name: 'Help: Failure Analysis' })).toHaveAttribute('data-help-topic', 'failure-analysis')
    expect(within(header).getByRole('button', { name: 'More actions' })).toBeInTheDocument()
    expect(within(header).getByRole('radiogroup', { name: 'Time window' })).toBeInTheDocument()
    // P2: the workflow ribbon (and its responsive 4/2-column grid) is gone.
    expect(container.querySelector('[data-ribbon-columns]')).toBeNull()
  })

  it('a saved widget selection no longer hides any section, and there is no Customize button (P2)', async () => {
    const { useFlakyTests, useFailureCategories, useTopFailing, useTrendData } = await import('@/hooks/useMetrics')
    const { useRuns } = await import('@/hooks/useRuns')
    // A narrow saved selection used to hide every other section forever once
    // the picker was gone. The page must not read it any more (W25c: the hook
    // that read it is deleted).
    ;(useFlakyTests as ReturnType<typeof vi.fn>).mockReturnValue({ data: { items: [] }, isLoading: false })
    ;(useFailureCategories as ReturnType<typeof vi.fn>).mockReturnValue({ data: { items: [] }, isLoading: false })
    ;(useTopFailing as ReturnType<typeof vi.fn>).mockReturnValue({ data: { items: [] }, isLoading: false })
    ;(useTrendData as ReturnType<typeof vi.fn>).mockReturnValue({ data: { data: [] }, isLoading: false })
    ;(useRuns as ReturnType<typeof vi.fn>).mockReturnValue({ data: { items: [] }, isLoading: false })

    render(
      <MemoryRouter initialEntries={['/failure-analysis']}>
        <Routes><Route path="/failure-analysis" element={<FailureAnalysisPage />} /></Routes>
      </MemoryRouter>,
    )

    expect(await screen.findByRole('heading', { name: 'Failure Analysis' })).toBeInTheDocument()
    expect(screen.getByRole('region', { name: 'Failure metrics' })).toBeInTheDocument()
    // P3: the What's-failing and Flakiness cards are one table; the categories are a tab.
    expect(screen.getByRole('heading', { name: 'Top failing tests' })).toBeInTheDocument()
    expect(screen.getByRole('tab', { name: 'Categories' })).toBeInTheDocument()
    fireEvent.click(screen.getByRole('tab', { name: 'Categories' }))
    expect(await screen.findByText('Failure category distribution')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /Customize/i })).toBeNull()
    expect(screen.queryByTitle(/Customize widgets/i)).toBeNull()
  })

  it('treats a manually-triaged flake as a flake (not a "hard regression") and labels it "Flagged"', async () => {
    // Regression for the /failures vs /flaky-coach disagreement: when the only
    // flaky signal is a human-triaged FLAKY_TEST (source==='manual', the 100
    // marker), the page must (a) NOT render "flake detector found zero
    // intermittents / treat as a hard regression", and (b) render the entry as
    // "Flagged" rather than a misleading "100% flake".
    const { useFlakyTests, useFailureCategories, useTopFailing, useTrendData } = await import('@/hooks/useMetrics')
    const { useRuns } = await import('@/hooks/useRuns')

    ;(useFlakyTests as ReturnType<typeof vi.fn>).mockReturnValue({
      data: { items: [{ test_name: 'login_flow', test_fingerprint: 'mfp-1', failure_rate_pct: 100, source: 'manual' }] },
      isLoading: false,
    })
    ;(useFailureCategories as ReturnType<typeof vi.fn>).mockReturnValue({ data: { items: [] }, isLoading: false })
    // A repeat failure exists — without the manual flake this would be a
    // REPEAT_FAILURE verdict and show the "hard regression" copy.
    ;(useTopFailing as ReturnType<typeof vi.fn>).mockReturnValue({
      data: { items: [{ test_name: 'login_flow', fail_count: 4 }] },
      isLoading: false,
    })
    ;(useTrendData as ReturnType<typeof vi.fn>).mockReturnValue({
      data: { data: [{ date: '2026-04-01', passed: 6, failed: 4, skipped: 0, broken: 0, pass_rate: 60 }] },
      isLoading: false,
    })
    ;(useRuns as ReturnType<typeof vi.fn>).mockReturnValue({ data: { items: [] }, isLoading: false })

    render(
      <MemoryRouter initialEntries={['/failure-analysis']}>
        <Routes>
          <Route path="/failure-analysis" element={<FailureAnalysisPage />} />
        </Routes>
      </MemoryRouter>,
    )

    // Verdict flipped to FLAKY → the contradictory copy is gone.
    expect(screen.queryByText(/zero intermittents/i)).not.toBeInTheDocument()
    expect(await screen.findByText('Flaky', { selector: '[data-verdict="FLAKY"] span' })).toBeInTheDocument()
    expect(screen.queryByTitle(/a real failure, not a flake/i)).not.toBeInTheDocument()
    // Manual entry rendered distinctly, not as "100% flake" (nor a "100% failure rate" from its marker counts).
    const flagged = await screen.findByText(/^Flagged$/)
    expect(screen.queryByText(/100% flake/i)).not.toBeInTheDocument()
    expect(screen.queryByText(/100% failure rate/i)).not.toBeInTheDocument()
    // Its tooltip says it was manually flagged (P3: explanation is a tooltip, not a paragraph).
    expect(flagged).toHaveAttribute('title', expect.stringMatching(/manually flagged as flaky/i))
  })

  it('shows a per-test-data-pending warning instead of "no failures" when trend reports failures but top-failing is empty', async () => {
    // Regression test for the "pass rate < 100% but What's failing says
    // 'No failures'" bug — caused by per-test rows not landing for
    // live-stream runs while ``test_runs.failed_tests`` aggregates are
    // already populated. The card MUST cross-check the trend prop and
    // render the warning empty state with a link to the failed runs,
    // not the green "every recent run passed" all-clear.
    const { useFlakyTests, useFailureCategories, useTopFailing, useTrendData } = await import('@/hooks/useMetrics')
    const { useRuns } = await import('@/hooks/useRuns')

    ;(useFlakyTests as ReturnType<typeof vi.fn>).mockReturnValue({ data: { items: [] }, isLoading: false })
    ;(useFailureCategories as ReturnType<typeof vi.fn>).mockReturnValue({ data: { items: [] }, isLoading: false })
    ;(useRuns as ReturnType<typeof vi.fn>).mockReturnValue({ data: { items: [] }, isLoading: false })
    // The per-test endpoint returns NO failing tests (live-stream gap).
    ;(useTopFailing as ReturnType<typeof vi.fn>).mockReturnValue({ data: { items: [] }, isLoading: false })
    // But trend data (read from test_runs.failed_tests) reports failures.
    ;(useTrendData as ReturnType<typeof vi.fn>).mockReturnValue({
      data: {
        data: [
          { date: '2026-05-15', passed: 9, failed: 1, skipped: 0, broken: 0, total: 10, pass_rate: 90 },
        ],
      },
      isLoading: false,
    })

    render(
      <MemoryRouter initialEntries={['/failure-analysis?days=7']}>
        <Routes>
          <Route path="/failure-analysis" element={<FailureAnalysisPage />} />
        </Routes>
      </MemoryRouter>,
    )

    // The green "no failures" message must NOT render.
    expect(
      screen.queryByText(/No failing tests in this window/i),
    ).not.toBeInTheDocument()

    // Warning empty state appears with the failing-execution count.
    expect(
      await screen.findByText(/failing execution.*detected in this window/i),
    ).toBeInTheDocument()
    expect(screen.getByText(/Per-test data pending/i)).toBeInTheDocument()
  })

  it('keeps the green "no failures" empty state when trend has zero failures', async () => {
    // Counterpart to the bug-fix test: when there are TRULY no failures
    // anywhere, the original green all-clear empty state is unchanged.
    // This pins that the new branch is gated on trend-level failures, not
    // applied unconditionally.
    const { useFlakyTests, useFailureCategories, useTopFailing, useTrendData } = await import('@/hooks/useMetrics')
    const { useRuns } = await import('@/hooks/useRuns')

    ;(useFlakyTests as ReturnType<typeof vi.fn>).mockReturnValue({ data: { items: [] }, isLoading: false })
    ;(useFailureCategories as ReturnType<typeof vi.fn>).mockReturnValue({ data: { items: [] }, isLoading: false })
    ;(useRuns as ReturnType<typeof vi.fn>).mockReturnValue({ data: { items: [] }, isLoading: false })
    ;(useTopFailing as ReturnType<typeof vi.fn>).mockReturnValue({ data: { items: [] }, isLoading: false })
    ;(useTrendData as ReturnType<typeof vi.fn>).mockReturnValue({
      data: {
        data: [
          { date: '2026-05-15', passed: 10, failed: 0, skipped: 0, broken: 0, total: 10, pass_rate: 100 },
        ],
      },
      isLoading: false,
    })

    render(
      <MemoryRouter initialEntries={['/failure-analysis?days=7']}>
        <Routes>
          <Route path="/failure-analysis" element={<FailureAnalysisPage />} />
        </Routes>
      </MemoryRouter>,
    )

    expect(
      await screen.findByText(/No failing tests in this window/i),
    ).toBeInTheDocument()
    expect(screen.queryByText(/Per-test data pending/i)).not.toBeInTheDocument()
  })

  it('renders an inline current-vs-prior comparison when "Compare to previous window" is clicked', async () => {
    // Pin the user-visible bug fix: the CTA used to navigate to /trends,
    // which didn't show any comparison. Now the CTA toggles an inline
    // strip computed from a double-window trend fetch.

    // The page reads window from useTimeWindowStore (shared across
    // /summary, /live, /coverage, /trends, /runs, /overview, /my-failures).
    // Seed 30 so the strip's right-slot label is deterministic.
    useTimeWindowStore.setState({ days: 30 })

    const { useFlakyTests, useFailureCategories, useTopFailing, useTrendData } = await import('@/hooks/useMetrics')
    const { useRuns } = await import('@/hooks/useRuns')

    ;(useFlakyTests as ReturnType<typeof vi.fn>).mockReturnValue({ data: { items: [] }, isLoading: false })
    ;(useFailureCategories as ReturnType<typeof vi.fn>).mockReturnValue({ data: { items: [] }, isLoading: false })
    ;(useTopFailing as ReturnType<typeof vi.fn>).mockReturnValue({ data: { items: [] }, isLoading: false })
    ;(useRuns as ReturnType<typeof vi.fn>).mockReturnValue({ data: { items: [] }, isLoading: false })

    // 4 trend points — 2 prior (low failures) + 2 current (high failures).
    // The strip should compute a +3 failure delta and render it.
    ;(useTrendData as ReturnType<typeof vi.fn>).mockReturnValue({
      data: {
        data: [
          { date: '2026-04-01', passed: 10, failed: 1, skipped: 0, broken: 0, total: 11, pass_rate: 90 },
          { date: '2026-04-02', passed: 10, failed: 1, skipped: 0, broken: 0, total: 11, pass_rate: 90 },
          { date: '2026-04-03', passed: 8,  failed: 3, skipped: 0, broken: 0, total: 11, pass_rate: 72 },
          { date: '2026-04-04', passed: 7,  failed: 2, skipped: 0, broken: 0, total: 9,  pass_rate: 78 },
        ],
      },
      isLoading: false,
    })

    render(
      <MemoryRouter initialEntries={['/failure-analysis?days=30']}>
        <Routes>
          <Route path="/failure-analysis" element={<FailureAnalysisPage />} />
        </Routes>
      </MemoryRouter>,
    )

    // Before the click, no comparison strip should be rendered.
    expect(screen.queryByText(/last \d+d vs prior \d+d/i)).toBeNull()

    // The "Compare to previous window" action lives in the verdict CTAs.
    // Click it — page state flips and the inline panel appears.
    fireEvent.click(await screen.findByText(/Compare to previous window/i))

    // The strip's right-slot label is unique on the page — use it as
    // the "strip is rendered" signal. With only 4 trend points (2 per
    // half) inside a 30d window, the label now shows the ACTUAL data
    // span — "last 2d (of 30d) vs prior 2d" — rather than the old
    // unconditional "last 30d vs prior 30d" (which misled users into
    // reading single-day totals as 30-day totals; see the comment on
    // ``actualLabel`` in FailureAnalysisPage.tsx).
    expect(
      await screen.findByText(/last 2d \(of 30d\) vs prior 2d/i),
    ).toBeInTheDocument()
    // Prior failures = 1+1 = 2; current failures = 3+2 = 5; delta = +3.
    // The failures cell renders the up-arrow with "3" — pin that one
    // delta value as the proof the math ran. Use a word-boundary so it
    // doesn't also match "↑ 33".
    expect(screen.getByText(/↑\s*3\b/)).toBeInTheDocument()

    // Re-clicking hides the panel.
    fireEvent.click(screen.getByText(/Hide comparison/i))
    expect(screen.queryByText(/last \d+d vs prior \d+d/i)).toBeNull()
  })

  it('does not show "0% failure rate" when a top failing test has small fail_count vs total executions', async () => {
    // Regression for the user-reported "0% failure rate on
    // api_key_scope_enforced — failed 8 of 2773 executions" bug.
    // The old code divided one test's fail_count by the suite's total
    // executions, then rounded to whole percent — so 8/2773 = 0.29%
    // rounded to "0%". The new code drops that misleading denominator
    // and instead shows count + share of failures, or a per-test rate
    // when the flaky list has matching total_runs.
    const { useFlakyTests, useFailureCategories, useTopFailing, useTrendData } = await import('@/hooks/useMetrics')
    const { useRuns } = await import('@/hooks/useRuns')

    ;(useFlakyTests as ReturnType<typeof vi.fn>).mockReturnValue({ data: { items: [] }, isLoading: false })
    ;(useFailureCategories as ReturnType<typeof vi.fn>).mockReturnValue({ data: { items: [] }, isLoading: false })
    ;(useRuns as ReturnType<typeof vi.fn>).mockReturnValue({ data: { items: [] }, isLoading: false })
    ;(useTopFailing as ReturnType<typeof vi.fn>).mockReturnValue({
      data: { items: [{ test_name: 'api_key_scope_enforced', fail_count: 8 }] },
      isLoading: false,
    })
    // Trend has 2773 total executions, 8 failures (all from the one
    // top-failing test). Old math: 8/2773 = 0%.
    ;(useTrendData as ReturnType<typeof vi.fn>).mockReturnValue({
      data: {
        data: [
          { date: '2026-05-16', passed: 2765, failed: 8, skipped: 0, broken: 0, total: 2773, pass_rate: 99.7 },
        ],
      },
      isLoading: false,
    })

    render(
      <MemoryRouter initialEntries={['/failure-analysis']}>
        <Routes>
          <Route path="/failure-analysis" element={<FailureAnalysisPage />} />
        </Routes>
      </MemoryRouter>,
    )

    // P3: the verdict card's issue row is the test's row in the Top failing
    // table; its Failures cell carries the same words. The cell is split
    // across <strong> and text, so match its joined textContent.
    await screen.findAllByText('api_key_scope_enforced')
    const row = within(screen.getByRole('table', { name: 'Top failing tests' })).getAllByRole('row')[1]
    expect(row).toHaveTextContent('api_key_scope_enforced')
    const cell = (row.querySelector('[data-failure-rate]') as HTMLElement).textContent ?? ''
    expect(cell).toMatch(/failed/)
    expect(cell).toMatch(/8 times/)
    expect(cell).toMatch(/100%/)
    expect(cell).toMatch(/of failures here/)
    // The misleading "0% failure rate" headline must NOT appear.
    expect(document.body.textContent).not.toMatch(/0% failure rate/)
    // The wrong denominator "of 2773 executions" must NOT appear.
    expect(document.body.textContent).not.toMatch(/of 2773 executions/)
  })

  it('shows the per-test failure rate when the flaky list has matching total_runs', async () => {
    // When ``flaky[]`` carries the test's own ``total_runs``, we can
    // produce an honest failure rate (this_test.fail_count / this_test.total_runs).
    const { useFlakyTests, useFailureCategories, useTopFailing, useTrendData } = await import('@/hooks/useMetrics')
    const { useRuns } = await import('@/hooks/useRuns')

    ;(useFailureCategories as ReturnType<typeof vi.fn>).mockReturnValue({ data: { items: [] }, isLoading: false })
    ;(useRuns as ReturnType<typeof vi.fn>).mockReturnValue({ data: { items: [] }, isLoading: false })
    ;(useTopFailing as ReturnType<typeof vi.fn>).mockReturnValue({
      data: { items: [{ test_name: 'flaky_pay', fail_count: 4 }] },
      isLoading: false,
    })
    // Same test in flaky → has total_runs=20 (so 4/20 = 20%).
    ;(useFlakyTests as ReturnType<typeof vi.fn>).mockReturnValue({
      data: { items: [{ test_fingerprint: 'fp', test_name: 'flaky_pay', suite_name: 'S', total_runs: 20, fail_count: 4, failure_rate_pct: 20 }] },
      isLoading: false,
    })
    ;(useTrendData as ReturnType<typeof vi.fn>).mockReturnValue({
      data: { data: [{ date: '2026-05-16', passed: 16, failed: 4, skipped: 0, broken: 0, total: 20, pass_rate: 80 }] },
      isLoading: false,
    })

    render(
      <MemoryRouter initialEntries={['/failure-analysis']}>
        <Routes>
          <Route path="/failure-analysis" element={<FailureAnalysisPage />} />
        </Routes>
      </MemoryRouter>,
    )

    // 4 / 20 = 20%, using the test's own runs as denominator.
    expect(await screen.findByText(/20% failure rate/i)).toBeInTheDocument()
    // The truthful "failed 4 of 20 executions" denominator IS shown
    // because we have the right number.
    expect(screen.getByText(/failed 4 of 20 executions/i)).toBeInTheDocument()
  })

  it('shows a sub-1% rate as "0.3%" instead of collapsing to "0%"', async () => {
    // Direct user-scenario pin: 8 failures out of 2773 of the SAME
    // test (flaky list matches) should render "0.3%", not "0%".
    const { useFlakyTests, useFailureCategories, useTopFailing, useTrendData } = await import('@/hooks/useMetrics')
    const { useRuns } = await import('@/hooks/useRuns')

    ;(useFailureCategories as ReturnType<typeof vi.fn>).mockReturnValue({ data: { items: [] }, isLoading: false })
    ;(useRuns as ReturnType<typeof vi.fn>).mockReturnValue({ data: { items: [] }, isLoading: false })
    ;(useTopFailing as ReturnType<typeof vi.fn>).mockReturnValue({
      data: { items: [{ test_name: 'api_key_scope_enforced', fail_count: 8 }] },
      isLoading: false,
    })
    ;(useFlakyTests as ReturnType<typeof vi.fn>).mockReturnValue({
      data: { items: [{ test_fingerprint: 'fp', test_name: 'api_key_scope_enforced', suite_name: 'S', total_runs: 2773, fail_count: 8, failure_rate_pct: 0.3 }] },
      isLoading: false,
    })
    ;(useTrendData as ReturnType<typeof vi.fn>).mockReturnValue({
      data: { data: [{ date: '2026-05-16', passed: 2765, failed: 8, skipped: 0, broken: 0, total: 2773, pass_rate: 99.7 }] },
      isLoading: false,
    })

    render(
      <MemoryRouter initialEntries={['/failure-analysis']}>
        <Routes>
          <Route path="/failure-analysis" element={<FailureAnalysisPage />} />
        </Routes>
      </MemoryRouter>,
    )

    expect(await screen.findByText(/0\.3% failure rate/i)).toBeInTheDocument()
    expect(screen.queryByText(/^0% failure rate$/i)).toBeNull()
  })

  it('offers Classify for an uncategorised window, never the misleading "clustering ran" claim (P3: ⋯ and the Categories tab)', async () => {
    // Regression for user-reported "Category unknown — clustering ran
    // but 100% of failures couldn't be matched to a known pattern. No
    // owner auto-routed; no playbook attached." The new copy drops the
    // misleading "clustering ran" reference and the absolute "no owner
    // auto-routed" claim, replacing both with a shorter actionable
    // sentence.
    const { useFlakyTests, useFailureCategories, useTopFailing, useTrendData } = await import('@/hooks/useMetrics')
    const { useRuns } = await import('@/hooks/useRuns')

    ;(useFlakyTests as ReturnType<typeof vi.fn>).mockReturnValue({ data: { items: [] }, isLoading: false })
    ;(useRuns as ReturnType<typeof vi.fn>).mockReturnValue({ data: { items: [] }, isLoading: false })
    ;(useTopFailing as ReturnType<typeof vi.fn>).mockReturnValue({ data: { items: [] }, isLoading: false })
    ;(useFailureCategories as ReturnType<typeof vi.fn>).mockReturnValue({
      data: { items: [{ category: 'UNKNOWN', count: 10 }] },
      isLoading: false,
    })
    ;(useTrendData as ReturnType<typeof vi.fn>).mockReturnValue({
      data: { data: [{ date: '2026-05-16', passed: 5, failed: 10, skipped: 0, broken: 0, total: 15, pass_rate: 33 }] },
      isLoading: false,
    })

    renderFailures('?tab=categories')

    // Old (incorrect) copy must NOT appear.
    expect(await screen.findByText('Failure category distribution')).toBeInTheDocument()
    expect(screen.queryByText(/clustering ran/i)).toBeNull()
    expect(screen.queryByText(/No owner auto-routed/i)).toBeNull()
    expect(screen.queryByText(/no playbook attached/i)).toBeNull()
    // The share is the KPI; the category card states it and offers the bulk Classify beside it.
    const kpis = screen.getByRole('region', { name: 'Failure metrics' })
    expect(within(kpis).getByText('100%')).toBeInTheDocument()
    expect(screen.getByText(/100% of failures are sitting in/i)).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: /Classify them so owners can be auto-routed/i }))
    expect(await screen.findByRole('region', { name: 'Classify uncategorised failures' })).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }))
    // …and the same dialog from the header's ⋯ (the verdict card's "Classify" issue row).
    fireEvent.click(await overflowItem('Classify uncategorised failures'))
    expect(await screen.findByRole('region', { name: 'Classify uncategorised failures' })).toBeInTheDocument()
  })

  it('Export (in the header ⋯) triggers a CSV download with the in-window failure data', async () => {
    // Pin the user-visible feature: the Export button used to be a
    // placeholder toast. Now it downloads a CSV with the page's data.
    const { useFlakyTests, useFailureCategories, useTopFailing, useTrendData } = await import('@/hooks/useMetrics')
    const { useRuns } = await import('@/hooks/useRuns')

    ;(useFlakyTests as ReturnType<typeof vi.fn>).mockReturnValue({
      data: { items: [
        { test_fingerprint: 'fp-1', test_name: 'flaky_a', suite_name: 'A', total_runs: 12, fail_count: 3, failure_rate_pct: 25 },
      ] },
      isLoading: false,
    })
    ;(useFailureCategories as ReturnType<typeof vi.fn>).mockReturnValue({
      data: { items: [{ category: 'INFRA_FAILURE', count: 4 }] }, isLoading: false,
    })
    ;(useTopFailing as ReturnType<typeof vi.fn>).mockReturnValue({
      data: { items: [
        { test_name: 'test_pay', suite_name: 'PaymentSuite', class_name: 'CheckoutTests', failure_category: 'PRODUCT_BUG', fail_count: 5, last_failed: '2026-05-16T10:00:00Z' },
      ] }, isLoading: false,
    })
    ;(useTrendData as ReturnType<typeof vi.fn>).mockReturnValue({
      data: { data: [{ date: '2026-05-15', passed: 10, failed: 5, skipped: 0, broken: 0, total: 15, pass_rate: 67 }] },
      isLoading: false,
    })
    ;(useRuns as ReturnType<typeof vi.fn>).mockReturnValue({ data: { items: [] }, isLoading: false })

    // Spy on the Blob constructor so we can read what the page tried
    // to download without depending on jsdom Blob.text() (which is not
    // implemented). Then stub URL.createObjectURL + the anchor click
    // so nothing tries to actually navigate.
    const blobInputs: BlobPart[] = []
    const OrigBlob = globalThis.Blob
    globalThis.Blob = class extends OrigBlob {
      constructor(parts: BlobPart[] = [], options?: BlobPropertyBag) {
        super(parts, options)
        blobInputs.push(...parts)
      }
    }
    const origCreateUrl = URL.createObjectURL
    const origRevokeUrl = URL.revokeObjectURL
    URL.createObjectURL = vi.fn(() => 'blob:fake')
    URL.revokeObjectURL = vi.fn()
    const clickSpy = vi.fn()
    const origCreateElement = document.createElement.bind(document)
    vi.spyOn(document, 'createElement').mockImplementation((tag: string) => {
      const el = origCreateElement(tag) as HTMLElement
      if (tag === 'a') (el as HTMLAnchorElement).click = clickSpy
      return el
    })

    render(
      <MemoryRouter initialEntries={['/failure-analysis']}>
        <Routes>
          <Route path="/failure-analysis" element={<FailureAnalysisPage />} />
        </Routes>
      </MemoryRouter>,
    )

    fireEvent.click(await overflowItem('Export CSV'))

    expect(clickSpy).toHaveBeenCalledTimes(1)
    const csv = blobInputs.filter((p): p is string => typeof p === 'string').join('')
    expect(csv).toContain('# Top failing tests')
    expect(csv).toContain('test_pay')
    expect(csv).toContain('PaymentSuite')
    expect(csv).toContain('# Failure categories')
    expect(csv).toContain('INFRA_FAILURE')
    expect(csv).toContain('# Flaky tests')
    expect(csv).toContain('flaky_a')

    globalThis.Blob = OrigBlob
    URL.createObjectURL = origCreateUrl
    URL.revokeObjectURL = origRevokeUrl
  })
})

// VIZ-606: the page's private csvCell was replaced by the shared one
// (lib/viz/csv.ts). Ordinary data must come out byte-for-byte as before; a
// formula-shaped name — test names come from ingested CI reports — is made inert.
describe('buildFailuresCsv — shared csvCell (VIZ-606 regression)', () => {
  const meta = { projectName: 'Shop', windowLabel: '7d', suiteName: null, generatedAt: '2026-05-16T11:00:00.000Z' }

  it('a normal export is byte-for-byte what the page always wrote', () => {
    const csv = buildFailuresCsv({
      topFailing: [
        {
          test_name: 'test_pay',
          suite_name: 'PaymentSuite',
          class_name: 'Checkout, "v2"',
          failure_category: 'PRODUCT_BUG',
          fail_count: 5,
          last_failed: '2026-05-16T10:00:00Z',
        } as never,
      ],
      categories: [{ category: 'INFRA_FAILURE', count: 4 } as never],
      flaky: [{ test_name: 'flaky_a', suite_name: null, total_runs: 12, fail_count: 3, failure_rate_pct: 25 } as never],
      meta,
    })
    expect(csv).toBe(
      [
        '# TestLookup — Failure analysis export',
        '# Project,Shop',
        '# Window,7d',
        '# Suite filter,All suites',
        '# Generated,2026-05-16T11:00:00.000Z',
        '',
        '# Top failing tests',
        'test_name,suite_name,class_name,failure_category,fail_count,last_failed',
        'test_pay,PaymentSuite,"Checkout, ""v2""",PRODUCT_BUG,5,2026-05-16T10:00:00Z',
        '',
        '# Failure categories',
        'category,count',
        'INFRA_FAILURE,4',
        '',
        '# Flaky tests',
        'test_name,suite_name,total_runs,fail_count,failure_rate_pct',
        'flaky_a,,12,3,25',
        '',
      ].join('\r\n'),
    )
  })

  it('a formula-shaped test, suite or project is neutralised; a negative number is not', () => {
    const csv = buildFailuresCsv({
      topFailing: [
        {
          test_name: '=HYPERLINK("http://x","y")',
          suite_name: '-2+3',
          class_name: '@SUM(A1)',
          failure_category: null,
          fail_count: -1,
          last_failed: null,
        } as never,
      ],
      categories: [],
      flaky: [],
      meta: { ...meta, projectName: '+evil' },
    })
    expect(csv).toContain(`\r\n"'=HYPERLINK(""http://x"",""y"")",'-2+3,'@SUM(A1),,-1,\r\n`)
    expect(csv).toContain(`# Project,'+evil\r\n`)
  })

  // Review A6 / F9: Excel in a `;` list-separator locale splits on `;` and
  // honours our quotes only at a line start; a test named `x;=…` must not
  // leave a cell `=…` behind. Full-width and space-led forms (A11) too.
  it('a formula hidden after a `;`, behind a space or in full width is neutralised', () => {
    const csv = buildFailuresCsv({
      topFailing: [
        {
          test_name: 'x;=1+1;',
          suite_name: ' =1',
          class_name: '＝SUM(A1)',
          failure_category: null,
          fail_count: 3,
          last_failed: null,
        } as never,
      ],
      categories: [],
      flaky: [],
      meta,
    })
    expect(csv).toContain(`\r\n"x;'=1+1;",' =1,'＝SUM(A1),,3,\r\n`)
  })
})

describe('FailureAnalysisPage — US-2.4 wired actions', () => {
  beforeEach(() => {
    try { localStorage.removeItem('testlookup-time-window') } catch { /* ignore */ }
    useTimeWindowStore.setState({ days: DEFAULT_TIME_WINDOW_DAYS })
    vi.clearAllMocks()
  })

  /** Seed the metrics hooks with a repeat-failing test scenario. */
  async function seedFailingScenario({
    topFailingItem = { test_name: 'checkout_flow', fail_count: 4, test_fingerprint: 'fp-top', suite_name: 'Checkout' },
    categories = [] as { category: string; count: number }[],
    flakyItems = [] as unknown[],
  } = {}) {
    const { useFlakyTests, useFailureCategories, useTopFailing, useTrendData } = await import('@/hooks/useMetrics')
    const { useRuns } = await import('@/hooks/useRuns')

    ;(useFlakyTests as ReturnType<typeof vi.fn>).mockReturnValue({ data: { items: flakyItems }, isLoading: false })
    ;(useFailureCategories as ReturnType<typeof vi.fn>).mockReturnValue({ data: { items: categories }, isLoading: false })
    ;(useTopFailing as ReturnType<typeof vi.fn>).mockReturnValue({
      data: { items: [topFailingItem] },
      isLoading: false,
    })
    ;(useTrendData as ReturnType<typeof vi.fn>).mockReturnValue({
      data: { data: [{ date: '2026-07-01', passed: 6, failed: 4, skipped: 0, broken: 0, total: 10, pass_rate: 60 }] },
      isLoading: false,
    })
    ;(useRuns as ReturnType<typeof vi.fn>).mockReturnValue({ data: { items: [] }, isLoading: false })
  }

  function renderPage(search = '') {
    return renderFailures(search)
  }

  it('every row carries Mute, Jira and Suspects (Epic 8 US-8.2 — the bisect, now a side panel)', async () => {
    await seedFailingScenario()
    renderPage()

    expect(await screen.findByRole('button', { name: 'Mute test checkout_flow' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Create Jira issue for checkout_flow' })).toBeInTheDocument()
    // The row names no failing run of its own: nothing to attribute commits
    // against, said in the tooltip.
    const suspects = screen.getByRole('button', { name: 'Suspects for checkout_flow' })
    expect(suspects).toBeDisabled()
    expect(suspects).toHaveAttribute('title', expect.stringMatching(/No failing run of this test in this window/))
  })

  // Docs pass 2026-10-11: Mute proposes a quarantine (POST /quarantine, QA
  // lead) and Jira files a defect (POST /projects/{id}/defects/jira, QA
  // engineer). Both were offered to every role and answered 403 below them.
  it.each([
    ['VIEWER', 'QA Lead role required', 'QA Engineer role required'],
    ['TESTER', 'QA Lead role required', 'QA Engineer role required'],
    ['QA_ENGINEER', 'QA Lead role required', null],
    ['QA_LEAD', null, null],
  ] as const)('a %s gets Mute and Jira only where the API lets them', async (role, muteReason, jiraReason) => {
    useAuthStore.setState({ user: { id: role, role } as never })
    await seedFailingScenario()
    renderPage()

    const mute = await screen.findByRole('button', { name: 'Mute test checkout_flow' })
    const jira = screen.getByRole('button', { name: 'Create Jira issue for checkout_flow' })
    if (muteReason) {
      expect(mute).toBeDisabled()
      expect(mute).toHaveAttribute('title', muteReason)
    } else {
      expect(mute).toBeEnabled()
    }
    if (jiraReason) {
      expect(jira).toBeDisabled()
      expect(jira).toHaveAttribute('title', jiraReason)
    } else {
      expect(jira).toBeEnabled()
    }
  })

  it('Suspects opens the ranked suspect commits under its row (in the page), and closes it', async () => {
    await seedFailingScenario({
      topFailingItem: {
        test_name: 'checkout_flow', fail_count: 4, test_fingerprint: 'fp-top', suite_name: 'Checkout',
        last_failed_run_id: 'run-9',
      } as never,
    })
    const { useSuspects } = await import('@/hooks/useCommitAttribution')
    renderPage()

    // Closed at load: the panel (and its ranking) is a drill-down, not page content.
    expect(document.querySelector('[data-in-page-row]')).toBeNull()
    expect(screen.queryByTestId('suspects-panel')).toBeNull()
    const trigger = await screen.findByRole('button', { name: 'Suspects for checkout_flow' })
    fireEvent.click(trigger)
    const panel = await screen.findByRole('complementary', { name: 'Suspects: checkout_flow' })
    // W27 PAN-04: in a full-width row right under its own row, across all six columns.
    const formRow = panel.closest('tr[data-in-page-row]') as HTMLElement
    expect(formRow).not.toBeNull()
    expect(formRow.previousElementSibling).toBe(trigger.closest('tr'))
    expect(formRow.querySelector('td')).toHaveAttribute('colspan', '6')
    expect(within(panel).getByTestId('suspects-panel')).toBeInTheDocument()
    expect(within(panel).getByText(/No commit range available for this failure yet/)).toBeInTheDocument()
    // The ranking is asked for that run and that row's test.
    expect(useSuspects).toHaveBeenLastCalledWith('run-9', { fingerprint: 'fp-top' })
    // W23b FAIL-12: the narrowing block renders inside the section, above SuspectsPanel,
    // read for the same run and fingerprint.
    const { useBisectNarrowing } = await import('@/hooks/useBisectNarrowing')
    const block = within(panel).getByRole('region', { name: 'Narrowed range' })
    expect(block.compareDocumentPosition(within(panel).getByTestId('suspects-panel')) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
    expect(useBisectNarrowing).toHaveBeenLastCalledWith('run-9', 'fp-top')
    // The table stays on the page beside it.
    expect(screen.getByRole('table', { name: 'Top failing tests' })).toBeInTheDocument()

    fireEvent.click(within(panel).getByRole('button', { name: 'Close suspects' }))
    await waitFor(() => expect(document.querySelector('[data-in-page-row]')).toBeNull())
  })

  // HON-05: every row's panel used the project's newest FAILED run (useRuns
  // size 1), so a test whose last failure was in an older run was shown the
  // commit range of a run it did not fail in.
  it("each row's Suspects asks for the run of that test's own last failure, not the newest failed run", async () => {
    await seedFailingScenario()
    const { useTopFailing } = await import('@/hooks/useMetrics')
    ;(useTopFailing as ReturnType<typeof vi.fn>).mockReturnValue({
      data: {
        items: [
          {
            test_name: 'checkout_flow', fail_count: 4, test_fingerprint: 'fp-top',
            last_failed_run_id: 'run-older', last_failed_build: 'build-41',
          },
          { test_name: 'login_flow', fail_count: 2, test_fingerprint: 'fp-login', last_failed_run_id: 'run-newest' },
          { test_name: 'no_run_flow', fail_count: 1, test_fingerprint: 'fp-none' },
        ],
      },
      isLoading: false,
    })
    const { useRuns } = await import('@/hooks/useRuns')
    // The project's newest failed run — what every row used to get.
    ;(useRuns as ReturnType<typeof vi.fn>).mockReturnValue({
      data: { items: [{ id: 'run-newest', primary_suite_name: 'Login', suite_names: ['Login'] }] },
      isLoading: false,
    })
    const { useSuspects } = await import('@/hooks/useCommitAttribution')
    renderPage()

    fireEvent.click(await screen.findByRole('button', { name: 'Suspects for checkout_flow' }))
    const first = await screen.findByRole('complementary', { name: 'Suspects: checkout_flow' })
    expect(useSuspects).toHaveBeenLastCalledWith('run-older', { fingerprint: 'fp-top' })
    // The panel names that run (its build), linked to it.
    const runLine = within(first).getByTestId('suspects-run')
    expect(runLine).toHaveTextContent(/in run build-41/)
    expect(within(runLine).getByRole('link', { name: 'build-41' })).toHaveAttribute('href', '/runs/run-older')
    fireEvent.click(within(first).getByRole('button', { name: 'Close suspects' }))
    await waitFor(() => expect(document.querySelector('[data-in-page-row]')).toBeNull())

    fireEvent.click(screen.getByRole('button', { name: 'Suspects for login_flow' }))
    await screen.findByRole('complementary', { name: 'Suspects: login_flow' })
    expect(useSuspects).toHaveBeenLastCalledWith('run-newest', { fingerprint: 'fp-login' })

    // A row without a run of its own is disabled per row, not by the page.
    const none = screen.getByRole('button', { name: 'Suspects for no_run_flow' })
    expect(none).toBeDisabled()
    expect(screen.getByRole('button', { name: 'Suspects for checkout_flow' })).toBeEnabled()
  })

  // D-11: the narrowing names the build that FIRST failed; the suspects used to be ranked against the
  // test's LATEST failing run, whose commits are another build's.
  it("D-11: Suspects ranks against the narrowing's first failing run and says \"first failure\"", async () => {
    await seedFailingScenario()
    const { useTopFailing } = await import('@/hooks/useMetrics')
    ;(useTopFailing as ReturnType<typeof vi.fn>).mockReturnValue({
      data: {
        items: [{
          test_name: 'checkout_flow', fail_count: 4, test_fingerprint: 'fp-top',
          last_failed_run_id: 'run-latest', last_failed_build: 'main-1865',
        }],
      },
      isLoading: false,
    })
    const { useBisectNarrowing } = await import('@/hooks/useBisectNarrowing')
    const { narrowing, runRef } = await import('@/test/bisectDriftMocks')
    const answer = narrowing({ run_id: 'run-latest', bad: runRef({ run_id: 'run-first', build_number: 'nightly-1858' }) })
    ;(useBisectNarrowing as ReturnType<typeof vi.fn>).mockImplementation(() => ({
      data: answer, error: undefined, isLoading: false, retry: vi.fn(),
    }))
    const { useSuspects } = await import('@/hooks/useCommitAttribution')
    try {
      renderPage()
      fireEvent.click(await screen.findByRole('button', { name: 'Suspects for checkout_flow' }))
      const panel = await screen.findByRole('complementary', { name: 'Suspects: checkout_flow' })
      expect(useSuspects).toHaveBeenLastCalledWith('run-first', { fingerprint: 'fp-top' })
      expect(useSuspects).not.toHaveBeenCalledWith('run-latest', expect.anything())
      // The narrowing itself is still read for the row's own run.
      expect(useBisectNarrowing).toHaveBeenLastCalledWith('run-latest', 'fp-top')
      const runLine = within(panel).getByTestId('suspects-run')
      expect(runLine).toHaveTextContent("Commits leading up to this test's first failure, in run nightly-1858.")
      expect(within(runLine).getByRole('link', { name: 'nightly-1858' })).toHaveAttribute('href', '/runs/run-first')
    } finally {
      ;(useBisectNarrowing as ReturnType<typeof vi.fn>).mockImplementation((runId: string) => ({
        data: narrowing({ run_id: runId, bad: runRef({ run_id: runId }) }), error: undefined, isLoading: false, retry: vi.fn(),
      }))
    }
  })

  // Browser E2E pass (2026-10-08): every quarantine endpoint answers 503 while
  // the flag is off; Mute opened a dialog that could only fail.
  it('with quarantine off, Mute is disabled and says how to turn it on', async () => {
    useAuthStore.setState({ user: { id: 'lead', role: 'QA_LEAD' } as never })  // Mute is QA lead on the API
    flags.quarantineOn = false
    try {
      await seedFailingScenario()
      renderPage()
      const mute = await screen.findByRole('button', { name: /Mute test/i })
      expect(mute).toBeDisabled()
      expect(mute).toHaveAttribute(
        'title',
        'Quarantine is off for this project: the flaky_auto_quarantine flag in Settings › Feature flags is switched off or limited to other projects.',
      )
    } finally {
      flags.quarantineOn = true
    }
  })

  it('opens the mute modal and posts a quarantine proposal with the typed reason', async () => {
    useAuthStore.setState({ user: { id: 'lead', role: 'QA_LEAD' } as never })  // Mute is QA lead on the API
    const { flakyQuarantineService } = await import('@/services/flakyQuarantineService')
    ;(flakyQuarantineService.propose as ReturnType<typeof vi.fn>).mockResolvedValue({ status: 'PROPOSED' })

    await seedFailingScenario()
    renderPage()

    fireEvent.click(await screen.findByRole('button', { name: /Mute test/i }))
    const dialog = await screen.findByRole('region', { name: /Mute test \(propose quarantine\)/i })

    // Submit is disabled until a reason is provided (required field).
    const submit = within(dialog).getByRole('button', { name: /Propose quarantine/i })
    expect(submit).toBeDisabled()
    fireEvent.click(submit)
    expect(flakyQuarantineService.propose).not.toHaveBeenCalled()

    fireEvent.change(within(dialog).getByPlaceholderText(/Why should this test stop gating runs/i), {
      target: { value: 'Known infra flake, tracked in JIRA-123' },
    })
    fireEvent.click(within(dialog).getByRole('button', { name: /Propose quarantine/i }))

    await waitFor(() => expect(flakyQuarantineService.propose).toHaveBeenCalledTimes(1))
    expect(flakyQuarantineService.propose).toHaveBeenCalledWith(expect.objectContaining({
      project_id: 'proj-1',
      test_fingerprint: 'fp-top',
      test_name: 'checkout_flow',
      suite_name: 'Checkout',
      detection_method: 'manual',
      rationale: expect.objectContaining({ reason: 'Known infra flake, tracked in JIRA-123' }),
    }))
    // Modal closes after a successful proposal.
    await waitFor(() => expect(screen.queryByRole('region', { name: /Mute test/i })).toBeNull())
  })

  // D-41: the form and the toast named a raw route ("on /quarantine") and printed a raw status enum.
  it('D-41: the Mute form and its toasts name Flaky tests › Proposed, never a route or a raw status', async () => {
    useAuthStore.setState({ user: { id: 'lead', role: 'QA_LEAD' } as never })
    const { flakyQuarantineService } = await import('@/services/flakyQuarantineService')
    const success = vi.spyOn(toast, 'success')
    try {
      for (const status of ['PROPOSED', 'RECHECK_SCHEDULED']) {
        success.mockClear()
        ;(flakyQuarantineService.propose as ReturnType<typeof vi.fn>).mockResolvedValue({ status })
        await seedFailingScenario()
        const { unmount } = renderPage()
        fireEvent.click(await screen.findByRole('button', { name: /Mute test/i }))
        const form = await screen.findByRole('region', { name: /Mute test \(propose quarantine\)/i })
        expect(form).not.toHaveTextContent('/quarantine')
        expect(form).toHaveTextContent('A QA lead approves or rejects it under Flaky tests › Proposed. Nothing is muted until then.')
        fireEvent.change(within(form).getByPlaceholderText(/Why should this test stop gating runs/i), { target: { value: 'infra flake' } })
        fireEvent.click(within(form).getByRole('button', { name: /Propose quarantine/i }))
        await waitFor(() => expect(success).toHaveBeenCalledTimes(1))
        const message = String(success.mock.calls[0][0])
        expect(message).not.toMatch(/\/quarantine|PROPOSED|RECHECK_SCHEDULED/)
        expect(message).toBe(status === 'PROPOSED'
          ? 'Quarantine proposed. It waits for a QA lead under Flaky tests › Proposed.'
          : 'Quarantine request updated: now waiting for its recheck.')
        unmount()
      }
    } finally {
      success.mockRestore()
    }
  })

  // D-42: the primary "Open triage queue" went to the Runs list; the triage queue is the Inbox.
  it('D-42: "Open triage queue" links to the Inbox (/my-failures)', async () => {
    await seedFailingScenario()
    renderPage()
    expect(await screen.findByRole('link', { name: /Open triage queue/ })).toHaveAttribute('href', '/my-failures')
  })

  // D-44: clicking a test's name opened Search; it now opens the row's detail, which carries the Search link.
  it("D-44: the test name toggles the row's detail and does not navigate; \"Find this test's runs\" is inside it", async () => {
    await seedFailingScenario()
    renderPage()
    const name = await screen.findByRole('button', { name: 'checkout_flow' })
    expect(name).toHaveAttribute('aria-expanded', 'false')
    expect(screen.queryByRole('link', { name: 'checkout_flow' })).toBeNull()
    fireEvent.click(name)
    expect(name).toHaveAttribute('aria-expanded', 'true')
    // Still on the page (the router has no /search route: a navigation would unmount it).
    expect(screen.getByRole('table', { name: 'Top failing tests' })).toBeInTheDocument()
    const detail = document.querySelector('[data-failure-detail]') as HTMLElement
    expect(detail).not.toBeNull()
    expect(within(detail).getByRole('link', { name: "Find this test's runs" })).toHaveAttribute(
      'href', '/search?q=checkout_flow&scope=tests&mode=keyword',
    )
    fireEvent.click(name)
    expect(name).toHaveAttribute('aria-expanded', 'false')
    expect(document.querySelector('[data-failure-detail]')).toBeNull()
  })

  it('disables "Mute test" with a tooltip when the top failing test has no fingerprint', async () => {
    useAuthStore.setState({ user: { id: 'lead', role: 'QA_LEAD' } as never })  // Mute is QA lead on the API
    await seedFailingScenario({
      topFailingItem: { test_name: 'no_fp_test', fail_count: 3 } as never,
    })
    renderPage()

    const muteBtn = await screen.findByRole('button', { name: /Mute test/i })
    expect(muteBtn).toBeDisabled()
    expect(muteBtn).toHaveAttribute('title', expect.stringMatching(/fingerprint/i))
    fireEvent.click(muteBtn)
    expect(screen.queryByRole('region', { name: /Mute test/i })).toBeNull()
  })

  it('opens the correct-classification dialog and submits rating=incorrect feedback', async () => {
    const { useAnalysisLookup } = await import('@/hooks/useAnalysisLookup')
    ;(useAnalysisLookup as ReturnType<typeof vi.fn>).mockReturnValue({
      lookup: { analysis_id: 'an-1', failure_category: 'UNKNOWN', analyzed_at: '2026-07-01T00:00:00Z' },
      isLoading: false,
      isError: false,
    })
    const { aiFeedbackService } = await import('@/services/aiFeedbackService')
    ;(aiFeedbackService.submitFeedback as ReturnType<typeof vi.fn>).mockResolvedValue({ feedback_id: 'fb-1', message: 'ok' })

    // ≥50% UNKNOWN so the category card renders its correction CTA.
    await seedFailingScenario({ categories: [{ category: 'UNKNOWN', count: 4 }] })
    renderPage('?tab=categories')

    fireEvent.click(await screen.findByRole('button', { name: /Correct the classification/i }))
    const dialog = await screen.findByRole('region', { name: /Correct classification/i })

    // Shows the current category from the lookup.
    expect(within(dialog).getByText('UNKNOWN')).toBeInTheDocument()

    // Submit needs a selected category first.
    const submit = within(dialog).getByRole('button', { name: /Record correction/i })
    expect(submit).toBeDisabled()

    fireEvent.click(within(dialog).getByRole('radio', { name: /Infrastructure/i }))
    fireEvent.change(within(dialog).getByPlaceholderText(/What gave the misclassification away/i), {
      target: { value: 'Stack trace is a DNS timeout' },
    })
    fireEvent.click(within(dialog).getByRole('button', { name: /Record correction/i }))

    await waitFor(() => expect(aiFeedbackService.submitFeedback).toHaveBeenCalledTimes(1))
    expect(aiFeedbackService.submitFeedback).toHaveBeenCalledWith('an-1', expect.objectContaining({
      rating: 'incorrect',
      corrected_category: 'INFRASTRUCTURE',
      comment: 'Stack trace is a DNS timeout',
    }))
    await waitFor(() => expect(screen.queryByRole('region', { name: /Correct classification/i })).toBeNull())
  })

  it('shows the "no AI analysis recorded" empty state instead of a form when the lookup finds nothing', async () => {
    const { useAnalysisLookup } = await import('@/hooks/useAnalysisLookup')
    ;(useAnalysisLookup as ReturnType<typeof vi.fn>).mockReturnValue({
      lookup: { analysis_id: null, failure_category: null, analyzed_at: null },
      isLoading: false,
      isError: false,
    })

    await seedFailingScenario({ categories: [{ category: 'UNKNOWN', count: 4 }] })
    renderPage('?tab=categories')

    fireEvent.click(await screen.findByRole('button', { name: /Correct the classification/i }))
    const dialog = await screen.findByRole('region', { name: /Correct classification/i })

    expect(within(dialog).getByText(/No analysis recorded for this test yet/i)).toBeInTheDocument()
    // No submit button in the empty state — nothing to correct.
    expect(within(dialog).queryByRole('button', { name: /Record correction/i })).toBeNull()
  })

  it('the correction dialog is reached from the category card; the Recommended-actions card is gone (P2)', async () => {
    const { useAnalysisLookup } = await import('@/hooks/useAnalysisLookup')
    ;(useAnalysisLookup as ReturnType<typeof vi.fn>).mockReturnValue({
      lookup: { analysis_id: 'an-1', failure_category: 'UNKNOWN', analyzed_at: '2026-07-01T00:00:00Z' },
      isLoading: false,
      isError: false,
    })

    await seedFailingScenario({ categories: [{ category: 'UNKNOWN', count: 4 }] })
    renderPage('?tab=categories')

    // The QA rec's "Open" repeated the category card's correction CTA (and
    // its two siblings were placeholder toasts). Only the card's path stays.
    await screen.findByRole('heading', { name: 'Failure category distribution' })
    expect(screen.queryByText(/Recommended actions/i)).toBeNull()
    expect(screen.queryByText(/QA · clustering/i)).toBeNull()
    expect(screen.queryByRole('button', { name: /^Open$/i })).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: /Correct the classification/i }))
    expect(await screen.findByRole('region', { name: /Correct classification/i })).toBeInTheDocument()
  })

  it('shows no fabricated detail on the Top failing table or the footer (P2)', async () => {
    await seedFailingScenario()
    renderPage()

    await screen.findByRole('button', { name: /Mute test/i })
    expect(screen.queryByRole('button', { name: /View run logs/i })).toBeNull()
    expect(screen.queryByRole('region', { name: /Recent failure summary/i })).toBeNull()
    expect(screen.queryByText(/stack traces will appear here/i)).toBeNull()
    expect(screen.queryByText(/owner data not yet available/i)).toBeNull()
    expect(screen.queryByText(/Mean time to fix/i)).toBeNull()
    expect(screen.queryByText(/^Provenance$/)).toBeNull()
    expect(screen.queryByRole('button', { name: /Decision trail/i })).toBeNull()
    // The KPI row holds the four counts and, since W07 FAIL-02, the MEASURED time to fix (here: not measured).
    const kpis = screen.getByRole('region', { name: 'Failure metrics' })
    expect(Array.from(kpis.querySelectorAll('[data-metric-card]')).map(c => c.textContent?.match(/^[A-Za-z ]+?(?=\d|—|$)/)?.[0])).toEqual([
      'Repeat failures', 'Flaky tests', 'Uncategorized', 'Total executions', 'Median time to fix',
    ])
  })

  describe('the row\'s status pill comes from the data (P2; P3: the Signal column of the Top failing table)', () => {
    const pills = () => within(screen.getByRole('table', { name: 'Top failing tests' }))

    it('a repeat failure the flake detector did not flag reads "Repeat failure", never "Hard regression" / "Not flaky"', async () => {
      await seedFailingScenario()
      renderPage()
      await screen.findByRole('button', { name: /Mute test/i })
      expect(pills().getByText('Repeat failure')).toBeInTheDocument()
      expect(screen.queryByText('Hard regression')).toBeNull()
      expect(screen.queryByText('Not flaky')).toBeNull()
    })

    it('a test on the flaky list reads "Flaky"', async () => {
      await seedFailingScenario({
        flakyItems: [{ test_fingerprint: 'fp-top', test_name: 'checkout_flow', total_runs: 10, fail_count: 4, failure_rate_pct: 40 }],
      })
      renderPage()
      await screen.findByRole('button', { name: /Mute test/i })
      expect(pills().getByText('Flaky')).toBeInTheDocument()
      expect(pills().queryByText('Repeat failure')).toBeNull()
    })

    it('a single failure of a test not on the flaky list carries no pill', async () => {
      await seedFailingScenario({
        topFailingItem: { test_name: 'checkout_flow', fail_count: 1, test_fingerprint: 'fp-top', suite_name: 'Checkout' },
      })
      renderPage()
      await screen.findByRole('button', { name: /Mute test/i })
      expect(pills().queryByText('Repeat failure')).toBeNull()
      expect(pills().queryByText('Flaky')).toBeNull()
    })
  })
})

describe('FailureAnalysisPage — failure-kind triad (US-9.2)', () => {
  beforeEach(() => {
    try { localStorage.removeItem('testlookup-time-window') } catch { /* ignore */ }
    useTimeWindowStore.setState({ days: DEFAULT_TIME_WINDOW_DAYS })
    vi.clearAllMocks()
  })

  /** Seed a window with product + infrastructure failures and a by-kind
   *  aggregation (the backend ships it on the failure-categories payload). */
  async function seedKindScenario() {
    const { useFlakyTests, useFailureCategories, useTopFailing, useTrendData } = await import('@/hooks/useMetrics')
    const { useRuns } = await import('@/hooks/useRuns')

    ;(useFlakyTests as ReturnType<typeof vi.fn>).mockReturnValue({ data: { items: [] }, isLoading: false })
    ;(useRuns as ReturnType<typeof vi.fn>).mockReturnValue({ data: { items: [] }, isLoading: false })
    ;(useFailureCategories as ReturnType<typeof vi.fn>).mockReturnValue({
      data: {
        items: [
          { category: 'PRODUCT_BUG', count: 5, kind: 'product' },
          { category: 'INFRASTRUCTURE', count: 2, kind: 'infrastructure' },
        ],
        by_kind: [
          { kind: 'product', count: 5 },
          { kind: 'test_code', count: 0 },
          { kind: 'infrastructure', count: 3 },  // includes 1 BROKEN-nudged row
          { kind: 'unknown', count: 0 },
        ],
      },
      isLoading: false,
    })
    ;(useTopFailing as ReturnType<typeof vi.fn>).mockReturnValue({
      data: { items: [{ test_name: 'checkout_flow', fail_count: 5, failure_category: 'PRODUCT_BUG', failure_kind: 'product' }] },
      isLoading: false,
    })
    ;(useTrendData as ReturnType<typeof vi.fn>).mockReturnValue({
      data: { data: [{ date: '2026-07-01', passed: 12, failed: 8, skipped: 0, broken: 0, total: 20, pass_rate: 60 }] },
      isLoading: false,
    })
  }

  /** P3: the kind chips and the category card are the Categories tab. */
  function renderPage(search = '?tab=categories') {
    return renderFailures(search)
  }

  it('renders the kind filter chips with by-kind counts and the "Classified" provenance copy', async () => {
    await seedKindScenario()
    renderPage()

    const group = await screen.findByRole('group', { name: /Filter by failure kind \(classified\)/i })
    // All four kinds stay visible (zero counts included) + the All chip
    // (5 product + 3 infrastructure = 8 analyzed failures).
    const allChip = within(group).getByRole('button', { name: /All\s*8/i })
    expect(allChip).toBeInTheDocument()
    expect(within(group).getByRole('button', { name: /Product\s*5/i })).toBeInTheDocument()
    expect(within(group).getByRole('button', { name: /Test code\s*0/i })).toBeInTheDocument()
    expect(within(group).getByRole('button', { name: /Infrastructure\s*3/i })).toBeInTheDocument()
    expect(within(group).getByRole('button', { name: /Unknown\s*0/i })).toBeInTheDocument()
    // Provenance copy: kinds are a classification, never ground truth. D-13 row 13: no model produced them,
    // so the chip row does not say "AI".
    expect(within(group).getByText('Classified')).toBeInTheDocument()
    expect(within(group).queryByText(/AI/)).toBeNull()
    expect(group.getAttribute('aria-label')).not.toMatch(/AI/)
    // "All" starts active.
    expect(allChip).toHaveAttribute('aria-pressed', 'true')
  })

  it('filters the category distribution card when a kind chip is selected', async () => {
    await seedKindScenario()
    renderPage()

    const group = await screen.findByRole('group', { name: /Filter by failure kind/i })
    fireEvent.click(within(group).getByRole('button', { name: /Infrastructure\s*3/i }))

    // Card copy flips to the filtered wording…
    // D-13 row 13: "filtered to infrastructure failures", no "AI-classified".
    const filtered = (await screen.findByText(/filtered to/i)).closest('p') as HTMLElement
    expect(filtered).toHaveTextContent(/filtered to infrastructure failures/)
    expect(filtered).not.toHaveTextContent(/AI/)
    // …and the card total now reflects only the infrastructure category rows
    // (2 categorised INFRASTRUCTURE failures; the BROKEN-nudged row has no
    // category item, which is exactly the category-only fidelity limit).
    expect(screen.getByText(/^2 failures$/)).toBeInTheDocument()

    // Switching back to All restores the full distribution total (7).
    fireEvent.click(within(group).getByRole('button', { name: /All\s*8/i }))
    expect(screen.getByText(/^7 failures$/)).toBeInTheDocument()
  })

  it("shows a color-coded kind badge in the headline test's row of the Top failing table", async () => {
    await seedKindScenario()
    renderPage('')

    await screen.findAllByText('checkout_flow')
    // The badge names the kind in its tooltip (KindEvidence's wording, with or without a provenance word).
    const row = within(screen.getByRole('table', { name: 'Top failing tests' })).getAllByRole('row')[1]
    const badges = within(row).getAllByTitle(/failure kind: Product/i)
    expect(badges.length).toBeGreaterThan(0)
  })

  it('derives chip counts client-side when an older payload has no by_kind block', async () => {
    const { useFlakyTests, useFailureCategories, useTopFailing, useTrendData } = await import('@/hooks/useMetrics')
    const { useRuns } = await import('@/hooks/useRuns')

    ;(useFlakyTests as ReturnType<typeof vi.fn>).mockReturnValue({ data: { items: [] }, isLoading: false })
    ;(useRuns as ReturnType<typeof vi.fn>).mockReturnValue({ data: { items: [] }, isLoading: false })
    ;(useTopFailing as ReturnType<typeof vi.fn>).mockReturnValue({ data: { items: [] }, isLoading: false })
    // No ``by_kind`` and no per-item ``kind`` — the page falls back to the
    // category → kind mirror (AUTOMATION_DEFECT → test_code).
    ;(useFailureCategories as ReturnType<typeof vi.fn>).mockReturnValue({
      data: { items: [{ category: 'AUTOMATION_DEFECT', count: 4 }] },
      isLoading: false,
    })
    ;(useTrendData as ReturnType<typeof vi.fn>).mockReturnValue({
      data: { data: [{ date: '2026-07-01', passed: 6, failed: 4, skipped: 0, broken: 0, total: 10, pass_rate: 60 }] },
      isLoading: false,
    })

    renderPage()

    const group = await screen.findByRole('group', { name: /Filter by failure kind/i })
    expect(within(group).getByRole('button', { name: /Test code\s*4/i })).toBeInTheDocument()
    expect(within(group).getByRole('button', { name: /Product\s*0/i })).toBeInTheDocument()
  })
})

describe('buildFailuresCsv', () => {
  // Pure-function tests — no DOM, no render. Pin the CSV shape so a
  // future tweak (extra column, reordered section) doesn't silently
  // break a customer's downstream pipeline that consumes the file.
  it('produces a multi-section CSV with header / top-failing / categories / flaky blocks', () => {
    const csv = buildFailuresCsv({
      topFailing: [
        { test_name: 'test_a', suite_name: 'S1', class_name: 'C', failure_category: 'PRODUCT_BUG', fail_count: 3, last_failed: '2026-05-16T10:00:00Z' },
      ],
      flaky: [
        { test_fingerprint: 'fp', test_name: 'flaky_b', suite_name: 'S2', total_runs: 10, fail_count: 2, failure_rate_pct: 20 },
      ],
      categories: [{ category: 'INFRA_FAILURE', count: 5 }],
      meta: {
        projectName: 'My Project',
        windowLabel: '7d',
        suiteName: null,
        generatedAt: '2026-05-16T11:00:00.000Z',
      },
    })

    expect(csv).toContain('# TestLookup — Failure analysis export')
    expect(csv).toContain('# Project,My Project')
    expect(csv).toContain('# Window,7d')
    expect(csv).toContain('# Suite filter,All suites')
    expect(csv).toContain('# Top failing tests')
    expect(csv).toContain('test_name,suite_name,class_name,failure_category,fail_count,last_failed')
    expect(csv).toContain('test_a,S1,C,PRODUCT_BUG,3,2026-05-16T10:00:00Z')
    expect(csv).toContain('# Failure categories')
    expect(csv).toContain('category,count')
    expect(csv).toContain('INFRA_FAILURE,5')
    expect(csv).toContain('# Flaky tests')
    expect(csv).toContain('flaky_b,S2,10,2,20')
    // Section separators (blank lines) keep Excel users sane.
    expect(csv.split(/\r\n\r\n/).length).toBeGreaterThanOrEqual(4)
  })

  it('quotes cells that contain commas, quotes, or newlines', () => {
    const csv = buildFailuresCsv({
      topFailing: [
        { test_name: 'has,comma', suite_name: 'has "quote"', class_name: null, failure_category: null, fail_count: 1, last_failed: null },
      ],
      flaky: [],
      categories: [],
      meta: { projectName: 'P', windowLabel: '1d', suiteName: null, generatedAt: 'now' },
    })

    // ``has,comma`` must be wrapped in quotes; the inner quote in
    // ``has "quote"`` must be doubled.
    expect(csv).toContain('"has,comma"')
    expect(csv).toContain('"has ""quote"""')
  })

  it('falls back to safe defaults when the project name is missing or empty', () => {
    const csv = buildFailuresCsv({
      topFailing: [],
      flaky: [],
      categories: [],
      meta: { projectName: 'All projects', windowLabel: '24h', suiteName: 'Smoke', generatedAt: 'now' },
    })

    expect(csv).toContain('# Project,All projects')
    expect(csv).toContain('# Suite filter,Smoke')
  })
})

const point = (date: string, passed: number, failed: number, skipped = 0, broken = 0) => ({
  date, passed, failed, skipped, broken, pass_rate: passed + failed ? (passed / (passed + failed)) * 100 : 0,
})

describe("runStripCells (What's failing: the 14-day run strip)", () => {
  const today = '2026-09-28'

  it('is always the last 14 days, oldest first, whatever the trend holds', () => {
    const cells = runStripCells([point('2026-01-01', 5, 0)], today)
    expect(cells).toHaveLength(RUN_STRIP_DAYS)
    expect(cells[0].key).toBe(shiftDayIso(today, -13))
    expect(cells[13].key).toBe(today)
    expect(cells.every((c) => c.tone === 'none')).toBe(true)
  })

  it('a failure makes the day fail; a pass with no failure passes; nothing (or skips only) did not run', () => {
    const cells = runStripCells(
      [
        point(shiftDayIso(today, -4), 9, 1),
        point(shiftDayIso(today, -3), 4, 0),
        point(shiftDayIso(today, -2), 0, 0, 3, 0), // skipped only: nothing passed or failed
      ],
      today,
    )
    expect(cells.slice(-5).map((c) => c.tone)).toEqual(['fail', 'pass', 'none', 'none', 'none'])
    expect(cells[9].label).toBe(`${shiftDayIso(today, -4)} · failed`)
    expect(cells[13].label).toBe(`${today} · not run`)
    // Only `fail` cells carry the failure cue: no mixed tone on this strip.
    expect(cells.some((c) => c.tone === 'mixed')).toBe(false)
  })

  // The owner's rule (OD-7 / OD-16): a chart does not silently drop a status.
  // A broken-only day used to be drawn as "not run" — a quiet day.
  it('broken is failure-like: a broken-only day is a failing day, not "not run"', () => {
    const cells = runStripCells(
      [
        point(shiftDayIso(today, -1), 0, 0, 2, 1), // skipped + broken only
        point(today, 5, 0, 0, 2), // passes and breakages, no failure
      ],
      today,
    )
    expect(cells.slice(-2).map((c) => c.tone)).toEqual(['fail', 'fail'])
    expect(cells[12].label).toBe(`${shiftDayIso(today, -1)} · broken`)
    expect(runStripLabel(cells)).toBe('Run strip: 2 failed, 0 passed, 12 not run.')
    expect(runStripCells([point(today, 0, 1, 0, 1)], today)[13].label).toBe(`${today} · failed and broken`)
  })

  it('keeps the "Run strip:" name the card and its visual spec find it by, with real counts', () => {
    const cells = runStripCells([point(shiftDayIso(today, -3), 9, 1), point(shiftDayIso(today, -2), 4, 0)], today)
    expect(runStripLabel(cells)).toBe('Run strip: 1 failed, 1 passed, 12 not run.')
  })
})

describe('failureTimelineCells (the failure timeline)', () => {
  const today = '2026-09-28'

  it('draws at most 30 days and names the drawn window', () => {
    const cells = failureTimelineCells([], 90, today)
    expect(cells).toHaveLength(TIMELINE_MAX_CELLS)
    expect(failureTimelineLabel(cells)).toBe('Failure timeline: 0 days with failures over the last 30 days.')
    expect(failureTimelineCells([], 7, today)).toHaveLength(7)
  })

  it("deepens a failed day by its failed share (the severity), and counts only drawn days", () => {
    const cells = failureTimelineCells(
      [
        point(shiftDayIso(today, -40), 0, 5), // outside the drawn 30: not counted
        point(shiftDayIso(today, -2), 3, 1),
        point(shiftDayIso(today, -1), 0, 4),
        point(today, 6, 0),
      ],
      90,
      today,
    )
    const [d2, d1, d0] = cells.slice(-3)
    expect([d2.tone, d1.tone, d0.tone]).toEqual(['fail', 'fail', 'pass'])
    expect(d2.severity).toBe(0.25)
    expect(d1.severity).toBe(1)
    expect(d0.severity).toBeUndefined()
    expect(d2.label).toBe(`${shiftDayIso(today, -2)} · 1 of 4 failed`)
    expect(failureTimelineLabel(cells)).toBe('Failure timeline: 2 days with failures over the last 30 days.')
  })

  it('a day with results that are all zero is an empty day, not a pass', () => {
    const cells = failureTimelineCells([point(today, 0, 0)], 3, today)
    // The run strip's word for the same day, on the same page.
    expect(cells[2]).toMatchObject({ tone: 'none', label: `${today} · not run` })
    expect(runStripCells([point(today, 0, 0)], today)[13]).toMatchObject({ tone: 'none', label: `${today} · not run` })
  })

  // R1 F6: `total` counts skipped, so 5 passed + 3 skipped read "8 passing",
  // and a skips-only day read "4 passing" and was drawn green, while the run
  // strip on the same card called that day "not run".
  it('names passed and skipped truthfully, and a skips-only day is "not run", as on the run strip', () => {
    const cells = failureTimelineCells(
      [point(shiftDayIso(today, -1), 5, 0, 3), point(today, 0, 0, 4)],
      2,
      today,
    )
    expect(cells[0]).toMatchObject({ tone: 'pass', label: `${shiftDayIso(today, -1)} · 5 passed, 3 skipped` })
    expect(cells[1]).toMatchObject({ tone: 'none', label: `${today} · not run (4 skipped)` })
    expect(runStripCells([point(today, 0, 0, 4)], today)[13].tone).toBe(cells[1].tone)
  })

  // OD-7 / OD-16: broken counts, in the total and as failure-like.
  it('counts broken alongside failed: a broken-only day fails, and broken deepens the severity', () => {
    const cells = failureTimelineCells(
      [
        point(shiftDayIso(today, -2), 0, 0, 0, 3), // broken only: was "0 runs"
        point(shiftDayIso(today, -1), 6, 1, 0, 1), // 1 failed + 1 broken of 8
        point(today, 3, 0, 1, 0), // passes and a skip: a pass day
      ],
      3,
      today,
    )
    expect(cells.map((c) => c.tone)).toEqual(['fail', 'fail', 'pass'])
    expect(cells[0]).toMatchObject({ severity: 1, label: `${shiftDayIso(today, -2)} · 3 of 3 broken` })
    expect(cells[1]).toMatchObject({
      severity: 0.25,
      label: `${shiftDayIso(today, -1)} · 2 of 8 failed or broken (1 broken)`,
    })
    expect(cells[2].label).toBe(`${today} · 3 passed, 1 skipped`)
    expect(failureTimelineLabel(cells)).toBe('Failure timeline: 2 days with failures over the last 3 days.')
  })
})

describe('FailureAnalysisPage — verdict meter and strips', () => {
  it('draws the stability score as a meter, and both strips as named day strips', async () => {
    const { useFlakyTests, useFailureCategories, useTopFailing, useTrendData } = await import('@/hooks/useMetrics')
    const { useRuns } = await import('@/hooks/useRuns')
    ;(useFlakyTests as ReturnType<typeof vi.fn>).mockReturnValue({ data: { items: [] }, isLoading: false })
    ;(useFailureCategories as ReturnType<typeof vi.fn>).mockReturnValue({ data: { items: [] }, isLoading: false })
    ;(useTopFailing as ReturnType<typeof vi.fn>).mockReturnValue({
      data: { items: [{ test_name: 'test A', fail_count: 4 }] },
      isLoading: false,
    })
    const today = utcDayIso()
    ;(useTrendData as ReturnType<typeof vi.fn>).mockReturnValue({
      data: { data: [point(shiftDayIso(today, -1), 8, 2), point(today, 10, 0)] },
      isLoading: false,
    })
    ;(useRuns as ReturnType<typeof vi.fn>).mockReturnValue({ data: { items: [] }, isLoading: false })

    renderFailures()

    // P3: the run strip heads the Top failing table; the meter and the
    // timeline are in Disclosures below it, closed until opened.
    const strip = await screen.findByRole('img', { name: 'Run strip: 1 failed, 1 passed, 12 not run.' })
    expect(within(screen.getByRole('region', { name: 'Top failing tests' })).getByRole('img', { name: /^Run strip:/ })).toBe(strip)
    expect(screen.queryByRole('meter', { name: 'Stability score' })).toBeNull()
    expect(screen.queryByRole('img', { name: /^Failure timeline:/ })).toBeNull()
    await openDisclosure('How this score is computed')
    await openDisclosure('Failure timeline')

    const meter = await screen.findByRole('meter', { name: 'Stability score' })
    expect(meter).toHaveAttribute('data-gauge-bar', 'fill')
    expect(meter.getAttribute('aria-valuetext')).toMatch(/^\d+ of 100, /)
    for (const tick of ['Block · 0', 'At risk · 33', 'Stable · 66', '100']) expect(within(meter).getByText(tick)).toBeInTheDocument()
    // The four weighted dimensions sit beside it (the verdict card's grid, moved).
    for (const label of ['Pass rate', 'Categorization', 'Flake-free', 'Time to fix']) {
      expect(screen.getAllByText(label).length).toBeGreaterThan(0)
    }

    expect(strip.querySelectorAll('[data-day-cell]')).toHaveLength(14)
    // The failed day carries the failure cue, not colour alone.
    expect(strip.querySelectorAll('[data-day-cue="fail"]')).toHaveLength(1)
    expect(screen.getByText('1 fail · 12 idle · 1 pass')).toBeInTheDocument()

    const timeline = screen.getByRole('img', { name: /^Failure timeline: 1 day with failures over the last \d+ days\.$/ })
    expect(timeline.closest('[data-day-strip]')).toHaveAttribute('data-day-strip', 'status')
    // One word for an empty day on this page: both strips state it as "Not run"
    // (the run strip has no legend; its table says it), never "No runs".
    for (const img of [strip, timeline]) {
      const table = img.closest('[data-day-strip]')?.querySelector('[data-day-strip-table]') as HTMLElement
      expect(table).toHaveTextContent('Not run')
      expect(table).not.toHaveTextContent('No runs')
    }
    const legend = timeline.closest('[data-day-strip]')?.querySelector('[data-day-strip-legend]') as HTMLElement
    expect(legend).toHaveTextContent('Not run')
    expect(legend).not.toHaveTextContent('No runs')
  })

  it('with no runs the verdict is PENDING and the bar is not measured, never a 0 reading', async () => {
    const { useFlakyTests, useFailureCategories, useTopFailing, useTrendData } = await import('@/hooks/useMetrics')
    const { useRuns } = await import('@/hooks/useRuns')
    ;(useFlakyTests as ReturnType<typeof vi.fn>).mockReturnValue({ data: { items: [] }, isLoading: false })
    ;(useFailureCategories as ReturnType<typeof vi.fn>).mockReturnValue({ data: { items: [] }, isLoading: false })
    ;(useTopFailing as ReturnType<typeof vi.fn>).mockReturnValue({ data: { items: [] }, isLoading: false })
    ;(useTrendData as ReturnType<typeof vi.fn>).mockReturnValue({ data: { data: [] }, isLoading: false })
    ;(useRuns as ReturnType<typeof vi.fn>).mockReturnValue({ data: { items: [] }, isLoading: false })

    renderFailures()

    // The banner says PENDING, with no score, and so does the Disclosure's summary.
    const banner = await screen.findByRole('region', { name: 'Failure verdict' })
    expect(banner.querySelector('[data-status-banner]')).toHaveAttribute('data-status-banner', 'pending')
    expect(banner).toHaveTextContent('Stability —')
    expect(screen.getByRole('button', { name: /How this score is computed/ })).toHaveTextContent('not measured')
    await openDisclosure('How this score is computed')
    expect(await screen.findByRole('img', { name: 'Stability score: not measured' })).toBeInTheDocument()
    expect(screen.queryByRole('meter', { name: 'Stability score' })).toBeNull()
  })
})

describe('FailureAnalysisPage — Wave 3', () => {
  async function renderWithCategories() {
    const { useFlakyTests, useFailureCategories, useTopFailing, useTrendData } = await import('@/hooks/useMetrics')
    const { useRuns } = await import('@/hooks/useRuns')
    ;(useFlakyTests as ReturnType<typeof vi.fn>).mockReturnValue({ data: { items: [] }, isLoading: false })
    ;(useFailureCategories as ReturnType<typeof vi.fn>).mockReturnValue({
      data: { items: [{ category: 'PRODUCT_BUG', count: 21 }, { category: 'UNKNOWN', count: 6 }] },
      isLoading: false,
    })
    ;(useTopFailing as ReturnType<typeof vi.fn>).mockReturnValue({ data: { items: [] }, isLoading: false })
    ;(useTrendData as ReturnType<typeof vi.fn>).mockReturnValue({ data: { data: [] }, isLoading: false })
    ;(useRuns as ReturnType<typeof vi.fn>).mockReturnValue({ data: { items: [] }, isLoading: false })
    try { localStorage.removeItem('testlookup-time-window') } catch { /* ignore */ }
    useTimeWindowStore.setState({ days: 30 })
    sections.mounts = []
    renderFailures('?tab=categories')
    return screen.findByText('Failure category distribution')
  }

  /** Seed an empty window (the section tabs do not depend on the data) and render at `search`. */
  async function renderSections(search = '') {
    const { useFlakyTests, useFailureCategories, useTopFailing, useTrendData } = await import('@/hooks/useMetrics')
    const { useRuns } = await import('@/hooks/useRuns')
    ;(useFlakyTests as ReturnType<typeof vi.fn>).mockReturnValue({ data: { items: [] }, isLoading: false })
    ;(useFailureCategories as ReturnType<typeof vi.fn>).mockReturnValue({ data: { items: [] }, isLoading: false })
    ;(useTopFailing as ReturnType<typeof vi.fn>).mockReturnValue({ data: { items: [] }, isLoading: false })
    ;(useTrendData as ReturnType<typeof vi.fn>).mockReturnValue({ data: { data: [] }, isLoading: false })
    ;(useRuns as ReturnType<typeof vi.fn>).mockReturnValue({ data: { items: [] }, isLoading: false })
    try { localStorage.removeItem('testlookup-time-window') } catch { /* ignore */ }
    useTimeWindowStore.setState({ days: 30 })
    sections.mounts = []
    renderFailures(search)
    await screen.findByRole('tablist', { name: 'Failure analysis sections' })
  }

  const mounted = () => [...new Set(sections.mounts.map((m) => m.name))]
  const selectedTab = () => screen.getByRole('tab', { selected: true })
  const location = () => screen.getByTestId('location').textContent

  it('Groups is the default tab: only the failure groups mount, with the page window and suite scope', async () => {
    await renderSections()
    expect(selectedTab()).toHaveTextContent('Groups')
    expect(await screen.findByTestId('section-groups')).toBeInTheDocument()
    expect(mounted()).toEqual(['groups'])
    expect(sections.mounts[sections.mounts.length - 1].props).toEqual({ days: 30, suiteFilter: null })
    expect(screen.getByRole('tabpanel', { name: 'Failure groups' })).toContainElement(screen.getByTestId('section-groups'))
    expect(location()).toBe('')
  })

  it.each([
    ['suite', 'By suite', 'section-drill', 'drill', { days: 30, suiteFilter: null }],
    ['scatter', 'Scatter', 'section-scatter', 'scatter', { days: 30, suiteFilter: null, placement: 'project' }],
  ])('?tab=%s selects "%s" and mounts only its section', async (id, label, testId, name, props) => {
    await renderSections(`?tab=${id}`)
    expect(selectedTab()).toHaveTextContent(label)
    expect(await screen.findByTestId(testId)).toBeInTheDocument()
    expect(mounted()).toEqual([name])
    expect(sections.mounts[sections.mounts.length - 1].props).toEqual(props)
  })

  it('?tab=categories selects "Categories": the kind chips and the category card, and no catalogue section', async () => {
    await renderSections('?tab=categories')
    expect(selectedTab()).toHaveTextContent('Categories')
    expect(await screen.findByText('Failure category distribution')).toBeInTheDocument()
    expect(screen.getByRole('group', { name: /Filter by failure kind/ })).toBeInTheDocument()
    expect(mounted()).toEqual([])
  })

  it('a tab that does not exist reads as the default', async () => {
    await renderSections('?tab=nonsense')
    expect(selectedTab()).toHaveTextContent('Groups')
    expect(await screen.findByTestId('section-groups')).toBeInTheDocument()
  })

  it('picking a tab writes ?tab= and swaps the section; the default tab has the clean URL', async () => {
    await renderSections()
    await screen.findByTestId('section-groups')
    fireEvent.click(screen.getByRole('tab', { name: 'Scatter' }))
    expect(await screen.findByTestId('section-scatter')).toBeInTheDocument()
    expect(screen.queryByTestId('section-groups')).toBeNull()
    expect(location()).toBe('?tab=scatter')
    fireEvent.click(screen.getByRole('tab', { name: 'Groups' }))
    expect(await screen.findByTestId('section-groups')).toBeInTheDocument()
    expect(location()).toBe('')
  })

  it('a link with a drill path and no tab opens By suite (the ladder\'s), and says so in the URL', async () => {
    await renderSections('?drill=suite~payments')
    expect(selectedTab()).toHaveTextContent('By suite')
    expect(await screen.findByTestId('section-drill')).toBeInTheDocument()
    expect(mounted()).toEqual(['drill'])
    await waitFor(() => expect(new URLSearchParams(location() ?? '').get('tab')).toBe('suite'))
    expect(new URLSearchParams(location() ?? '').getAll('drill')).toEqual(['suite~payments'])
  })

  it('a link with a rows panel opens the tab of the section that owns it (the scatter\'s)', async () => {
    await renderSections('?rows=by~scatter-project&rows=test~fp-1')
    expect(selectedTab()).toHaveTextContent('Scatter')
    expect(await screen.findByTestId('section-scatter')).toBeInTheDocument()
    await waitFor(() => expect(new URLSearchParams(location() ?? '').get('tab')).toBe('scatter'))
  })

  it('a link with the groups\' rows panel stays on Groups, the default (nothing added to the URL)', async () => {
    await renderSections('?rows=by~failures-groups&rows=error_signature~x')
    expect(selectedTab()).toHaveTextContent('Groups')
    expect(await screen.findByTestId('section-groups')).toBeInTheDocument()
    expect(new URLSearchParams(location() ?? '').has('tab')).toBe(false)
  })

  it('leaving a tab closes its section\'s state: the drill path and the rows panel leave the URL', async () => {
    await renderSections('?tab=suite&drill=suite~payments&rows=by~failures-drill&rows=test~fp-1&release=r1')
    await screen.findByTestId('section-drill')
    fireEvent.click(screen.getByRole('tab', { name: 'Groups' }))
    expect(await screen.findByTestId('section-groups')).toBeInTheDocument()
    // Unrelated keys (the top bar's release) are kept.
    expect(location()).toBe('?release=r1')
  })

  it('category rows share ONE grid whose label column is as wide as the widest label (no fixed 220 px)', async () => {
    const heading = await renderWithCategories()
    const rows = within(heading.closest('.card') as HTMLElement).getAllByRole('row')
    expect(rows).toHaveLength(6)
    const grid = rows[0].parentElement as HTMLElement
    // The label column's FLOOR is its min-content: the widest whole name (or badge), never 0 (R2-B F-17).
    expect(grid.style.gridTemplateColumns).toBe('minmax(min-content, max-content) minmax(48px, 1fr) 56px 56px')
    expect(grid).toHaveAttribute('data-category-layout', 'columns')
    for (const row of rows) {
      expect(row.parentElement).toBe(grid)
      expect(row.style.gridTemplateColumns).toBe('subgrid')
      expect(row.style.gridColumn).toBe('1 / -1')
    }
    expect(screen.getByRole('row', { name: 'Assertion / product: 78% (21 of 27)' })).toBeInTheDocument()
  })

  // R2-B F-17: at 640 the label column collapsed to the badge ("Un…", three INFRASTRUCTURE rows with no name), at 375
  // name and badge were drawn over the bars, and on Linux at 768 the names were cut again.
  describe('category names are never cut, at any card width', () => {
    const widths = (grid: number) => {
      vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(function (this: HTMLElement) {
        const width = this.hasAttribute('data-category-grid')
          ? grid
          : this.hasAttribute('data-category-name')
            ? 140
            : this.hasAttribute('data-category-badge')
              ? 105
              : 0
        return { width, height: 0, top: 0, left: 0, right: width, bottom: 0, x: 0, y: 0, toJSON: () => ({}) } as DOMRect
      })
    }
    const grid = (heading: HTMLElement) =>
      (heading.closest('.card') as HTMLElement).querySelector('[data-category-grid]') as HTMLElement

    afterEach(() => vi.restoreAllMocks())

    it('a name is whole text that never truncates; the badge may wrap under it', async () => {
      const heading = await renderWithCategories()
      for (const name of grid(heading).querySelectorAll<HTMLElement>('[data-category-name]')) {
        expect(name).toHaveClass('whitespace-nowrap')
        expect(name.querySelector('.truncate')).toBeNull()
        expect(name).not.toHaveClass('truncate')
        expect((name.parentElement as HTMLElement).style.flexWrap).toBe('wrap')
      }
      expect(grid(heading).querySelectorAll('[data-category-name]')).toHaveLength(6)
      expect(grid(heading).querySelector('[data-category-name]')).toHaveTextContent('Unknown')
    })

    it('the four columns while the widest name + bar + counts fit (140 + 196 = 336 px)', async () => {
      widths(336)
      const heading = await renderWithCategories()
      expect(grid(heading)).toHaveAttribute('data-category-layout', 'columns')
    })

    it('narrower: each row stacks, its name (and badge) on a line above its bar and counts', async () => {
      widths(335)
      const heading = await renderWithCategories()
      const card = grid(heading)
      expect(card).toHaveAttribute('data-category-layout', 'stacked')
      expect(card.style.gridTemplateColumns).toBe('minmax(0px, 1fr)')
      const rows = within(card).getAllByRole('row')
      expect(rows).toHaveLength(6)
      for (const row of rows) {
        expect(row.style.gridTemplateColumns).toBe('minmax(0px, 1fr) 56px 56px')
        expect((row.firstElementChild as HTMLElement).style.gridColumn).toBe('1 / -1')
      }
      expect(screen.getByRole('row', { name: 'Assertion / product: 78% (21 of 27)' })).toHaveTextContent('Assertion / product')
    })
  })
})

// ── The headline counts are the whole counts (browser E2E pass, 2026-10-08) ──
//
// The flaky list is a top 20 and top-failing a top 15; the page read their
// lengths as its counts ("20 tests intermittent", "Repeat failures 15") on a
// project with 30 flaky tests. And the repeat-failure headline said "<test>
// broken in 3 of 3 runs": the failure count as its own denominator.

describe('FailureAnalysisPage — the headline counts', () => {
  beforeEach(() => {
    try { localStorage.removeItem('testlookup-time-window') } catch { /* ignore */ }
    useTimeWindowStore.setState({ days: 7 })
  })

  async function feed(flaky: unknown, top: unknown) {
    const { useFlakyTests, useFailureCategories, useTopFailing, useTrendData } = await import('@/hooks/useMetrics')
    const { useRuns } = await import('@/hooks/useRuns')
    ;(useFlakyTests as ReturnType<typeof vi.fn>).mockReturnValue({ data: flaky, isLoading: false })
    ;(useFailureCategories as ReturnType<typeof vi.fn>).mockReturnValue({ data: { items: [] }, isLoading: false })
    ;(useTopFailing as ReturnType<typeof vi.fn>).mockReturnValue({ data: top, isLoading: false })
    ;(useTrendData as ReturnType<typeof vi.fn>).mockReturnValue({
      data: { data: [{ date: '2026-10-07', passed: 30, failed: 6, skipped: 0, broken: 0, pass_rate: 83 }] },
      isLoading: false,
    })
    ;(useRuns as ReturnType<typeof vi.fn>).mockReturnValue({ data: { items: [] }, isLoading: false })
    renderFailures()
    await screen.findByRole('heading', { name: 'Failure Analysis' })
  }

  it('states the totals, not the lengths of the listed tops', async () => {
    await feed(
      {
        items: [
          { test_fingerprint: 'f1', test_name: 'flake one', failure_rate_pct: 40, total_runs: 10, fail_count: 4, pass_count: 6 },
          { test_fingerprint: 'f2', test_name: 'flake two', failure_rate_pct: 30, total_runs: 10, fail_count: 3, pass_count: 7 },
        ],
        total: 30,
      },
      {
        items: [
          { test_fingerprint: 'r1', test_name: 'repeat one', fail_count: 3 },
          { test_fingerprint: 'r2', test_name: 'repeat two', fail_count: 2 },
        ],
        total: 40,
        repeat_total: 17,
      },
    )
    const kpis = screen.getByRole('region', { name: 'Failure metrics' })
    expect(kpis).toHaveTextContent(/Flaky tests\s*30/)
    expect(kpis).toHaveTextContent(/Repeat failures\s*17/)
    expect(screen.getByRole('region', { name: 'Failure verdict' })).toHaveTextContent('30 tests intermittent')
  })

  it('falls back to the lists when an older server sends no totals', async () => {
    await feed(
      { items: [{ test_fingerprint: 'f1', test_name: 'flake one', failure_rate_pct: 40, total_runs: 10, fail_count: 4, pass_count: 6 }] },
      { items: [{ test_fingerprint: 'r1', test_name: 'repeat one', fail_count: 3 }] },
    )
    const kpis = screen.getByRole('region', { name: 'Failure metrics' })
    expect(kpis).toHaveTextContent(/Flaky tests\s*1(?!\d)/)
    expect(kpis).toHaveTextContent(/Repeat failures\s*1(?!\d)/)
  })

  it('a repeat failure says how often it failed, not "N of N runs"', async () => {
    await feed(
      { items: [], total: 0 },
      { items: [{ test_fingerprint: 'r1', test_name: 'test_checkout', fail_count: 3 }], total: 1, repeat_total: 1 },
    )
    const banner = screen.getByRole('region', { name: 'Failure verdict' })
    expect(banner).toHaveTextContent('test_checkout failed 3 times in 7 days')
    expect(banner).not.toHaveTextContent(/of 3 runs/)
  })
})


describe('FailureAnalysisPage — a viewer is not offered category writes (E2E 2026-10-10)', () => {
  beforeEach(() => {
    try { localStorage.removeItem('testlookup-time-window') } catch { /* ignore */ }
    useTimeWindowStore.setState({ days: DEFAULT_TIME_WINDOW_DAYS })
    useAuthStore.setState({ user: { id: 'v', role: 'VIEWER' } as never })
  })

  it('shows the uncategorised share but neither Correct nor Classify, in the card or the ⋯ menu', async () => {
    // The API answers 403 below QA_ENGINEER for both: a correction rewrites
    // the AI analysis and Classify relabels every uncategorised failure.
    const { useFlakyTests, useFailureCategories, useTopFailing, useTrendData } = await import('@/hooks/useMetrics')
    const { useRuns } = await import('@/hooks/useRuns')
    ;(useFlakyTests as ReturnType<typeof vi.fn>).mockReturnValue({ data: { items: [] }, isLoading: false })
    ;(useRuns as ReturnType<typeof vi.fn>).mockReturnValue({ data: { items: [] }, isLoading: false })
    ;(useTopFailing as ReturnType<typeof vi.fn>).mockReturnValue({
      data: { items: [{ test_name: 'test A', fail_count: 4, test_fingerprint: 'fp-a' }] },
      isLoading: false,
    })
    ;(useFailureCategories as ReturnType<typeof vi.fn>).mockReturnValue({
      data: { items: [{ category: 'UNKNOWN', count: 10 }] },
      isLoading: false,
    })
    ;(useTrendData as ReturnType<typeof vi.fn>).mockReturnValue({
      data: { data: [{ date: '2026-05-16', passed: 5, failed: 10, skipped: 0, broken: 0, total: 15, pass_rate: 33 }] },
      isLoading: false,
    })

    renderFailures('?tab=categories')

    expect(await screen.findByText(/100% of failures are sitting in/i)).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /Correct the classification/i })).toBeNull()
    expect(screen.queryByRole('button', { name: /Classify them so owners can be auto-routed/i })).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: 'More actions' }))
    expect(await screen.findByRole('menuitem', { name: /Export CSV/i })).toBeInTheDocument()
    expect(screen.queryByRole('menuitem', { name: /Classify uncategorised failures/i })).toBeNull()
    expect(screen.queryByText('Classify uncategorised failures')).toBeNull()
    // Notify mails the suite owner: QA engineer and above too.
    expect(screen.queryByText('Notify suite owner')).toBeNull()
  })
})

// ── W07 FAIL-02: the measured time to fix (the fifth tile and the dimension) ──
describe('FailureAnalysisPage — Median time to fix (W07 FAIL-02)', () => {
  const measured = (over: Record<string, unknown> = {}) => ({
    measured: true, reason: null, median_hours: 43.2, mean_hours: 60.5, fixed: 23, open: 4,
    excluded_flaky_tests: 2, excluded_oscillating_tests: 1, min_fixes: 5, window_days: 30, ...over,
  })

  async function seed(timeToFix: unknown, trendPoints?: unknown[]) {
    const { useFlakyTests, useFailureCategories, useTopFailing, useTrendData } = await import('@/hooks/useMetrics')
    const { useRuns } = await import('@/hooks/useRuns')
    const { useTimeToFix } = await import('@/hooks/useFailureInsights')
    ;(useFlakyTests as ReturnType<typeof vi.fn>).mockReturnValue({ data: { items: [] }, isLoading: false })
    ;(useFailureCategories as ReturnType<typeof vi.fn>).mockReturnValue({ data: { items: [] }, isLoading: false })
    ;(useTopFailing as ReturnType<typeof vi.fn>).mockReturnValue({
      data: { items: [{ test_name: 'checkout_flow', fail_count: 4, test_fingerprint: 'fp-top' }] },
      isLoading: false,
    })
    // Pass rate 60 %, nothing categorised (0), no flake (100).
    ;(useTrendData as ReturnType<typeof vi.fn>).mockReturnValue({
      data: { data: trendPoints ?? [{ date: '2026-07-01', passed: 6, failed: 4, skipped: 0, broken: 0, total: 10, pass_rate: 60 }] },
      isLoading: false,
    })
    ;(useRuns as ReturnType<typeof vi.fn>).mockReturnValue({ data: { items: [] }, isLoading: false })
    ;(useTimeToFix as ReturnType<typeof vi.fn>).mockReturnValue({ data: timeToFix, isLoading: false, error: undefined })
  }

  const tile = () => {
    const el = screen.getByRole('region', { name: 'Failure metrics' }).querySelector('[data-time-to-fix]') as HTMLElement
    expect(el).not.toBeNull()
    return el
  }

  async function dimensions() {
    await openDisclosure('How this score is computed')
    const meter = await screen.findByRole('meter', { name: 'Stability score' })
    const ttf = document.querySelector('[data-dimension="time_to_fix"]') as HTMLElement
    return { meter, ttf, ttfValue: ttf.querySelector('[data-dimension-value]')?.textContent }
  }

  beforeEach(() => {
    try { localStorage.removeItem('testlookup-time-window') } catch { /* ignore */ }
    useTimeWindowStore.setState({ days: DEFAULT_TIME_WINDOW_DAYS })
  })
  afterEach(async () => {
    const { useTimeToFix } = await import('@/hooks/useFailureInsights')
    ;(useTimeToFix as ReturnType<typeof vi.fn>).mockReturnValue({ data: fixTime.notMeasured, isLoading: false, error: undefined })
  })

  it('the strip has five tiles; the fifth is the median in days with the fixed count beside it', async () => {
    await seed(measured())
    renderFailures()
    await screen.findByRole('heading', { name: 'Failure Analysis' })
    const cards = screen.getByRole('region', { name: 'Failure metrics' }).querySelectorAll('[data-metric-card]')
    expect(cards).toHaveLength(5)
    expect(tile()).toHaveAttribute('data-time-to-fix', 'measured')
    expect(tile()).toHaveTextContent(/^Median time to fix1\.8 d23 fixed$/)
    expect(within(tile()).getByText('Median time to fix')).toHaveAttribute(
      'title',
      'First failure → next pass, per test, over the last 30 days. Tests flagged flaky and tests that recovered 3+ times are left out (3); 4 still failing are not counted. A failure already open when the window starts counts from its first failure inside it.',
    )
  })

  it('a median under 48 h reads in hours', async () => {
    await seed(measured({ median_hours: 30 }))
    renderFailures()
    await screen.findByRole('heading', { name: 'Failure Analysis' })
    expect(tile()).toHaveTextContent(/^Median time to fix30\.0 h23 fixed$/)
  })

  it('below the floor reads "Not measured" with the server reason, never a 0', async () => {
    await seed(fixTime.notMeasured)
    renderFailures()
    await screen.findByRole('heading', { name: 'Failure Analysis' })
    expect(tile()).toHaveAttribute('data-time-to-fix', 'not-measured')
    expect(tile()).toHaveTextContent('Not measured')
    expect(tile()).toHaveTextContent(/^Median time to fix—/)
    expect(tile().textContent).not.toMatch(/\d/)
    expect(tile().querySelector('[data-time-to-fix-fixed]')).toBeNull()
    expect(within(tile()).getByText('Median time to fix')).toHaveAttribute(
      'title', 'Fewer than 5 tests were fixed in the last 30 days (2 fixed).',
    )
  })

  it('"Time to fix" scores the measured median (43.2 h → 74) and the composite uses all four weights', async () => {
    await seed(measured())
    renderFailures()
    await screen.findByRole('heading', { name: 'Failure Analysis' })
    const { meter, ttf, ttfValue } = await dimensions()
    expect(ttf).toHaveAttribute('data-measured', 'true')
    expect(ttfValue).toBe('74')
    // 60 × .35 + 0 × .20 + 100 × .20 + 74.29 × .25 = 59.6 → 60.
    expect(meter.getAttribute('aria-valuetext')).toMatch(/^60 of 100, /)
  })

  it('not measured: "—" for the dimension, and the composite re-normalises over the other three', async () => {
    await seed(fixTime.notMeasured)
    renderFailures()
    await screen.findByRole('heading', { name: 'Failure Analysis' })
    const { meter, ttf, ttfValue } = await dimensions()
    expect(ttf).toHaveAttribute('data-measured', 'false')
    expect(ttfValue).toBe('—')
    expect(ttf.querySelector('i')).toBeNull()
    // (60 × .35 + 0 × .20 + 100 × .20) / .75 = 54.7 → 55.
    expect(meter.getAttribute('aria-valuetext')).toMatch(/^55 of 100, /)
  })

  it('the synthetic tail is gone: five failing days in a row no longer move the dimension', async () => {
    const days = ['2026-07-01', '2026-07-02', '2026-07-03', '2026-07-04', '2026-07-05']
    const failingTail = days.map(date => ({ date, passed: 0, failed: 2, skipped: 0, broken: 0, total: 2, pass_rate: 0 }))
    await seed(fixTime.notMeasured, failingTail)
    renderFailures()
    await screen.findByRole('heading', { name: 'Failure Analysis' })
    // The old block scored this 100 − 5 × 14 = 30; there is no measurement, so: "—".
    expect((await dimensions()).ttfValue).toBe('—')
  })

  it('the same measured median scores the same whatever the trend tail', async () => {
    const days = ['2026-07-01', '2026-07-02', '2026-07-03', '2026-07-04', '2026-07-05']
    const failingTail = days.map(date => ({ date, passed: 0, failed: 2, skipped: 0, broken: 0, total: 2, pass_rate: 0 }))
    await seed(measured(), failingTail)
    renderFailures()
    await screen.findByRole('heading', { name: 'Failure Analysis' })
    expect((await dimensions()).ttfValue).toBe('74')
  })

  // W29b UIX-06 / UIX-09: the ONE table, panel and KPI tile.
  it('Top failing is the compact Table in a Panel: Failures right-aligned in its header and cells', async () => {
    await seed(measured())
    renderFailures()
    const table = await screen.findByRole('table', { name: 'Top failing tests' })
    // Compact, not dense: the type scale's wider kind badges and row actions otherwise wrap every failure-rate line
    // at 1280 px (the source comment has the measurement).
    expect(table).toHaveAttribute('data-density', 'compact')
    const failures = within(table).getByRole('columnheader', { name: 'Failures' })
    expect(failures).toHaveClass('th', 'th-num')
    expect(within(table).getAllByRole('columnheader').every((th) => th.classList.contains('th'))).toBe(true)
    const row = table.querySelector('[data-failing-row]') as HTMLElement
    expect(row).toHaveClass('table-row')
    const cells = Array.from(row.children) as HTMLElement[]
    expect(cells[2]).toHaveClass('td', 'td-num')
    const panel = table.closest('[data-panel]') as HTMLElement
    expect(panel).toHaveClass('card')
    expect(within(panel).getByRole('heading', { level: 3, name: 'Top failing tests' })).toBeInTheDocument()
  })

  it('the four dimensions are the in-panel KPI tile, and the suites list sits in a well: no white sheen', async () => {
    await seed(measured())
    renderFailures()
    await screen.findByRole('heading', { name: 'Failure Analysis' })
    await dimensions()
    const tiles = Array.from(document.querySelectorAll<HTMLElement>('[data-dimension]'))
    expect(tiles).toHaveLength(4)
    for (const tile of tiles) {
      expect(tile).toHaveAttribute('data-metric-card', 'stat')
      expect(tile.outerHTML).not.toMatch(/rgba\(/)
    }
    const suites = screen.getByText('Suites with failures').closest('div.rounded-sm') as HTMLElement
    expect(suites).toHaveClass('bg-[var(--color-bg-secondary)]')
    expect(suites.outerHTML).not.toMatch(/rgba\(/)
  })
})

// ── W07 FAIL-10: the Classification hints button (Failures › Categories) ──
describe('FailureAnalysisPage — Classification hints (W07 FAIL-10)', () => {
  async function seed() {
    const { useFlakyTests, useFailureCategories, useTopFailing, useTrendData } = await import('@/hooks/useMetrics')
    const { useRuns } = await import('@/hooks/useRuns')
    ;(useFlakyTests as ReturnType<typeof vi.fn>).mockReturnValue({ data: { items: [] }, isLoading: false })
    ;(useFailureCategories as ReturnType<typeof vi.fn>).mockReturnValue({ data: { items: [{ category: 'INFRASTRUCTURE', count: 3 }] }, isLoading: false })
    ;(useTopFailing as ReturnType<typeof vi.fn>).mockReturnValue({ data: { items: [{ test_name: 'test A', fail_count: 3, test_fingerprint: 'fp-a' }] }, isLoading: false })
    ;(useTrendData as ReturnType<typeof vi.fn>).mockReturnValue({
      data: { data: [{ date: '2026-07-01', passed: 6, failed: 3, skipped: 0, broken: 0, total: 9, pass_rate: 66 }] },
      isLoading: false,
    })
    ;(useRuns as ReturnType<typeof vi.fn>).mockReturnValue({ data: { items: [] }, isLoading: false })
  }

  beforeEach(() => {
    try { localStorage.removeItem('testlookup-time-window') } catch { /* ignore */ }
    useTimeWindowStore.setState({ days: DEFAULT_TIME_WINDOW_DAYS })
  })

  it('a QA lead gets the button on the Categories card, and it opens the dialog for this project', async () => {
    useAuthStore.setState({ user: { id: 'lead', role: 'QA_LEAD' } as never })
    await seed()
    const { useClassificationHints } = await import('@/hooks/useClassificationHints')
    ;(useClassificationHints as ReturnType<typeof vi.fn>).mockClear()
    renderFailures('?tab=categories')
    const button = await screen.findByTestId('open-classification-hints')
    expect(button).toHaveTextContent('Classification hints')
    // The card's header holds it, beside the title.
    expect(button.closest('.overflow-hidden')).toHaveTextContent('Failure category distribution')
    // The list is asked only once the dialog opens.
    expect(useClassificationHints).not.toHaveBeenCalled()
    fireEvent.click(button)
    expect(await screen.findByRole('region', { name: 'Classification hints' })).toBeInTheDocument()
    expect(useClassificationHints).toHaveBeenCalledWith('proj-1')
  })

  it.each(['VIEWER', 'TESTER', 'QA_ENGINEER'])('a %s gets no button', async (role) => {
    useAuthStore.setState({ user: { id: role, role } as never })
    await seed()
    renderFailures('?tab=categories')
    await screen.findByText('Failure category distribution')
    expect(screen.queryByTestId('open-classification-hints')).toBeNull()
  })
})
