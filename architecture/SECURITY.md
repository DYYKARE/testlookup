# Security & Tenancy — architecture

> Companion to [README.md](./README.md). How TestLookup authenticates,
> authorizes, isolates tenants, and fails closed — plus the guard rails that
> keep those properties from regressing. Verified against the implementation
> 2026-07-02.

## 1. Identity & tokens

- **JWT access + refresh** — the SPA holds a short-lived access token and
  refreshes it through a single-flight refresh flow within and across browser
  tabs (one rotation even when many requests 401 together). API clients use **API keys** (Bearer /
  `X-API-Key`), created per user under Settings → API Keys; streaming SDKs use
  project-scoped keys plus per-session tokens.
- **Revocation** — `core/token_revocation.py`: token validation consults a
  revocation list in addition to signature/expiry, so logout and key
  revocation take effect immediately rather than at token expiry. The check
  **fails closed** — if the revocation store cannot be reached, the request is
  answered 503 rather than honoured unchecked (see §7 for the availability
  trade-off).
- **MFA (TOTP)** — *shipped 2026-08-05, migration 0117.* Previously this
  section said MFA had to come from an IdP; it no longer does. RFC 6238 TOTP
  with ±1 step of drift tolerance, ten single-use recovery codes (SHA-256
  digests only), and a workspace policy that can require a second factor for
  a role and everything above it. See §1a for the mechanism, which is the part
  most likely to be got wrong on a re-implementation.
- **Account lockout** — *shipped 2026-08-05.* N consecutive failed password
  **or** second-factor attempts lock the account for a cooldown. State lives on
  `users` (`failed_login_attempts`, `locked_until`), not in the rate limiter:
  `main.rate_limit_auth` is a per-IP ceiling (its counters are in Redis in
  production and staging, `RATE_LIMIT_SHARED_STORAGE`, and in worker memory
  otherwise), which cannot express "this account has failed N times across
  the fleet". Postgres can, is already read on the login path, survives a
  restart, and — unlike a Redis-backed counter — has no fail-open/fail-closed
  dilemma to resolve. It cannot throttle attempts against usernames that do
  not exist; that stays the IP limiter's job, and counting failures for
  non-existent accounts would be an enumeration oracle in its own right.

### 1a. Why the second factor is not a claim on an access token

`core/deps.get_current_user` trusts any JWT whose `type` claim is `"access"`,
and `bootstrap.register_routers` mounts that dependency router-wide. A
"half-authenticated" access token carrying an `mfa_pending` marker would
therefore be fully authenticated on every one of the ~300 existing handlers,
none of which know to look for the marker. There is no marker that would have
been safe.

Instead `core/security.create_mfa_token` mints tokens with their own `type`
claims — `mfa_challenge` (password accepted, second factor owed) and
`mfa_enroll` (password accepted, policy requires enrollment). `decode_token`
rejects a type mismatch **at the decode layer**, the same defence that already
separates access from refresh tokens, so presenting one as a bearer token
fails before any user is loaded. They are short-lived
(`MFA_CHALLENGE_TTL_SECONDS`, default 300 s) and single-use — consumption
reuses the existing `revoke_jti` denylist rather than introducing a second
store with its own availability semantics. `create_mfa_token` raises on any
attempt to mint one with type `access`.

Two more properties that are easy to lose:

- **Replay of a TOTP code inside its own validity window is rejected.**
  `users.mfa_last_used_step` records the highest accepted time-step and a code
  is honoured only when its step is strictly greater. Postgres again, for the
  same reason as lockout.
- **"Enrolled but the seed will not decrypt" denies, it does not pass.**
  The TOTP seed lives in `secret_refs` (scope `user_totp`) and
  `secret_service.read_secret` returns `None` both for "never stored" and for
  "stored but undecryptable" — so after an `APP_SECRET_KEY` rotation without
  `APP_SECRET_KEY_PREVIOUS`, every enrolled seed reads back as absent. Rounding
  that to "MFA is off" would silently disable the control workspace-wide at the
  worst possible moment. `mfa_service.load_totp_secret` distinguishes the two
  states and the login path answers **503** for the broken one.

**API keys are exempt by construction.** MFA is enforced where interactive
credentials are *minted* (`POST /auth/login`), not on every request, so a
CI-embedded key — which cannot type a code — keeps working when an admin turns
the policy on. `mfa_service.mfa_gate_applies` is written as
`credential_kind(user) == CREDENTIAL_KIND_JWT` so an unknown credential kind
falls out of the "interactive" bucket rather than being assumed to be one.
The corollary is stated in §7.

