import { expect, test } from '@playwright/test'
import { assertHermetic, networkQuiet, openRollout, requestsTo } from '../lib/rollout'
import { respond, type ApiHandlers } from '../lib/production-pages'
import { RUN_COMPARE, RUN_COMPARE_PAGE } from '../visual/production/fixtures-ai-history'
import { VIEWER } from '../visual/production/fixtures-releases'

const PATH = '/runs/compare?mode=latest&suite=Auth'
const LATEST = '/api/v1/runs/compare/latest'
const ADVISORY = '/api/v1/runs/compare/advisory'
const BASELINE_COMMIT = 'a'.repeat(40)
const TARGET_COMMIT = 'b'.repeat(40)

const response = {
  state: 'ready',
  reason: null,
  scope: {
    project_id: RUN_COMPARE.right.project_id,
    baseline_run_id: RUN_COMPARE.left.id,
    target_run_id: RUN_COMPARE.right.id,
    baseline_commit_sha: BASELINE_COMMIT,
    target_commit_sha: TARGET_COMMIT,
    suite_name: 'Auth',
    branch: 'producer-branch',
    environment: 'producer-environment',
  },
  denominators: { baseline_tests: 42, target_tests: 41, matched_tests: 41 },
  signals: [{
    kind: 'new_skip',
    suite_name: 'producer-controlled suite title',
    source_id: '10000000-0000-4000-8000-000000000001',
    target_test_id: '10000000-0000-4000-8000-000000000001',
    baseline_test_id: '30000000-0000-4000-8000-000000000002',
    baseline_status: 'PASSED',
    target_status: 'SKIPPED',
    observed_at: null,
    affected_tests: 1,
    retry_count: null,
  }],
  total_signals: 1,
}

const baseCompare: ApiHandlers = [
  [LATEST, () => ({ ...RUN_COMPARE, ai_report: null, selection: { ...RUN_COMPARE.selection, mode: 'latest' } })],
  ...RUN_COMPARE_PAGE,
]

test('a reader opens source evidence, reviews one signal and copies an authorized sanitized brief', async ({ page, context }) => {
  await context.grantPermissions(['clipboard-read', 'clipboard-write'])
  const { api, errors } = await openRollout(page, PATH, {
    handlers: [[ADVISORY, () => response], ...baseCompare],
    user: VIEWER,
    ready: (readyPage) => readyPage.getByRole('button', { name: 'Load advisory evidence' }),
  })
  expect(requestsTo(api, ADVISORY)).toHaveLength(0)
  await page.getByRole('button', { name: 'Load advisory evidence' }).click()
  await expect(page.getByText('42 baseline tests, 41 target tests, 41 matched.')).toBeVisible()
  await page.getByRole('button', { name: /^New skip/ }).click()
  await expect(page.getByText('Recorded result (baseline / target)', { exact: true })).toBeVisible()
  await expect(page.getByText('PASSED / SKIPPED', { exact: true })).toBeVisible()
  await expect(page.getByText('Review check', { exact: true })).toBeVisible()
  await expect(page.getByRole('link', { name: 'Open target result' })).toHaveAttribute(
    'href', `/runs/${RUN_COMPARE.right.id}/tests/${response.signals[0].target_test_id}`,
  )
  await expect(page.getByRole('button', { name: 'Copy evidence brief' })).toBeDisabled()
  await page.getByLabel('Reviewer disposition').selectOption('investigate')
  const preview = page.getByLabel('Evidence brief preview')
  await expect(preview).toContainText(RUN_COMPARE.left.id)
  await expect(preview).toContainText('Needs investigation')
  await expect(preview).toContainText(`Baseline commit SHA - ${BASELINE_COMMIT}`)
  await expect(preview).toContainText(`Target commit SHA - ${TARGET_COMMIT}`)
  await expect(preview).not.toContainText('producer-')
  await page.getByRole('button', { name: 'Copy evidence brief' }).click()
  await expect(page.getByText('Evidence brief copied.')).toBeVisible()
  const clipboard = await page.evaluate(() => navigator.clipboard.readText())
  expect(clipboard).toContain(response.signals[0].target_test_id)
  expect(clipboard).toContain(`Baseline commit SHA - ${BASELINE_COMMIT}`)
  expect(clipboard).toContain(`Target commit SHA - ${TARGET_COMMIT}`)
  expect(clipboard).not.toContain('producer-')
  await networkQuiet(page, api)
  expect(requestsTo(api, ADVISORY)).toHaveLength(2)
  assertHermetic(api, errors)
})

