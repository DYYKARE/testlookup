/**
 * In-app documentation.
 *
 * These tests pin four things:
 *
 *  1. the page renders, and every registered topic is reachable;
 *  2. the registry and the content files cannot drift apart;
 *  3. internal links point at topics that exist;
 *  4. the NUMBERS the documentation states match the implementation.
 *
 * (4) matters more than it looks, and (2) is what makes it durable.
 * Documentation that drifts from the code is the same defect class this
 * codebase keeps producing — a value published to a reader that nothing in the
 * system actually produces. A doc page claiming a threshold the engine no
 * longer uses is a lie with a nice font. The backend-side companion
 * (`backend/tests/regression/test_docs_match_the_engine.py`) asserts these same
 * constants from the Python side, so the pair fails if either half moves.
 *
 * Content lives in `src/content/docs/*.md`; these tests read the same sources
 * the page renders, so a claim cannot be "tested" in a file the UI never shows.
 */
import { act, render, screen, fireEvent, within } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { afterEach, describe, expect, it, vi } from 'vitest'

import DocsPage from './DocsPage'
import { DOC_SOURCES } from '@/content/guide/sources'
import { DOC_PAGES, DOC_GROUPS, adjacentDocPages } from '@/content/guide/manifest'
import { anchorIds } from '@/content/guide/slug'
import { copyTextToClipboard } from '@/utils/clipboard'
import { dispositions, insufficientReasons, signalLabels } from '@/components/runs/runAdvisoryBrief'

// The copy control delegates to this util (real behavior — the async Clipboard
// API with a <textarea>/execCommand fallback — is covered by its own tests).
// Here we only assert the button hands it the block's text and reflects success.
vi.mock('@/utils/clipboard', () => ({ copyTextToClipboard: vi.fn() }))

function renderDocs(path = '/docs') {
  // Real routes, not a bare render: `useParams` only populates inside a
  // matched Route, so a bare render would silently always show the default
  // topic and the deep-link test would pass without testing anything.
  return render(
    <MemoryRouter initialEntries={[path]}>
      <Routes>
        <Route path="/docs" element={<DocsPage />} />
        <Route path="/docs/:docId" element={<DocsPage />} />
      </Routes>
    </MemoryRouter>,
  )
}

// ── The registry and the content cannot drift ────────────────────────────────

