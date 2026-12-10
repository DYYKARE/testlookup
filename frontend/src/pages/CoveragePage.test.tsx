import { cleanup, render, screen, fireEvent, waitFor, within } from '@testing-library/react'
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom'
import axe from 'axe-core'
import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from 'vitest'

import CoveragePage, { buildCoverageCsv, CADENCE_MAX_CELLS, CoverageComparisonStrip, coverageCadence } from './CoveragePage'
import { shiftDayIso, utcDayIso } from '@/utils/calendarDay'
import type { TrendPoint } from '@/types/metrics'

// Mock every export from useMetrics — the page (and any child it renders)
// may pull in more hooks than the test exercises, and vitest errors out if
// an imported export isn't defined on the mock module. Defaults to an
// empty SWR shape; individual tests can ``mockReturnValue`` to override.
// P1: the header's Views menu reads this page's saved views (none here).
vi.mock('@/services/savedViewsService', () => ({
  listSavedViews: vi.fn(async () => []),
  createSavedView: vi.fn(),
  updateSavedView: vi.fn(),
  deleteSavedView: vi.fn(),
}))
vi.mock('@/hooks/useMetrics', () => {
  const d = () => ({ data: undefined, isLoading: false })
  return {
    useDashboardSummary:  vi.fn(d),
    useTrendData:         vi.fn(d),
    useFlakyTests:        vi.fn(d),
    useFailureCategories: vi.fn(d),
    useTopFailing:        vi.fn(d),
    useCoverage:          vi.fn(d),
    useDefects:           vi.fn(d),
    useSuiteDetail:       vi.fn(d),
    useAiSummary:         vi.fn(d),
  }
})
// W08 TRND-07: the History tab's read (asked only while that tab is open) and
// the timeline notes it draws. Controllable per test; the calls are recorded.
const history = vi.hoisted(() => ({
  answer: { history: null, malformed: false, isLoading: false, error: undefined } as {
    history: unknown
    malformed: boolean
    isLoading: boolean
    error: unknown
  },
  calls: [] as unknown[][],
}))
vi.mock('@/hooks/useCoverageHistory', () => ({
  COVERAGE_HISTORY_KEY: 'analytics-coverage-history',
  UNTAGGED_TESTS_KEY: 'analytics-coverage-untagged-tests',
  useCoverageHistory: (...args: unknown[]) => {
    history.calls.push(args)
    return args[1] === true ? { ...history.answer, mutate: vi.fn() } : { history: null, malformed: false, isLoading: false, error: undefined, mutate: vi.fn() }
  },
  useUntaggedTests: () => ({ list: { items: [], total: 0, page: 1, size: 50, window_days: 30 }, malformed: false, isLoading: false, error: undefined }),
}))
vi.mock('@/hooks/useTimelineNotes', () => ({
  TIMELINE_NOTES_KEY: 'timeline-notes',
  useTimelineNotes: () => ({ notes: [], total: 0, truncated: false, isLoading: false, unavailable: false, mutate: vi.fn() }),
  useTimelineNoteActions: () => ({ create: vi.fn(), update: vi.fn(), remove: vi.fn() }),
}))
vi.mock('@/hooks/useSuites', () => ({ useSuites: () => ({ data: { items: [], total: 0 } }) }))
// Other hooks the page transitively imports — stubbed so SWR doesn't fire.
vi.mock('@/hooks/useSuiteOptions', () => ({
  useSuiteOptions: () => ({ options: [], isLoading: false }),
}))
vi.mock('@/hooks/useRuns', () => ({
  useRuns: () => ({ data: { items: [] }, isLoading: false }),
}))

vi.mock('@/store/projectStore', () => ({
  ALL_PROJECTS_ID: '__ALL__',
  useProjectStore: vi.fn((selector: (state: { activeProjectId: string; activeProject: { name: string } | null }) => unknown) =>
    selector({ activeProjectId: 'proj-1', activeProject: { name: 'Project One' } })),
}))

// W23a TRND-03: the expected-run status the score reads on load ("no cadence" unless a test says
// otherwise; `calls` records every (projectId, days) the page asked with).
const cadences = vi.hoisted(() => ({ status: undefined as unknown, error: null as unknown, calls: [] as unknown[][] }))
vi.mock('@/hooks/useRunCadences', async () => {
  const { cadenceStatus } = await import('@/test/insightCadenceMocks')
  return {
    useRunCadenceStatus: (projectId: string | null, days: number) => {
      cadences.calls.push([projectId, days])
      if (!projectId) return { data: null, error: undefined, isLoading: false, mutate: async () => undefined }
      const data = cadences.error ? null : (cadences.status ?? cadenceStatus('none'))
      return { data, error: cadences.error ?? undefined, isLoading: false, mutate: async () => undefined }
    },
  }
})
afterEach(() => {
  cadences.status = undefined
  cadences.error = null
  cadences.calls = []
})

// Lazy chunks (the coverage sections) can take longer than waitFor's 1 s default under the full
// suite's load, and more than 5 s with coverage on (seen twice), so 10 s here.
const LAZY_TIMEOUT = 10_000

// EVERY test in this file: an observer that never reports the Wave 3 sections near, so the lazy coverage map never
// mounts. jsdom has no IntersectionObserver, so without this stub the section mounts as soon as its chunk loads and
// asks `/analytics/coverage-map` + `/releases`. The W08 harness fix stubbed it only in the describe blocks that had
// failed; under CI load the chunk also finished inside "suite breakdown fit" (PR #349: the network guard failed
// "keeps the runs column from 400 px up"). No test here needs the sections mounted — the lazy-mount test asserts the
// placeholder. A test that stubs IntersectionObserver itself still wins (it stubs after this runs).
class FarAwayObserver {
  observe() {}
  unobserve() {}
  disconnect() {}
  takeRecords() {
    return []
  }
}
beforeEach(() => {
  vi.stubGlobal('IntersectionObserver', FarAwayObserver)
})
afterEach(() => {
  vi.unstubAllGlobals()
})

/** P3: the verdict, its score, its dimensions and the gaps are in a collapsed disclosure below the table. */
function openScore() {
  fireEvent.click(screen.getByRole('button', { name: /How this score is computed/ }))
}

/** P3: every header action beyond Views is in the ⋯ menu; picks one item. */
function pickFromMenu(name: string | RegExp) {
  fireEvent.click(screen.getByRole('button', { name: 'More actions' }))
  fireEvent.click(screen.getByRole('menuitem', { name }))
}

/** The ⋯ menu's items, as their names, with the menu left open. */
function menuItems(): string[] {
  fireEvent.click(screen.getByRole('button', { name: 'More actions' }))
  return screen.getAllByRole('menuitem').map((item) => item.textContent ?? '')
}

describe('CoveragePage', () => {
  // P2: the 4-stage "Coverage workflow" ribbon was invented (fixed stages and
  // an evidence count spread across them: "the rest get 1 each so users see the
  // workflow ran end-to-end") and is gone.
  it('renders the verdict and the suite breakdown, and no invented workflow ribbon', async () => {
    const { useCoverage } = await import('@/hooks/useMetrics')

    ;(useCoverage as ReturnType<typeof vi.fn>).mockReturnValue({
      data: {
        summary: {
          unique_tests: 18,
          suite_count: 4,
          total_executions: 120,
          avg_pass_rate: 92.5,
          days_with_runs: 7,
        },
        suites: [
          { suite_name: 'Payments', unique_tests: 6, passed: 48, failed: 2, skipped: 1, pass_rate: 96 },
          { suite_name: 'Auth', unique_tests: 4, passed: 32, failed: 3, skipped: 0, pass_rate: 91 },
        ],
      },
      isLoading: false,
    })

    render(
      <MemoryRouter initialEntries={['/coverage']}>
        <Routes>
          <Route path="/coverage" element={<CoveragePage />} />
        </Routes>
      </MemoryRouter>,
    )

    expect(await screen.findByRole('heading', { name: 'Test Coverage' })).toBeInTheDocument()
    // P3: the verdict is in the score disclosure, collapsed until asked for.
    expect(screen.queryByRole('region', { name: 'Coverage verdict' })).toBeNull()
    openScore()
    expect(screen.getByRole('region', { name: 'Coverage verdict' })).toBeInTheDocument()
    expect(screen.getByRole('region', { name: 'Suite coverage breakdown' })).toBeInTheDocument()
    // UX redesign P4: each suite name opens the suite's own page (by name, resolved to its id).
    const breakdown = screen.getByRole('region', { name: 'Suite coverage breakdown' })
    expect(within(breakdown).getByRole('link', { name: 'Payments' })).toHaveAttribute('href', '/coverage/suite?name=Payments')
    expect(screen.queryByRole('region', { name: 'Coverage workflow' })).toBeNull()
    expect(screen.queryByText(/Coverage Workflow/i)).toBeNull()
    expect(screen.queryByText(/Coverage Snapshot|Suite Breadth|Coverage Risk|Coverage Actions/)).toBeNull()
    expect(screen.queryByText(/evidence/i)).toBeNull()
    expect(screen.queryByText(/% coverage score/i)).toBeNull()
    // US-15.1: no invented confidence anywhere.
    expect(screen.queryByText(/% confidence/i)).toBeNull()
  })

  // P2: the widget picker is gone, so a selection saved with it must not keep
  // hiding a section forever (W25c: the hook that read it is deleted).
  it('renders every section whatever widget selection was saved', async () => {
    const { useCoverage } = await import('@/hooks/useMetrics')
    ;(useCoverage as ReturnType<typeof vi.fn>).mockReturnValue({
      data: {
        summary: { unique_tests: 1, suite_count: 1, total_executions: 5, avg_pass_rate: 80, days_with_runs: 1 },
        suites: [{ suite_name: 'Payments', unique_tests: 1, passed: 4, failed: 1, skipped: 0, pass_rate: 80 }],
      },
      isLoading: false,
    })

    render(
      <MemoryRouter initialEntries={['/coverage']}>
        <Routes><Route path="/coverage" element={<CoveragePage />} /></Routes>
      </MemoryRouter>,
    )

    expect(await screen.findByRole('heading', { name: 'Test Coverage' })).toBeInTheDocument()
    expect(screen.getByRole('region', { name: 'Coverage metrics' })).toBeInTheDocument()
    expect(screen.getByRole('region', { name: 'Suite coverage breakdown' })).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /Customize/ })).toBeNull()
  })

  it('Export button triggers a CSV download with the in-window coverage data', async () => {
    // Regression for the old toast placeholder (it promised the export for
    // a later release). Now wires through to a real CSV with the summary
    // KPIs, per-suite breakdown, and daily cadence trend.
    const { useCoverage, useTrendData } = await import('@/hooks/useMetrics')

    ;(useCoverage as ReturnType<typeof vi.fn>).mockReturnValue({
      data: {
        summary: {
          unique_tests: 18, suite_count: 2, total_executions: 120,
          avg_pass_rate: 92.5, days_with_runs: 7,
        },
        suites: [
          { suite_name: 'Payments', unique_tests: 6, passed: 48, failed: 2, skipped: 1, pass_rate: 96 },
          { suite_name: 'Auth',     unique_tests: 4, passed: 32, failed: 3, skipped: 0, pass_rate: 91 },
        ],
      },
      isLoading: false,
    })
    ;(useTrendData as ReturnType<typeof vi.fn>).mockReturnValue({
      data: {
        data: [
          { date: '2026-05-15', passed: 10, failed: 1, skipped: 0, broken: 0, total: 11, pass_rate: 90.9 },
          { date: '2026-05-16', passed: 12, failed: 0, skipped: 0, broken: 0, total: 12, pass_rate: 100 },
        ],
      },
      isLoading: false,
    })

    // Spy on the Blob constructor so we can read the CSV bytes back
    // without depending on jsdom's Blob.text() (which is not implemented).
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
      <MemoryRouter initialEntries={['/coverage']}>
        <Routes>
          <Route path="/coverage" element={<CoveragePage />} />
        </Routes>
      </MemoryRouter>,
    )

    await screen.findByRole('heading', { name: 'Test Coverage' })
    // P3: Export is in the header's ⋯ menu.
    pickFromMenu('Export CSV')

    expect(clickSpy).toHaveBeenCalledTimes(1)
    const csv = blobInputs.filter((p): p is string => typeof p === 'string').join('')
    expect(csv).toContain('# Summary')
    expect(csv).toContain('# Per-suite breakdown')
    expect(csv).toContain('Payments,6,48,2,1,96')
    expect(csv).toContain('Auth,4,32,3,0,91')
    expect(csv).toContain('# Daily cadence')
    expect(csv).toContain('2026-05-15,10,1,0,0,11,90.9')

    globalThis.Blob = OrigBlob
    URL.createObjectURL = origCreateUrl
    URL.revokeObjectURL = origRevokeUrl
  })
})

