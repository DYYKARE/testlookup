import { getData } from './http'

export type AdvisorySignalKind =
  | 'new_skip'
  | 'missing_test'
  | 'missing_suite'
  | 'retry_to_pass'
  | 'quarantine_approved'
  | 'quarantine_released'
  | 'inventory_retired'

export type AdvisoryInsufficientReason =
  | 'baseline_required'
  | 'different_projects'
  | 'branch_unknown'
  | 'branch_mismatch'
  | 'environment_unknown'
  | 'environment_mismatch'
  | 'run_incomplete'
  | 'baseline_order'
  | 'baseline_suite_missing'
  | 'no_shared_suites'
  | 'missing_suite_identity'
  | 'missing_test_identity'
  | 'unknown_test_status'
  | 'input_limit'
  | 'ci_lane_mismatch'
  | 'row_count_mismatch'
  | 'target_suite_unverified'

type AdvisoryStatus = 'PASSED' | 'FAILED' | 'BROKEN' | 'SKIPPED'

export interface AdvisorySignal {
  kind: AdvisorySignalKind
  suite_name: string
  baseline_test_id: string | null
  target_test_id: string | null
  baseline_status: AdvisoryStatus | null
  target_status: AdvisoryStatus | null
  source_id: string
  observed_at: string | null
  affected_tests: number
  retry_count: number | null
}

export interface RunAdvisoryResponse {
  state: 'ready' | 'no_signals' | 'insufficient'
  scope: {
    baseline_run_id: string | null
    target_run_id: string
    baseline_commit_sha?: string | null
    target_commit_sha?: string | null
    project_id: string | null
    suite_name: string | null
    branch: string | null
    environment: string | null
  }
  reason: AdvisoryInsufficientReason | null
  denominators: { baseline_tests: number; target_tests: number; matched_tests: number } | null
  signals: AdvisorySignal[]
  total_signals: number
}

export function getRunAdvisory(
  left: string,
  right: string,
  suiteName: string | null | undefined,
  signal: AbortSignal,
) {
  return getData<RunAdvisoryResponse>('/api/v1/runs/compare/advisory', {
    params: { left, right, ...(suiteName ? { suite_name: suiteName } : {}) },
    signal,
  })
}
