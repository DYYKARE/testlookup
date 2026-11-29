import type { AgentKeyCreate, AgentKeyCreated, AgentPrincipal, AgentPrincipalCreate } from '@/types/agentPrincipals'
import { getData, patchData, postData } from './http'

const BASE = '/api/v1/agent-principals'

/** Enterprise roles E01-S02/S03: register, scope, revoke and key AI agents. Rides the shared Axios base. */
export const agentPrincipalsService = {
  /** Administrators get every agent; `mine` lists the agents the caller sponsors. */
  list: (mine = false) => getData<AgentPrincipal[]>(BASE, { params: mine ? { mine: true } : undefined }),
  register: (body: AgentPrincipalCreate) => postData<AgentPrincipal, AgentPrincipalCreate>(BASE, body),
  update: (id: string, body: Partial<Pick<AgentPrincipalCreate, 'purpose' | 'project_ids' | 'permissions' | 'expires_days'>>) =>
    patchData<AgentPrincipal, typeof body>(`${BASE}/${id}`, body),
  revoke: (id: string, reason: string) => postData<AgentPrincipal, { reason: string }>(`${BASE}/${id}/revoke`, { reason }),
  mintKey: (id: string, body: AgentKeyCreate) => postData<AgentKeyCreated, AgentKeyCreate>(`${BASE}/${id}/keys`, body),
  revokeAll: (reason: string) =>
    postData<{ revoked_agents: number; revoked_keys: number }, { reason: string }>(`${BASE}/revoke-all`, { reason }),
}