**SSO-authenticated sessions are exempt from the local requirement.**
`/api/v1/sso/acs` and the OIDC callback do not consult the MFA policy: the IdP
has already asserted the identity and, per the customer's own policy,
performed its own MFA. Account linkage alone grants no exemption, so a linked
or SCIM-provisioned user who submits a local password must still enroll or
verify local MFA when policy covers the role. Refresh tokens carry a signed
`auth_assurance` claim, and rotation preserves it; a legacy token without the
claim is treated as password-only. `mfa_service.is_sso_managed` still checks
two account-management signals, because
`scim_service.scim_create_user` only creates the `federated_identities` link
`if sso_config_id and external_id` — a SCIM user provisioned without either
looks purely local. The unconditional `SCIM_USER_CREATED` identity event on
that same code path is the second signal.

**Breakglass is a script, not an endpoint.** `backend/scripts/mfa_breakglass.py`
clears MFA and lockout for one user. It is gated on `MFA_BREAKGLASS_ENABLED`
in the backend environment (mirroring `SSO_ADMIN_FALLBACK_ENABLED` — no in-app
toggle, so enabling it takes deployment-level access), requires a `--reason`,
and writes an `MFA_BREAKGLASS_RESET` identity event in the same transaction as
the reset. It is deliberately not an admin API: a user who can reset their own
second factor does not have one, and an endpoint that resets *another* user's
factor is an account-takeover primitive behind whatever the weakest admin
session is. Note that `IdentityEventType.ADMIN_FALLBACK_LOGIN` is **not** this
— that is the SSO fallback in `routers/auth.py` and says nothing about a second
factor.

## 2. Authorization — the guard family and PostgreSQL authority

Every router whose path carries a resource id (`{project_id}`, `{run_id}`,
`{release_id}`, …) depends on the matching `require_*_access` guard from
`core/deps.py`, and the guard **verifies the id that was provided** — not just
the None path. (The distinction is a recurring bug class: a guard that only
gates "no id supplied" leaves the direct-object reference wide open. The IDOR
sweeps hit exactly this on several routers; the convention plus its
architectural test now enforce the correct shape.)

Project membership is authorization state. For user membership scopes,
`get_accessible_project_ids` queries the current `project_members` rows in
PostgreSQL on every request; no Redis value is accepted as authority. The
existing ADMIN bypass, project-bound API-key confinement, and project-role
floors still apply before the selected project scope reaches a report or other
tenant query.

```mermaid
sequenceDiagram
    participant RQ as Request ({project_id})
    participant G as Authorization guard
    participant PG as PostgreSQL (membership authority)
    participant M as Membership change / erasure
    participant R as Redis (legacy cleanup only)

    RQ->>G: id + JWT/API key
    G->>G: apply ADMIN, API-key binding, and role-floor rules
    alt user membership must be resolved
        G->>PG: SELECT current project_members rows
        PG-->>G: current project ids / roles
    end
    G-->>RQ: allow with scoped query / 403

    M->>PG: commit membership mutation or erasure
    M->>R: delete membership:{user_id}
    Note over M,R: This cleanup serves older replicas. New authorization reads ignore the key.
```

`invalidate_membership_cache` remains best-effort so membership mutations and
subject erasure can remove keys written by an older replica during a rolling
deployment. That deletion is compatibility cleanup, not an access control: a
failed delete or a stale writer cannot widen the scope returned by new code.
Deploy this change to **all read-serving replicas before relying on the new
authorization path**; until then, an older replica can still accept its legacy
Redis membership cache.

### Roles, ranks and permissions (enterprise roles E00)

`backend/app/core/permissions.py` separates **rank** from **role**:

- **Five ranks**, `VIEWER < TESTER < QA_ENGINEER < QA_LEAD < ADMIN`. Every
  `require_role(X)` compares ranks, and `rank_index` is the only code that
  indexes the ladder (the `backend.single-role-rank-helper` and
  `frontend.single-role-order` quality-gate guards keep it that way).
- **Job roles** (`RELEASE_MANAGER`, `PROJECT_MANAGER`, `PRODUCT_MANAGER`,
  `DEVELOPER`) and `AGENT` are not rungs. Each has a **base rank of VIEWER**:
  on a guard that names no permission it gets exactly what a viewer gets, so a
  new role never gains a write through an old guard by accident (fail closed).
