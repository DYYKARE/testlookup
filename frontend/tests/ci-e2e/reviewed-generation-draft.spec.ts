/** AI-S09–AI-S12 browser contract with deterministic generation and stored evidence fixtures. */
import { expect, test, type Page } from '@playwright/test'
import { respond, type ApiHandlers } from '../lib/production-pages'
import { assertHermetic, openRollout, requestsTo } from '../lib/rollout'
import { PROJECT_ID } from '../visual/production/fixtures'
import { RAG_ANSWER, RAG_SOURCE, testLibraryWorld, tmCaseId } from '../visual/production/fixtures-in-page-b'

const apiRoot = '/api/v1/test-management'
const caseId = tmCaseId(1)
const caseTitle = RAG_ANSWER.test_cases[0].title
const citationsPath = `${apiRoot}/cases/${caseId}/citations`
const ready = (page: Page) => page.getByRole('heading', { name: 'Test Case Management', level: 1 })

test('a grounded case remains Draft after acceptance and its saved evidence can be reopened', async ({ page }) => {
  const world = testLibraryWorld()
  const listHandler = world.handlers.find(([path, , method]) => path === `${apiRoot}/cases` && method !== 'POST')![1]
  const acceptPath = `${apiRoot}/batches/${RAG_ANSWER.batch_id}/cases/${caseId}/accept`
  let accepted = false
  const generationRequests: unknown[] = []
  const handlers: ApiHandlers = [
    [`${apiRoot}/cases/rag-generate`, request => {
      generationRequests.push(request.route.request().postDataJSON())
      return { ...RAG_ANSWER, created_ids: [caseId, RAG_ANSWER.created_ids[1]] }
    }, 'POST'],
    [acceptPath, () => {
      accepted = true
      return { id: caseId, title: caseTitle, status: 'draft' }
    }, 'POST'],
    [`${apiRoot}/cases`, async request => {
      const answer = await listHandler(request) as { items: Record<string, unknown>[] }
      if (!accepted) return answer
      return {
        ...answer,
        items: answer.items.map(row => row.id === caseId
          ? { ...row, title: caseTitle, status: 'draft', ai_generated: true }
          : row),
      }
    }],
    [citationsPath, () => [{
      source_id: RAG_SOURCE.id,
      chunk_vector_id: 'checkout-coupon-v1',
      section_heading: 'Coupon requirements',
      chunk_text_preview: 'The discount must survive a page refresh.',
      relevance_score: 0.95,
      is_stale: true,
    }]],
    ...world.handlers,
  ]
  const { api, errors } = await openRollout(page, '/test-management?tab=knowledge', { handlers, ready })
  await page.getByText(RAG_SOURCE.title, { exact: true }).click()
  await page.getByPlaceholder(/^Describe what test cases to generate/).fill('Checkout coupons')
  await page.getByRole('button', { name: 'Generate Test Cases' }).click()
  await expect(page.getByRole('heading', { name: caseTitle })).toBeVisible()
  expect(generationRequests).toEqual([{
    project_id: PROJECT_ID,
    prompt_text: 'Checkout coupons',
    source_ids: [RAG_SOURCE.id],
    persist: true,
  }])
  await page.getByText('Steps and expected results').click()
  await expect(page.getByText('Discount shown')).toBeVisible()
  await page.getByRole('button', { name: 'Accept draft' }).first().click()
  await expect(page.getByText('Accepted as draft')).toBeVisible()
  await page.getByRole('link', { name: `Open draft: ${caseTitle}` }).click()
  await expect(page).toHaveURL(new RegExp(`[?&]case=${caseId}`))
  await expect(page.locator('[data-case-panel]').getByRole('heading', { name: caseTitle })).toBeVisible()
  expect(requestsTo(api, citationsPath)).toEqual([])
  await page.reload()
  await page.getByRole('button', { name: 'Saved citations' }).click()
  await expect(page.getByText('The discount must survive a page refresh.')).toBeVisible()
  await expect(page.getByText('Source evidence is stale. Recheck before review.')).toBeVisible()
  expect(requestsTo(api, acceptPath)).toHaveLength(1)
  expect(api.seen.filter(line => line.startsWith('POST ') && line.endsWith('/transition'))).toEqual([])
  assertHermetic(api, errors)
})

test('an empty evidence preview and an unavailable selected source stay visible in place', async ({ page }) => {
  const world = testLibraryWorld()
  const handlers: ApiHandlers = [
    [`${apiRoot}/cases/rag-retrieve`, () => ({ chunks: [], total: 0 }), 'POST'],
    [`${apiRoot}/cases/rag-generate`, () => respond(404, {
      detail: 'One or more selected knowledge sources are not available in this project',
    }), 'POST'],
    ...world.handlers,
  ]
  const { api, errors } = await openRollout(page, '/test-management?tab=knowledge', { handlers, ready })
  await page.getByText(RAG_SOURCE.title, { exact: true }).click()
  await page.getByRole('button', { name: 'Preview Evidence' }).click()
  await expect(page.getByText(/No usable evidence was retrieved/)).toBeVisible()
  await page.getByRole('button', { name: 'Generate Test Cases' }).click()
  await expect(page.getByRole('alert')).toContainText('selected knowledge sources are not available')
  await expect(page.getByText(/No usable evidence was retrieved/)).toHaveCount(0)
  await expect(page.getByRole('button', { name: 'Accept draft' })).toHaveCount(0)
  assertHermetic(api, errors)
})