describe('buildCoverageCsv', () => {
  // Pure-function tests pin the CSV shape so a future tweak (extra
  // column, reordered section) doesn't silently break a downstream
  // pipeline consuming the file.
  const _meta = {
    projectName: 'My Project',
    windowLabel: '7d',
    suiteFilter: null,
    generatedAt: '2026-05-16T11:00:00.000Z',
    healthScore: 87,
    verdict: 'HEALTHY',
  }

  it('produces a four-section CSV with header / summary / suites / cadence', () => {
    const csv = buildCoverageCsv({
      summary: {
        unique_tests: 18, suite_count: 2, total_executions: 120,
        avg_pass_rate: 92.5, days_with_runs: 7,
      },
      suites: [
        { suite_name: 'Payments', unique_tests: 6, passed: 48, failed: 2, skipped: 1, pass_rate: 96 },
      ],
      trend: [
        { date: '2026-05-16', passed: 12, failed: 0, skipped: 0, broken: 0, total: 12, pass_rate: 100 },
      ],
      meta: _meta,
    })

    expect(csv).toContain('# TestLookup — Coverage export')
    expect(csv).toContain('# Project,My Project')
    expect(csv).toContain('# Window,7d')
    expect(csv).toContain('# Suite filter,All suites')
    expect(csv).toContain('# Health score,87')
    expect(csv).toContain('# Verdict,HEALTHY')
    expect(csv).toContain('# Summary')
    expect(csv).toContain('unique_tests,suite_count,total_executions,avg_pass_rate,days_with_runs')
    expect(csv).toContain('18,2,120,92.5,7')
    expect(csv).toContain('# Per-suite breakdown')
    expect(csv).toContain('suite_name,unique_tests,passed,failed,skipped,pass_rate')
    expect(csv).toContain('Payments,6,48,2,1,96')
    expect(csv).toContain('# Daily cadence')
    expect(csv).toContain('date,passed,failed,skipped,broken,total,pass_rate')
    expect(csv).toContain('2026-05-16,12,0,0,0,12,100')
    // Four sections → at least three blank-line separators.
    expect(csv.split(/\r\n\r\n/).length).toBeGreaterThanOrEqual(4)
  })

  it('quotes suite names that contain commas, quotes, or newlines', () => {
    const csv = buildCoverageCsv({
      summary: {},
      suites: [
        { suite_name: 'has,comma', unique_tests: 1, passed: 1, failed: 0, skipped: 0, pass_rate: 100 },
        { suite_name: 'has "quote"', unique_tests: 1, passed: 1, failed: 0, skipped: 0, pass_rate: 100 },
      ],
      trend: [],
      meta: _meta,
    })

    expect(csv).toContain('"has,comma"')
    // Internal double-quote escaped by doubling.
    expect(csv).toContain('"has ""quote"""')
  })

  it('renders the compare-to-previous-window panel when the CTA is clicked', async () => {
    // Regression: the CTA used to raise a "not built yet" toast. Now it
    // toggles an inline strip computed from a double-window trend fetch.
    const { useCoverage, useTrendData } = await import('@/hooks/useMetrics')

    ;(useCoverage as ReturnType<typeof vi.fn>).mockReturnValue({
      data: {
        summary: { unique_tests: 10, suite_count: 2, total_executions: 50, avg_pass_rate: 90, days_with_runs: 4 },
        suites: [
          { suite_name: 'Payments', unique_tests: 5, passed: 25, failed: 2, skipped: 0, pass_rate: 92 },
        ],
      },
      isLoading: false,
    })
    const { shiftDayIso, utcDayIso } = await import('@/utils/calendarDay')
    const currentStart = shiftDayIso(utcDayIso(), -29)
    const priorStart = shiftDayIso(currentStart, -30)
    ;(useTrendData as ReturnType<typeof vi.fn>).mockReturnValue({
      data: {
        data: [
          { date: priorStart, passed: 5,  failed: 5, skipped: 0, broken: 0, total: 10, pass_rate: 50 },
          { date: shiftDayIso(currentStart, -1), passed: 6,  failed: 4, skipped: 0, broken: 0, total: 10, pass_rate: 60 },
          { date: currentStart, passed: 9,  failed: 1, skipped: 0, broken: 0, total: 10, pass_rate: 90 },
          { date: utcDayIso(), passed: 10, failed: 0, skipped: 0, broken: 0, total: 10, pass_rate: 100 },
        ],
      },
      isLoading: false,
    })

    render(
      <MemoryRouter initialEntries={['/coverage']}>
        <Routes>
          <Route path="/coverage" element={<CoveragePage />} />
        </Routes>
      </MemoryRouter>,
    )

    // Before click: comparison strip must not render.
    expect(screen.queryByLabelText(/Coverage comparison/i)).toBeNull()

    // P3: the toggle is the header's ⋯ menu item (it was the verdict card's button).
    await screen.findByRole('heading', { name: 'Test Coverage' })
    pickFromMenu('Compare to previous window')

    // Strip renders with the three cells. Pass rate prior = 11/20 = 55%;
    // current = 19/20 = 95%; delta = +40%. ``Total executions`` /
    // ``Pass rate`` labels also appear on the page's KPI tiles, so we
    // anchor the assertions on the strip's aria-labelled section.
    const strip = await screen.findByLabelText(/Coverage comparison/i)
    const stripText = strip.textContent ?? ''
    expect(stripText).toContain('Total executions')
    expect(stripText).toContain('Pass rate')
    expect(stripText).toContain('95.0%')
    expect(stripText).toContain('55.0%')
    expect(stripText).toMatch(/↑\s*40\.0%/)

    // Toggle off — strip disappears, the item's words flip back.
    pickFromMenu('Hide comparison')
    expect(screen.queryByLabelText(/Coverage comparison/i)).toBeNull()
    expect(menuItems()).toContain('Compare to previous window')
  })

  it('does not invent a prior period by splitting sparse current-window rows', async () => {
    const { useCoverage, useTrendData } = await import('@/hooks/useMetrics')
    const { shiftDayIso, utcDayIso } = await import('@/utils/calendarDay')
    ;(useCoverage as ReturnType<typeof vi.fn>).mockReturnValue({
      data: {
        summary: { unique_tests: 1, suite_count: 1, total_executions: 10, avg_pass_rate: 100, days_with_runs: 2 },
        suites: [{ suite_name: 'Sparse', unique_tests: 1, passed: 10, failed: 0, skipped: 0, pass_rate: 100 }],
      },
      isLoading: false,
    })
    ;(useTrendData as ReturnType<typeof vi.fn>).mockReturnValue({
      data: {
        data: [
          { date: shiftDayIso(utcDayIso(), -2), passed: 4, failed: 0, skipped: 0, broken: 0, total: 4, pass_rate: 100 },
          { date: utcDayIso(), passed: 6, failed: 0, skipped: 0, broken: 0, total: 6, pass_rate: 100 },
        ],
      },
      isLoading: false,
    })

    render(
      <MemoryRouter initialEntries={['/coverage']}>
        <Routes><Route path="/coverage" element={<CoveragePage />} /></Routes>
      </MemoryRouter>,
    )
    await screen.findByRole('heading', { name: 'Test Coverage' })
    pickFromMenu('Compare to previous window')

    const strip = await screen.findByLabelText(/Coverage comparison/i)
    expect(strip.textContent).toContain('vs prior 0')
    expect(strip.textContent).toContain('10')
  })

  it('falls back to safe defaults for missing summary fields and empty data', () => {
    const csv = buildCoverageCsv({
      summary: {},
      suites: [],
      trend: [],
      meta: { ..._meta, suiteFilter: 'Smoke' },
    })

    // Summary row uses 0 for any missing KPI rather than blanking the cell.
    expect(csv).toContain('0,0,0,0,0')
    // The suite filter is surfaced in the metadata block.
    expect(csv).toContain('# Suite filter,Smoke')
    // Section markers still appear even when the sections are empty —
    // consumers can detect "no data" by header-presence + empty body.
    expect(csv).toContain('# Per-suite breakdown')
    expect(csv).toContain('# Daily cadence')
  })

  // VIZ-606: the page's private csvCell was replaced by the shared one
  // (lib/viz/csv.ts). The output for ordinary data must not move by a byte;
  // only a formula-shaped name changes, and only by becoming inert.
  it('VIZ-606 regression: a normal export is byte-for-byte what the page always wrote', () => {
    const csv = buildCoverageCsv({
      summary: { unique_tests: 18, suite_count: 2, total_executions: 120, avg_pass_rate: 92.5, days_with_runs: 7 },
      suites: [
        { suite_name: 'Payments', unique_tests: 6, passed: 48, failed: 2, skipped: 1, pass_rate: 96 },
        { suite_name: 'Pay, "ments"', unique_tests: 1, passed: 1, failed: 0, skipped: 0, pass_rate: 100 },
      ],
      trend: [{ date: '2026-05-16', passed: 12, failed: 0, skipped: 0, broken: 0, total: 12, pass_rate: 100 }],
      meta: _meta,
    })
    expect(csv).toBe(
      [
        '# TestLookup — Coverage export',
        '# Project,My Project',
        '# Window,7d',
        '# Suite filter,All suites',
        '# Generated,2026-05-16T11:00:00.000Z',
        '# Health score,87',
        '# Verdict,HEALTHY',
        '',
        '# Summary',
        'unique_tests,suite_count,total_executions,avg_pass_rate,days_with_runs',
        '18,2,120,92.5,7',
        '',
        '# Per-suite breakdown',
        'suite_name,unique_tests,passed,failed,skipped,pass_rate',
        'Payments,6,48,2,1,96',
        '"Pay, ""ments""",1,1,0,0,100',
        '',
        '# Daily cadence',
        'date,passed,failed,skipped,broken,total,pass_rate',
        '2026-05-16,12,0,0,0,12,100',
        '',
      ].join('\r\n'),
    )
  })

  it('VIZ-606 regression: a formula-shaped suite, project or filter is neutralised; numbers are not', () => {
    const csv = buildCoverageCsv({
      summary: {},
      suites: [{ suite_name: '=HYPERLINK("http://x","y")', unique_tests: 1, passed: 1, failed: 0, skipped: 0, pass_rate: -0 }],
      trend: [],
      meta: { ..._meta, projectName: '@evil', suiteFilter: '+1+1' },
    })
    expect(csv).toContain(`\r\n"'=HYPERLINK(""http://x"",""y"")",1,1,0,0,0\r\n`)
    expect(csv).toContain(`# Project,'@evil\r\n`)
    expect(csv).toContain(`# Suite filter,'+1+1\r\n`)
  })

  // Review A6 / F9: in a `;` list-separator locale Excel splits the line on
  // `;` and honours our quotes only at a line start, so a suite named
  // `x;=…` would yield a cell `=…`. Quoted, and neutralised after the `;`.
  it('a suite hiding a formula after a `;` (the list separator of much of Europe) is neutralised there', () => {
    const csv = buildCoverageCsv({
      summary: {},
      suites: [{ suite_name: `x;=1+cmd|' /C calc'!A0`, unique_tests: 1, passed: 1, failed: 0, skipped: 0, pass_rate: 100 }],
      trend: [],
      meta: { ..._meta, suiteFilter: 'a\t=1+1' },
    })
    expect(csv).toContain(`\r\n"x;'=1+cmd|' /C calc'!A0",1,1,0,0,100\r\n`)
    expect(csv).toContain(`# Suite filter,"a\t'=1+1"\r\n`)
  })
})

