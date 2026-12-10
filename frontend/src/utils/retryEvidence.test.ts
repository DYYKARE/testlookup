import { describe, expect, it } from 'vitest'

import { retryAttempts, wasRetried } from './retryEvidence'

// One meaning of "attempt" for run detail, test detail and the history timeline.
describe('retryAttempts and wasRetried', () => {
  it('counts a first-time pass as one attempt', () => {
    expect(retryAttempts({ retry_count: 0, is_flaky_run: false })).toBe(1)
    expect(wasRetried({ retry_count: 0, is_flaky_run: false })).toBe(false)
  })

  it('counts retries plus the first attempt', () => {
    expect(retryAttempts({ retry_count: 2 })).toBe(3)
    expect(wasRetried({ retry_count: 2 })).toBe(true)
  })

  it('reads a flaky flag without a count as at least one retry', () => {
    expect(retryAttempts({ retry_count: null, is_flaky_run: true })).toBe(2)
    expect(wasRetried({ retry_count: null, is_flaky_run: true })).toBe(true)
  })

  it.each([
    ['null fields', { retry_count: null, is_flaky_run: null }],
    ['missing fields', {}],
  ])('treats %s as one attempt, not retried', (_name, evidence) => {
    expect(retryAttempts(evidence)).toBe(1)
    expect(wasRetried(evidence)).toBe(false)
  })
})
