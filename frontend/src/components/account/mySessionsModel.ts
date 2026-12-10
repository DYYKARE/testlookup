/** The wording and small helpers of the "Where you're signed in" card (kept apart from the component file). */
import { formatCompactDateTime } from '@/utils/formatCompactDateTime'

export interface SignInSession {
  id: string
  started_at: string | null
  last_used_at: string | null
  expires_at: string | null
  client_address: string | null
  user_agent: string | null
}

export const SESSIONS_TITLE = "Where you're signed in"
export const SESSIONS_BODY =
  'Each browser or device you signed in on is listed here. Ending one signs that device out; the others stay signed in.'
export const SESSIONS_SHOW = 'Show my sessions'
export const SESSIONS_LOAD_FAILED = 'Your sessions could not be loaded.'
export const SESSION_END_FAILED = 'That session could not be ended.'
export const SESSIONS_NONE = 'No other sign-in is recorded.'

export const when = (value: string | null): string => formatCompactDateTime(value)

/** A browser's User-Agent is long; the product and platform at its start are what tells devices apart. */
export function deviceLabel(userAgent: string | null): string {
  if (!userAgent) return 'Unknown device'
  return userAgent.length > 80 ? `${userAgent.slice(0, 77)}…` : userAgent
}
