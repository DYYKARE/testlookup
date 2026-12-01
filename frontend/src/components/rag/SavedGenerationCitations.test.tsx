import { fireEvent, render, screen } from '@testing-library/react'
import { SWRConfig } from 'swr'
import { describe, expect, it, vi } from 'vitest'

import { ragService } from '@/services/ragGenerationService'
import SavedGenerationCitations from './SavedGenerationCitations'

vi.mock('@/services/ragGenerationService', () => ({
  ragService: { getCaseCitations: vi.fn() },
}))

describe('SavedGenerationCitations', () => {
  it('loads persisted evidence on demand and identifies stale evidence', async () => {
    vi.mocked(ragService.getCaseCitations).mockResolvedValueOnce([{
      source_id: 'source-1',
      chunk_vector_id: 'chunk-1',
      section_heading: 'Checkout',
      chunk_text_preview: 'The discount can be applied once.',
      relevance_score: 0.9,
      is_stale: true,
    }])
    render(
      <SWRConfig value={{ provider: () => new Map() }}>
        <SavedGenerationCitations caseId="case-1" />
      </SWRConfig>,
    )

    expect(ragService.getCaseCitations).not.toHaveBeenCalled()
    fireEvent.click(screen.getByRole('button', { name: 'Saved citations' }))
    expect(await screen.findByText('The discount can be applied once.')).toBeVisible()
    expect(screen.getByText('Source evidence is stale. Recheck before review.')).toBeVisible()
    expect(screen.getByText(/excerpts were saved at generation time/)).toBeVisible()
    expect(ragService.getCaseCitations).toHaveBeenCalledWith('case-1')
  })
})
