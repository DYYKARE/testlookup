export interface Project {
  id: string
  name: string
  slug: string
  description?: string
  jira_project_key?: string
  splunk_index?: string
  ocp_namespace?: string
  jenkins_job_pattern?: string
  component_owner_map?: Record<string, unknown>
  start_date?: string | null
  end_date?: string | null
  tags?: string[]
  is_active: boolean
  /** W17 ADM-04: set while archived (null when archived before migration 0232). */
  archived_at?: string | null
  archived_by_user_id?: string | null
  archived_by_name?: string | null
  created_at: string
  updated_at?: string
  /** Program manager (migration 0076). Legacy fallback for suite ownership. */
  manager_user_id?: string | null
  /**
   * Default QA lead (migration 0079). Every new TestSuite materialised
   * during ingest gets a TestSuiteOwner row pointing here. Must be a
   * ProjectMember with role=QA_LEAD on this project (backend rejects
   * with 400 otherwise).
   */
  default_qa_lead_user_id?: string | null
  /** W28 TCM-02 (migration 0222): a test case needs an approved review before it can be made Active. Default off. */
  require_case_review?: boolean
  /** W13 TCL-03 (migration 0228): the library health's automation target, 0-100. Default 60. */
  automation_target_pct?: number
  /**
   * W36 STRAT-03 (migration 0255): offer "Create epic for this cluster" on failure clusters that recur in 3 or more
   * runs. Suggest-only (nothing is filed until someone clicks it). Default off; an older server sends nothing.
   */
  cluster_epic_suggestions?: boolean
  /**
   * Migration 0272: keep no copy of the uploaded report file. The file is parsed and then discarded, so it cannot
   * be replayed later. Default off; an older server sends nothing.
   */
  discard_raw_uploads?: boolean
}

export interface ProjectUpdate {
  name?: string
  description?: string | null
  jira_project_key?: string | null
  splunk_index?: string | null
  ocp_namespace?: string | null
  jenkins_job_pattern?: string | null
  start_date?: string | null
  end_date?: string | null
  tags?: string[]
  manager_user_id?: string
  default_qa_lead_user_id?: string
  /** W28 TCM-02: sent only when it differs from the project's current value. */
  require_case_review?: boolean
  /** W13 TCL-03: 0-100 (QA_LEAD+, the existing PUT). */
  automation_target_pct?: number
  /** W36 STRAT-03: sent only when it differs from the project's current value (QA_LEAD+, the existing PUT). */
  cluster_epic_suggestions?: boolean
  /** Sent only when it differs from the project's current value (QA_LEAD+, the existing PUT). */
  discard_raw_uploads?: boolean
}
