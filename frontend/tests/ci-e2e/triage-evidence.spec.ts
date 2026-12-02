import { expect, test, type Page } from '@playwright/test'
import { assertHermetic, openRollout, requestsTo } from '../lib/rollout'
import { respondRaw, type ApiHandlers } from '../lib/production-pages'
import { RUN_ID } from '../visual/production/fixtures'
import { runAnalysisWorld } from '../visual/production/fixtures-in-page'
import { VIEWER } from '../visual/production/fixtures-releases'
import { TEST_CASE, TEST_CASE_ID, TEST_CASE_NAME, TEST_CASE_PATH } from '../visual/production/fixtures-pages'
import type { TriageEvidence } from '../../src/types/ai'

const EVIDENCE_PATH = `/api/v1/analyze/${TEST_CASE_ID}/triage-evidence`
const PREVIOUS_RUN = '00000000-0000-4000-8000-000000000087'
const PREVIOUS_TEST = '00000000-0000-4000-8000-000000000088'

const failure: TriageEvidence = {
  run_id: '00000000-0000-4000-8000-000000000099',
  test_case_id: TEST_CASE_ID,
  build_number: 'current-91',
  status: 'FAILED',
  current_category: 'FLAKY',
  classification_source: 'analysis',
  history_status: 'conflicting',
  sources: [{
    kind: 'human_correction',
    source_id: '00000000-0000-4000-8000-000000000089',
    run_id: PREVIOUS_RUN,
    test_case_id: PREVIOUS_TEST,
    build_number: 'prior-87',
    category: 'PRODUCT_BUG',
    recorded_at: '2026-11-05T10:00:00Z',
  }],
}

const ready = (page: Page) => page.getByRole('heading', { level: 1, name: TEST_CASE_NAME })

test('loads the current result and attributed evidence only on request', async ({ page }) => {
  let accessRevoked = false
  const handlers: ApiHandlers = [
    [EVIDENCE_PATH, () => accessRevoked ? respondRaw('{}', 'application/json', 403) : failure],
    ...TEST_CASE,
  ]
  const { api, errors } = await openRollout(page, TEST_CASE_PATH, { handlers, ready })
  const evidence = page.getByRole('region', { name: 'Triage evidence' })
  await expect(evidence).toHaveCount(0)
  await page.getByRole('tab', { name: 'Triage evidence' }).click()
  await expect(page).toHaveURL(TEST_CASE_PATH + '?tab=triage-evidence')

  await expect(evidence.getByRole('button', { name: 'Review evidence' })).toBeVisible()
  expect(requestsTo(api, EVIDENCE_PATH)).toEqual([])
  await evidence.getByRole('button', { name: 'Review evidence' }).click()

  await expect(evidence).toContainText('Build current-91 · failed')
  await expect(evidence).toContainText('Recorded classifications differ')
  await expect(evidence).toContainText('Human correction · product bug')
  await expect(evidence.getByRole('link', { name: 'Open result from build prior-87' }))
    .toHaveAttribute('href', `/runs/${PREVIOUS_RUN}/tests/${PREVIOUS_TEST}`)
  expect(requestsTo(api, EVIDENCE_PATH)).toEqual([`GET ${EVIDENCE_PATH}`])

  accessRevoked = true
  await evidence.getByRole('button', { name: 'Refresh evidence' }).click()
  await expect(evidence.getByRole('alert')).toContainText('Unable to load triage evidence')
  await expect(evidence.getByRole('link', { name: 'Open result from build prior-87' })).toHaveCount(0)
  expect(requestsTo(api, EVIDENCE_PATH)).toHaveLength(2)
  assertHermetic(api, errors)
})

test('shows the current result when classification history is unavailable', async ({ page }) => {
  const handlers: ApiHandlers = [
    [EVIDENCE_PATH, () => ({ ...failure, history_status: 'unavailable', sources: [] })],
    ...TEST_CASE,
  ]
  const { api, errors } = await openRollout(page, TEST_CASE_PATH, { handlers, ready })
  const evidence = page.getByRole('region', { name: 'Triage evidence' })

  await page.getByRole('tab', { name: 'Triage evidence' }).click()
  await evidence.getByRole('button', { name: 'Review evidence' }).click()
  await expect(evidence.getByRole('status')).toContainText('Classification history is temporarily unavailable')
  await expect(evidence).toContainText('Build current-91 · failed')
  await expect(evidence.getByRole('link')).toHaveCount(0)
  assertHermetic(api, errors)
})

test('a viewer stays on History when requesting the restricted evidence tab', async ({ page }) => {
  const { api, errors } = await openRollout(page, TEST_CASE_PATH + '?tab=triage-evidence', {
    handlers: TEST_CASE, ready, user: VIEWER,
  })
  await expect(page.getByRole('tab', { name: 'History' })).toHaveAttribute('aria-selected', 'true')
  await expect(page.getByRole('tab', { name: 'Triage evidence' })).toHaveCount(0)
  await expect(page.getByRole('region', { name: 'Triage evidence' })).toHaveCount(0)
  expect(requestsTo(api, EVIDENCE_PATH)).toEqual([])
  assertHermetic(api, errors)
})

test('the run side panel keeps its host tab and loads evidence on request', async ({ page }) => {
  const world = runAnalysisWorld()
  const broken = world.tests.find((result) => result.status === 'BROKEN')
  if (!broken) throw new Error('A broken run result is required')
  const path = `/api/v1/analyze/${broken.id}/triage-evidence`
  const { api, errors } = await openRollout(page, `/runs/${RUN_ID}?tab=tests`, {
    handlers: [[path, () => ({ ...failure, run_id: RUN_ID, test_case_id: broken.id })], ...world.handlers],
    ready: (p) => p.locator('[data-primary] table'),
  })
  await page.locator(`[data-test-row="${broken.id}"]`).click()
  const pane = page.getByRole('complementary', { name: String(broken.test_name), exact: true })
  const evidence = pane.getByRole('region', { name: 'Triage evidence' })
  const hostUrl = page.url()
  await expect(evidence).toHaveCount(0)
  await pane.getByRole('tab', { name: 'Triage evidence' }).click()
  await expect(evidence.getByRole('button', { name: 'Review evidence' })).toBeVisible()
  expect(requestsTo(api, path)).toEqual([])
  await evidence.getByRole('button', { name: 'Review evidence' }).click()
  await expect(evidence).toContainText('Build current-91 · failed')
  expect(requestsTo(api, path)).toEqual([`GET ${path}`])
  await pane.getByRole('tab', { name: 'History' }).click()
  await expect(evidence).toHaveCount(0)
  await expect(page).toHaveURL(hostUrl)
  assertHermetic(api, errors)
})
