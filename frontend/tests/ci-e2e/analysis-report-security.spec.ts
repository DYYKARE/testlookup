/**
 * The standalone analysis report is opened from disk, as downloaded and
 * emailed copies are.  Its CSP must still permit the fixed section toggle,
 * while renderer-rejected Jira destinations remain plain, inert text.
 */
import { expect, test } from '@playwright/test'
import { fileURLToPath, pathToFileURL } from 'node:url'

const FIXTURE_PATH = fileURLToPath(
  new URL('../fixtures/analysis-report-security.html', import.meta.url),
)
const FIXTURE_URL = pathToFileURL(FIXTURE_PATH).href

test('local analysis report keeps controls and inert off-origin Jira text', async ({ page }) => {
  const externalRequests: string[] = []
  page.on('request', (request) => {
    if (!request.url().startsWith('file:')) externalRequests.push(request.url())
  })

  await page.goto(FIXTURE_URL)

  const section = page.locator('.section-body')
  await expect(section).toBeVisible()
  await page.getByRole('heading', { name: 'Open defects' }).click()
  await expect(section).toBeHidden()
  await page.getByRole('heading', { name: 'Open defects' }).click()
  await expect(section).toBeVisible()

  await expect(page.locator('[data-configured-link]')).toHaveAttribute(
    'href',
    'https://jira.example.test:8443/products/jira/browse/ABC-123',
  )
  const offOrigin = page.locator('[data-off-origin-link]')
  await expect(offOrigin).toHaveText('ABC-999')
  await expect(offOrigin).not.toHaveAttribute('href', /.+/)
  await offOrigin.click()

  expect(page.url()).toBe(FIXTURE_URL)
  expect(externalRequests).toEqual([])
})
