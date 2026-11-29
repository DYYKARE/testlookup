import type { Permission } from '@/types/permissions'

/**
 * Enterprise roles E01 (SoD-1): what an AI agent can never hold, whatever its grants say. The server refuses
 * these at registration (`permissions.AGENT_FORBIDDEN`); the register form shows them disabled. Catalogue order;
 * `test_spa_permission_parity.py` keeps it equal to the backend's. Kept here, not in
 * `types/permissions.ts`, so it rides only the AI agents page's lazy chunk.
 */
export const AGENT_FORBIDDEN: readonly Permission[] = [
  'run.delete', 'failure.triage.any', 'quarantine.decide', 'testcase.review', 'testcase.approve',
  'testplan.schedule', 'testplan.execute', 'ownership.manage', 'taxonomy.manage', 'uat.manage',
  'acceptance.signoff', 'risk.accept', 'release.write', 'release.schedule', 'release.signoff', 'release.decide',
  'release.override.request', 'release.override.approve', 'release.calendar.manage', 'release.delete',
  'gate_policy.write', 'gate_policy.publish', 'audit.read.project', 'agent.proposal.approve', 'agent.manage',
  'apikey.create.own', 'project.settings', 'member.manage', 'instance.admin',
]

/**
 * Enterprise roles E01-S02: the permission checklist of the register-agent form, grouped by domain. Only the
 * permissions an agent may ever hold are listed; `note` says how far (its writes become proposals, or drafts).
 * Reads (`project.read`, `requirement.read`) come with the AGENT role and are not listed.
 */
export interface AgentPermissionOption {
  permission: Permission
  label: string
  note?: string
}

export const AGENT_PERMISSION_GROUPS: readonly { domain: string; options: readonly AgentPermissionOption[] }[] = [
  {
    domain: 'Results and triage',
    options: [
      { permission: 'run.ingest', label: 'Send test results' },
      { permission: 'analysis.trigger', label: 'Start AI analysis and investigations' },
      { permission: 'failure.triage.assigned', label: 'Triage failures', note: 'proposals a person approves' },
      { permission: 'classification.correct', label: 'Correct an AI classification', note: 'proposals a person approves' },
      { permission: 'defect.create', label: 'File defects', note: 'drafts only' },
      { permission: 'quarantine.propose', label: 'Propose quarantining a flaky test' },
    ],
  },
  {
    domain: 'Tests and plans',
    options: [
      { permission: 'testcase.write', label: 'Write managed test cases', note: 'drafts only' },
      { permission: 'testplan.write', label: 'Write test plans', note: 'drafts only' },
    ],
  },
  {
    domain: 'Requirements',
    options: [
      { permission: 'requirement.write', label: 'Write requirements', note: 'drafts only' },
      { permission: 'requirement.link', label: 'Link tests to requirements', note: 'proposals a person approves' },
    ],
  },
  {
    domain: 'Releases and reports',
    options: [
      { permission: 'release.gate.evaluate', label: 'Evaluate a release gate' },
      { permission: 'release.checklist.manage', label: 'Add readiness evidence', note: 'proposals a person approves' },
      { permission: 'risk.write', label: 'Write the risks and blockers register' },
      { permission: 'report.publish', label: 'Prepare status reports', note: 'drafts only' },
    ],
  },
  {
    domain: 'AI',
    options: [{ permission: 'ai.chat', label: 'Ask AI' }],
  },
]

/** Why the never-available list exists, in one sentence. */
export const AGENT_FORBIDDEN_REASON =
  'Signing, deciding, approving, administering, deleting and creating keys always stay with people.'

