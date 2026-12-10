/**
 * MySessionsCard: the caller's sign-in sessions, listed on request and ended one at a time.
 */
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import MySessionsCard from './MySessionsCard'
import {
  deviceLabel,
  SESSIONS_LOAD_FAILED,
  SESSIONS_NONE,
  SESSIONS_SHOW,
  type SignInSession,
} from './mySessionsModel'
import { api } from '@/services/api'

vi.mock('@/services/api', () => ({ api: { get: vi.fn(), delete: vi.fn() } }))
vi.mock('react-hot-toast', () => ({ default: { success: vi.fn(), error: vi.fn() } }))

const LAPTOP: SignInSession = {
  id: '11111111-1111-4111-8111-111111111111',
  started_at: '2026-12-01T09:00:00Z',
  last_used_at: '2026-12-10T08:30:00Z',
  expires_at: '2026-12-17T08:30:00Z',
  client_address: '203.0.113.7',
  user_agent: 'Laptop/1.0',
}
const PHONE: SignInSession = { ...LAPTOP, id: '22222222-2222-4222-8222-222222222222', user_agent: 'Phone/2.0', client_address: null }

describe('MySessionsCard', () => {
  beforeEach(() => {
    vi.mocked(api.get).mockReset()
    vi.mocked(api.delete).mockReset()
  })

  it('asks the server for nothing until the reader asks', () => {
    render(<MySessionsCard />)
    expect(screen.getByRole('button', { name: SESSIONS_SHOW })).toBeInTheDocument()
    expect(api.get).not.toHaveBeenCalled()
  })

  it('lists each session with its device and address', async () => {
    vi.mocked(api.get).mockResolvedValue({ data: [LAPTOP, PHONE] })
    render(<MySessionsCard />)
    fireEvent.click(screen.getByRole('button', { name: SESSIONS_SHOW }))

    const list = await screen.findByRole('list', { name: 'Your sessions' })
    expect(api.get).toHaveBeenCalledWith('/api/v1/auth/sessions')
    const rows = within(list).getAllByRole('listitem')
    expect(rows).toHaveLength(2)
    expect(rows[0]).toHaveTextContent('Laptop/1.0')
    expect(rows[0]).toHaveTextContent('203.0.113.7')
    expect(rows[1]).toHaveTextContent('Address not recorded')
  })

  it('ends one session only after the second click, and removes it from the list', async () => {
    vi.mocked(api.get).mockResolvedValue({ data: [LAPTOP, PHONE] })
    vi.mocked(api.delete).mockResolvedValue({})
    render(<MySessionsCard />)
    fireEvent.click(screen.getByRole('button', { name: SESSIONS_SHOW }))
    const list = await screen.findByRole('list', { name: 'Your sessions' })
    const phoneRow = within(list).getAllByRole('listitem')[1]

    fireEvent.click(within(phoneRow).getByRole('button', { name: 'Sign out' }))
    expect(api.delete).not.toHaveBeenCalled()
    fireEvent.click(within(phoneRow).getByRole('button', { name: 'End session' }))

    await waitFor(() => expect(api.delete).toHaveBeenCalledWith(`/api/v1/auth/sessions/${PHONE.id}`))
    await waitFor(() => expect(within(list).getAllByRole('listitem')).toHaveLength(1))
    expect(list).toHaveTextContent('Laptop/1.0')
  })

  it('"Keep" sends nothing', async () => {
    vi.mocked(api.get).mockResolvedValue({ data: [LAPTOP] })
    render(<MySessionsCard />)
    fireEvent.click(screen.getByRole('button', { name: SESSIONS_SHOW }))
    const row = (await screen.findAllByRole('listitem'))[0]
    fireEvent.click(within(row).getByRole('button', { name: 'Sign out' }))
    fireEvent.click(within(row).getByRole('button', { name: 'Keep' }))
    expect(api.delete).not.toHaveBeenCalled()
    expect(within(row).getByRole('button', { name: 'Sign out' })).toBeInTheDocument()
  })

  it('says so when the list cannot be loaded, and when there is none', async () => {
    vi.mocked(api.get).mockRejectedValueOnce(new Error('down'))
    render(<MySessionsCard />)
    fireEvent.click(screen.getByRole('button', { name: SESSIONS_SHOW }))
    expect(await screen.findByRole('alert')).toHaveTextContent(SESSIONS_LOAD_FAILED)

    vi.mocked(api.get).mockResolvedValueOnce({ data: [] })
    fireEvent.click(screen.getByRole('button', { name: SESSIONS_SHOW }))
    expect(await screen.findByText(SESSIONS_NONE)).toBeInTheDocument()
  })

  it('shortens a very long browser string and names an unknown device', () => {
    expect(deviceLabel(null)).toBe('Unknown device')
    expect(deviceLabel('x'.repeat(200))).toHaveLength(78)
    expect(deviceLabel('Laptop/1.0')).toBe('Laptop/1.0')
  })
})