test('an incompatible comparison shows insufficient evidence and cannot be exported', async ({ page }) => {
  const handlers: ApiHandlers = [
    [ADVISORY, () => ({
      ...response, state: 'insufficient', reason: 'environment_mismatch', signals: [],
      denominators: null, total_signals: 0,
    })],
    ...baseCompare,
  ]
  const { api, errors } = await openRollout(page, PATH, {
    handlers, user: VIEWER,
    ready: (readyPage) => readyPage.getByRole('button', { name: 'Load advisory evidence' }),
  })
  await page.getByRole('button', { name: 'Load advisory evidence' }).click()
  await expect(page.getByText('Insufficient evidence. Choose two runs from the same environment.')).toBeVisible()
  await expect(page.getByRole('button', { name: 'Copy evidence brief' })).toHaveCount(0)
  await networkQuiet(page, api)
  assertHermetic(api, errors)
})


test('copy checks authorization again and clears the preview when access is revoked', async ({ page, context }) => {
  await context.grantPermissions(['clipboard-read', 'clipboard-write'])
  let authorized = true
  const handlers: ApiHandlers = [
    [ADVISORY, () => authorized ? response : respond(403, { detail: 'Forbidden' })],
    ...baseCompare,
  ]
  const { api, errors } = await openRollout(page, PATH, {
    handlers, user: VIEWER,
    ready: (readyPage) => readyPage.getByRole('button', { name: 'Load advisory evidence' }),
  })
  await page.evaluate(() => navigator.clipboard.writeText('original clipboard'))
  await page.getByRole('button', { name: 'Load advisory evidence' }).click()
  await page.getByRole('button', { name: /^New skip/ }).click()
  await page.getByLabel('Reviewer disposition').selectOption('investigate')
  await expect(page.getByLabel('Evidence brief preview')).toBeVisible()
  authorized = false
  await page.getByRole('button', { name: 'Copy evidence brief' }).click()
  await expect(page.getByText('Advisory evidence is unavailable. Check access or try again.')).toBeVisible()
  await expect(page.getByLabel('Evidence brief preview')).toHaveCount(0)
  expect(await page.evaluate(() => navigator.clipboard.readText())).toBe('original clipboard')
  await networkQuiet(page, api)
  expect(requestsTo(api, ADVISORY)).toHaveLength(2)
  assertHermetic(api, errors)
})

test('updated evidence requires fresh review before it can replace the clipboard', async ({ page, context }) => {
  await context.grantPermissions(['clipboard-read', 'clipboard-write'])
  let current = response
  const { api, errors } = await openRollout(page, PATH, {
    handlers: [[ADVISORY, () => current], ...baseCompare],
    user: VIEWER,
    ready: (readyPage) => readyPage.getByRole('button', { name: 'Load advisory evidence' }),
  })
  await page.evaluate(() => navigator.clipboard.writeText('existing clipboard'))
  await page.getByRole('button', { name: 'Load advisory evidence' }).click()
  const signal = page.getByRole('button', { name: /^New skip/ })
  const copy = page.getByRole('button', { name: 'Copy evidence brief' })
  const disposition = page.getByLabel('Reviewer disposition')
  const preview = page.getByLabel('Evidence brief preview')
  await signal.click()
  await disposition.selectOption('investigate')
  await expect(preview).toContainText('42 / 41 / 41')

  current = { ...response, denominators: { ...response.denominators, baseline_tests: 43 } }
  await copy.click()
  await expect(page.getByText('Evidence changed. Review it again before copying.')).toBeVisible()
  await expect(page.getByText('43 baseline tests, 41 target tests, 41 matched.')).toBeVisible()
  await expect(preview).toHaveCount(0)
  expect(await page.evaluate(() => navigator.clipboard.readText())).toBe('existing clipboard')

  await signal.click()
  await expect(disposition).toHaveValue('')
  await expect(copy).toBeDisabled()
  await disposition.selectOption('expected')
  await expect(preview).toContainText('43 / 41 / 41')
  await copy.click()
  await expect(page.getByText('Evidence brief copied.')).toBeVisible()
  const clipboard = await page.evaluate(() => navigator.clipboard.readText())
  expect(clipboard).toContain('43 / 41 / 41')
  expect(clipboard).toContain('Expected change')
  expect(clipboard).not.toContain('Needs investigation')
  expect(requestsTo(api, ADVISORY)).toHaveLength(3)
  await networkQuiet(page, api)
  assertHermetic(api, errors)
})

test('the Runs guide has a direct anchor for advisory evidence', async ({ page }) => {
  const { api, errors } = await openRollout(page, '/docs/runs#advisory-test-evidence', {
    handlers: baseCompare,
    user: VIEWER,
    ready: (readyPage) => readyPage.getByRole('heading', { name: 'Advisory test evidence' }),
  })
  await expect(page.locator('#advisory-test-evidence')).toHaveText('Advisory test evidence')
  await networkQuiet(page, api)
  assertHermetic(api, errors)
})
