import type {
  AdvisoryInsufficientReason,
  AdvisorySignal,
  AdvisorySignalKind,
  RunAdvisoryResponse,
} from '@/services/runAdvisoryService'

export const insufficientReasons: Record<AdvisoryInsufficientReason, string> = {
  baseline_required: 'Choose a different baseline run.',
  different_projects: 'Choose two runs from the same project.',
  branch_unknown: 'Both runs need a recorded branch.',
  branch_mismatch: 'Choose two runs from the same branch.',
  environment_unknown: 'Both runs need a recorded environment.',
  environment_mismatch: 'Choose two runs from the same environment.',
  run_incomplete: 'Both runs need completed ingestion and recorded test results.',
  baseline_order: 'Choose a baseline that finished before the target.',
  baseline_suite_missing: 'The baseline has no recorded results in this scope.',
  no_shared_suites: 'Whole-run comparisons require a suite observed in both runs.',
  missing_suite_identity: 'Some results have no recorded suite.',
  missing_test_identity: 'Some results lack a unique test identity.',
  unknown_test_status: 'Some results have an unknown execution status.',
  ci_lane_mismatch: 'Choose two runs from the same recorded CI lane.',
  row_count_mismatch: 'The retained results do not reconcile with the run totals.',
  target_suite_unverified: 'Baseline suites have no target results and the expected suite coverage could not be verified.',
  input_limit: 'This scope exceeds the advisory evidence limit. Choose builds with fewer recorded tests.',
}

export const dispositions = {
  investigate: 'Needs investigation',
  expected: 'Expected change',
  false_positive: 'False positive',
} as const

export type Disposition = keyof typeof dispositions

export const signalLabels: Record<AdvisorySignalKind, {
  label: string
  observed: string
  expected: string
  source: string
  reviewCheck: string
}> = {
  new_skip: {
    label: 'New skip',
    observed: 'A previously executed test reported a skip in the target.',
    expected: 'The test executes in the target or the reviewer confirms an intentional skip.',
    source: 'Target execution',
    reviewCheck: 'Check for an intentional skip or a changed test selector.',
  },
  missing_test: {
    label: 'Missing test result',
    observed: 'A baseline test has no target result in its baseline suite.',
    expected: 'The target reports the test or the reviewer confirms an intentional scope change.',
    source: 'Baseline execution',
    reviewCheck: 'Check for a rename, suite move, or change in sharding or test selection.',
  },
  missing_suite: {
    label: 'Missing suite results',
    observed: 'The target report has no results for a baseline suite.',
    expected: 'The target reports the suite or the reviewer confirms an intentional scope change.',
    source: 'Sample baseline execution',
    reviewCheck: 'Check whether the target was configured to run this suite.',
  },
  retry_to_pass: {
    label: 'Passed after a retry',
    observed: 'The target passed and the producer recorded retries with varying outcomes.',
    expected: 'The test passes consistently across attempts in the same environment.',
    source: 'Target execution',
    reviewCheck: 'Check producer retry details for an infrastructure issue or a missing attempt sequence.',
  },
  quarantine_approved: {
    label: 'Quarantine approved',
    observed: 'A quarantine approval was recorded between the two run finish times.',
    expected: 'The reviewer checks whether the recorded approval is relevant to these results.',
    source: 'Quarantine request',
    reviewCheck: 'Check which producer or test lane applies the quarantine.',
  },
  quarantine_released: {
    label: 'Quarantine released',
    observed: 'A release action was recorded between the two run finish times.',
    expected: 'The reviewer checks whether the recorded release is relevant to these results.',
    source: 'Quarantine audit record',
    reviewCheck: 'Check whether the release took effect in the target test lane.',
  },
  inventory_retired: {
    label: 'Confirmed inventory retirement',
    observed: 'A baseline test missing in the target has a confirmed catalog retirement in this interval.',
    expected: 'The reviewer confirms the retirement accounts for the missing result.',
    source: 'Catalog retirement audit record',
    reviewCheck: 'Check whether the test was restored or replaced after this retirement.',
  },
}

export function advisorySignalFacts(signal: AdvisorySignal): [string, string][] {
  const facts: [string, string][] = [[`${signalLabels[signal.kind].source} ID`, signal.source_id]]
  if (signal.baseline_status || signal.target_status) {
    facts.push([
      'Recorded result (baseline / target)',
      `${signal.baseline_status ?? 'absent'} / ${signal.target_status ?? 'absent'}`,
    ])
  }
  if (signal.observed_at) facts.push(['Recorded at', signal.observed_at])
  if (signal.retry_count !== null) facts.push(['Reported retries', String(signal.retry_count)])
  facts.push(['Affected tests', String(signal.affected_tests)])
  return facts
}

function fullCommit(value: string | null | undefined): value is string {
  return typeof value === 'string' && (value.length === 40 || value.length === 64) && !/[^0-9a-f]/.test(value)
}

export function advisoryBrief(
  evidence: RunAdvisoryResponse,
  signal: AdvisorySignal,
  disposition: Disposition,
): string {
  const { label, observed, expected, reviewCheck } = signalLabels[signal.kind]
  const { scope, denominators } = evidence
  if (evidence.state !== 'ready' || !scope.project_id || !scope.baseline_run_id || !denominators) return ''
  // Free-form producer metadata such as suite/test names, branch names and logs stays in the app.
  return [
    'TestLookup advisory evidence brief',
    'Signal - ' + label,
    'Reviewer disposition - ' + dispositions[disposition],
    'Project ID - ' + scope.project_id,
    'Comparison scope - ' + (scope.suite_name ? 'selected suite' : 'whole run'),
    'Baseline build run ID - ' + scope.baseline_run_id,
    'Target build run ID - ' + scope.target_run_id,
    ...(fullCommit(scope.baseline_commit_sha) ? ['Baseline commit SHA - ' + scope.baseline_commit_sha] : []),
    ...(fullCommit(scope.target_commit_sha) ? ['Target commit SHA - ' + scope.target_commit_sha] : []),
    'Recorded test counts (baseline / target / matched) - ' +
      [denominators.baseline_tests, denominators.target_tests, denominators.matched_tests].join(' / '),
    ...(signal.baseline_test_id ? ['Baseline test result ID - ' + signal.baseline_test_id] : []),
    ...(signal.target_test_id ? ['Target test result ID - ' + signal.target_test_id] : []),
    ...advisorySignalFacts(signal).map(([name, value]) => `${name} - ${value}`),
    'Observed - ' + observed,
    'Expected - ' + expected,
    'Review check - ' + reviewCheck,
  ].join('\n')
}
