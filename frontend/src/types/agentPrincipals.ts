/** Enterprise roles E01: AI agents as governed principals (`/api/v1/agent-principals`). */

export interface AgentProjectGrant {
  project_id: string
  project_name: string | null
  permissions: string[]
}

export interface AgentPrincipal {
  id: string
  name: string
  username: string
  purpose: string | null
  sponsor_user_id: string
  sponsor_username: string | null
  sponsor_active: boolean
  is_active: boolean
  expires_at: string | null
  created_at: string | null
  projects: AgentProjectGrant[]
  active_key_count: number
  last_used_at: string | null
}

export interface AgentPrincipalCreate {
  name: string
  purpose: string
  sponsor_user_id: string
  project_ids: string[]
  permissions: string[]
  expires_days: number
}

export interface AgentKeyCreate {
  project_id: string
  name: string
  scopes: string[]
  expires_days: number
}

export interface AgentKeyCreated {
  id: string
  name: string
  key_hint: string
  scopes: string[]
  project_id: string | null
  expires_at: string | null
  raw_key: string
}

/** The scopes an agent key may carry (never `project:admin`). */
export const AGENT_KEY_SCOPES = ['project:read', 'project:write', 'stream:write'] as const
