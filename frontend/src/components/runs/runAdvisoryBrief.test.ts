import { expect, test } from 'vitest'
import { advisoryBrief } from './runAdvisoryBrief'
import type { AdvisorySignal, RunAdvisoryResponse } from '@/services/runAdvisoryService'

const signal: AdvisorySignal = {
  kind: 'new_skip',
  suite_name: 'internal suite',
  baseline_test_id: 'before-evidence',
  target_test_id: 'after-evidence',
  baseline_status: 'PASSED',
  target_status: 'SKIPPED',
  source_id: 'after-evidence',
  observed_at: null,
  affected_tests: 1,
  retry_count: null,
}

const evidence: RunAdvisoryResponse = {
  state: 'ready',
  scope: {
    baseline_run_id: 'before-build',
    target_run_id: 'after-build',
    project_id: 'project-id',
    suite_name: 'internal suite',
    branch: 'internal branch',
    environment: 'internal environment',
  },
  reason: null,
  denominators: { baseline_tests: 20, target_tests: 19, matched_tests: 19 },
  signals: [signal],
  total_signals: 1,
}

test('exports the reviewed disposition and typed evidence with producer metadata excluded', () => {
  const brief = advisoryBrief(evidence, signal, 'false_positive')
  expect(brief).toContain('False positive')
  expect(brief).toContain('after-build')
  expect(brief).toContain('before-evidence')
  expect(brief).toContain('20 / 19 / 19')
  expect(brief).toContain('PASSED / SKIPPED')
  expect(brief).toContain('Observed')
  expect(brief).toContain('Expected')
  expect(brief).toContain('Review check - Check for an intentional skip or a changed test selector.')
  expect(brief).not.toContain('internal')
})

test('requires denominators and real scope for an export', () => {
  expect(advisoryBrief({ ...evidence, denominators: null }, signal, 'investigate')).toBe('')
  expect(advisoryBrief({
    ...evidence, scope: { ...evidence.scope, project_id: null },
  }, signal, 'investigate')).toBe('')
  expect(advisoryBrief({ ...evidence, state: 'insufficient' }, signal, 'investigate')).toBe('')
})

test('exports a full commit SHA and omits free-form producer build references', () => {
  const commit = 'ab'.repeat(20)
  const brief = advisoryBrief({
    ...evidence,
    scope: {
      ...evidence.scope,
      baseline_commit_sha: commit,
      target_commit_sha: `${'c'.repeat(39)}\n`,
    },
  }, signal, 'investigate')
  expect(brief).toContain(`Baseline commit SHA - ${commit}`)
  expect(brief).not.toContain('Target commit SHA')
})