- A **permission catalogue** (46 permissions, each with the rank that grants it
  on the ladder and the most an agent may ever hold). Ladder roles' permission
  sets are computed from rank, so moving a route from `require_role(X)` to
  `require_permission(P)` (with `P`'s rank equal to `X`) answers every ladder
  role exactly as before. Job roles' sets are explicit. A permission an agent
  may never hold (`AGENT_FORBIDDEN`: sign, decide, override, administer,
  delete, mint keys) is refused to an `AGENT` whatever it was granted.
- **Extra roles** (`users.additional_roles`, `project_members.additional_roles`)
  add a job role's permissions; only the primary role gives the rank.
- **The lower of the two decides**: on a write into a project the caller's
  instance permissions and project permissions **intersect**; a read uses the
  project permissions. `enforce_project_role_floor` records every
  `(rank, permission)` pair a route's guards name and holds a member to all of
  them.
- **Grant ceiling**: a non-admin may give a project role or extra role only
  when every permission of it is in their own effective permissions on that
  project; `RELEASE_MANAGER`, `PROJECT_MANAGER` and `PRODUCT_MANAGER`
  (`ADMIN_ONLY_GRANTS`) are given only by an administrator whatever the
  granter holds; only an administrator changes instance roles; nobody changes
  their own; `AGENT` is never given through the user or member routes.

What each of the ten roles may do on every route is a reviewed file,
`backend/tests/security_role_access_matrix.json`, computed from each route's
guards; a pull request that changes any role's access shows as a diff there.
`tests/test_role_access_runtime.py` sends real requests as each role to a
sample of write routes and checks the answers match the file.
`GET /api/v1/me/permissions` tells the SPA what the caller may do in a project
(`useMyPermissions().can(...)`); the server stays the authority.


### AI agents as principals (enterprise roles E01)

An AI agent is a `users` row with `principal_type = 'agent'`, the role `AGENT`
and a human **sponsor** (`users.sponsor_user_id`, `ON DELETE RESTRICT`;
`ck_users_principal_type` keeps the three together; migration `0267`).
`backend/app/core/agent_principals.py` decides what it may do:

- **Authentication**: only an agent key, minted by
  `POST /api/v1/agent-principals/{id}/keys` (an administrator or the sponsor):
  bound to one of the agent's projects, scoped (`project:read` /
  `project:write` / `stream:write`, never `project:admin`), expiring (at most
  30 days, never after the agent). `_validate_api_key` refuses (401, one
  generic message) an agent key that is unbound, unscoped or never-expiring,
  an expired agent, an inactive or erased sponsor, and everything while the
  `agent_principals` flag is off (the kill switch). Every sign-in path
  (password, dev, demo, refresh, SSO, MFA) refuses an agent, and
  `get_current_user` refuses a session token that names one. An agent cannot
  mint keys (`POST /api/v1/keys` refuses it, and refuses to mint for it).
- **Authorization**: rank VIEWER on every route. In its key's project its
  permissions are `(AGENT base ∪ registered grants) ∩ the sponsor's effective
  permissions there ∖ AGENT_FORBIDDEN`, computed once per request
  (`permissions.agent_effective_grants`, `agent_permission_grants`); anywhere
  else, nothing. `_instance_holds`, `_requirements_refusal`,
  `_project_permission_held` and `GET /api/v1/me/permissions` take this path
  whenever `principal_type` is `agent`, whatever the role string says.
- **Registration** (`/api/v1/agent-principals`, an administrator, never a
  project-bound key or an agent) refuses a grant in `AGENT_FORBIDDEN` and a
  grant the sponsor lacks in any listed project. Deactivating or erasing the
  sponsor revokes the agents and their keys in the same transaction (users
  routes, SCIM, erasure); the runtime sponsor check covers any other path.
  Every change writes an identity event (actor, grants before and after) and
  a project activity event.

`backend/tests/test_agent_principals.py` drives all of this through the real
routes; `backend/tests/test_agent_effective_permissions_property.py` checks
the intersection over random grants.


### The ratchet's blind spot — ids that don't arrive in the path

`tests/test_architectural_authorization.py` matches routers whose **path**
declares a resource id and requires the matching guard. An id that arrives as a
**query parameter** or a **request-body field** is therefore invisible to it —
the check simply never applies.

