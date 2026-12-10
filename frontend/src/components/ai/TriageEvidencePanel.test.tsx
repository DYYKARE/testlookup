import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import TriageEvidencePanel from './TriageEvidencePanel'
import type { TriageEvidence } from '@/types/ai'

const { fetchEvidence } = vi.hoisted(() => ({ fetchEvidence: vi.fn() }))
vi.mock('@/services/aiService', () => ({ aiService: { getTriageEvidence: fetchEvidence } }))

const current: TriageEvidence = {
  run_id: 'run-1',
  test_case_id: 'test-1',
  build_number: '101',
  status: 'FAILED',
  current_category: 'PRODUCT_BUG',
  classification_source: null,
  history_status: 'insufficient',
  sources: [],
}

describe('TriageEvidencePanel', () => {
  beforeEach(() => {
    fetchEvidence.mockReset()
  })

  it('reads evidence only on request and preserves unknown classification provenance', async () => {
    fetchEvidence.mockResolvedValue(current)
    render(<TriageEvidencePanel testCaseId={current.test_case_id} />, { wrapper: MemoryRouter })

    expect(fetchEvidence).not.toHaveBeenCalled()
    fireEvent.click(screen.getByRole('button', { name: 'Review evidence' }))

    expect(await screen.findByText('Recorded classification: product bug (source unknown)')).toBeVisible()
    expect(screen.getByRole('status')).toHaveTextContent('No retained classification history')
    expect(fetchEvidence).toHaveBeenCalledTimes(1)
  })

  it('keeps the evidence already loaded when a refresh fails for an outage', async () => {
    fetchEvidence.mockResolvedValueOnce(current)
    render(<TriageEvidencePanel testCaseId={current.test_case_id} />, { wrapper: MemoryRouter })
    fireEvent.click(screen.getByRole('button', { name: 'Review evidence' }))
    expect(await screen.findByText('Recorded classification: product bug (source unknown)')).toBeVisible()

    fetchEvidence.mockRejectedValueOnce({ response: { status: 503 } })
    fireEvent.click(screen.getByRole('button', { name: 'Refresh evidence' }))

    expect(await screen.findByRole('alert')).toHaveTextContent('Unable to refresh triage evidence. Showing the evidence loaded at')
    expect(screen.getByText('Recorded classification: product bug (source unknown)')).toBeVisible()
    expect(screen.getByText('Build 101 · failed')).toBeVisible()

    // The next successful read replaces it and clears the notice.
    fetchEvidence.mockResolvedValueOnce({ ...current, build_number: '102' })
    fireEvent.click(screen.getByRole('button', { name: 'Refresh evidence' }))
    expect(await screen.findByText('Build 102 · failed')).toBeVisible()
    expect(screen.queryByRole('alert')).toBeNull()
  })

  it.each([401, 403, 404])('removes loaded evidence when a refresh is refused with %i', async (status) => {
    fetchEvidence.mockResolvedValueOnce(current)
    render(<TriageEvidencePanel testCaseId={current.test_case_id} />, { wrapper: MemoryRouter })
    fireEvent.click(screen.getByRole('button', { name: 'Review evidence' }))
    expect(await screen.findByText('Build 101 · failed')).toBeVisible()

    fetchEvidence.mockRejectedValueOnce({ response: { status } })
    fireEvent.click(screen.getByRole('button', { name: 'Refresh evidence' }))

    expect(await screen.findByRole('alert')).toHaveTextContent('Unable to load triage evidence. Review the current test result or try again.')
    expect(screen.queryByText('Build 101 · failed')).toBeNull()
    expect(screen.queryByText('Recorded classification: product bug (source unknown)')).toBeNull()
  })

  it('cancels the pending evidence read when leaving the test', async () => {
    fetchEvidence.mockImplementation((_testCaseId: string, signal: AbortSignal) => new Promise((_, reject) => {
      signal.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')), { once: true })
    }))
    const { unmount } = render(<TriageEvidencePanel testCaseId={current.test_case_id} />, { wrapper: MemoryRouter })
    fireEvent.click(screen.getByRole('button', { name: 'Review evidence' }))

    await waitFor(() => expect(fetchEvidence).toHaveBeenCalledTimes(1))
    const signal = fetchEvidence.mock.calls[0][1] as AbortSignal
    expect(screen.getByRole('button', { name: 'Loading evidence…' })).toBeDisabled()
    expect(signal.aborted).toBe(false)
    unmount()
    expect(signal.aborted).toBe(true)
  })
})
