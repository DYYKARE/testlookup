import { beforeEach, describe, expect, it, vi } from 'vitest'

const http = vi.hoisted(() => ({ getData: vi.fn(), postData: vi.fn() }))

vi.mock('./http', () => http)

describe('runCompareService report generation', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    http.getData.mockResolvedValue({ ai_report: null })
    http.postData.mockResolvedValue({ ai_report: { status: 'queued' } })
  })

  it('uses GET for opening a comparison', async () => {
    const { runCompareService } = await import('./runCompareService')

    await runCompareService.compare('left-run', 'right-run', 'Auth')

    expect(http.getData).toHaveBeenCalledWith('/api/v1/runs/compare', {
      params: { left: 'left-run', right: 'right-run', suite_name: 'Auth' },
    })
    expect(http.postData).not.toHaveBeenCalled()
  })

  it('uses the explicit POST only when generation is requested', async () => {
    const { runCompareService } = await import('./runCompareService')

    await runCompareService.generateReport('left-run', 'right-run', 'Auth')

    expect(http.postData).toHaveBeenCalledWith('/api/v1/runs/compare/report', undefined, {
      params: { left: 'left-run', right: 'right-run', suite_name: 'Auth' },
    })
  })
})