This is not hypothetical. Three separate endpoints shipped unguarded through
that gap and were fixed:

| endpoint | id source | what leaked |
|---|---|---|
| `GET /digests/preview` | query | another tenant's digest content — the access check ran **only when `project_id` was absent**, i.e. only when there was nothing to guard |
| `POST /digests/subscriptions` | body | a persistent daily email subscription bound to a project the caller can't see; the delivery task re-reads `project_id` off the row and never re-checks membership |
| `GET /audit-dashboard/events` | query | another project's audit trail; a member of one project fell through to a completely unscoped query |

**Grepping for the guard name does not close this.** In the digests case
`get_accessible_project_ids` *was* imported and called — inside the one branch
that could not leak. The call site looked correct in review and in a grep.

**What to do instead.** For any id that does not arrive in the path, call
`resolve_project_scope(db, user, requested_project_id)` explicitly: it raises
403 for a non-admin naming a project they are not a member of, returns the
membership set when none is named, and leaves ADMIN unrestricted. When writing
the id to a row that a background job will later act on, verify at **write**
time — the job will not.

> Verify with a **non-admin** account. ADMIN bypasses membership everywhere, so
> an admin-only probe cannot detect a tenancy bug. An account with *zero*
> memberships is also a poor probe: several endpoints short-circuit on the empty
> set, so "no access" and "broken scoping" look identical. Use an account that
> is a member of **exactly one** project.


## 3. Tenancy — project scoping as defence-in-depth

The project is the tenancy boundary, enforced at more than one layer:

- **Queries** — data access is project-scoped in SQL (and fingerprint lookups
  are scoped per project — a global fingerprint index would leak cross-tenant
  test existence).
- **Vector stores & caches** — the semantic analysis cache has a ChromaDB
  collection per project (see [AI_QUALITY.md](./AI_QUALITY.md)). Two
  collections are shared by every project: `test_case_search` (semantic
  search) and `agent_memory_vectors` (agent memory). Each entry carries its
  `project_id`, every query filters on it, and what a query returns is read
  again from PostgreSQL with the project in the `WHERE` clause, so a row of
  another project is not returned even if the vector filter were wrong.
  Isolation there is by filter, not by a separate store. Content-addressable caches being
  tenant-scoped is an explicit convention: same error text from two customers
  must not share a cache entry.
- **Rate limiting** — ingest budgets are charged per project, with the project
  resolved server-side (see [INGESTION_SCALE.md](./INGESTION_SCALE.md)).

## 4. Secure by default (deployment posture)

The naive path — `cp .env.example .env && docker compose up` — must not
produce an insecure install:

- `.env.example` ships `APP_ENV=production`, `DEV_AUTO_LOGIN_ENABLED=false`,
  `APP_DEBUG=false`. The compose files default the same way
  (`${APP_ENV:-production}`) as a second layer for partial `.env`s.
- **Startup fail-fast** — in production/staging, `Settings.
  critical_security_failures` (the CRITICAL subset of
  `validate_production_secrets()`) refuses to boot on default/guessable
  secrets. In development each placeholder secret is logged as a warning
  and a placeholder `JWT_SECRET_KEY` refuses to boot unless
  `ALLOW_INSECURE_DEV_SECRETS=true`; `scripts/gen-dev-env.sh` / `make quickstart` generate
  random local secrets and re-enable dev conveniences deliberately.
- **Dev auto-login** is a 404 unless explicitly enabled — the endpoint that
  mints an admin JWT for local demos cannot exist in a default deployment.
- **Redis is authenticated**, closing the "internal service, no auth needed"
  gap, but it is not project-membership authority. PostgreSQL supplies current
  membership on authorization reads; `membership:*` deletion is legacy cleanup
  for rolling deployments and erasure.

## 5. Offline-first as a security property

`AI_OFFLINE_MODE` defaults to **True**, and outbound integrations short-circuit
on it *before* any feature-flag check. The consequence: a default install
sends nothing anywhere — no LLM API, no webhook, no external fetch —
regardless of how feature flags are set. New integrations are required to join
the existing offline gate list (with tests), not add their own ad-hoc checks.

Two classes do not simply short-circuit:

