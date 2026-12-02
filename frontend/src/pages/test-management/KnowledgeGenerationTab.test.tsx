import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { describe, expect, it, vi } from 'vitest'

import KnowledgeGenerationTab from './KnowledgeGenerationTab'
import { ragService } from '@/services/ragGenerationService'
import type { RagRetrieveResponse } from '@/types/rag-generation'
import { PANEL_TITLE_CLASS } from '@/components/ui/PanelHeader'

const state = { activeProjectId: 'project-a' }

vi.mock('@/store/projectStore', () => ({
  ALL_PROJECTS_ID: '__ALL__',
  useProjectStore: (selector: (value: typeof state) => unknown) => selector(state),
}))
vi.mock('@/hooks/useGenerationBatch', () => ({
  useRagStatus: () => ({ data: { enabled: true } }),
  useKnowledgeSources: () => ({
    data: { items: [{ id: 'source-a', title: 'Source A' }] }, isLoading: false,
  }),
}))
vi.mock('@/components/rag/KnowledgeSourcePicker', () => ({
  default: ({ selectedIds, onToggle, disabled }: { selectedIds: string[]; onToggle: (id: string) => void; disabled?: boolean }) => (
    <button disabled={disabled} onClick={() => onToggle('source-a')}>Selected {selectedIds.length}</button>
  ),
}))
vi.mock('@/components/rag/GenerationReviewPanel', () => ({ default: () => <div>review result</div> }))
vi.mock('@/services/ragGenerationService', () => ({
  ragService: { syncSource: vi.fn(), retrieve: vi.fn(), generate: vi.fn() },
}))
vi.mock('react-hot-toast', () => ({ default: { success: vi.fn(), error: vi.fn() } }))

describe('KnowledgeGenerationTab project isolation', () => {
  it('clears prompt and source selection when the active project changes', async () => {
    state.activeProjectId = 'project-a'
    const view = render(<MemoryRouter><KnowledgeGenerationTab /></MemoryRouter>)
    const prompt = screen.getByPlaceholderText(/Describe what test cases/) as HTMLTextAreaElement
    fireEvent.change(prompt, { target: { value: 'Project A secret prompt' } })
    fireEvent.click(screen.getByRole('button', { name: 'Selected 0' }))
    expect(prompt.value).toBe('Project A secret prompt')
    expect(screen.getByRole('button', { name: 'Selected 1' })).toBeInTheDocument()

    state.activeProjectId = 'project-b'
    view.rerender(<MemoryRouter><KnowledgeGenerationTab /></MemoryRouter>)
    await waitFor(() => {
      expect((screen.getByPlaceholderText(/Describe what test cases/) as HTMLTextAreaElement).value).toBe('')
      expect(screen.getByRole('button', { name: 'Selected 0' })).toBeInTheDocument()
    })
  })
})

describe('KnowledgeGenerationTab heading roles (W40 F-1)', () => {
  it('each card heading reads the panel-title role, and its card spaces with flex gap (a space-y gap loses to m-0)', () => {
    state.activeProjectId = 'project-a'
    render(<MemoryRouter><KnowledgeGenerationTab /></MemoryRouter>)
    for (const name of ['Knowledge Sources', 'Generation Prompt']) {
      const heading = screen.getByRole('heading', { level: 3, name })
      expect(heading.className).toBe(PANEL_TITLE_CLASS)
      // Tailwind v4: `space-y-*` reaches the children through a zero-specificity :where(), so the title's `m-0`
      // would zero the gap under it; the card spaces its children with `gap-*` instead.
      const card = heading.parentElement as HTMLElement
      expect(card.className.split(/\s+/)).toEqual(expect.arrayContaining(['card', 'flex', 'flex-col']))
      expect(card.className).not.toMatch(/\bspace-y-/)
    }
  })
})


describe('KnowledgeGenerationTab evidence is bound to submitted inputs', () => {
  it('locks inputs while retrieving and clears the previous evidence on edit', async () => {
    state.activeProjectId = 'project-a'
    let complete: (value: RagRetrieveResponse) => void = () => {}
    vi.mocked(ragService.retrieve).mockReturnValueOnce(new Promise(resolve => { complete = resolve }))
    render(<MemoryRouter><KnowledgeGenerationTab /></MemoryRouter>)

    const prompt = screen.getByPlaceholderText(/Describe what test cases/)
    fireEvent.change(prompt, { target: { value: 'First requirement' } })
    fireEvent.click(screen.getByRole('button', { name: 'Selected 0' }))
    fireEvent.click(screen.getByRole('button', { name: 'Preview Evidence' }))

    expect(prompt).toBeDisabled()
    expect(screen.getByRole('button', { name: 'Selected 1' })).toBeDisabled()
    complete({ total: 1, chunks: [{
      vector_id: 'vec-a',
      source_id: 'source-a',
      source_title: 'Stored source',
      section_heading: null,
      chunk_text: 'Evidence for the first requirement',
      relevance_score: 0.9,
      requirement_id: null,
    }] })

    expect(await screen.findByText('Evidence for the first requirement')).toBeVisible()
    expect(prompt).toBeEnabled()
    fireEvent.change(prompt, { target: { value: 'Second requirement' } })
    expect(screen.queryByText('Evidence for the first requirement')).not.toBeInTheDocument()
  })

  it('renders an explicit source refusal and clears it when the selection changes', async () => {
    state.activeProjectId = 'project-a'
    vi.mocked(ragService.generate).mockRejectedValueOnce({
      response: { data: { detail: 'A selected source is unavailable' } },
    })
    render(<MemoryRouter><KnowledgeGenerationTab /></MemoryRouter>)

    fireEvent.click(screen.getByRole('button', { name: 'Selected 0' }))
    fireEvent.click(screen.getByRole('button', { name: 'Generate Test Cases' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('A selected source is unavailable')
    fireEvent.click(screen.getByRole('button', { name: 'Selected 1' }))
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
  })
})