describe('CoverageComparisonStrip', () => {
  // Pure-render tests so we pin the delta math + colour direction
  // without a full page mount.

  const baseStats = (overrides: Partial<{
    passed: number; failed: number; skipped: number; total: number;
    passRate: number; days: number; daysWithRuns: number
  }> = {}) => ({
    passed: 0, failed: 0, skipped: 0, total: 0,
    passRate: 0, days: 7, daysWithRuns: 0,
    ...overrides,
  })

  it('shows an up-arrow with the absolute delta for total executions', () => {
    render(
      <CoverageComparisonStrip
        current={baseStats({ total: 120 })}
        prior={baseStats({ total: 100 })}
        windowDays={7}
      />,
    )
    const strip = screen.getByLabelText(/Coverage comparison/i)
    expect(strip.textContent).toContain('120')
    expect(strip.textContent).toMatch(/↑\s*20\b/)
    expect(strip.textContent).toContain('vs prior 100')
  })

  it('flags a falling pass rate red (down-arrow)', () => {
    render(
      <CoverageComparisonStrip
        current={baseStats({ passRate: 80 })}
        prior={baseStats({ passRate: 95 })}
        windowDays={7}
      />,
    )
    const strip = screen.getByLabelText(/Coverage comparison/i)
    expect(strip.textContent).toMatch(/↓\s*15\.0%/)
  })

  it('flags a falling days-with-runs as bad (cadence regressed)', () => {
    render(
      <CoverageComparisonStrip
        current={baseStats({ daysWithRuns: 3 })}
        prior={baseStats({ daysWithRuns: 6 })}
        windowDays={7}
      />,
    )
    const strip = screen.getByLabelText(/Coverage comparison/i)
    expect(strip.textContent).toMatch(/↓\s*3\b/)
    expect(strip.textContent).toContain('vs prior 6')
  })

  it('renders an em-dash (no arrow) when a metric is flat', () => {
    render(
      <CoverageComparisonStrip
        current={baseStats({ passRate: 90 })}
        prior={baseStats({ passRate: 90 })}
        windowDays={7}
      />,
    )
    const strip = screen.getByLabelText(/Coverage comparison/i)
    // Pass-rate cell shows the em-dash because delta < 0.01.
    expect(strip.textContent).toContain('—')
  })

  it('W29b: each compared metric is the one KPI tile at sm (no hand-made 18 px tile)', () => {
    render(
      <CoverageComparisonStrip
        current={baseStats({ total: 120, passRate: 80, daysWithRuns: 3 })}
        prior={baseStats({ total: 100, passRate: 95, daysWithRuns: 6 })}
        windowDays={7}
      />,
    )
    const strip = screen.getByLabelText(/Coverage comparison/i)
    const tiles = [...strip.querySelectorAll('[data-metric-card="stat"]')]
    expect(tiles.map((t) => t.querySelector('p')?.textContent)).toEqual(['Total executions', 'Pass rate', 'Days with runs'])
    expect(tiles.map((t) => t.querySelector('p.tabular-nums')?.textContent)).toEqual(['120', '80.0%', '3'])
    expect(tiles[1].querySelector('[data-metric-caption]')).toHaveTextContent(/^↓ 15\.0% vs prior 95\.0%$/)
    // A worse pass rate is the danger ink, never the status hue as small text.
    expect((tiles[1].querySelector('[data-metric-caption] span') as HTMLElement).style.color).toBe('var(--ui-danger-ink)')
    expect(strip.innerHTML).not.toMatch(/text-\[\d/)
  })
})

const day = (date: string, executions: number): TrendPoint => ({
  date, passed: executions, failed: 0, skipped: 0, broken: 0, pass_rate: executions ? 100 : 0,
})

describe('coverageCadence (the run cadence strip)', () => {
  const today = '2026-09-28'

  it('has one cell per day, quiet days included, oldest first, today marked', () => {
    const { cells } = coverageCadence([day('2026-09-27', 3)], 5, today)
    expect(cells.map((c) => c.key)).toEqual(['2026-09-24', '2026-09-25', '2026-09-26', '2026-09-27', '2026-09-28'])
    expect(cells.map((c) => c.tone)).toEqual(['none', 'none', 'none', 'pass', 'none'])
    expect(cells.map((c) => c.marker ?? null)).toEqual([null, null, null, null, 'today'])
    expect(cells[3].label).toBe('2026-09-27 · 3 executions')
    expect(cells[0].label).toBe('2026-09-24 · 0 executions')
  })

  it("keeps Coverage's five volume levels (0 / 1-5 / 6-20 / 21-50 / more than 50)", () => {
    const counts = [0, 1, 5, 6, 20, 21, 50, 51]
    const trend = counts.map((n, i) => day(shiftDayIso(today, -(counts.length - 1 - i)), n))
    const { cells } = coverageCadence(trend, counts.length, today)
    expect(cells.map((c) => c.level)).toEqual([0, 1, 1, 2, 2, 3, 3, 4])
  })

  it("counts every status in a day's volume, broken included", () => {
    const { cells } = coverageCadence(
      [{ date: `${today}T00:00:00Z`, passed: 2, failed: 2, skipped: 1, broken: 1, pass_rate: 33 }],
      1,
      today,
    )
    expect(cells[0].level).toBe(2) // 6 executions
  })

  it('is volume, not outcome: no cell is marked mixed or failed, so no failure cue', () => {
    const trend = [{ date: today, passed: 0, failed: 9, skipped: 0, broken: 0, pass_rate: 0 }]
    const { cells } = coverageCadence(trend, 3, today)
    expect(cells.map((c) => c.tone)).toEqual(['none', 'none', 'pass'])
  })

  // The bug B3 found: the label counted the whole window but said "last 30".
  it('labels only the cells it draws when the window is longer than 30 days', () => {
    // 90 days: runs on 20 days that are NOT drawn (61-80 days ago) and on 4 that are.
    const trend = [
      ...Array.from({ length: 20 }, (_, i) => day(shiftDayIso(today, -(61 + i)), 2)),
      ...[0, 3, 7, 12].map((ago) => day(shiftDayIso(today, -ago), 2)),
    ]
    const { cells, label } = coverageCadence(trend, 90, today)
    expect(cells).toHaveLength(CADENCE_MAX_CELLS)
    expect(cells[0].key).toBe(shiftDayIso(today, -29))
    expect(label).toBe('Run cadence over the last 30 days. 4 active days, 26 empty days.')
  })
})

describe('CoveragePage — verdict meter and cadence strip', () => {
  const renderPage = () =>
    render(
      <MemoryRouter initialEntries={['/coverage']}>
        <Routes><Route path="/coverage" element={<CoveragePage />} /></Routes>
      </MemoryRouter>,
    )

  it('draws the health score as a named meter and the cadence as a labelled strip', async () => {
    const { useCoverage, useTrendData } = await import('@/hooks/useMetrics')
    ;(useCoverage as ReturnType<typeof vi.fn>).mockReturnValue({
      data: {
        summary: { unique_tests: 18, suite_count: 4, total_executions: 120, avg_pass_rate: 92.5, days_with_runs: 7 },
        suites: [{ suite_name: 'Payments', unique_tests: 6, passed: 48, failed: 2, skipped: 1, pass_rate: 96 }],
      },
      isLoading: false,
    })
    ;(useTrendData as ReturnType<typeof vi.fn>).mockReturnValue({
      data: { data: [day(utcDayIso(), 30)], period_days: 30 },
      isLoading: false,
    })
    renderPage()

    await screen.findByRole('heading', { name: 'Test Coverage' })
    openScore()
    const meter = await screen.findByRole('meter', { name: 'Coverage health score' })
    const score = Number(meter.getAttribute('aria-valuenow'))
    expect(score).toBeGreaterThan(0)
    expect(meter.getAttribute('aria-valuetext')).toMatch(new RegExp(`^${score} of 100, (Healthy|At risk|Blocked)$`))
    expect(meter).toHaveAttribute('data-gauge-bar', 'fill')
    for (const tick of ['Block · 0', 'At risk · 33', 'Healthy · 66', '100']) expect(within(meter).getByText(tick)).toBeInTheDocument()

    const strip = screen.getByRole('img', { name: /^Run cadence over the last \d+ days\. 1 active day, \d+ empty days\.$/ })
    expect(strip.querySelectorAll('[data-day-cell]').length).toBeGreaterThan(1)
    expect(strip.querySelector('[data-day-cue]')).toBeNull()
    expect(strip.closest('[data-day-strip]')).toHaveAttribute('data-day-strip', 'intensity')

    // W29b UIX-09: the four weighted dimensions are the one KPI tile at sm — the weight as the note, the score's
    // bar — on the sunken well, never the white sheen.
    const verdict = screen.getByRole('region', { name: 'Coverage verdict' })
    const tiles = [...verdict.querySelectorAll('[data-metric-card="stat"]')]
    expect(tiles).toHaveLength(4)
    for (const tile of tiles) {
      expect(tile.querySelector('[data-metric-bar]')).not.toBeNull()
      expect(tile.querySelector('p')?.textContent).toMatch(/\d+%$/)
    }
    expect(verdict.innerHTML).not.toMatch(/rgba\(/)
    expect(verdict.querySelector('[data-metric-card="compact"]')).toBeNull()
  })

  it('a PENDING verdict (composite 0) draws no reading: the bar is not measured', async () => {
    const { useCoverage, useTrendData } = await import('@/hooks/useMetrics')
    ;(useCoverage as ReturnType<typeof vi.fn>).mockReturnValue({
      data: {
        summary: { unique_tests: 0, suite_count: 0, total_executions: 0, avg_pass_rate: 0, days_with_runs: 0 },
        suites: [{ suite_name: 'Payments', unique_tests: 0, passed: 0, failed: 0, skipped: 0, pass_rate: 0 }],
      },
      isLoading: false,
    })
    ;(useTrendData as ReturnType<typeof vi.fn>).mockReturnValue({ data: undefined, isLoading: false })
    renderPage()
    await screen.findByRole('heading', { name: 'Test Coverage' })
    // The disclosure's header says so too: no score.
    expect(screen.getByRole('button', { name: /How this score is computed/ })).toHaveTextContent('Pending · no score yet')
    openScore()
    expect(await screen.findByRole('img', { name: 'Coverage health score: not measured' })).toBeInTheDocument()
    expect(screen.queryByRole('meter', { name: 'Coverage health score' })).toBeNull()
  })
})


/** `matchMedia` answering `(min-width: 768px)` with `wide` (jsdom has none, which reads as wide). */
function stubViewportWide(wide: boolean) {
  vi.stubGlobal('matchMedia', (query: string) => ({
    matches: query === '(min-width: 768px)' ? wide : true,
    media: query,
    addEventListener: () => {},
    removeEventListener: () => {},
  }))
}

describe('CoveragePage — Wave 3 sections (VIZ-502 / 501)', () => {
  const coverage = {
    summary: { unique_tests: 18, suite_count: 2, total_executions: 120, avg_pass_rate: 92.5, days_with_runs: 7 },
    suites: [{ suite_name: 'Payments', unique_tests: 6, passed: 48, failed: 2, skipped: 1, pass_rate: 96 }],
  }
  beforeEach(async () => {
    const { useCoverage } = await import('@/hooks/useMetrics')
    ;(useCoverage as ReturnType<typeof vi.fn>).mockReturnValue({ data: coverage, isLoading: false })
  })
  const renderCoverage = () =>
    render(
      <MemoryRouter initialEntries={['/coverage']}>
        <Routes><Route path="/coverage" element={<CoveragePage />} /></Routes>
      </MemoryRouter>,
    )

  // X2-3: below 768 px the breakdown and the gaps get the whole width; from 768 px the desktop's 1.65 : 1.
  it.each([
    [false, 'minmax(0px, 1fr)'],
    [true, 'minmax(0px, 1.65fr) minmax(0px, 1fr)'],
  ])('body grid at min-width 768 = %s: %s', async (wide, columns) => {
    stubViewportWide(wide)
    onTestFinished(() => {
      vi.unstubAllGlobals()
    })
    const { container } = renderCoverage()
    await screen.findByRole('heading', { name: 'Test Coverage' })
    expect((container.querySelector('.body-grid') as HTMLElement).style.gridTemplateColumns).toBe(columns)
  })

  it('the coverage map and the heatmaps are mounted lazily, below the body grid (no flag asked since Phase D, S4)', async () => {
    // An observer that never reports the sections near: they stay placeholders.
    class FarAway {
      observe() {}
      unobserve() {}
      disconnect() {}
    }
    vi.stubGlobal('IntersectionObserver', FarAway)
    onTestFinished(() => {
      vi.unstubAllGlobals()
    })
    const { container } = renderCoverage()
    expect(await screen.findByRole('heading', { name: 'Test Coverage' })).toBeInTheDocument()
    // The sections arrive as ONE lazy module (the page chunk holds only the small composite).
    const advanced = await waitFor(() => {
      const found = container.querySelector('[data-coverage-advanced]') as HTMLElement | null
      expect(found).not.toBeNull()
      return found as HTMLElement
    }, { timeout: LAZY_TIMEOUT })
    // Not near the reader yet: the map's placeholder, no section, no request.
    await waitFor(() =>
      expect([...advanced.querySelectorAll('[data-lazy-section]')].map((el) => el.getAttribute('data-lazy-section'))).toEqual([
        'coverage-map',
      ]),
    { timeout: LAZY_TIMEOUT })
    expect(container.querySelector('[data-catalogue-section]')).toBeNull()
    // After the body grid (the provenance footer that followed it is gone, P2).
    expect((container.querySelector('.body-grid') as HTMLElement).compareDocumentPosition(advanced)).toBe(
      Node.DOCUMENT_POSITION_FOLLOWING,
    )
    // P3: in the Coverage map tab (the default), which renders the map alone
    // (`sections`): the heatmap is not rendered at all, not merely hidden.
    const scope = advanced.closest('[data-coverage-scope]') as HTMLElement
    expect(scope).toHaveAttribute('data-coverage-scope', 'map')
    expect(scope.className).not.toMatch(/:hidden/)
    expect(container.querySelector('[data-lazy-section^="heatmap-"], [data-catalogue-section^="heatmap-"]')).toBeNull()
  })
})

describe('CoveragePage — suite breakdown fit (W3 C0 BEFORE notes 1 and 2)', () => {
  const realRect = HTMLElement.prototype.getBoundingClientRect
  let barWidth = 0
  // The rows' grid is measured too (F-18): a desktop card unless a test narrows it.
  let gridWidth = 800
  beforeEach(() => {
    gridWidth = 800
    // The rows' grid reports `gridWidth`; every other measured element (the bars) reports `barWidth`.
    HTMLElement.prototype.getBoundingClientRect = function (this: HTMLElement) {
      const width = this.hasAttribute('data-suite-rows') ? gridWidth : barWidth
      return { x: 0, y: 0, top: 0, left: 0, right: width, bottom: 18, width, height: 18, toJSON: () => ({}) } as DOMRect
    }
  })
  afterEach(() => {
    HTMLElement.prototype.getBoundingClientRect = realRect
  })

  async function renderSuites(suites: { suite_name: string; passed: number; failed: number; skipped: number }[]) {
    const { useCoverage } = await import('@/hooks/useMetrics')
    ;(useCoverage as ReturnType<typeof vi.fn>).mockReturnValue({
      data: {
        summary: { unique_tests: 18, suite_count: suites.length, total_executions: 1000, avg_pass_rate: 92.5, days_with_runs: 7 },
        suites: suites.map((s) => ({ ...s, unique_tests: 12, pass_rate: 90 })),
      },
      isLoading: false,
    })
    const view = render(
      <MemoryRouter initialEntries={['/coverage']}>
        <Routes><Route path="/coverage" element={<CoveragePage />} /></Routes>
      </MemoryRouter>,
    )
    await within(view.container).findByText('Suite coverage breakdown')
    return view
  }
  const segments = (container: HTMLElement, suite: string) =>
    [...(container.querySelector(`[role="row"][aria-label^="${suite}:"]`) as HTMLElement).querySelectorAll('[data-suite-segment]')].map(
      (el) => [el.getAttribute('data-suite-segment'), el.textContent, el.getAttribute('title')],
    )

  it('a narrow segment hides its count instead of running it into the next one ("38" + "12" read "3812")', async () => {
    barWidth = 300
    const { container } = await renderSuites([{ suite_name: 'Auth', passed: 900, failed: 38, skipped: 12 }])
    // 300 px over 950: failed 12 px, skipped 3.8 px: neither count fits; every count stays in the title.
    expect(segments(container, 'Auth')).toEqual([
      ['passed', '900', '900 passed'],
      ['failed', '', '38 failed'],
      ['skipped', '', '12 skipped'],
    ])
    expect(container.textContent).not.toContain('3812')
  })

  it('a segment wide enough for its digits shows them, the same rule for every count', async () => {
    barWidth = 3000
    const { container } = await renderSuites([{ suite_name: 'Auth', passed: 900, failed: 38, skipped: 12 }])
    // failed 120 px, skipped 37.9 px: both fit two bold digits and their padding (21.1 px).
    expect(segments(container, 'Auth').map(([, text]) => text)).toEqual(['900', '38', '12'])
  })

  it('a count is shown only where it fits with its padding: one digit needs 13.6 px, two need 21.1 px', async () => {
    // 100 px over 100 executions: a segment is exactly its count in px.
    barWidth = 100
    const { container } = await renderSuites([
      { suite_name: 'One', passed: 72, failed: 14, skipped: 14 },
      { suite_name: 'Two', passed: 66, failed: 13, skipped: 21 },
    ])
    // 14 px: under the 21.1 px two digits need; 21 px: just under too.
    expect(segments(container, 'One').map(([, text]) => text)).toEqual(['72', '', ''])
    expect(segments(container, 'Two').map(([, text]) => text)).toEqual(['66', '', ''])
    cleanup()
    barWidth = 200
    const wider = await renderSuites([{ suite_name: 'Three', passed: 92, failed: 7, skipped: 1 }])
    // failed 14 px: "7" fits (13.6 px); skipped 2 px: "1" does not.
    expect(segments(wider.container, 'Three').map(([, text]) => text)).toEqual(['92', '7', ''])
  })

  it('draws no count before the bar is measured', async () => {
    barWidth = 0
    const { container } = await renderSuites([{ suite_name: 'Auth', passed: 900, failed: 38, skipped: 12 }])
    expect(segments(container, 'Auth').map(([, text]) => text)).toEqual(['', '', ''])
  })

  it('sizes the name column from the widest name (160 to 240 px) on one grid, so a long name is not cut by a fixed width', async () => {
    barWidth = 300
    const { container } = await renderSuites([
      { suite_name: 'Notifications', passed: 10, failed: 0, skipped: 2 },
      { suite_name: 'Auth', passed: 5, failed: 1, skipped: 0 },
    ])
    const rows = [...container.querySelectorAll('[role="row"]')] as HTMLElement[]
    const grid = rows[0].parentElement as HTMLElement
    expect(grid.style.gridTemplateColumns).toBe('fit-content(240px) minmax(0px, 1fr) 64px 76px')
    for (const row of rows) {
      expect(row.parentElement).toBe(grid)
      expect(row.style.gridTemplateColumns).toBe('subgrid')
      expect(row.style.gridColumn).toBe('1 / -1')
      expect((row.firstElementChild as HTMLElement).style.minWidth).toBe('160px')
    }
    expect(within(container).getByTitle('Notifications')).toHaveTextContent('Notifications')
  })

  const SUITES_TWO = [
    { suite_name: 'Auth', passed: 610, failed: 38, skipped: 12 },
    { suite_name: 'Notifications', passed: 10, failed: 0, skipped: 2 },
  ]
  const nameCell = (row: HTMLElement) => within(row).getAllByRole('cell')[0]

  it('rows 320-399 px wide drop the runs column and hold the name at 160 px, so the bar keeps its width (F-18)', async () => {
    barWidth = 60
    gridWidth = 360
    const { container } = await renderSuites(SUITES_TWO)
    const card = container.querySelector('section[aria-label="Suite coverage breakdown"]') as HTMLElement
    const grid = card.querySelector('[data-suite-rows]') as HTMLElement
    // 160 + 16 + bar + 16 + 76: at 360 px the bar is 92 px (it was 0 px in a 322 px card, and a row 348 px wide).
    expect(grid.style.gridTemplateColumns).toBe('fit-content(160px) minmax(0px, 1fr) 76px')
    const rows = within(card).getAllByRole('row')
    for (const row of rows) {
      expect(within(row).getAllByRole('cell')).toHaveLength(3)
      expect(nameCell(row).style.minWidth).toBe('160px')
      expect(nameCell(row).style.gridColumn).toBe('')
    }
    expect(card.textContent).not.toMatch(/\d runs?\b/)
    // The pass rate and every count stay: the cell, and the row's name.
    // 610 / (610 + 38): skipped is not in the denominator (it read 92%, over 660).
    expect(within(rows[0]).getByText('94%')).toBeInTheDocument()
    expect(within(card).getByRole('row', { name: 'Auth: 610 passed, 38 failed, 12 skipped' })).toBeInTheDocument()
    const results = await axe.run(card, { rules: { 'color-contrast': { enabled: false } } })
    expect(results.violations.map((v) => `${v.id}: ${v.nodes.length}`)).toEqual([])
  })

  it('rows under 320 px (the card at a 375 px viewport is ~170 px) put the name on its own line over the bar (F-18)', async () => {
    barWidth = 60
    for (const width of [319, 167]) {
      gridWidth = width
      const { container } = await renderSuites(SUITES_TWO)
      const card = container.querySelector('section[aria-label="Suite coverage breakdown"]') as HTMLElement
      const grid = card.querySelector('[data-suite-rows]') as HTMLElement
      // The bar takes everything the pass rate leaves: no fixed 160 px name column beside it.
      expect(grid.style.gridTemplateColumns).toBe('minmax(0px, 1fr) 76px')
      for (const row of within(card).getAllByRole('row')) {
        expect(within(row).getAllByRole('cell')).toHaveLength(3)
        expect(nameCell(row).style.gridColumn).toBe('1 / -1')
        expect(nameCell(row).style.minWidth).toBe('0px')
      }
      expect(card.textContent).not.toMatch(/\d runs?\b/)
      expect(within(card).getByTitle('Notifications')).toHaveTextContent('Notifications')
      const results = await axe.run(card, { rules: { 'color-contrast': { enabled: false } } })
      expect(results.violations.map((v) => `${v.id}: ${v.nodes.length}`)).toEqual([])
      cleanup()
    }
  })

  it('keeps the runs column from 400 px up, and before the card is measured (the committed desktop baselines)', async () => {
    for (const width of [400, 0]) {
      gridWidth = width
      barWidth = 200
      const { container } = await renderSuites([{ suite_name: 'Auth', passed: 610, failed: 38, skipped: 12 }])
      const grid = container.querySelector('[data-suite-rows]') as HTMLElement
      expect(grid.style.gridTemplateColumns).toBe('fit-content(240px) minmax(0px, 1fr) 64px 76px')
      expect(within(grid).getAllByRole('cell')).toHaveLength(4)
      expect(within(grid).getByText('660 runs')).toBeInTheDocument()
      expect(nameCell(within(grid).getByRole('row')).style.minWidth).toBe('160px')
      cleanup()
    }
    // The compact layout starts exactly at 320 px.
    gridWidth = 320
    const { container } = await renderSuites(SUITES_TWO)
    expect((container.querySelector('[data-suite-rows]') as HTMLElement).style.gridTemplateColumns).toBe(
      'fit-content(160px) minmax(0px, 1fr) 76px',
    )
  })

  it('the rows are a real table (rows of cells, a table parent): axe finds nothing on the card (FK2-4)', async () => {
    barWidth = 300
    const { container } = await renderSuites([
      { suite_name: 'Auth', passed: 610, failed: 38, skipped: 12 },
      { suite_name: 'Notifications', passed: 10, failed: 0, skipped: 2 },
    ])
    const card = container.querySelector('section[aria-label="Suite coverage breakdown"]') as HTMLElement
    const table = within(card).getByRole('table', { name: 'Suites' })
    const rows = within(table).getAllByRole('row')
    expect(rows).toHaveLength(2)
    expect(within(rows[0]).getAllByRole('cell')).toHaveLength(4)
    expect(within(card).getByRole('row', { name: 'Auth: 610 passed, 38 failed, 12 skipped' })).toBeInTheDocument()
    const results = await axe.run(card, { rules: { 'color-contrast': { enabled: false } } })
    expect(results.violations.map((v) => `${v.id}: ${v.nodes.length}`)).toEqual([])
  })
})

// P2 "remove the noise" (UX redesign): anything not built is not rendered.
// Every control below only raised a not-built toast; every value below was
// invented. Each test fails if its item comes back.
describe('CoveragePage P2: no stubs, no invented values', () => {
  beforeEach(async () => {
    const { useTimeWindowStore } = await import('@/store/timeWindowStore')
    useTimeWindowStore.setState({ days: 30 })
    // W08 harness fix: an observer that never reports the Wave 3 sections
    // near (as P3 below does). Without it, under a loaded machine the lazy
    // coverage-map chunk finished loading INSIDE these tests and asked
    // `/analytics/coverage-map` + `/releases` — the network guard failed the
    // test, and the leftover render failed the next ones ("multiple headings").
    class FarAway {
      observe() {}
      unobserve() {}
      disconnect() {}
    }
    vi.stubGlobal('IntersectionObserver', FarAway)
  })
  afterEach(() => {
    vi.unstubAllGlobals()
  })

  type Suite = { suite_name: string; unique_tests: number; passed: number; failed: number; skipped: number; pass_rate: number }

  async function renderCoverage(suites: Suite[], trend: TrendPoint[] = [], daysWithRuns = 1) {
    const { useCoverage, useTrendData } = await import('@/hooks/useMetrics')
    const total = suites.reduce((n, x) => n + x.passed + x.failed + x.skipped, 0)
    ;(useCoverage as ReturnType<typeof vi.fn>).mockReturnValue({
      data: {
        summary: { unique_tests: 18, suite_count: suites.length, total_executions: total, avg_pass_rate: 80, days_with_runs: daysWithRuns },
        suites,
      },
      isLoading: false,
    })
    ;(useTrendData as ReturnType<typeof vi.fn>).mockReturnValue({ data: { data: trend }, isLoading: false })
    const view = render(
      <MemoryRouter initialEntries={['/coverage']}>
        <Routes><Route path="/coverage" element={<CoveragePage />} /></Routes>
      </MemoryRouter>,
    )
    await screen.findByRole('heading', { name: 'Test Coverage' })
    return view
  }

  // A failing suite, an untagged group and a 1-of-30-day cadence: every issue
  // row (and the untagged callout) that once carried a stub renders.
  const NOISY: Suite[] = [
    { suite_name: 'Payments', unique_tests: 6, passed: 40, failed: 10, skipped: 0, pass_rate: 80 },
    { suite_name: 'Unknown Suite', unique_tests: 3, passed: 5, failed: 0, skipped: 0, pass_rate: 100 },
  ]

  // Browser E2E pass (2026-10-08): the tile read "7 / 7 days, 100%" above a
  // strip of "6 active days, 1 empty": the summary counted the days a rolling
  // window touched; the strip the window's calendar days.
  it('the Run cadence tile counts the days the strip draws, not the rolling summary', async () => {
    const day = (back: number) => ({
      date: shiftDayIso(utcDayIso(), -back), passed: 5, failed: 0, skipped: 0, broken: 0, total: 5, pass_rate: 100,
    })
    await renderCoverage(NOISY, [day(1), day(2), day(3), day(4), day(5), day(6)], 8)
    const kpis = within(screen.getByRole('region', { name: 'Coverage metrics' }))
    // W29b: the value is "N / D" ("12 / 14 days" drew past a room-size tile); the change line names the days.
    expect(kpis.getByText('Run cadence').closest('[data-metric-card]')).toHaveTextContent('6 / 30')
    expect(screen.getByRole('img', { name: /^Run cadence over the last 30 days\. 6 active days, 24 empty days\.$/ })).toBeInTheDocument()
  })

  it('an all-skipped suite has no pass rate, not 0% (browser E2E pass)', async () => {
    await renderCoverage([
      ...NOISY,
      { suite_name: 'QuarantinedSuite', unique_tests: 3, passed: 0, failed: 0, skipped: 12, pass_rate: 0 },
    ])
    const row = screen.getByRole('row', { name: 'QuarantinedSuite: 0 passed, 0 failed, 12 skipped' })
    const cells = within(row).getAllByRole('cell')
    const rate = cells[cells.length - 1]
    expect(rate).toHaveTextContent(/^—/)
    expect(rate).toHaveAttribute('title', 'No pass rate: every execution was skipped')
    expect(row).not.toHaveTextContent('0%')
  })

  it('has none of the not-built controls: issue rows, verdict, untagged callout, header', async () => {
    // One day with runs, in the trend the cadence tile counts as well as in the summary.
    await renderCoverage(NOISY, [
      { date: utcDayIso(), passed: 45, failed: 10, skipped: 0, broken: 0, total: 55, pass_rate: 81.8 },
    ])
    // P3: the verdict's issue rows are gone with the card; the facts they
    // stated stay on the page: the untagged executions (the callout and the
    // suites tile) and the 1-of-30-day cadence (the Run cadence tile).
    expect(screen.queryByText(/executions un-tagged/)).toBeNull()
    expect(screen.getByRole('region', { name: 'Untagged executions' })).toHaveTextContent("5 of 55 executions (9%) didn't carry a suite label")
    const kpis = within(screen.getByRole('region', { name: 'Coverage metrics' }))
    expect(kpis.getByText('Test suites').closest('[data-metric-card]')).toHaveTextContent('+ 1 untagged')
    expect(kpis.getByText('Run cadence').closest('[data-metric-card]')).toHaveTextContent('1 / 30')
    expect(kpis.getByText('Run cadence').closest('[data-metric-card]')).toHaveTextContent('Schedule may be paused')
    // W08 TRND-07: Fix tagging is BUILT now (QA engineer and above, see the
    // "Fix tagging" tests below); this reader (no role: a viewer) has none.
    // The other not-built controls stay absent.
    for (const name of [
      /Fix tagging/, /^Schedule/, /Configure schedule/, /Apply suite labels/, /Open runner config/,
      /Decision trail/, /Customize/, /^Open$/,
    ]) {
      expect(screen.queryByRole('button', { name })).toBeNull()
    }
    // The real actions stay, in the header's ⋯ menu (P3).
    expect(menuItems()).toEqual(['Compare to previous window', 'Export CSV', 'Open triage queue', 'View all suites'])
    expect(screen.getByRole('menuitem', { name: 'Open triage queue' })).toHaveAttribute('href', '/my-failures')
  })

  it('renders no recommended-actions card and no provenance footer', async () => {
    await renderCoverage(NOISY)
    expect(screen.queryByRole('region', { name: 'Recommended actions' })).toBeNull()
    expect(screen.queryByText(/routed by role/)).toBeNull()
    expect(screen.queryByText('Provenance')).toBeNull()
    expect(screen.queryByText(/coverage analyzer v1/)).toBeNull()
    expect(screen.queryByText(/evidence item/)).toBeNull()
  })

  it('shows the real Unique tests number with no invented delta', async () => {
    await renderCoverage(NOISY)
    const kpis = screen.getByRole('region', { name: 'Coverage metrics' })
    const cell = within(kpis).getByText('Unique tests').closest('[data-metric-card]') as HTMLElement
    expect(cell).toHaveTextContent(/^Unique tests18$/)
    expect(within(kpis).queryByText(/no change/)).toBeNull()
    expect(within(kpis).queryByText(/vs prev/)).toBeNull()
  })

  it('draws the Total executions delta only when it is measured, and says what it compares', async () => {
    // One trend day: no halves to compare, so no delta at all (it read "no change").
    await renderCoverage(NOISY, [{ date: utcDayIso(), passed: 10, failed: 0, skipped: 0, broken: 0, pass_rate: 100 }])
    let cell = within(screen.getByRole('region', { name: 'Coverage metrics' })).getByText('Total executions').closest('[data-metric-card]') as HTMLElement
    expect(cell).toHaveTextContent(/^Total executions55$/)
    cleanup()
    // Earlier half 10, later half 15: +50%, the later half against the earlier one.
    await renderCoverage(NOISY, [
      { date: shiftDayIso(utcDayIso(), -3), passed: 10, failed: 0, skipped: 0, broken: 0, pass_rate: 100 },
      { date: utcDayIso(), passed: 15, failed: 0, skipped: 0, broken: 0, pass_rate: 100 },
    ])
    cell = within(screen.getByRole('region', { name: 'Coverage metrics' })).getByText('Total executions').closest('[data-metric-card]') as HTMLElement
    // The compact tile words the direction ("Up") and its judgement ("(better)", more executions).
    expect(cell).toHaveTextContent('Up 50% · later vs earlier half of window')
    expect(cell.querySelector('[data-trend-judgement]')).toHaveTextContent('(better)')
  })

  it('links "View all suites" and the breakdown footer to the suites list, not a nameless suite page', async () => {
    await renderCoverage(NOISY)
    expect(screen.getByRole('link', { name: /Browse suites/ })).toHaveAttribute('href', '/suites')
    // P3: "View all suites" is a ⋯ menu item.
    menuItems()
    expect(screen.getByRole('menuitem', { name: 'View all suites' })).toHaveAttribute('href', '/suites')
    for (const link of screen.getAllByRole('link')) {
      expect(link.getAttribute('href')).not.toBe('/coverage/suite')
    }
  })

  it('counts every untagged group the breakdown draws', async () => {
    await renderCoverage([
      ...NOISY,
      { suite_name: '', unique_tests: 1, passed: 2, failed: 0, skipped: 0, pass_rate: 100 },
    ])
    const card = screen.getByRole('region', { name: 'Suite coverage breakdown' })
    const untaggedRows = within(card).getAllByRole('row', { name: /^Untagged group:/ })
    expect(untaggedRows).toHaveLength(2)
    expect(card).toHaveTextContent(`Showing 1 suite + ${untaggedRows.length} untagged groups`)
  })
})

// P3 (UX redesign, the page template): header (filters, Views, ⋯) · KPI strip
// · the suite table (`data-primary`) beside Run cadence · the score
// disclosure · the page's tabs (Coverage map · Env × release heatmap, in
// `?tab=`). Every section was moved, none rebuilt.
describe('CoveragePage P3: the page template', () => {
  beforeEach(async () => {
    const { useTimeWindowStore } = await import('@/store/timeWindowStore')
    useTimeWindowStore.setState({ days: 30 })
    // An observer that never reports a section near: the Wave 3 sections stay placeholders (no chunk, no request).
    class FarAway {
      observe() {}
      unobserve() {}
      disconnect() {}
    }
    vi.stubGlobal('IntersectionObserver', FarAway)
  })
  afterEach(() => {
    vi.unstubAllGlobals()
  })

  type Suite = { suite_name: string; unique_tests: number; passed: number; failed: number; skipped: number; pass_rate: number }
  const SUITES: Suite[] = [
    { suite_name: 'Payments', unique_tests: 6, passed: 40, failed: 10, skipped: 0, pass_rate: 80 },
    { suite_name: 'Auth', unique_tests: 4, passed: 32, failed: 3, skipped: 0, pass_rate: 91 },
  ]

  /** The router's location, rendered so a test can read the URL the page writes. */
  function Location() {
    const location = useLocation()
    return <output data-testid="location">{`${location.pathname}${location.search}`}</output>
  }

  async function renderAt(path: string, suites: Suite[] = SUITES) {
    const { useCoverage, useTrendData } = await import('@/hooks/useMetrics')
    const total = suites.reduce((n, x) => n + x.passed + x.failed + x.skipped, 0)
    ;(useCoverage as ReturnType<typeof vi.fn>).mockReturnValue({
      data: {
        summary: { unique_tests: 10, suite_count: suites.length, total_executions: total, avg_pass_rate: 85, days_with_runs: 20 },
        suites,
      },
      isLoading: false,
    })
    ;(useTrendData as ReturnType<typeof vi.fn>).mockReturnValue({ data: { data: [] }, isLoading: false })
    const view = render(
      <MemoryRouter initialEntries={[path]}>
        <Routes><Route path="/coverage" element={<><CoveragePage /><Location /></>} /></Routes>
      </MemoryRouter>,
    )
    await screen.findByRole('heading', { name: 'Test Coverage' })
    return view
  }

  const follows = (a: Element, b: Element) => Boolean(a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING)
  const tab = (name: string) => within(screen.getByRole('tablist', { name: 'Coverage views' })).getByRole('tab', { name })

  it('puts the one primary content (the suite table) before the page tab bar and the disclosure', async () => {
    await renderAt('/coverage')
    const primary = document.querySelectorAll('[data-primary]')
    expect(primary).toHaveLength(1)
    expect(primary[0]).toHaveAttribute('aria-label', 'Suite coverage breakdown')
    expect(within(primary[0] as HTMLElement).getByRole('table', { name: 'Suites' })).toBeInTheDocument()
    expect(follows(screen.getByRole('region', { name: 'Coverage metrics' }), primary[0])).toBe(true)
    const tablists = screen.getAllByRole('tablist')
    expect(tablists.map((t) => t.getAttribute('aria-label'))).toEqual(['Coverage views'])
    const disclosures = document.querySelectorAll('[data-disclosure]')
    expect(disclosures).toHaveLength(1)
    for (const later of [...tablists, ...disclosures]) expect(follows(primary[0], later)).toBe(true)
    expect(document.querySelectorAll('[data-kpi-strip] [data-metric-card="compact"]')).toHaveLength(5)
    // No verdict card above the table (its score is the disclosure's).
    expect(screen.queryByRole('region', { name: 'Coverage verdict' })).toBeNull()
  })

  it('has the suite filter, the window picker and Views in the header, every other action in ⋯, and the help ?', async () => {
    await renderAt('/coverage')
    const header = document.querySelector('[data-page-header]') as HTMLElement
    const toolbar = header.querySelector('[data-page-toolbar]') as HTMLElement
    const suite = within(toolbar).getByDisplayValue('All suites')
    const windows = within(toolbar).getByRole('radiogroup', { name: 'Time window' })
    const views = toolbar.querySelector('[data-saved-views-trigger]') as HTMLElement
    expect(views).toHaveTextContent('Views')
    expect(follows(suite, windows) && follows(windows, views)).toBe(true)
    expect(within(windows).getByRole('radio', { name: '30d' })).toHaveAttribute('aria-checked', 'true')
    expect(within(header).getByRole('button', { name: 'Help: Test Coverage' })).toHaveAttribute('data-help-topic', 'dashboards')
    // No page-level button outside the header's ⋯ (the verdict card's two and the header's two moved in).
    for (const name of [/^Export/, /Compare to previous window/, /Open triage queue/, /View all suites/]) {
      expect(screen.queryByRole('button', { name })).toBeNull()
      expect(screen.queryByRole('link', { name })).toBeNull()
    }
    expect(menuItems()).toEqual(['Compare to previous window', 'Export CSV', 'Open triage queue', 'View all suites'])
  })

  it('keeps the score collapsed: its header states the verdict and the score; it opens to the meter, the dimensions and the gaps', async () => {
    await renderAt('/coverage')
    const toggle = screen.getByRole('button', { name: /How this score is computed/ })
    expect(toggle).toHaveAttribute('aria-expanded', 'false')
    expect(toggle.textContent).toMatch(/(Healthy|At risk|Blocked) · health \d+ \/ 100$/)
    expect(screen.queryByRole('region', { name: 'Coverage gaps' })).toBeNull()
    openScore()
    const verdict = screen.getByRole('region', { name: 'Coverage verdict' })
    expect(within(verdict).getByRole('meter', { name: 'Coverage health score' })).toBeInTheDocument()
    // W23a TRND-03: with no expected cadence configured the run dimension is the measured "Days with runs".
    for (const dim of ['Pass rate', 'Tag quality', 'Days with runs', 'Suite breadth']) expect(within(verdict).getByText(dim)).toBeInTheDocument()
    expect(within(verdict).getByRole('region', { name: 'Coverage gaps' })).toBeInTheDocument()
    expect(verdict).toHaveClass('grid-cols-1', 'lg:grid-cols-[1.45fr_1fr]')
  })

  // W23a TRND-03 (contract §0.11 / §4.1): the score infers no schedule.
  describe('TRND-03 the run dimension and the gap rows', () => {
    const dimensionTile = (name: string) =>
      within(screen.getByRole('region', { name: 'Coverage verdict' })).getByText(name).closest('[data-metric-card]') as HTMLElement

    it('no cadence: "Days with runs" with its days, the measured no-runs row and the Configure line; nothing inferred', async () => {
      await renderAt('/coverage')
      expect(cadences.calls[cadences.calls.length - 1]).toEqual(['proj-1', 30])
      openScore()
      expect(dimensionTile('Days with runs')).toHaveTextContent('0 of 30 days')
      const gaps = screen.getByRole('region', { name: 'Coverage gaps' })
      expect(gaps).toHaveTextContent('No runs in the last 30 days')
      expect(gaps).toHaveTextContent('No expected cadence configured — a QA lead can set one in Settings')
      expect(document.body).not.toHaveTextContent('No nightly schedule firing')
      expect(document.body).not.toHaveTextContent('scheduled runs may be paused')
    })

    it('a QA lead gets the Configure link to Settings › Expected runs', async () => {
      const { useAuthStore } = await import('@/store/authStore')
      useAuthStore.setState({ user: { id: 'u-1', role: 'QA_LEAD' } as never })
      onTestFinished(() => {
        useAuthStore.setState({ user: null })
      })
      await renderAt('/coverage')
      openScore()
      const gaps = screen.getByRole('region', { name: 'Coverage gaps' })
      expect(gaps).toHaveTextContent('No expected cadence configured — Configure')
      expect(within(gaps).getByRole('link', { name: 'Configure' })).toHaveAttribute('href', '/settings/expected-runs')
    })

    it('a configured cadence: "Run cadence" met / expected (4 of 5) and the miss row; no Configure line', async () => {
      const { missedLine } = await import('@/types/runCadence')
      const mocks = await import('@/test/insightCadenceMocks')
      const item = mocks.statusItem({ expected: 5, met: 4, missed: 1, missed_windows: [mocks.missedWindow(2)] })
      cadences.status = mocks.cadenceStatus([item], 30)
      await renderAt('/coverage')
      openScore()
      const tile = dimensionTile('Run cadence')
      expect(tile).toHaveTextContent('4 of 5 expected runs')
      expect(tile).toHaveTextContent('80')
      const gaps = screen.getByRole('region', { name: 'Coverage gaps' })
      expect(gaps).toHaveTextContent(`nightly-regression: ${missedLine(item)}`)
      expect(gaps).not.toHaveTextContent('No expected cadence configured')
      expect(within(screen.getByRole('region', { name: 'Coverage verdict' })).queryByText('Days with runs')).toBeNull()
    })

    // W23a demo: a Healthy composite (69) said "all signals nominal … cadence … all above target" over a
    // configured cadence at 0 of 1. The verdict names the dimensions below target instead.
    it.each([
      [0, '1 dimension below target', 'Run cadence is below target.'],
      [1, 'all signals nominal', 'Pass rate, tagging, cadence, and breadth are all above target.'],
    ])('a Healthy verdict with the cadence %i of 1 reads "%s"', async (met, action, sentence) => {
      const mocks = await import('@/test/insightCadenceMocks')
      cadences.status = mocks.cadenceStatus([mocks.statusItem({ expected: 1, met, missed: 1 - met })], 30)
      // Five tagged suites at 85 %: Healthy whether the cadence scores 0 or 100.
      const five = ['Payments', 'Auth', 'Search', 'Cart', 'Profile'].map((suite_name) => ({
        suite_name, unique_tests: 2, passed: 17, failed: 3, skipped: 0, pass_rate: 85,
      }))
      await renderAt('/coverage', five)
      openScore()
      const verdict = screen.getByRole('region', { name: 'Coverage verdict' })
      expect(verdict).toHaveTextContent(`Healthy·${action}`)
      expect(verdict).toHaveTextContent(`Coverage signal is solid across 5 suites. ${sentence}`)
    })

    it('a failed status read says so in the gaps and keeps the measured dimension', async () => {
      cadences.error = new Error('503')
      await renderAt('/coverage')
      openScore()
      expect(screen.getByRole('region', { name: 'Coverage gaps' })).toHaveTextContent('Could not load the expected runs.')
      expect(dimensionTile('Days with runs')).toBeInTheDocument()
    })
  })

  it.each([
    ['/coverage', 'map', 'Coverage map'],
    ['/coverage?tab=map', 'map', 'Coverage map'],
    ['/coverage?tab=heatmap', 'heatmap', 'Env × release heatmap'],
    ['/coverage?tab=nope', 'map', 'Coverage map'],
  ] as const)('%s selects the %s tab and renders its section alone', async (path, id, label) => {
    // An observer that never reports the section near: it stays its placeholder (no request).
    class FarAway {
      observe() {}
      unobserve() {}
      disconnect() {}
    }
    vi.stubGlobal('IntersectionObserver', FarAway)
    onTestFinished(() => {
      vi.unstubAllGlobals()
    })
    const { container } = await renderAt(path)
    expect(tab(label)).toHaveAttribute('aria-selected', 'true')
    const panel = container.querySelector('[data-tab-panel]') as HTMLElement
    expect(panel).toHaveAttribute('data-tab-panel', id)
    expect(panel).toHaveAttribute('data-coverage-scope', id)
    // Composition, not concealment (`sections`): no CSS hides the other tab's section; it is not rendered.
    expect(panel.className).not.toMatch(/:hidden/)
    await waitFor(() => expect(panel.querySelector('[data-coverage-advanced]')).not.toBeNull(), { timeout: LAZY_TIMEOUT })
    const own = id === 'map' ? 'coverage-map' : 'heatmap-suite_environment'
    await waitFor(
      () => expect([...panel.querySelectorAll('[data-lazy-section]')].map((el) => el.getAttribute('data-lazy-section'))).toEqual([own]),
      { timeout: LAZY_TIMEOUT },
    )
    expect(container.querySelectorAll('[data-lazy-section]')).toHaveLength(1)
  })

  it('a tab click writes ?tab=, the default clears it, and the panel remounts', async () => {
    const { container } = await renderAt('/coverage')
    const before = container.querySelector('[data-tab-panel]')
    fireEvent.click(tab('Env × release heatmap'))
    expect(screen.getByTestId('location')).toHaveTextContent('/coverage?tab=heatmap')
    const after = container.querySelector('[data-tab-panel]')
    expect(after).not.toBe(before)
    fireEvent.click(tab('Coverage map'))
    expect(screen.getByTestId('location')).toHaveTextContent(/^\/coverage$/)
  })

  it('flags each suite\'s own gap in the table: no passing run, too few runs; a suite with neither, and the untagged group, carry none', async () => {
    const { container } = await renderAt('/coverage', [
      { suite_name: 'Payments', unique_tests: 6, passed: 40, failed: 10, skipped: 0, pass_rate: 80 },
      { suite_name: 'Broken', unique_tests: 2, passed: 0, failed: 6, skipped: 0, pass_rate: 0 },
      { suite_name: 'Tiny', unique_tests: 1, passed: 2, failed: 0, skipped: 0, pass_rate: 100 },
      { suite_name: 'Unknown Suite', unique_tests: 1, passed: 1, failed: 0, skipped: 0, pass_rate: 100 },
    ])
    const table = within(container.querySelector('[data-primary]') as HTMLElement).getByRole('table', { name: 'Suites' })
    // A fifth column, only because a suite has a gap.
    expect((table as HTMLElement).style.gridTemplateColumns).toBe('fit-content(240px) minmax(0px, 1fr) 64px 76px auto')
    const flagOf = (name: RegExp) => {
      const row = within(table).getByRole('row', { name })
      expect(within(row).getAllByRole('cell')).toHaveLength(5)
      return row.querySelector('[data-suite-gap]')
    }
    expect(flagOf(/^Payments:/)).toBeNull()
    expect(flagOf(/^Broken:/)).toHaveTextContent('No passing run')
    expect(flagOf(/^Broken:/)).toHaveAttribute('title', 'No passing run in 30d — blocks regression baseline')
    expect(flagOf(/^Broken:/)).toHaveAttribute('data-suite-gap', 'bad')
    expect(flagOf(/^Tiny:/)).toHaveTextContent('Too few runs')
    expect(flagOf(/^Tiny:/)).toHaveAttribute('data-suite-gap', 'warn')
    expect(flagOf(/^Untagged group:/)).toBeNull()
  })

  it('draws no gap column when no suite has a gap', async () => {
    const { container } = await renderAt('/coverage')
    const table = within(container.querySelector('[data-primary]') as HTMLElement).getByRole('table', { name: 'Suites' }) as HTMLElement
    expect(table.style.gridTemplateColumns).toBe('fit-content(240px) minmax(0px, 1fr) 64px 76px')
    expect(table.querySelector('[data-suite-gap]')).toBeNull()
  })

  it('states the cadence strip\'s reading as its title\'s tooltip, not a paragraph', async () => {
    await renderAt('/coverage')
    const card = screen.getByRole('region', { name: 'Run cadence' })
    expect(within(card).getByRole('heading', { name: /^Run cadence/ })).toHaveAttribute('title', expect.stringMatching(/^Each cell is a day/))
    expect(card).not.toHaveTextContent('Empty cells are missed windows')
  })
})

// ── W08 TRND-07: the last-run chip, the History tab, Fix tagging ─────────────
describe('CoveragePage W08: last run, History, Fix tagging', () => {
  const HOUR = 3_600_000
  const ago = (ms: number) => new Date(Date.now() - ms).toISOString()

  type Suite = {
    suite_name: string; unique_tests: number; passed: number; failed: number; skipped: number; pass_rate: number
    last_run_at?: string | null; last_run_id?: string | null
  }
  const UNTAGGED: Suite = { suite_name: 'Unknown Suite', unique_tests: 3, passed: 5, failed: 0, skipped: 0, pass_rate: 100 }

  beforeEach(async () => {
    const { useTimeWindowStore } = await import('@/store/timeWindowStore')
    useTimeWindowStore.setState({ days: 14 })
    class FarAway {
      observe() {}
      unobserve() {}
      disconnect() {}
    }
    vi.stubGlobal('IntersectionObserver', FarAway)
    history.calls = []
    history.answer = { history: null, malformed: false, isLoading: false, error: undefined }
  })
  afterEach(async () => {
    vi.unstubAllGlobals()
    const { useAuthStore } = await import('@/store/authStore')
    useAuthStore.setState({ user: null })
  })

  function Location() {
    const location = useLocation()
    return <output data-testid="location">{`${location.pathname}${location.search}`}</output>
  }

  /** Active days every `every` days over the window, so the project's typical gap is `every`. */
  function cadence(every: number): TrendPoint[] {
    const out: TrendPoint[] = []
    for (let back = 13; back >= 1; back -= every) {
      out.push({ date: shiftDayIso(utcDayIso(), -back), passed: 5, failed: 0, skipped: 0, broken: 0, total: 5, pass_rate: 100 } as TrendPoint)
    }
    return out
  }

  async function renderAt(path: string, suites: Suite[], trend: TrendPoint[] = cadence(1), role?: string) {
    if (role) {
      const { useAuthStore } = await import('@/store/authStore')
      useAuthStore.setState({ user: { id: 'u-1', role } as never })
    }
    const { useCoverage, useTrendData } = await import('@/hooks/useMetrics')
    const total = suites.reduce((n, x) => n + x.passed + x.failed + x.skipped, 0)
    ;(useCoverage as ReturnType<typeof vi.fn>).mockReturnValue({
      data: { summary: { unique_tests: 10, suite_count: suites.length, total_executions: total, avg_pass_rate: 85, days_with_runs: 10 }, suites },
      isLoading: false,
    })
    ;(useTrendData as ReturnType<typeof vi.fn>).mockReturnValue({ data: { data: trend }, isLoading: false })
    const view = render(
      <MemoryRouter initialEntries={[path]}>
        <Routes><Route path="/coverage" element={<><CoveragePage /><Location /></>} /></Routes>
      </MemoryRouter>,
    )
    await screen.findByRole('heading', { name: 'Test Coverage' })
    return view
  }

  const row = (name: string) => screen.getByRole('row', { name: new RegExp(`^${name}:`) })

  it('a suite row carries its last run as a chip after its tests chip, linking to the run', async () => {
    await renderAt('/coverage', [
      { suite_name: 'Payments', unique_tests: 6, passed: 40, failed: 10, skipped: 0, pass_rate: 80, last_run_at: ago(2 * HOUR), last_run_id: 'run-42' },
    ])
    const chip = within(row('Payments')).getByRole('link', { name: '2h ago' })
    expect(chip).toHaveAttribute('href', '/runs/run-42')
    expect(chip).toHaveAttribute('data-suite-last-run', 'recent')
    expect(chip.getAttribute('title')).toMatch(/^Last run 2h ago — /)
    // After the tests chip, in the same name cell: no column is added.
    const cell = chip.closest('[role="cell"]') as HTMLElement
    expect(cell.textContent).toMatch(/6 tests2h ago$/)
  })

  it('is amber past the project\'s median gap between active days, and its title says how often the project runs', async () => {
    const suites: Suite[] = [
      { suite_name: 'Payments', unique_tests: 6, passed: 40, failed: 10, skipped: 0, pass_rate: 80, last_run_at: ago(3 * 24 * HOUR), last_run_id: 'r1' },
      { suite_name: 'Auth', unique_tests: 4, passed: 32, failed: 3, skipped: 0, pass_rate: 91, last_run_at: ago(3 * 24 * HOUR), last_run_id: 'r2' },
    ]
    const { unmount } = await renderAt('/coverage', suites, cadence(1))
    const stale = within(row('Payments')).getByRole('link', { name: '3d ago' })
    expect(stale).toHaveAttribute('data-suite-last-run', 'stale')
    expect(stale.getAttribute('title')).toMatch(/; this project usually runs every 1 day$/)
    unmount()
    // A project that runs every 4 days: 3 days is not late.
    await renderAt('/coverage', suites, cadence(4))
    expect(within(row('Payments')).getByRole('link', { name: '3d ago' })).toHaveAttribute('data-suite-last-run', 'recent')
  })

  it('a payload without last_run_at (pre-W08) draws no chip and no made-up age', async () => {
    await renderAt('/coverage', [{ suite_name: 'Payments', unique_tests: 6, passed: 40, failed: 10, skipped: 0, pass_rate: 80 }])
    expect(row('Payments').querySelector('[data-suite-last-run]')).toBeNull()
  })

  it('the History tab is the third tab; it asks for the history only while open, and draws the chart', async () => {
    history.answer = {
      history: {
        window_days: 14, measured: true, reason: null, first_snapshot_day: '2026-09-01',
        points: [{ day: shiftDayIso(utcDayIso(), -2), catalogue_tests: 100, exercised_tests: 80, exercised_pct: 80, suites: 3 }],
      },
      malformed: false, isLoading: false, error: undefined,
    }
    await renderAt('/coverage', [{ suite_name: 'Payments', unique_tests: 6, passed: 40, failed: 10, skipped: 0, pass_rate: 80 }])
    const tabs = within(screen.getByRole('tablist', { name: 'Coverage views' })).getAllByRole('tab').map((t) => t.textContent)
    expect(tabs).toEqual(['Coverage map', 'Env × release heatmap', 'History'])
    // Default tab: the history hook is not even mounted.
    expect(history.calls).toHaveLength(0)
    fireEvent.click(within(screen.getByRole('tablist', { name: 'Coverage views' })).getByRole('tab', { name: 'History' }))
    expect(screen.getByTestId('location')).toHaveTextContent('/coverage?tab=history')
    expect(await screen.findByRole('heading', { name: 'Coverage history' })).toBeInTheDocument()
    expect(history.calls[history.calls.length - 1]).toEqual([14, true])
  })

  it('before the first snapshot the History tab says so, not a chart of zeros', async () => {
    history.answer = {
      history: { window_days: 14, measured: false, reason: 'No coverage snapshot yet: the first is taken at 00:05 UTC.', first_snapshot_day: null, points: [] },
      malformed: false, isLoading: false, error: undefined,
    }
    await renderAt('/coverage?tab=history', [{ suite_name: 'Payments', unique_tests: 6, passed: 40, failed: 10, skipped: 0, pass_rate: 80 }])
    expect(await screen.findByText('No coverage snapshot yet: the first is taken at 00:05 UTC.')).toBeInTheDocument()
  })

  it('a malformed history says "Coverage history is not available"; the rest of the page renders', async () => {
    history.answer = { history: null, malformed: true, isLoading: false, error: undefined }
    await renderAt('/coverage?tab=history', [{ suite_name: 'Payments', unique_tests: 6, passed: 40, failed: 10, skipped: 0, pass_rate: 80 }])
    expect(await screen.findByText('Coverage history is not available')).toBeInTheDocument()
    expect(screen.getByRole('region', { name: 'Suite coverage breakdown' })).toBeInTheDocument()
    expect(screen.getByRole('region', { name: 'Coverage metrics' })).toBeInTheDocument()
  })

  it('a QA engineer gets Fix tagging on the untagged callout, which opens the side panel; a viewer does not', async () => {
    const suites: Suite[] = [{ suite_name: 'Payments', unique_tests: 6, passed: 40, failed: 10, skipped: 0, pass_rate: 80 }, UNTAGGED]
    const { unmount } = await renderAt('/coverage', suites)
    expect(within(screen.getByRole('region', { name: 'Untagged executions' })).queryByRole('button', { name: 'Fix tagging' })).toBeNull()
    unmount()
    await renderAt('/coverage', suites, cadence(1), 'QA_ENGINEER')
    const button = within(screen.getByRole('region', { name: 'Untagged executions' })).getByRole('button', { name: 'Fix tagging' })
    expect(button).toBeEnabled()
    expect(screen.queryByRole('complementary', { name: 'Fix tagging' })).toBeNull()
    fireEvent.click(button)
    expect(screen.getByRole('complementary', { name: 'Fix tagging' })).toHaveTextContent(
      'Its executions — past and future — keep the suite label your test reporter sends',
    )
  })

  it('W27b: Fix tagging opens IN THE PAGE right after the untagged callout, in its column; its X closes it', async () => {
    const suites: Suite[] = [{ suite_name: 'Payments', unique_tests: 6, passed: 40, failed: 10, skipped: 0, pass_rate: 80 }, UNTAGGED]
    await renderAt('/coverage', suites, cadence(1), 'QA_ENGINEER')
    const callout = screen.getByRole('region', { name: 'Untagged executions' })
    fireEvent.click(within(callout).getByRole('button', { name: 'Fix tagging' }))
    const panel = screen.getByRole('complementary', { name: 'Fix tagging' })
    expect(callout.nextElementSibling).toBe(panel)
    expect(panel.parentElement).toBe(callout.parentElement)
    expect(panel).toHaveAttribute('data-fix-tagging-panel')
    expect(document.querySelector('[aria-modal], [role="dialog"]')).toBeNull()
    for (const el of [panel, ...panel.querySelectorAll('*')]) {
      expect(String(el.getAttribute('class') ?? '')).not.toMatch(/(^|\s)(fixed|h-screen|h-\[calc\(100vh)/)
    }
    fireEvent.click(within(panel).getByRole('button', { name: 'Close the fix tagging panel' }))
    expect(screen.queryByRole('complementary', { name: 'Fix tagging' })).toBeNull()
  })

  it('in All Projects Fix tagging is disabled and says why', async () => {
    const { useProjectStore } = await import('@/store/projectStore')
    const mocked = useProjectStore as unknown as ReturnType<typeof vi.fn>
    const original = mocked.getMockImplementation()
    mocked.mockImplementation((selector: (s: { activeProjectId: string; activeProject: null }) => unknown) =>
      selector({ activeProjectId: '__ALL__', activeProject: null }))
    try {
      await renderAt('/coverage', [{ suite_name: 'Payments', unique_tests: 6, passed: 40, failed: 10, skipped: 0, pass_rate: 80 }, UNTAGGED], cadence(1), 'QA_LEAD')
      const button = within(screen.getByRole('region', { name: 'Untagged executions' })).getByRole('button', { name: 'Fix tagging' })
      expect(button).toBeDisabled()
      expect(button).toHaveAttribute('title', 'Pick a project to fix tagging')
    } finally {
      if (original) mocked.mockImplementation(original)
    }
  })
})