- **Notification channels** are judged by **residency** rather than switched
  off: a Slack-compatible webhook or mail relay on the LAN still works
  offline, a public one is refused, and `OFFLINE_NOTIFICATION_ALLOWED_HOSTS` is
  the operator's explicit, per-host exception. Because the
  exception is per host, and Slack and Teams put every workspace on the same
  hosts, allow-listing `hooks.slack.com` admits every Slack workspace, not
  only the operator's. It therefore covers only the deployment's own
  destinations: the global Slack and Teams webhooks and the SMTP relay, which
  an admin configures. A webhook set per user (notification preferences, open
  to any authenticated user) or per team (the Ownership page, QA_LEAD and up)
  is judged by residency alone, whatever the list says. For mail the
  **recipients** are judged too: an allow-listed hosted relay
  would otherwise deliver wherever an address points, including a user's own
  email override. With `OFFLINE_EMAIL_ALLOWED_RECIPIENT_DOMAINS` set, every
  recipient must be in it (`corp.example` exactly, `.corp.example` any
  subdomain), whatever the relay; without it, an on-box relay may deliver
  (its own MTA policy governs onward routing) and an off-box relay is refused.
  Enforced at every SMTP send: notifications, digests, attachments, the
  trends report and the settings page's test email.

**Residency is pinned at connect time.** A residency check that
resolves a name and a client that resolves it again to connect can get two
different answers (DNS rebinding, or a TTL that turned over in between).
Offline, the LLM clients `get_llm()` builds (Ollama chat and embeddings, and
the OpenAI-wire LM Studio / LocalAI / vLLM clients) and every Slack or Teams
webhook admitted by residency connect through `services/llm_egress.py`: the
transport resolves the name itself, requires every answer to be on-box, dials
the validated address and checks the connected peer, while the `Host` header
and TLS SNI keep the name. **Accepted, not pinned:** the SMTP relay, which
`aiosmtplib`/`smtplib` dial by name. The relay is set by an admin, the actor
C3's threat model already trusts with the offline configuration, so a relay
name that rebinds is an admin choosing egress; the test
`test_documented_n8_limit_smtp_dials_the_relay_by_name` pins this behaviour.

**Splunk and OpenShift short-circuit** like Jira and GitHub: with `SPLUNK_ENABLED` or `OCP_ENABLED` set, offline mode still stops
the triage agent's Splunk log search (`tools/query_splunk.py`, joining the two
Splunk tools that were already gated), and the OpenShift pod lookups
(`services/ocp_client.get_pod_metadata`, called during ingestion and, via
`analyze_pod_events`, by the triage agent). Both are a hard gate, not
residency: the value of either integration is a query built from failure data
and a service-account token sent to the configured API.

The integration-health probes follow the gate of the integration they probe:
the Splunk and OpenShift probes are skipped offline, as the Jira and GitHub
probes are, so the 15-minute health task sends neither token anywhere in
offline mode (code review of H10).

**Ceiling semantics (2026-08-03).** The environment variable is a *hard
ceiling*, not a default. AI settings are also stored in the database
(`app_settings.ai_config`), and the runtime resolver merges the two — but the
merge for this one field is deliberately not "DB wins":

```
effective_offline = settings.AI_OFFLINE_MODE  OR  db_override.ai_offline_mode
```

The stored override may only ever make the system **more** restrictive. When
the environment says offline, nothing reachable from the application — no API
call, no admin, no settings row — can re-enable outbound LLM egress; the only
lever is the environment itself, plus a restart. (Before this, LLM egress was
the one outbound path that honoured the DB override, so an ADMIN could turn
cloud API calls back on from `/settings/ai` while Jira, webhooks, GitHub,
GitLab, the Fixer and the Investigator all stayed blocked by the same env var.
The env var now means the same thing everywhere.)

Resolution is centralised in `services/ai_config_resolver.resolve_offline_mode`
so every consumer inherits it — `llm_factory.get_llm()`, the `/settings/ai`
read + write endpoints, and the `/settings/ai/model-status` probe that renders
the fallback chain. The resolver publishes **provenance** next to the flag
(`offline_mode_source`: `env` | `override` | `not_offline`, plus
`offline_mode_env_pinned`), and the AI settings page renders the toggle
**disabled with the reason and the remedy** when the environment pins it —
an ignored click is how an operator ends up believing egress is enabled when
it is not. A `PUT` that tries to disable offline mode while the environment
pins it is refused with **409**, not silently recorded.