describe('documentation registry', () => {
  it('has a content file for every registered topic', () => {
    const missing = DOC_PAGES.filter((p) => !DOC_SOURCES[p.id]?.trim())
    expect(
      missing.map((p) => p.id),
      'registered topics with no content file render as an empty panel',
    ).toEqual([])
  })

  it('has a registry entry for every content file', () => {
    const registered = new Set(DOC_PAGES.map((p) => p.id))
    const orphans = Object.keys(DOC_SOURCES).filter((id) => !registered.has(id))
    expect(
      orphans,
      'content files with no registry entry are unreachable — nothing links to them',
    ).toEqual([])
  })

  it('covers every documentation area the product needs', () => {
    // Named rather than counted: losing one should say WHICH.
    const required = [
      'introduction', 'getting-started', 'concepts', 'ingestion',
      'ai-agents', 'failure-analysis', 'flaky', 'search', 'dashboards', 'charts',
      'reports', 'decisions', 'releases', 'test-management',
      'integrations', 'administration', 'architecture', 'workflows',
      'security', 'troubleshooting', 'legal',
    ]
    const have = new Set(DOC_PAGES.map((p) => p.id))
    expect(required.filter((id) => !have.has(id))).toEqual([])
  })

  it('gives every topic a group the navigation renders', () => {
    for (const page of DOC_PAGES) {
      expect(DOC_GROUPS, `${page.id} has group "${page.group}"`).toContain(page.group)
    }
  })

  it('gives every topic a summary and a heading', () => {
    for (const page of DOC_PAGES) {
      expect(page.summary.length, `${page.id} needs a summary`).toBeGreaterThan(10)
      expect(DOC_SOURCES[page.id], `${page.id} must open with an H1`).toMatch(/^#\s+\S/)
    }
  })
})

// ── Links resolve ────────────────────────────────────────────────────────────

describe('internal links', () => {
  it('every /docs/... link points at a topic that exists', () => {
    const ids = new Set(DOC_PAGES.map((p) => p.id))
    const broken: string[] = []
    for (const [id, body] of Object.entries(DOC_SOURCES)) {
      for (const m of body.matchAll(/\]\(\/docs\/([a-z-]+)(#[a-z0-9-]*)?\)/g)) {
        if (!ids.has(m[1])) broken.push(`${id}.md -> /docs/${m[1]}`)
      }
    }
    expect(broken, 'a link to a topic that does not exist is a dead end').toEqual([])
  })

  it('every #fragment link lands on a heading that exists', () => {
    // A cross-reference to `…#section` that names no rendered heading does not
    // fail — it silently drops the reader at the TOP of the page, which reads
    // as "the link is broken" for exactly the deep reference the author took
    // the trouble to write. `anchorIds` computes the ids the same way DocsPage
    // renders them, so this catches a heading rename that orphans a link.
    const headings: Record<string, Set<string>> = {}
    for (const [id, body] of Object.entries(DOC_SOURCES)) {
      headings[id] = new Set(anchorIds(body))
    }
    const broken: string[] = []
    for (const [id, body] of Object.entries(DOC_SOURCES)) {
      // `](#frag)` is same-page; `](/docs/other#frag)` targets another topic.
      for (const m of body.matchAll(/\]\((?:\/docs\/([a-z-]+))?#([a-z0-9-]+)\)/g)) {
        const target = m[1] ?? id
        if (!headings[target]?.has(m[2])) {
          broken.push(`${id}.md -> ${m[1] ? `/docs/${m[1]}` : ''}#${m[2]}`)
        }
      }
    }
    expect(broken, 'a #fragment link with no matching heading dumps the reader at the top').toEqual([])
  })

  it('renders each heading with the id its TOC and #fragment links target', () => {
    // The check above trusts that DocsPage renders the very ids `anchorIds`
    // computes. That held only for plain-text headings. A heading carrying
    // inline Markdown — `### `defect_commander`` in administration.md — reached
    // the heading renderer as a React `<code>` element, and slugifying
    // `String(children)` turned it into the id "object-object" (two such
    // headings would even collide on that one id). So the on-page TOC entry and
    // any cross-page link to `#defect_commander` scrolled nowhere. Prove the
    // rendered DOM actually carries every id `anchorIds` promises, for each
    // topic whose headings carry inline Markdown.
    const inlineMarkdownHeading = /^#{2,3}\s+.*[`*_[]/m
    const topics = Object.entries(DOC_SOURCES).filter(([, body]) =>
      inlineMarkdownHeading.test(body),
    )
    expect(topics.length, 'a topic must exercise an inline-Markdown heading').toBeGreaterThan(0)
    for (const [id, body] of topics) {
      const { unmount } = renderDocs(`/docs/${id}`)
      for (const anchor of anchorIds(body)) {
        expect(
          document.getElementById(anchor),
          `${id}.md renders no element with id "${anchor}" — its TOC/#fragment target`,
        ).not.toBeNull()
      }
      unmount()
    }
  })
})

// ── Diagrams ────────────────────────────────────────────────────────────────

describe('diagrams', () => {
  it('every mermaid block is closed and non-empty', () => {
    for (const [id, body] of Object.entries(DOC_SOURCES)) {
      const opens = (body.match(/```mermaid/g) ?? []).length
      const fences = (body.match(/```/g) ?? []).length
      expect(fences % 2, `${id}.md has an unclosed code fence`).toBe(0)
      for (const m of body.matchAll(/```mermaid\n([\s\S]*?)```/g)) {
        expect(m[1].trim().length, `${id}.md has an empty mermaid block`).toBeGreaterThan(10)
      }
      expect(opens).toBeGreaterThanOrEqual(0)
    }
  })

  it('every diagram is followed by a written description', () => {
    // A picture the reader cannot render — and a screen reader never gets — is
    // not an explanation. Each diagram carries prose saying the same thing.
    const missing: string[] = []
    for (const [id, body] of Object.entries(DOC_SOURCES)) {
      for (const m of body.matchAll(/```mermaid\n[\s\S]*?```\n+([^\n]*)/g)) {
        if (!/\*\*In words:\*\*/.test(m[1])) missing.push(`${id}.md`)
      }
    }
    expect([...new Set(missing)], 'diagrams need an "In words:" description').toEqual([])
  })
})

// ── Rendering and navigation ────────────────────────────────────────────────

describe('rendering', () => {
  it('renders the default topic', () => {
    renderDocs()
    expect(screen.getByRole('heading', { name: /Documentation/i })).toBeInTheDocument()
  })

  it('lists every topic in the navigation', () => {
    renderDocs()
    // Scope to the sidebar: the sequential pager also renders a button for the
    // adjacent topic's label, so a page-wide query would match two.
    const sidebar = within(screen.getByRole('navigation', { name: /documentation sections/i }))
    for (const page of DOC_PAGES) {
      expect(
        sidebar.getByRole('button', { name: new RegExp(page.label, 'i') }),
      ).toBeInTheDocument()
    }
  })

  it('deep-links a topic by URL', () => {
    renderDocs('/docs/flaky')
    expect(screen.getByText(/Flakiness is about/i)).toBeInTheDocument()
  })

  it('falls back to the default topic for an unknown id', () => {
    renderDocs('/docs/not-a-real-topic')
    expect(screen.getAllByRole('heading').length).toBeGreaterThan(0)
    expect(
      screen.queryByRole('navigation', { name: /documentation pages/i }),
      'an invalid deep link must not acquire the default topic\'s neighbours',
    ).toBeNull()
  })

  it('filters the navigation', () => {
    renderDocs()
    fireEvent.change(screen.getByRole('searchbox', { name: /filter documentation/i }), {
      target: { value: 'flaky' },
    })
    expect(screen.getByRole('button', { name: /Flaky tests/i })).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /^Administration$/i })).not.toBeInTheDocument()
  })
})

// ── Sequential pager ─────────────────────────────────────────────────────────

describe('adjacentDocPages', () => {
  it('walks the reading order forward and back across the whole guide', () => {
    // Chaining next from the first topic must visit every page exactly once,
    // in DOC_PAGES order — a self-hoster reading straight through sees the whole
    // guide with no topic skipped or repeated.
    const visited: string[] = []
    let cursor: string | undefined = DOC_PAGES[0].id
    while (cursor) {
      visited.push(cursor)
      cursor = adjacentDocPages(cursor).next?.id
      if (visited.length > DOC_PAGES.length + 1) break // guard a bad cycle
    }
    expect(visited).toEqual(DOC_PAGES.map((p) => p.id))
  })

  it('has no previous on the first topic and no next on the last', () => {
    const first = adjacentDocPages(DOC_PAGES[0].id)
    expect(first.prev).toBeUndefined()
    expect(first.next?.id).toBe(DOC_PAGES[1].id)

    const last = adjacentDocPages(DOC_PAGES[DOC_PAGES.length - 1].id)
    expect(last.next).toBeUndefined()
    expect(last.prev?.id).toBe(DOC_PAGES[DOC_PAGES.length - 2].id)
  })

  it('returns neither neighbour for an unknown id', () => {
    // A fallback-to-default render must show no pager rather than link nowhere.
    expect(adjacentDocPages('not-a-real-topic')).toEqual({})
    expect(adjacentDocPages(undefined)).toEqual({})
  })
})

describe('pager navigation', () => {
  it('offers the next topic, then focuses and scrolls to its article start', () => {
    const scrollIntoView = vi.fn()
    Element.prototype.scrollIntoView = scrollIntoView
    const focus = vi.spyOn(HTMLElement.prototype, 'focus')
    try {
      renderDocs(`/docs/${DOC_PAGES[0].id}`)
      scrollIntoView.mockClear()
      focus.mockClear()

      const pager = screen.getByRole('navigation', { name: /documentation pages/i })
      const next = within(pager).getByRole('button', { name: new RegExp(DOC_PAGES[1].label, 'i') })
      fireEvent.click(next)

      // The panel now shows the second topic — the group·summary line names it.
      expect(screen.getByText(new RegExp(DOC_PAGES[1].summary.slice(0, 20), 'i'))).toBeInTheDocument()
      const article = screen.getByRole('article', { name: DOC_PAGES[1].label })
      expect(focus).toHaveBeenCalledWith({ preventScroll: true })
      expect(document.activeElement).toBe(article)
      expect(scrollIntoView).toHaveBeenCalledWith({ behavior: 'auto', block: 'start' })
    } finally {
      focus.mockRestore()
      // @ts-expect-error — restore jsdom's "not implemented" absence.
      delete Element.prototype.scrollIntoView
    }
  })

  it('offers previous and next on an interior topic', () => {
    renderDocs(`/docs/${DOC_PAGES[2].id}`)
    const pager = screen.getByRole('navigation', { name: /documentation pages/i })
    expect(within(pager).getByRole('button', { name: new RegExp(DOC_PAGES[1].label, 'i') })).toBeInTheDocument()
    expect(within(pager).getByRole('button', { name: new RegExp(DOC_PAGES[3].label, 'i') })).toBeInTheDocument()
  })

  it('shows no next link on the last topic', () => {
    const last = DOC_PAGES[DOC_PAGES.length - 1]
    renderDocs(`/docs/${last.id}`)
    const pager = screen.getByRole('navigation', { name: /documentation pages/i })
    // Previous is present; nothing links forward past the final topic.
    expect(within(pager).getByRole('button', { name: new RegExp(DOC_PAGES[DOC_PAGES.length - 2].label, 'i') })).toBeInTheDocument()
    expect(within(pager).queryByText(/^Next$/i)).toBeNull()
  })
})

// ── Cross-reference navigation ───────────────────────────────────────────────

describe('in-content links', () => {
  // jsdom leaves `scrollIntoView` undefined; the effect guards on that, so we
  // install a spy where a test needs to observe the scroll and remove it after.
  afterEach(() => {
    // @ts-expect-error — restore jsdom's "not implemented" absence.
    delete Element.prototype.scrollIntoView
  })

  it('follows a cross-topic link client-side, without a full reload', () => {
    renderDocs('/docs/getting-started')
    // A link in the prose to another topic — react-router should swap the
    // content in place rather than the browser reloading the whole SPA.
    fireEvent.click(screen.getByRole('link', { name: 'Administration' }))
    expect(screen.getByText(/Settings that need/i)).toBeInTheDocument()
  })

  it('scrolls a deep-linked #fragment onto its heading once rendered', () => {
    const scrollIntoView = vi.fn()
    Element.prototype.scrollIntoView = scrollIntoView
    renderDocs('/docs/ingestion#suite-name-resolution')
    // The heading gains its id only after the Markdown renders — which is why
    // the browser's own load-time scroll misses it and the effect is needed.
    const heading = document.getElementById('suite-name-resolution')
    expect(heading, 'ingestion renders a heading with this id').not.toBeNull()
    expect(scrollIntoView).toHaveBeenCalledWith({ behavior: 'smooth', block: 'start' })
  })

  it('lands a cross-page anchor click on the target section', () => {
    const scrollIntoView = vi.fn()
    Element.prototype.scrollIntoView = scrollIntoView
    renderDocs('/docs/getting-started')
    // Select by href, not text: the page links the same topic with and without
    // a fragment, so only the href disambiguates the anchor variant under test.
    const link = screen
      .getAllByRole('link')
      .find((a) => a.getAttribute('href') === '/docs/ingestion#suite-name-resolution')
    if (!link) throw new Error('getting-started must link the ingestion suite-name section')
    fireEvent.click(link)
    // Navigated to the ingestion topic AND scrolled to its #suite-name section.
    expect(document.getElementById('suite-name-resolution')).not.toBeNull()
    expect(scrollIntoView).toHaveBeenCalled()
  })
})

// ── The numbers match the engine ────────────────────────────────────────────

describe('stated values match the implementation', () => {
  it('states the flakiness weights the scorer actually uses', () => {
    const body = DOC_SOURCES['flaky']
    for (const weight of ['0.45', '0.25', '0.20', '0.10']) {
      expect(body, `flaky docs must state weight ${weight}`).toContain(weight)
    }
  })

  it('states the observation floor and confidence bands correctly', () => {
    const body = DOC_SOURCES['flaky']
    expect(body).toMatch(/Fewer than \*\*5\*\*/)
    expect(body).toMatch(/5 – 9/)
    expect(body).toMatch(/10 – 19/)
    expect(body).toMatch(/20 or more/)
  })

  it('does not present a missing flakiness score as zero', () => {
    const body = DOC_SOURCES['flaky']
    expect(body).toMatch(/insufficient/i)
    expect(body).toMatch(/would read as evidence of/i)
  })

  it('lists all seven risk dimensions', () => {
    const body = DOC_SOURCES['releases']
    for (const dim of [
      'User impact',
      'Environment sensitivity',
      'Reproducibility',
      'Regression likelihood',
      'Historical recurrence',
      'Blast radius',
      'Diagnosis confidence',
    ]) {
      expect(body, `release docs must list "${dim}"`).toContain(dim)
    }
  })

  it('states the decision rules in the order the engine evaluates them', () => {
    const body = DOC_SOURCES['releases']
    expect(body).toMatch(/70% of your configured bar/)
    const hardFloor = body.indexOf('70% of your configured bar')
    const otherwise = body.indexOf('Otherwise')
    expect(hardFloor).toBeGreaterThan(-1)
    expect(otherwise).toBeGreaterThan(hardFloor)
  })

  it('says bands can only tighten the verdict, never loosen it', () => {
    expect(DOC_SOURCES['releases']).toMatch(/never unblock/i)
  })

  it('tells the reader AI output is advisory, not authoritative', () => {
    expect(DOC_SOURCES['ai-agents']).toMatch(/advisory, not authoritative/i)
  })

  it('explains that a summary may be deterministic rather than model-written', () => {
    expect(DOC_SOURCES['reports']).toMatch(/fallback_used/)
  })

  it('states the analysis routing order the router actually uses', () => {
    expect(DOC_SOURCES['ai-agents']).toMatch(/ML → LLM → Rules/)
  })

  it('never claims TestLookup changes the user\'s test suite', () => {
    // Quarantine is a record, not an action. Getting this wrong would be the
    // most consequential inaccuracy in the whole guide.
    expect(DOC_SOURCES['flaky']).toMatch(/does not change your test suite/i)
  })

  it('names every advisory signal and disposition the comparison panel shows', () => {
    // The guide listed the signals in one sentence and named no disposition, so
    // a reader could not match a row of the panel to its meaning.
    const runs = DOC_SOURCES['runs']
    for (const { label } of Object.values(signalLabels)) {
      expect(runs).toContain(`**${label}**`)
    }
    for (const label of Object.values(dispositions)) {
      expect(runs).toContain(`**${label}**`)
    }
    expect(runs).toContain(insufficientReasons.environment_mismatch)
  })

  it('says a comparison report is requested, never written by opening the page', () => {
    // The guide said the report "is written the first time a QA engineer or
    // above opens the comparison". No page view writes one, for any role.
    const runs = DOC_SOURCES['runs']
    expect(runs).toMatch(/Opening a comparison never writes one/)
    expect(runs).toContain('**Generate comparison report**')
    expect(runs).not.toMatch(/written the first time/i)
  })
})

// ── The markdown actually renders ────────────────────────────────────────────

describe('markdown rendering', () => {
  it('renders GFM tables as real tables, not raw pipes', () => {
    // The defect this exists for: react-markdown does NOT support GFM tables
    // without remark-gfm. Every table in the guide — the flaky weights, the
    // confidence bands, the decision tables, the stage list — rendered as
    // pipe-delimited paragraphs on the deployment.
    //
    // The earlier tests missed it entirely because they assert on the SOURCE
    // and on innerText, and both contain the same words whether the table
    // renders or not. This asserts the DOM.
    renderDocs('/docs/flaky')

    const tables = document.querySelectorAll('article table')
    expect(tables.length, 'flaky docs contain tables that must render as tables')
      .toBeGreaterThan(0)

    const text = document.querySelector('article')?.textContent ?? ''
    expect(text, 'raw table pipes are visible — the GFM plugin is not applied')
      .not.toMatch(/\|\s*---/)
  })

  it('renders a table on every page that writes one', () => {
    const withTables = DOC_PAGES.filter((p) => /\n\|.*\|\n\|\s*-/.test(DOC_SOURCES[p.id] ?? ''))
    expect(withTables.length, 'no page has a table — this check is vacuous')
      .toBeGreaterThan(5)

    for (const page of withTables) {
      const { unmount } = renderDocs(`/docs/${page.id}`)
      expect(
        document.querySelectorAll('article table').length,
        `${page.id} writes a table that did not render`,
      ).toBeGreaterThan(0)
      unmount()
    }
  })

  it('never puts a diagram inside a <pre>', () => {
    // <pre> takes phrasing content, so a <figure> inside one is invalid HTML.
    // React builds the DOM with createElement, so nothing corrects it the way
    // an HTML parser would. It was not cosmetic either: <pre> makes its
    // contents inherit monospace, which is why Mermaid — measuring labels in
    // the body's sans font — sized every node box too narrow and clipped them.
    for (const id of ['architecture', 'introduction', 'ai-agents']) {
      const { unmount } = renderDocs(`/docs/${id}`)
      expect(
        document.querySelectorAll('pre figure').length,
        `${id}: a diagram is nested inside a <pre>`,
      ).toBe(0)
      unmount()
    }
  })

  it('never nests one <pre> inside another', () => {
    // The same defect on the other branch: the inner <code> used to render its
    // own block container inside the wrapper react-markdown had already made.
    for (const id of ['getting-started', 'ingestion', 'integrations']) {
      const { unmount } = renderDocs(`/docs/${id}`)
      expect(
        document.querySelectorAll('pre pre').length,
        `${id}: nested <pre> elements`,
      ).toBe(0)
      unmount()
    }
  })

  it('still renders a fenced code block, exactly once', () => {
    // Guard against fixing the nesting by dropping the block altogether.
    renderDocs('/docs/getting-started')
    const article = document.querySelector('article')
    const blocks = article?.querySelectorAll('pre') ?? []
    expect(blocks.length, 'the code blocks disappeared').toBeGreaterThan(0)
    expect(article?.textContent, 'the command text is missing').toContain('curl -X POST')
  })
})

// ── Copy affordance on fenced code blocks ────────────────────────────────────

describe('code block copy control', () => {
  const mockCopy = vi.mocked(copyTextToClipboard)

  afterEach(() => {
    mockCopy.mockReset()
    vi.useRealTimers()
  })

  it('gives every runnable command block a copy button', () => {
    // The getting-started page carries three bash `curl` blocks; each must be
    // copyable so a reader following it never has to re-type a multi-line
    // command. The Mermaid flow diagram on the same page is not a code block
    // and must not gain a copy button.
    renderDocs('/docs/getting-started')
    const bashBlocks = (DOC_SOURCES['getting-started'].match(/```bash/g) ?? []).length
    expect(bashBlocks).toBeGreaterThan(0)
    expect(screen.getAllByLabelText('Copy code')).toHaveLength(bashBlocks)
  })

  it('copies the block text and reflects success', async () => {
    // Fake timers, because the confirmed state CLEARS ITSELF after 2 s
    // (`setTimeout(() => setCopied(false), 2000)` in DocCodeBlock). The original
    // version awaited a `waitFor` and only then looked for "Copied", so under a
    // loaded full-suite run the reset had already fired, `findByLabelText` then
    // burned its own 5 s timeout, and the test failed having found no bug.
    // Holding the clock makes the window unmissable instead of merely wide.
    vi.useFakeTimers()
    mockCopy.mockResolvedValue(true)
    renderDocs('/docs/getting-started')

    const button = screen.getAllByLabelText('Copy code')[0]
    fireEvent.click(button)

    // Flush the awaited clipboard promise inside handleCopy.
    await act(async () => { await Promise.resolve() })

    expect(mockCopy).toHaveBeenCalledTimes(1)
    // The first bash block is the JSON ingest call.
    expect(mockCopy.mock.calls[0][0]).toContain('curl -X POST')
    // The icon flips to the confirmed state, so the reader sees it landed.
    expect(screen.getByLabelText('Copied')).toBeInTheDocument()
  })

  it('returns to the copy icon after the confirmation window', async () => {
    // The reset was never asserted — only its 2 s race made the test above
    // flaky. Now it is pinned behaviour rather than an ambient hazard.
    vi.useFakeTimers()
    mockCopy.mockResolvedValue(true)
    renderDocs('/docs/getting-started')

    fireEvent.click(screen.getAllByLabelText('Copy code')[0])
    await act(async () => { await Promise.resolve() })
    expect(screen.getByLabelText('Copied')).toBeInTheDocument()

    // Only this component's timeout matters. The async timer-drain helper also
    // waits on unrelated Mermaid timers and can exhaust the suite timeout when
    // all test files run together, leaving fake timers active for the next
    // test. React's synchronous act commits this timeout's state update.
    act(() => { vi.advanceTimersByTime(2000) })
    expect(screen.queryByLabelText('Copied')).toBeNull()
    expect(screen.getAllByLabelText('Copy code').length).toBeGreaterThan(0)
  })

  it('does not claim success when the clipboard is unavailable', async () => {
    // An http self-host is not a secure context and the fallback can still be
    // blocked; the util returns false, and the button must not show "Copied".
    mockCopy.mockResolvedValue(false)
    renderDocs('/docs/getting-started')

    fireEvent.click(screen.getAllByLabelText('Copy code')[0])

    await act(async () => { await Promise.resolve() })
    expect(mockCopy).toHaveBeenCalledTimes(1)
    expect(screen.queryByLabelText('Copied')).toBeNull()
  }, 15_000)
})
