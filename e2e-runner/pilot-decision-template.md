# Pilot enablement decision record

Copy this template to the private evidence folder for one candidate and one project.
Start with **Hold**. Record a disposition and evidence link for each applicable
criterion. Use **Pending** until an observation is available, **Pass** or **Fail**
for observed checks, and **Not applicable** with a reason where the deployment
profile excludes a check. Apply the existing release policy to exceptions and
record any exception the policy permits. [Release policy](policy.py)

## Decision and scope

| Record | Value |
| --- | --- |
| Decision and date | Hold / date pending |
| Pilot owner sign-off | Pending |
| Authorized project and deployment profile | Project ID or slug / profile name and evidence link |
| Enabled entry points | List the approved pilot workflows and their project-scoped admission controls |
| Support owner and escalation | Pending |
| Enablement criteria | Record the evidence required for the selected workflows and the approved operating limits |
| Stop criteria | Record the observed conditions that call for a pause, the operator response, and escalation |
| Next review or end of pilot | Pending |

The pilot owner records **Enable**, **Hold**, or **Pause** after reviewing the
evidence and scope. Enablement requires the existing release campaign's **GO**,
the candidate packet's **READY_FOR_OWNER_REVIEW**, and the owner's decision for
the named project and workflows. [Pilot evidence packet instructions](README.md#prepare-the-pilot-evidence-packet)

## Candidate and evidence

| Record | Value |
| --- | --- |
| Candidate identity | Full source SHA, verified CI run and manifest link, manifest SHA-256, observed backend, frontend and MCP image digests |
| Upgrade baseline | Distinct previous source SHA, previous manifest SHA-256 and verified artifact link |
| Measured deployment profile | Profile link and SHA-256, migration head, fixture version, relevant flags, dependency and egress modes, model settings if applicable |
| Qualification artifacts | Release workflow run, merged results, sanitized JUnit and summary, qualification packet and receipt links |

| Criterion | Disposition | Evidence and finding |
| --- | --- | --- |
| Release and upgrade | Pending | Link the exact-candidate release verdict, first-attempt results, build and role controls, and the verified upgrade and rollback proof. Record observed failures, flakes, skips, blocks and any permitted exception. |
| Pilot workflow coverage | Pending | Link the applicable triage, Jenkins submission and readback, advisory release and grounded Draft journeys. Record positive controls, refusal checks and persisted readback. |
| Disable and recovery | Pending | Link the operator receipt and observations on the exact profile. Include refused new work, recovered pending items, authorized readback, and manual and legacy compatibility. Record the packet's `disable_recovery.receipt_pending_at_revocation`: `true` means the accepted receipt was read as `pending` before and after the key was revoked, `false` means it had already settled. |
| Sealed boundary, if applicable | Pending | Link the operator receipt and the API and worker observations for allowed storage, denied provider contact and sanitized degradation. |
| Measured model, if enabled | Pending | Link the evaluator's complete measured report and identify the selected arm on the exact profile. Record approved thresholds, held-out and guardrail counts, serious errors, failures, reviewer effort, supported hardware, latency and cost. |
| Residual risk | Pending | Link unresolved findings and record the expected impact, response and owner for each. |

Use the [sealed-pilot controls](../user-guide/offline-model-pack.md#verify-a-sealed-pilot)
and [model evidence guide](../architecture/AI_EVALUATION.md#8-pilot-model-evidence)
for applicable profiles. Keep private reports, credentials and raw test output
in their approved locations. Share the sanitized decision with the intended reviewers.

## Operator pause and recovery

1. Record the current controls and open work for the named project. Keep the
   receipt, run, Draft or report identifiers used to correlate recovery in
   the private notes.
2. Pause the selected admission controls. For Jenkins, revoke the scoped
   pilot upload key and confirm a new submission is refused. For grounded
   generation, pause the project's admission and confirm a fresh request is
   refused. When legacy report generation is in the approved scope, use its
   separate admission control.
3. Reconcile accepted work by its original identity. Verify the Jenkins receipt
   and run, the Draft and citations, and any retained reports through authorized
   readback. Check the manual-case review path and existing triage and advisory
   readers. Record each pending item's terminal outcome or supported retry.
4. Record the reason for the pause, any unresolved items, and the steps that
   apply to resuming the approved workflows. Link the operator rehearsal.
   [Recovery and receipt checks](README.md#prepare-the-pilot-evidence-packet)

If a build, profile, fixture, relevant flag or model setting changes, record
which criteria it affects and rerun the required checks before enablement.

| Date | Change and affected criteria | New evidence | Decision |
| --- | --- | --- | --- |
| Pending | Pending | Pending | Hold |