For customer-supplied URLs that *are* fetched when integrations are enabled
(knowledge sources), fetching can be restricted by a **domain allowlist**
(`_validate_url_domain`). Note its scope honestly. The list is empty on a new
install and an empty list admits every host, so it restricts nothing until an
administrator fills it (`PUT /api/v1/knowledge-sources/governance/domain-allowlist`).
The control that keeps a fetch away from internal addresses is the public-only
HTTP transport, which applies whatever the list says. The allowlist covers
knowledge URL sources only: outbound webhooks, Slack and Teams webhooks, OIDC
endpoints and per-project GitHub or GitLab bases have no allowlist and rely on
that transport. Combining both with network-level egress policy is the
recommended posture for hardened deployments.

## 6. Audit & data hygiene

- **Audit log** — security-relevant mutations (quarantine transitions, gate
  overrides, admin actions) flow through `audit_log_service` into
  append-oriented storage (PostgreSQL audit tables + immutable Mongo event
  streams), so "who did what" survives the UI.
- **PII redaction at boundaries** — a stated convention for anything leaving
  the system (exports, training corpora, LLM prompts): redact at the boundary,
  not at the source, so internal analysis keeps fidelity while exports stay
  clean.

## 7. Where these properties stop

Two boundaries are worth naming here, because every section above is
easier to over-read than to under-read:

- **Application-level encryption covers secrets, not bulk data.**
  `services/secret_service.py` (Fernet/MultiFernet derived from
  `APP_SECRET_KEY`, failing closed on a weak or empty key) protects
  integration credentials and provider API keys. Everything else — test
  data, failure text, analyses, reports, audit rows in
  PostgreSQL/MongoDB/MinIO — is written in the clear as far as the app is
  concerned. Encryption at rest is delegated to the storage/platform
  layer and the operator must configure it.
- **In-transit protection is inherited from the deployment target.** The
  app serves plain HTTP behind whatever ingress fronts it; the OpenShift
  overlay terminates TLS at the Route (see
  [DEPLOYMENT.md](./DEPLOYMENT.md)). There is no in-cluster mTLS between
  the backend, the workers, and the datastores.

### 7a. The direct-to-bucket upload path is only as tenant-safe as the S3 credential

Re-audit N13. `POST /webhooks/minio` takes the project from the object key --
`{project_id}/runs/{build}/upload_complete.json` -- and reads the run's result
files from that prefix (N10, R15). That makes the key prefix the tenant
boundary. The application enforces nothing past that point, and MinIO decides
who may write under which prefix.

**The drop-folder watcher (W34 STRAT-13) trusts bucket writers exactly as the
webhook does.** A beat task polls `<project id>/runs/` and `<slug>/runs/` of
every active project and queues each new `upload_complete.json` through the
same `ingest_test_run` path: the first key segment is the project, and the
sentinel's own `project_id` is ignored. It adds no credential and no endpoint.
The worker therefore checks the immutable deployment capability
`DROP_FOLDER_PRINCIPAL_ISOLATION` before its lock, feature flag, database, or
storage access; false is the default. Migration 0269 also switches the mutable
`drop_folder_watcher` flag off for new and untouched installs. Both controls
must be enabled before polling can ingest a sentinel.

**The bundled credential boundary.** Every Compose file and the Kubernetes
secret template provide one `MINIO_ACCESS_KEY` / `MINIO_SECRET_KEY` pair to the
backend, and versitygw maps it to `ROOT_ACCESS_KEY` / `ROOT_SECRET_KEY`. It can
read, overwrite, or delete
every project's objects, so it is an application/operator credential, never a
CI uploader credential. `backend/scripts/simulate_upload.py` deliberately does
not read those variables or create buckets; it requires separate
`DROP_FOLDER_UPLOAD_ACCESS_KEY` / `DROP_FOLDER_UPLOAD_SECRET_KEY` values. If an
operator nevertheless copies the root pair into CI, storage isolation is lost,
but the default-false deployment gate still prevents the watcher from turning
an attacker-chosen project prefix into a run.

