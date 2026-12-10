import useSWR from 'swr'
import {
  runCompareService,
  type RunCompareResponse,
} from '@/services/runCompareService'

export const RUN_COMPARE_REPORT_POLL_MS = 2_000

// SWR needs a fresh callback when data changes to start polling after a cache miss.
const reportPollInterval = (latest: RunCompareResponse | undefined) =>
  latest?.ai_report?.status === 'queued' ? RUN_COMPARE_REPORT_POLL_MS : 0

/**
 * SWR hook for the two-run compare endpoint. Returns ``null`` when
 * either side is missing so the caller can render an empty state
 * without firing an invalid request.
 */
export function useRunCompare(
  leftId: string | null,
  rightId: string | null,
  suiteName?: string | null,
) {
  const enabled = Boolean(leftId && rightId && leftId !== rightId)
  const { data, error, isLoading, mutate } = useSWR<RunCompareResponse>(
    enabled ? ['run-compare', leftId, rightId, suiteName || ''] : null,
    () => {
      if (!leftId || !rightId) {
        throw new Error('Left and right run IDs are required')
      }
      return runCompareService.compare(leftId, rightId, suiteName)
    },
    { revalidateOnFocus: false, refreshInterval: (latest) => reportPollInterval(latest) },
  )
  return {
    compare: data,
    isLoading,
    isError: !!error,
    error: error as unknown,
    refreshCompare: () => mutate(),
  }
}

export function useLatestSuiteCompare(suiteName: string | null, projectId?: string | null) {
  const enabled = Boolean(suiteName?.trim())
  const { data, error, isLoading, mutate } = useSWR<RunCompareResponse>(
    enabled ? ['run-compare-latest-suite', suiteName, projectId || ''] : null,
    () => {
      if (!suiteName) {
        throw new Error('Suite name is required')
      }
      return runCompareService.compareLatestSuite(suiteName.trim(), projectId)
    },
    { revalidateOnFocus: false, refreshInterval: (latest) => reportPollInterval(latest) },
  )
  return {
    compare: data,
    isLoading,
    isError: !!error,
    error: error as unknown,
    refreshCompare: () => mutate(),
  }
}

/**
 * Extract the backend's ``detail`` from an axios error, falling back to
 * the JS Error message, then a generic string. Centralised so both the
 * page and any future shared component render the same copy.
 */
export function extractCompareErrorMessage(err: unknown): string {
  const detail = (err as { response?: { data?: { detail?: unknown } } })
    ?.response?.data?.detail
  if (typeof detail === 'string' && detail.trim()) return detail
  if (err instanceof Error && err.message) return err.message
  return 'Could not load compare'
}