**Policy: one MinIO user per project, allowed to add objects under its own
prefix only.** Give each project's CI its own MinIO user, keep the root
credential for the backend and operators, then explicitly enable the
application gate:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": ["s3:PutObject"],
      "Resource": ["arn:aws:s3:::<bucket>/<project_id>/*"]
    }
  ]
}
```

The bundled object store (versitygw) runs with a single root account: it has no
per-user accounts configured, so on it the policy above cannot be applied.
Shipped Compose and Kubernetes configuration therefore leave
`DROP_FOLDER_PRINCIPAL_ISOLATION=false`, and the worker refuses drop-folder
polling even if its feature flag is turned on. Keep the S3 credential out of CI
entirely and send results through the API (`POST /api/v1/ingest/file` with a
project-scoped streaming API key), which needs no S3 credential at all. With a
MinIO-compatible server that supports users and policies, first apply and test
the policy below, then set `DROP_FOLDER_PRINCIPAL_ISOLATION=true` on every
worker and enable `drop_folder_watcher`. The `mc` alias `local` points at the
server with the operator credential; `<bucket>` is `MINIO_BUCKET_NAME`:

```sh
PROJECT=<project_id>          # the UUID the project's runs are filed under
BUCKET=<bucket>
sed -e "s#<bucket>#${BUCKET}#" -e "s#<project_id>#${PROJECT}#" uploader-policy.json \
  > "uploader-${PROJECT}.json"            # the JSON above, saved as uploader-policy.json
mc admin policy create local "uploader-${PROJECT}" "uploader-${PROJECT}.json"
mc admin user add local "ci-${PROJECT}" "$(openssl rand -hex 24)"   # hand this pair to that CI only
mc admin policy attach local "uploader-${PROJECT}" --user "ci-${PROJECT}"
# Check it: the project's own prefix is writable, a neighbour's is not.
mc alias set ci "$MINIO_ENDPOINT" "ci-${PROJECT}" "<its secret>"
mc cp ./upload_complete.json "ci/${BUCKET}/${PROJECT}/runs/probe/upload_complete.json"      # succeeds
mc cp ./upload_complete.json "ci/${BUCKET}/<another-project>/runs/probe/upload_complete.json"  # AccessDenied
mc rm "local/${BUCKET}/${PROJECT}/runs/probe/upload_complete.json"
```

Consequences to state plainly:

- **PutObject only.** The uploader cannot list, read, overwrite-then-read or
  delete, even inside its own prefix. S3 PutObject does overwrite an existing
  key, so a project's CI can replace its own earlier objects. That stays
  within the tenant.
- **Rotate by user.** `mc admin user disable local ci-<project>` revokes one
  CI without touching the others, which the shared root credential cannot do.
- **Explicit application gate.** The backend cannot introspect arbitrary S3
  policies, so `DROP_FOLDER_PRINCIPAL_ISOLATION=true` is an operator
  attestation, not policy discovery. The default false value prevents the
  bundled root account from activating polling; verify the cross-prefix
  `AccessDenied` above before changing it.
- **The webhook secret is a different boundary.** `WEBHOOK_SECRET` (sent by
  MinIO as its `auth_token`) proves a notification came from MinIO. It says
  nothing about which uploader wrote the object.

Similarly, the audit tables in §6 are append-only **by application
convention** — no triggers, restricted grants, or WORM storage prevent
direct modification — and an enabled retention policy deliberately
deletes project-scoped audit rows past the audit clock.

MFA and lockout (§1, §1a) have their own boundaries, and they are the ones
an auditor will ask about:

- **An API key is a single-factor credential that bypasses MFA, permanently.**
  This is not an oversight — a CI pipeline cannot present a TOTP code — but it
  does mean a user subject to the policy can create a key and use it as a
  second way in. Treat key issuance as the sensitive operation it is: keys are
  per-user, listed under Settings → API Keys, revocable, and can be pinned to
  one project. There is currently no policy switch to forbid key creation for
  MFA-required roles.
- **Password-only sessions minted before the policy changed are challenged on
  refresh.** Turning the requirement on is enforced at `/auth/login` and
  re-evaluated against signed session assurance on every `/auth/refresh` — so
  a password-only session is bounced to enrollment within one access-token
  lifetime, while sessions established by MFA or SSO continue rotating. It is
  not enforced per request.
- **Lockout is per account, not per source.** An attacker who knows a username
  can lock its owner out for the cooldown by failing enough times. The window
  is bounded (default 15 minutes), failures while already locked do not extend
  it, and `scripts/mfa_breakglass.py` clears it — but the denial-of-service is
  real and inherent to lockout. Set `lockout_enabled: false` if that trade is
  wrong for your deployment.
- **The lockout response leaks account existence.** A locked account answers
  429 with `Retry-After` to every sign-in attempt, whatever the password, so
  any caller who names a locked account learns that it exists and is locked.
  The answer does not depend on the password (it used to: 401 for a wrong one,
  429 for the right one, which confirmed a correct guess during the lock). The
  `403 Account disabled` branch leaks the same class of fact. The alternative
  — a generic 401 — leaves a locked-out user retrying with no idea why.
- **`identity_events` still has no retention clock.** MFA verification
  failures and lockouts write rows there, so a sustained credential-stuffing
  campaign grows that table without bound (the retention purge does not touch
  it — the table has no project scope). This is why there is deliberately *no*
  per-attempt `LOGIN_FAILED` event: the MFA events that exist are either
  operator-initiated or bounded by the lockout threshold. A SAML response
  refused before its signature verifies is logged, not stored, and the SSO
  sign-in routes are rate limited. Prune out-of-band if volume becomes a
  problem, but keep the `SCIM_USER_CREATED` rows: they mark the accounts an
  unbound SCIM token may manage.
- **Recovery codes are 80-bit values protected by a plain SHA-256 digest**,
  not a password KDF. That is adequate because there is nothing to
  brute-force at that entropy — the same reasoning as `ApiKey.key_hash` — but
  it is a deliberate choice, not an omission.

Access-token revocation (§1) **fails closed** as of 2026-08-03: when the
revocation store (Redis) cannot be consulted, `get_current_user` answers
**503**, not 401 — the honest signal is "revocation cannot be verified
right now", and 401 would send the SPA into a re-login loop that cannot
succeed.

> **Correction (2026-08-05): between 2026-08-03 and 2026-08-05 that 503
> did not reach clients.** `get_current_user` raised it correctly, but the
> shared dual-auth dependency it is called from
> (`get_current_user_or_api_key` / `get_api_key_context`, injected
> router-wide by `bootstrap.register_routers`) caught **every**
> `HTTPException` from the bearer path in order to fall through to the
> `X-API-Key` path, and ended at a generic 401 "Authentication required".
> Since no route depends on `get_current_user` directly, the documented
> behaviour was unobservable: a Redis outage arrived at the SPA as
> 401-everywhere and produced exactly the re-login loop described above.
> **As of 2026-08-05 only a 401 from the bearer path falls through to the
> API key**; every other status — 503 today, any future 429/5xx —
> propagates unchanged, `Retry-After` header included. The paragraph below
> now describes what clients actually receive.

Two consequences worth stating plainly:

- **A Redis outage is an authentication outage.** `/auth/login` and
  `/auth/refresh` are Postgres-only and keep working — they will happily
  mint tokens — but every request carrying one gets 503 until Redis
  returns. Recovery is to restore Redis. An operator who consciously
  accepts unenforced revocation can set `AUTH_REVOCATION_FAIL_OPEN=true`
  and restart; it is environment-only (no in-app toggle), defaults to
  false, and logs an ERROR on every use.
- **The write path depends on the environment.** `revoke_jti` /
  `revoke_all_user_tokens` write to PostgreSQL first and to Redis as a
  cache. With `APP_ENV` `production` or `staging`, a failed PostgreSQL
  write raises and the handler answers 503, so a sign-out or password
  change is never reported as done when it was not recorded. In
  `development` the failure is logged at ERROR and the call goes on, so a
  revocation issued during an outage is lost. Refresh-token revocation is
  in PostgreSQL in every environment; an access token is otherwise bounded
  by `JWT_ACCESS_TOKEN_EXPIRE_MINUTES` (30 by default).

## 8. Mapping these properties to control families

For the auditor-facing view — which of these properties supports which
SOC 2 / GDPR / HIPAA control family, with the concrete surface to point
at and the limitation on each — see
[user-guide/compliance.md → Control-family mapping](../user-guide/compliance.md#control-family-mapping).
It is framed as **enablement, not certification**, and it carries an
explicit
["what TestLookup does NOT provide"](../user-guide/compliance.md#what-testlookup-does-not-provide)
section plus an evidence-gathering quickstart. Content is not duplicated:
this document explains how the properties work, that one says which
control question each answers.

## 9. What enforces all this

These properties are guarded, not aspirational: the quality-gate suite
(`scripts/quality_gate.py`) and architectural tests ratchet the conventions —
authorization guards on id-bearing routers, transaction boundaries, the
offline-gate list, tenant scoping patterns — so a PR that violates one fails
CI rather than relying on review memory. See
[DEVELOPER_GUIDE.md](./DEVELOPER_GUIDE.md) for the full gate list.
