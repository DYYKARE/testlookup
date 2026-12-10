# Administration & settings

The operator side of running TestLookup: who can do what, people and projects, sign-in (SSO, SCIM, MFA, lockout), integrations and notifications, the AI agents, commit attribution, retention, and backup, restore and upgrades.

What each settings page shows, field by field, is in the in-app guide: **Settings and administration** (`/docs/administration` on your instance, source [administration.md](../frontend/src/content/guide/administration.md)). This page does not repeat it; it covers the decisions and procedures behind those pages.

## Roles and access

Each person has a **role** for the whole instance and, in every project they belong to, a **project role**. Project membership decides which projects a user sees; the roles decide what they can do there. There are ten roles.

**Five ranks**, each including the abilities of those below it: `VIEWER` < `TESTER` < `QA_ENGINEER` < `QA_LEAD` < `ADMIN`.

**Four job roles** for the rest of a release team, and one for AI agents:

| Role | For |
|---|---|
| `RELEASE_MANAGER` | Owns each release end to end: readiness, sign-offs, the go / no-go call |
| `PROJECT_MANAGER` | Owns the schedule: phase dates, plan assignees, risks, status reports |
| `PRODUCT_MANAGER` | Owns requirements and acceptance: acceptance criteria, UAT, acceptance sign-off |
| `DEVELOPER` | Fixes what breaks: triages their own failures, proposes quarantine, links fixes |
| `AGENT` | A registered AI agent. Never given to a person |

A job role ranks as `VIEWER`. Until the pages built for each job are released (release cockpit, delivery plan, feature readiness, developer inbox), someone whose only role is a job role reads what a viewer reads and changes nothing.

**Extra roles.** A person can hold job roles on top of their role: a QA engineer who is also the release manager, a developer who is also a product manager. The role alone sets the rank; extra roles only add what those jobs may do. Administrators set them under **Users** (Edit, Add User, Invite User) for the whole instance, and under **Members & access** (**Extra roles** under a member) for one project.

**The lower of the two decides.** In a project, what someone may change is what both their instance roles and their project roles allow. A QA lead who is a viewer in one project only reads there; a viewer given QA lead in a project still cannot change anything there. What they may read follows the project role.

**Who may give which role.** Only administrators change instance roles and instance extra roles, and only administrators give the release manager, project manager and product manager roles, in any project: those people own sign-offs, schedules and acceptance. A QA lead may give any other project role, or project extra role, when they hold every permission it carries in that project: they can make someone a developer, tester, QA engineer or viewer there, but not an administrator. **Members & access** offers a QA lead only the roles they may give (a manager role a member already holds stays shown, and can be removed). The refusal names what is missing. Nobody changes their own role, and these pages never give `AGENT`.

**SSO, SCIM and MFA.** An identity-provider group mapped to a job role adds it as an extra role; it never competes for the rank (see [Single sign-on](#single-sign-on-saml-and-scim)). Release and product managers sign off releases, so an MFA policy that applies from QA lead up covers them; **Also require it from** names job roles that need MFA whatever the level (see [Workspace policy](#workspace-policy-admin)).

The pages below are offered by rank:

- **The settings area** (the sidebar's **Admin**, `/settings` and every settings page except **Profile**, **My notifications** and **My API keys**) needs **`QA_LEAD` or `ADMIN`**.
- **Administrator only, read and write**: **SSO & identity**, **Feature flags**, **MFA & lockout**, **Retention & purge** (the pages, which only an administrator is offered; through the API a QA lead can also read the MFA policy, and any project member a project's retention policy), **Project data** (import and reset; a QA lead with the project can export), changing user roles and project membership, generating streaming (project-bound) API keys.
- **QA leads can read, administrators change**: **AI configuration**, **Integrations** (Jira, Splunk, OpenShift, Slack, Teams), **Email (SMTP)**, **Data & storage**, **LLM cost budget**, **Gate policies**, the **AI evaluation** write actions, and the audit dashboard's CSV export.
- **QA leads**: projects, releases and their phases, linking runs to releases, ownership rules, team channels, outbound webhooks, quarantine decisions, AI-report reviews, gate overrides, agent policies, workflows.
- **QA engineers**: sending results, owning API keys, triage, corrections, defects, suites and test cases.

Some pages show a button to a QA lead that the API then refuses (for example **Save** on Email (SMTP), the audit **Export CSV**, editing gate policies, deleting a release). The API's rule is the one listed above.

## People & projects

- **Projects** (`/projects`) — create, edit and archive. Each project is the tenancy boundary: its own runs, owners, policies, API keys and caches. Creating a project makes the creator a member and auto-provisions the project's default QA-lead user (see [Test catalog governance and ownership](test-management.md#the-default-qa-lead)). **Archive** is a soft delete that also revokes the project's credentials. An administrator can bring it back with **Restore** on the **Archived** tab; its API keys stay revoked, and its shared QA-lead account stays off until someone uses **Reset QA Lead password** under **Users** › **Project access**. An archived project's runs are left out of all-projects digests.
- **A project's integration fields** (Edit Project, `PUT /api/v1/projects/{id}`): **Splunk Index** (`splunk_index`) is the index the AI's Splunk look-ups search for this project, ahead of the deployment's `SPLUNK_INDEX`; **OCP Namespace** (`ocp_namespace`) is used for a run that names a pod but no namespace, ahead of the saved **Default Namespace** and `OCP_DEFAULT_NAMESPACE`. Both are checked when saved: an index of letters, digits, `_` and `-` (1-80 characters, starting with a letter or digit, so nothing else can reach the search), a namespace that is a DNS label (lowercase letters, digits and `-`, at most 63). A refused value answers `422` with the rule, shown under the field. An empty value clears the field (the deployment's value applies). A value stored before this check that breaks it is refused when used, not rewritten. **Jenkins Job Pattern** left the form: no code ever read it; the column, the API field and the MCP `create_project` parameter stay for older clients, and a stored value is kept.
- **Suggest Jira epics for recurring failure clusters** (Edit Project, `QA_LEAD`; the `PUT /api/v1/projects/{id}` field `cluster_epic_suggestions`, column `projects.cluster_epic_suggestions`): when ticked, a systemic flake cluster whose tests failed together in 3 or more runs offers **Create epic for this cluster** on Failures. Nothing is filed until someone clicks it. Off by default for every project, existing ones included. See [Epics for recurring failure clusters](defects.md#epics-for-recurring-failure-clusters).
- **Users** (`/users`) — QA leads see the list; administrators **Add User** (a temporary password, shown once, that must be changed at first sign-in), change roles inline, edit, and activate or deactivate accounts. Deactivating an account signs the person out everywhere and revokes their API keys; reactivating it lets them sign in again, but the old sessions and keys stay revoked, so they create new keys. An account's e-mail must be on an ordinary domain: the server refuses reserved ones such as `.local`, `.test` and `.localhost` (Add User, Invite User and Edit User show the reason in the form). Roles gate what pages show: only QA leads and administrators get the team scope in the Inbox. **All Projects** in the top bar follows membership, not role: administrators get it over every project, anyone who belongs to two or more projects gets it over their own projects only, and someone in one project keeps that project selected.
- **Members & access** (`/users?tab=project-members`) — per-project membership and roles, and the project's default QA lead. Administrators add, change and remove members (removing someone also revokes the API keys they bound to that project, unless they are an administrator); QA leads can reset the default QA lead's password.
- **Self-registration** is off by default (`REGISTRATION_ENABLED=false`): the sign-in page hides **Register** and `POST /api/v1/auth/register` answers 403. Turn it on only if everyone who can reach the instance may have an account. A self-registered account is a `VIEWER` in no project and must change its password at first sign-in; it sees no data until you add it to a project. The endpoint is rate-limited to 5 a minute.
- **Invitations.** **Invite User** records an invitation, but there is not yet a page that accepts it; create accounts with **Add User** instead.
- **Development quick login.** The sign-in page's passwordless "quick login" panel exists only in development frontend builds, and the backend honours it only with `APP_ENV=development` and `DEV_AUTO_LOGIN_ENABLED`. A production build never shows it.

## Single sign-on (SAML) and SCIM

TestLookup supports **SAML 2.0** and **OpenID Connect** single sign-on (no LDAP) and **SCIM 2.0** provisioning. Both are off until the deployment enables them:

| Setting | Default | Meaning |
|---|---|---|
| `SSO_ENABLED` | `false` | Turns SAML sign-in on |
| `SCIM_ENABLED` | `false` | Turns the SCIM 2.0 API (`/api/v1/scim/v2`) on |
| `SAML_SP_ENTITY_ID` | a placeholder URL | TestLookup's entity ID as the service provider; set it to your own URL |
| `SAML_BASE_URL` | `http://localhost:8000` | The public base URL used to build the ACS URL; set it to your instance's public URL |
| `PUBLIC_BASE_URL` | first `CORS_ORIGINS` entry | The URL users open; after the identity provider signs someone in, the browser returns to `<PUBLIC_BASE_URL>/sso/callback` |
| `SAML_ALLOW_IDP_INITIATED` | `false` | Accept identity-provider-initiated sign-ins (weaker replay protection) |
| `SAML_CLOCK_SKEW_SECONDS` | `60` | Allowed clock drift |
| `SSO_ADMIN_FALLBACK_ENABLED` | `true` | Administrators may still use password sign-in when SSO is required |
| `SSO_ALLOW_PRIVATE_IDP_ENDPOINTS` | `false` | Let **Test Connection** reach an identity provider on a private address |
| `SSO_MAX_PROVISIONED_ROLE` | `ADMIN` | The highest role SSO or SCIM may grant; set it lower (for example `QA_LEAD`) to refuse identity-provider-driven admin grants |

Where these go for your deployment is in the [configuration reference](../docs/operations/configuration.md).

Then, in **Settings → Security & access → SSO & identity** (administrators):

1. **SSO Configuration**: enter the identity provider's **IdP Entity ID**, **IdP SSO URL** and **IdP Certificate (PEM)**; TestLookup's **SP Entity ID** and **SP ACS URL** (`<SAML_BASE_URL>/api/v1/sso/acs`; the SP metadata is at `/api/v1/sso/metadata`); an optional **Group Attribute**; the enforcement (**Optional (password login allowed)** or **SSO Required (admin fallback only)**); and the **default role** for new SSO users (Viewer, Tester, QA Engineer or QA Lead). Mapping identity-provider groups to roles (`role_mapping`) is set through the SSO configuration API (`/api/v1/sso/configs`). A group mapped to a rank sets the user's role (the highest wins); a group mapped to a job role adds it as an extra role. When the mapping names a job role, each sign-in sets the user's extra roles to what their groups give; otherwise an administrator manages them. SCIM group mappings to a project work the same way: the highest rank is the project role, job-role groups add project extra roles, and leaving the group removes them.
2. **Test Connection** checks the certificate and reaches the identity provider's SSO URL.
3. **Activate**. Activating an **SSO Required** configuration asks for confirmation, because password sign-in then works only for administrators (and only while `SSO_ADMIN_FALLBACK_ENABLED` is on).
4. For provisioning, **SCIM Tokens → Generate Token** (shown once) and give it to the identity provider with the SCIM base URL `<your API URL>/api/v1/scim/v2`.

Sign-in is started by TestLookup: **Sign in with SSO** sends a SAML request to the identity provider and returns the user to the page they started from. TestLookup's requests are unsigned, so an identity provider that insists on signed requests will refuse them. Single logout works in one direction. When the identity provider ends a session and the configuration has an **IdP SLO URL**, the provider's signed logout request ends that user's TestLookup sessions as well (IdP-initiated SAML single logout). Signing out of TestLookup does not sign the user out of the identity provider. Details: [Single logout](../docs/operations/integrations.md#single-logout-idp-initiated).

**Identity Events** shows sign-ins, provisioning and role changes for the last 30 days; **Sync Status** shows federated users, the last SSO sign-in and SCIM sync, and recent failures. Sessions established through SSO are exempt from the local MFA requirement below.

### When your identity provider deletes a user

On the **SCIM Tokens** tab, **When your identity provider deletes a user** decides what a SCIM `DELETE` does, for every token:

- **Deactivate the account (default)** — the account is switched off and kept. The person can no longer sign in or use the API: their sessions end and their API keys are revoked. An administrator can reactivate them; they then sign in again and create new keys. This is what happens until you change the setting.
- **Erase the person's data — cannot be undone** — the identity provider's `DELETE` runs the same erasure an administrator can start from **Users** ([Personal data](compliance.md)): the person is signed out and their sessions, tokens and API keys stop working at once, then their account is pseudonymised in the background. Audit records are kept, as the law allows. If the person had asked for erasure, that request is marked accepted. Choosing it shows a warning and the box **I understand an erasure cannot be undone**, which you must tick before **Save**.

Only an administrator signed in to the app can change the setting (an API key can read it, not change it). Every change is written to the settings audit log and appears in **Identity Events** as `SCIM_DELETE_ACTION_UPDATED`, by the administrator who made it.

In erase mode, an erasure the identity provider starts appears as `SCIM_USER_ERASURE_STARTED` in **Identity Events**, and in the person's **Personal data** panel under **Users**, with the requester shown as "Your identity provider (SCIM)". The identity provider retrying the `DELETE`, or deleting someone already erased, changes nothing.

**When the erasure is refused, the account is deactivated instead.** TestLookup never leaves a deleted user able to sign in. It refuses to erase a service or synthetic account, a person whose personal-data export is still running, and the last active administrator. In those cases the account is deactivated as in the default mode and a failed `SCIM_ERASURE_REFUSED` event (with the reason) appears in **Identity Events** and in **Sync Status** under recent failures. Once the reason is gone (for example the export has finished, or there is another administrator), erase the person by hand from **Users**.

## Multi-factor authentication & account lockout

Added 2026-08-05 (migration 0117). Before this, MFA had to come from your IdP over SAML and there was no lockout at all.

### Enrolling

Anyone can turn on MFA for their own account (**My profile → Two-Factor Authentication**), whether or not policy requires it.

1. Start enrollment. The server returns a base32 secret and an `otpauth://` provisioning URI; the UI renders it as a QR code and also shows the secret so you can type it into an authenticator that cannot scan.
2. Enter a six-digit code from the authenticator to confirm. **Nothing changes until you do** — an abandoned enrollment leaves the account exactly as it was.
3. Confirming enables MFA and shows **ten recovery codes, once**. Only their digests are stored, so nobody — including an admin with database access — can recover them later. Save them somewhere that is not the phone holding the authenticator.

Codes are standard RFC 6238 TOTP: six digits, 30-second period, and one step of clock drift tolerated in either direction. A code that has already been accepted cannot be used again, even within its own 30-second window.

### Signing in with MFA

Password first, then a second factor. The intermediate token the server hands back between the two steps is **not** a session — it is only accepted by the verification endpoint, and it expires in five minutes and works exactly once. At the second step you can enter either an authenticator code or one of your recovery codes.

### Recovery codes

- Ten codes, single-use, formatted `XXXX-XXXX-XXXX-XXXX`. Spacing and case do not matter when you type one back.
- Using one consumes it permanently. The response tells you how many are left.
- You can reissue the whole set at any time (password + a live second factor required). **Reissuing invalidates every previous code**, including unused ones.
- Running out is not a lock-out on its own — you can reissue while you still have your authenticator. It becomes a lock-out only if you lose the authenticator *and* have no codes left, which is what breakglass is for.

### Turning MFA off

Requires your password **and** a live second factor. If workspace policy requires MFA for your role, you cannot turn it off — an admin has to change the policy or use breakglass.

### Workspace policy (admin)

**Settings → Security & access → MFA & lockout** (administrators). Workspace-wide:

| Setting | Default | What it does |
|---|---|---|
| Require MFA to sign in | off | Master switch for the requirement. Enrollment is always *available* regardless. |
| Applies to | everyone | MFA is required for the chosen role **and every role above it**, or for everyone. Release and product managers count as QA lead here. |
| Also require it from | none | Job roles (release manager, project manager, product manager, developer) that need MFA whatever **Applies to** says, held as a role or an extra role. Off while the policy applies to everyone. |
| Lock accounts after repeated failures | **on** | See below. |
| Failed attempts before lockout | 10 | Consecutive failures before the account locks (3–100). |
| Lockout duration | 15 min | How long the lock lasts (1–1440 minutes). |

Turning the requirement on takes effect immediately for new password sign-ins. The next token refresh rechecks policy for existing sessions. Affected users sign in again to enroll or verify their authenticator.

**SAML and OIDC sign-ins are exempt from local MFA policy.** Your identity provider handles authentication for those sessions. Password sign-in follows workspace MFA policy for federated and SCIM-provisioned accounts as well. Linked users who enroll a local authenticator can manage its recovery codes in **Profile → Security**. Workspace policy prevents disabling a required local authenticator on a linked account.

After upgrading, older refresh tokens without a recorded authentication method are treated as password-only. Affected users may need to sign in once more through their identity provider or complete local MFA to renew their session.

**API keys are never challenged.** A key embedded in a CI pipeline cannot type a TOTP code, so keys keep working when you turn the policy on. The flip side is that a key is a single-factor way into the account, so treat key issuance as a sensitive grant — keys are per-user, listed under **My API keys** (and, for project-bound keys, **Streaming API keys**), and revocable. Keys *can* read MFA status but cannot enroll, disable, or reissue recovery codes.

### Account lockout

**This is on by default.** After 10 consecutive failed attempts — failed passwords and failed second factors both count — the account locks for 15 minutes and answers `429` with a `Retry-After` header even for the correct password.

- A **completely** successful sign-in resets the counter. A correct password followed by a failed second factor does not.
- Failures while the account is already locked do **not** extend the lock, so someone hammering an account cannot keep its owner out indefinitely.
- The lock expires on its own. There is nothing to clear manually in the normal case.
- Counters live on the user row in PostgreSQL, so the limit is genuinely global — it is not per-worker and it survives a restart. (The separate per-IP rate limits on the auth endpoints are in-process and per-worker; they are anti-automation, not account protection.)
- Attempts against a username that does not exist are never counted. Only the per-IP rate limit applies there.
- Every lock writes an `ACCOUNT_LOCKED` row to the identity event trail.

`identity_events` has **no retention clock** — the per-project purge does not touch it, because the table has no project scope. If a sustained attack inflates the table, prune it out-of-band.

### Breakglass — lost authenticator, no recovery codes left

There is deliberately no admin button for this: an endpoint that resets *someone else's* factor is an account-takeover primitive. It is a script, run with deployment-level access:

```bash
# Inside the backend container:
MFA_BREAKGLASS_ENABLED=true python /app/scripts/mfa_breakglass.py \
    --user alice@example.com \
    --operator "on-call: sam" \
    --reason "lost phone, recovery codes exhausted, identity verified by video"

# Kubernetes:
kubectl -n testlookup exec -it deployment/testlookup-backend -- \
    env MFA_BREAKGLASS_ENABLED=true python /app/scripts/mfa_breakglass.py \
    --user alice --operator "sam" --reason "..."

# Inspect without changing anything (no env gate needed):
python /app/scripts/mfa_breakglass.py --user alice --dry-run
```

- **`MFA_BREAKGLASS_ENABLED` must be set in the backend environment.** It is environment-only, defaults to false, and there is no in-app toggle. This mirrors `SSO_ADMIN_FALLBACK_ENABLED`.
- `--reason` is mandatory. It is written to the audit trail.
- The reset clears MFA (flag, seed, and every recovery code) and any active lockout, in one transaction with an `MFA_BREAKGLASS_RESET` identity event.
- `--keep-lockout` clears MFA but leaves an active lock in place.
- The user then signs in with their password alone. **If policy requires MFA for their role, their very next login hands them an enrollment challenge.**

### If MFA stops working for everyone at once

One failure mode is worth recognising on sight: **`503` at sign-in with "MFA is enabled but its stored secret cannot be read"**.

TOTP seeds are encrypted with a key derived from `APP_SECRET_KEY`. If that key is rotated without carrying the old one in `APP_SECRET_KEY_PREVIOUS`, every enrolled seed becomes undecryptable. TestLookup refuses those logins rather than treating an unreadable seed as "this user has no MFA". Fix it by restoring the previous key in `APP_SECRET_KEY_PREVIOUS` and restarting. If the old key is genuinely gone, use breakglass per affected user and have them re-enroll.

## Connecting to your world

Everything outbound — Jira, Splunk, OpenShift, Slack, Teams, email to an outside relay, outbound webhooks, GitHub, GitLab, a hosted LLM — is **subordinate to `AI_OFFLINE_MODE`**, which defaults to `true`: in a default install these are inert regardless of their own settings. Turn outbound mode on deliberately, or use the narrow allow-lists (`OFFLINE_NOTIFICATION_ALLOWED_HOSTS` for the deployment-wide Slack, Teams and SMTP destinations; `OFFLINE_EMAIL_ALLOWED_RECIPIENT_DOMAINS` for email recipients). Every outbound client honours a corporate CA bundle (`HTTP_CA_BUNDLE`). The environment variables for each integration are in the [integrations reference](../docs/operations/integrations.md).

### Integrations (`/settings/integrations`)

One card per integration; QA leads can read, administrators save. Tokens and webhook URLs are stored encrypted and never returned (the page shows **(set)**). **Save Integrations** sends only the fields the reader changed, and the server stores the saved row plus those changes, never the environment's values.

| Integration | Fields | Used for |
|---|---|---|
| **Jira** | Domain, Email, Default Project Key, API Token | One-click issues, recurrence notes, status sync-back, the tickets the triage stage, defect promotion and `POST /api/v1/integrations/jira` file. See [Issue trackers and defect automation](defects.md) |
| **Splunk** | Base URL, API Token | Log evidence for the AI analysis (the Splunk look-ups) |
| **OpenShift / Kubernetes** | API URL, Default Namespace, Service Account Token | Pod and event evidence for the AI analysis, and a sentinel run's pod metadata |
| **Slack** | Webhook URL | The shared notification channel and digests |
| **Microsoft Teams** | Webhook URL | The shared notification channel and digests |
| **Prometheus** | Base URL, Bearer token, Metric templates | Application metrics for the deep investigation's log stage (see [Prometheus](#prometheus-application-metrics) below; saved here only, no environment fallback) |

**Which value applies** (the same rule for every runtime path, the health probes included; first match wins):

| Key | Order |
|---|---|
| any outbound call | `AI_OFFLINE_MODE=true` refuses it (read live, never cached) |
| Splunk index | the project's **Splunk Index** (non-empty) → `SPLUNK_INDEX` |
| OpenShift namespace of a run | the run's own namespace → the project's **OCP Namespace** → the saved **Default Namespace** → `OCP_DEFAULT_NAMESPACE` |
| every other text field or switch | the value saved here (a non-empty text, any saved switch) → the environment variable |
| every token | the stored secret → the environment variable (clearing a token hands it back to the environment) |
| GitHub / GitLab | per project only (`/settings/github`, `/settings/gitlab`); `GITHUB_TOKEN` feeds only the deployment-wide GitHub row of Integration health |

A text field saved empty counts as never saved, so the environment applies again; a saved switch always counts (saved off beats `SPLUNK_ENABLED=true`). `GET /api/v1/settings/integrations` lists in `environment_fields` the fields whose shown value comes from the environment (never the value), and the page writes **From the deployment environment** under each (a token: **(set in the environment)**). A save reaches every worker within 30 seconds (each process caches the resolved configuration that long; the saving process at once).

> **Upgrading.** Before this release the page re-sent every field it showed, so the first save of an install copied the environment's values into the stored row, and a later change to the environment never reached them. Such a copy does not show **From the deployment environment**. To hand a field back to the environment, empty it and save.

**Targets are checked.** A Splunk base URL, an OpenShift API URL or `https://<Jira domain>` that resolves to a loopback, link-local (`169.254.169.254` included) or unspecified address is refused at save (`422`, `Target host is not allowed`, nothing stored) and again before every call, before a token is sent. RFC 1918 addresses are allowed (on-premises Splunk and OpenShift), and so is a host that does not resolve yet. A URL must be `http://` or `https://` with a host and no user name or password; the Jira domain is a host name (optionally `:port`) without a scheme or path; the Default Namespace is a DNS label.

**Slack's channel** is the one the incoming webhook was created for: the former **Default Channel** field changed nothing and is gone. The API still accepts `slack_default_channel` and ignores it (it is never stored); the read still returns it, marked deprecated. Route a team's alerts to another channel in **Team channels** (below).

There is no test button on this page except the Prometheus card's **Test connection**; **Integration health** probes each connection.

### Prometheus (application metrics)

The **Prometheus** card on `/settings/integrations` (administrators save; QA leads read and test) points the deep investigation's **Log intelligence** stage at the **system under test's** Prometheus. It is not TestLookup's own: the `PROMETHEUS_URL` environment variable stays the Performance page's self-monitoring server and is never used here, and this block has **no environment fallback** (nothing is queried until an administrator saves it).

- **Enabled**, **Base URL** (for example `http://prometheus.monitoring:9090`; checked like the hosts above: a loopback, link-local or unspecified address is refused at save and again before every call, before the token is sent; RFC 1918 is allowed) and **Bearer token** (optional; stored encrypted in `secret_refs`, never in the settings row, shown as **(set)**; a `vault:<path>#<key>` value is stored as a Vault reference and shown **(set — Vault)**; saving it empty clears it).
- **Metric templates**: up to 12, each an id (`a-z`, digits and `_`, 2-40 characters, starting with a letter), a label, a unit (`seconds`, `bytes`, `ratio`, `per_second` or `count`) and a PromQL expression containing `{service}` exactly where the service name goes. Until you save your own, four defaults are used (**Defaults in use**): p95 latency, 5xx error rate (label `service`), memory working set and CPU usage (label `container`). **Use the defaults** clears your list. Only these templates are ever queried: the stage passes template ids, never PromQL; the service name must be a plain label value (letters, digits, `_`, `.`, `:`, `-`, at most 128 characters) and is escaped before it is substituted.
- **Offline mode refuses every query** (`AI_OFFLINE_MODE=true`, read live): there is no exception for an in-cluster Prometheus. The stage records "Prometheus lookup disabled: offline mode" and the probe reads **skipped**.
- **What the stage records.** For each of the first 3 failure clusters that name a service (the analysis's, else the failing result's `service_name`, which JSON ingest results may carry) and a failure time, it asks up to 4 templates for the 15 minutes before the failure plus 2 minutes after, against the 15 minutes before that as the baseline (at most 120 points per series), and writes one sentence per series: "p95 latency for checkout rose 3.1× in the failure window" (1.5× or more counts as a rise), "… stayed within 1.1× of its baseline in the failure window" or "…: no data before the failure window to compare with", with an evidence reference (source `prometheus`). The run's **Evidence** tab shows them under **Specialist evidence → Log intelligence** with a sparkline. Nothing else Prometheus returns is kept (label values are dropped). When it cannot ask, it says why: "metrics unavailable: Prometheus is not configured", "… the Prometheus integration is switched off", "… Prometheus timed out" (the 10-second timeout is never "no data"), "… Prometheus refused the token (HTTP 401)", "… the failures name no service and failure time". The metrics never change the stage's own status.
- **Test connection** (on the card) and **Integration health** probe the **saved** settings with `GET {base}/api/v1/status/buildinfo`: **healthy** "Prometheus API reachable", **auth error**, **timeout**, **down** "Target host is not allowed (…)", or **skipped** "Prometheus is switched off or has no URL" — not configured is never shown as healthy.

API: `GET` / `PUT /api/v1/settings/integrations` carry `prometheus_enabled`, `prometheus_base_url`, `prometheus_token_set` (read only; the token is never returned), `prometheus_bearer_token` (write only), `prometheus_metric_templates` (`[]` restores the defaults) and `prometheus_templates_source` (`saved` or `default`). A template without `{service}`, a duplicate id or a 13th template is refused with `422` under the field. `POST /api/v1/integration-health/probe?provider=prometheus` probes it.

### Email (SMTP) & channels (`/settings/notifications`)

The SMTP relay: host, port, from address, optional username and password, and **Implicit TLS** (port 465) or **STARTTLS** (587 or 25); plain SMTP is not supported. **Send test email** sends to your own address using the **saved** settings, and applies the offline allow-lists. Saving needs an administrator. Each person's event choices live on their own **My notifications** page, which can also point at a personal Slack or Teams webhook (personal and team webhooks are not covered by `OFFLINE_NOTIFICATION_ALLOWED_HOSTS`).

**Project notification policy** (the third card, `QA_LEAD`; `GET/PUT /api/v1/notifications/projects/{project_id}/transition-policy`, also the MCP `get_transition_policy` / `set_transition_policy` tools): for the project selected in the top bar, which events are sent at all, whatever each person ticked. A project with no saved policy reads "Using defaults: state changes ON, every run OFF."; a project that existed before migration 0103 has an explicit row with state changes off and every run on. Each change is recorded in the activity feed as `notification_policy.updated` ("Notification policy changed: every run").

| Switch (field) | Governs |
|---|---|
| **Notify on every run** (`per_run_events_enabled`) | `run_failed`, `run_passed`, `high_failure_rate` |
| **Notify on state changes** (`transitions_enabled`) and the seven boxes (`enabled_events`) | `test.newly_failing`, `test.recovered`, `test.newly_flaky`, `test.quarantined`, `test.unquarantined`, `test.quarantine_stale`, `test.ready_to_unquarantine` |
| **Failed runs in a row before "Test newly failing"** (`consecutive_failure_threshold`, 1-20, default 2) | When `test.newly_failing` fires |
| (not governed) | `ai_analysis_complete`, `quality_gate_failed`, `test.newly_slow`, `suite.newly_slow` |

On **My notifications**, each event the selected project's policy will not send carries a note ("Not sent in Checkout: per-run notifications are off"). If the policy cannot be read the dispatcher sends anyway (it fails open), so no note is shown.

**Quality gate failed** (`quality_gate_failed`) is delivered on a recorded transition into `NO_GO`: a release or phase gate evaluation (`POST /api/v1/releases/{id}/gate/evaluate`, or the phase route, with `record=true`) whose previous recorded verdict was not `NO_GO`; a run's release-readiness decision published as `NO_GO` by the analysis pipeline (not while the review gate withholds it as `PENDING_REVIEW`); or a QA lead's override into `NO_GO`. One delivery per subscriber and channel per decision; evaluating again while still `NO_GO` adds nothing. The in-app entry links to `/releases/<id>` (QA lead and above) or `/release-gate/<run>`; email, Slack and Teams go through the relay, offline-gated as every notification. The legacy event `flaky_test_detected` never had a producer: migration 0220 rewrote stored preferences to `test.newly_flaky`, and the API stores it as `test.newly_flaky` from now on.

### Team channels (`/settings/team-channels`)

For each team named in the ownership rules, a Slack webhook, Teams webhook or email destination (`QA_LEAD`). A failing test's alerts go to the owning team's channel; a cluster goes to the team owning more than half of its tests; anything else (no channel, unowned, mixed ownership, failed delivery) falls back to each person's own notification settings.

### Outbound webhooks (`/settings/webhooks`)

Per-project subscriptions that POST events to your own HTTPS endpoints.

> **On for new installs.** Delivery needs the `outbound_webhooks` feature flag and `AI_OFFLINE_MODE=false`. Migration 0224 turns the flag on for a new install only; an upgraded install keeps its stored value (off unless an administrator turned it on: `PATCH /api/v1/feature-flags/outbound_webhooks {"enabled_global": true}` or **Feature flags**). The page does not show a banner when the flag is off: **Test** answers "No delivery enqueued — check that outbound_webhooks is enabled, AI_OFFLINE_MODE is off…" and **Replay** answers `503`.

- **Events**: `run.completed`, `defect.promoted`, `defect.create_requested` (the Jira form's fallback, see [defects.md](defects.md#no-jira-use-the-webhook-fallback)), `release.decided`, `flaky.quarantined`, `quota.exceeded`.
- **Headers**: `X-TestLookup-Event` (the event type), `X-TestLookup-Delivery` (a delivery id), and, when the subscription has a secret, `X-TestLookup-Signature`: the hex HMAC-SHA256 of the raw request body, keyed with the secret. Verify it before trusting a payload.
- **Retries**: 408, 425, 429, 5xx and network errors are retried with backoff up to **Max retries** (default 5, at most 10); other 4xx responses fail at once. **Recent deliveries** lists the last 20 attempts, with **Replay** for failed ones.
- **Circuit breaker**: a subscription is paused after `breaker_threshold` deliveries in a row end `FAILED` or `DLQ` (**Pause after** on the form; 1-100, default 10). A delivery counts once, at its terminal status: a retried attempt does not count until its retries are spent (a read timeout is not a failure until then), while a refused or private target, a missing signing secret and a non-retryable 4xx count at once. "Webhooks disabled", "offline mode" and the relay's own dispatch errors never count (not the receiver's fault). A `SUCCESS` sets `consecutive_failures` to 0; `failure_count` still counts every failed attempt (the "✗ n" on the row). The pause writes `enabled = false`, `disabled_reason = "circuit_open"` and `disabled_at` in the delivery's own transaction, exactly once however many workers fail at the same moment; it emails the subscription's last editor and the project's QA leads (their bell lists it), records `webhook.circuit_opened` in the activity log ("Webhook … paused after N consecutive failures") and counts `testlookup_webhook_circuit_opened_total`. **Re-enable** (`PATCH /api/v1/webhooks/{id}` with the full body and `enabled: true`) sets the count to 0 and clears `disabled_*`; turning a subscription off yourself writes `disabled_reason = "manual"` and keeps the count. Events meanwhile create no delivery; failed deliveries can be replayed after Re-enable.
- **Private test receivers**: an outbound subscription must target a public address (checked at create, update and every delivery). `OUTBOUND_WEBHOOK_PRIVATE_ALLOWED_HOSTS` (exact host names, comma-separated, empty by default) lets a named private or loopback host through, reached through the shared client (`HTTP_CA_BUNDLE` honoured). Every QA lead of every project may then point a subscription at it: name a test receiver or a trusted internal endpoint only. It is separate from `WEBHOOK_PRIVATE_ALLOWED_HOSTS`, which covers chat servers, and offline mode still refuses every delivery.
- Creating, editing, testing and replaying need `QA_LEAD`.

### Digests (`/settings/digests`)

Scheduled summaries to email, Slack or Teams: **Daily** (dispatched at 07:00 UTC), **Weekly**, **Per Run** (all, failed only, or degraded only), **Per Release**, **Per Suite**, and **Weekly Retro** (see below).

- **Per Release** names one release of the subscription's project (`scope_type: "release"`, `scope_value`: the release id). It is sent after the AI summary of each run whose primary release, or any release it is linked to (`release_test_run_links`, a secondary link included), is that release. The API refuses a Per Release subscription without a release, with another project's release, or without a project (`422`); a Per Suite one needs a suite name. Subscriptions saved before this check that cannot deliver show **Not delivering — choose a release** (or **choose a suite**, or **its release no longer exists**) with the fix in their row.
- **Saved views.** A Daily or Weekly digest may name a saved **report view** of its project (`saved_view_id`; the views saved on Trends, Failures and the other reports, or made on the Saved Views tab). Its content is then filtered by the view's releases (the runs' primary release), suites (each run's effective suite) and window (when shorter than the period); the digest says so ("Filtered by view: …"), drops any release that no longer belongs to the project with a note, and leaves out the project-wide sections (flaky debt by team, hours saved). A view of another project, another user's unshared view, or a widget layout is refused (`422`). The release ids are re-checked against the project at every send.
- **Deleted views.** The subscription keeps the view's name (`saved_view_name`, migration 0221). When the view is deleted (`saved_view_id` becomes `NULL`) or its owner can no longer read it, the digest covers the whole project and says so in the row ("View deleted — this digest covers the whole project"), the preview and the delivered digest, until someone picks another view.
- **Preview Digest** takes the same view (`GET /api/v1/digests/preview?saved_view_id=…`).

**Attached analysis report**: tick *Attach analysis report* on a daily or weekly **email** digest for one project, and each delivery carries `testlookup-report-<project>-<date>[-weekly].html`: a single self-contained HTML file (inline styles and SVG charts, works offline) with the full window analysis — executive summary (unique tests across the window), runs, new-vs-recurring failures with top failing tests and clusters, the failure-kind split, flaky and quarantine debt, slowest tests, the latest release-gate verdict, open linked defects (including the "closed in Jira but still failing" badge), and failures grouped by owning team. Daily covers 1 day, weekly 7. A failed report build never blocks the digest itself. The same document is downloadable from the Summary report or `GET /api/v1/projects/{id}/reports/analysis?window=1d|7d` (`QA_ENGINEER` and above).

### Weekly retro digest (`weekly_retro_digest` flag)

A per-team "week in review". Off by default; enable the `weekly_retro_digest` flag, then pick the **Weekly Retro** schedule on a digest subscription. It is sent on Mondays shortly after 07:00 UTC.

Each edition composes the week's **top 5 failures** (ranked by count × severity), **recovered flaky tests** (quarantines released since last week), **new regressions** against the previous week's baseline, and a short **written summary**. The summary goes through the same LLM factory as everything else, so an air-gapped deployment gets a template-based summary with the same numbers. With the flag off, retro subscriptions are simply skipped.

### Integration health (`/settings/integration-health`)

The status board for everything above: Jira, Splunk, GitHub, OpenShift, Slack, Teams, Prometheus, SMTP, the local model server and the vector store, probed every 15 minutes (**Probe All Now** to probe at once). Check here first when "the webhook didn't fire", then the audit dashboard.

- **Per-project rows.** Every enabled per-project GitHub / GitHub Enterprise and GitLab integration is probed with that project's own API base and token (`GET {api_base}/repos/{owner}/{name}`, `GET {base}/api/v4/projects/{path}`; at most 5 at a time; the target is checked as above before the token is sent). A row is keyed `(provider, scope_key)`, the scope being the project id, so two projects on different GitHub Enterprise hosts get two rows. A row never probed reads **Not probed yet** (`probed: false`, status `unknown`), never healthy. A project without a stored token reads `auth_error` "No token is stored for this project's GitHub integration." without a request. The 15-minute beat probes them all and prunes the rows of integrations removed or turned off.
- **Paused webhooks** lists the subscriptions the circuit breaker paused (above), with their streak, threshold and last error.
- **Who sees what.** An administrator sees every project; a QA lead who is not an administrator sees the deployment-wide rows and the rows of their own projects, and gets `403` for a probe or a history read of another project's id (`project_id` is checked before anything is read). Roles below QA lead are not offered the page.
- **API.** `GET /api/v1/integration-health/status` answers the deployment-wide rows (as before); `?scope=all` adds the project and paused-webhook rows. `POST /api/v1/integration-health/probe?provider=github&project_id=<id>` (or `gitlab`) probes one project; GitLab is probed per project only. `GET /history/{provider}?project_id=<id>` reads one project's history; `/trends` and the `testlookup_integration_health` gauge stay deployment-wide, and `testlookup_integration_project_health{provider,status}` counts the project rows per status (never a project label).

### GitHub (`/settings/github`)

Per-project: one repo (`owner/name` + API base URL for GitHub Enterprise), one PAT (stored encrypted; needs `repo` scope or fine-grained `checks:write` + `issues:write`). Gated by the `github_checks` feature flag (on for a new install; an upgraded install keeps it off until an administrator turns it on) and, as always, `AI_OFFLINE_MODE`. Two outbound surfaces:

- **Check runs** — every ingested run with a full 40-character commit SHA posts a check run (pass/fail counts + a deep link to the run's Analysis tab) next to the commit's CI results. The check carries up to **50 per-test annotations** (GitHub's per-request cap — overflow is noted in the check text): newly failed tests first, then remaining failures by cluster size, with known-flaky failures annotated at `warning` level instead of `failure`. File/line locations are parsed from stack traces where possible (Python and JS/TS traces with repo-relative paths resolve; Java surefire frames carry only a bare file name, so those failures are listed in the check's text instead). **Flaky-aware conclusion:** a run whose failures are *all* known-flaky or quarantined concludes `neutral` ("N failures — all known-flaky/quarantined") instead of `failure`, mirroring `testlookup ci-verdict`; any real failure still concludes `failure`.
- **PR summary comment** — when a run arrives with PR context (repo + PR number, [auto-detected by the SDKs/CLI in CI](getting-results-in.md#ci-context-prs)) matching the configured repo, TestLookup keeps **one sticky comment** on that PR: **newly failed** tests vs the baseline run (latest completed run on `main`/`master`, falling back to the latest run on another branch), **known flaky** failures (labelled as likely not caused by the PR), and tests the PR **fixed**, plus a still-failing-on-baseline count. Re-runs update the same comment. The **PR summary comment** mode selector: `off`, `failures_only` (default — a PR that went red→green still gets its existing comment updated), or `always`.

Delivery problems land in the page's **Last error** banner and on Integration health, where each project's integration is probed with its own base URL and PAT (see above).

The same integration is the only source of a run's **commits** on the run page's **Changes** tab and for the build-changes agent tool: the range between the baseline's commit and the run's, read from the stored commit range (the **Suspects** panel's), resolved lazily when the tab opens (at most once per run every 6 hours, never offline). The instance-wide `GITHUB_TOKEN` / `GITHUB_REPO` are no longer read for commits: they bypassed the egress check and offline mode. When no list can be shown the tab names the reason (`offline_mode`, `github_checks_off`, `no_integration`, `integration_disabled`, `repo_mismatch`, `no_token`, `no_commit_hash`, `no_baseline_commit`, `not_resolved`, `fetch_failed`, `no_commits`: `commit_range_status.reason` in `GET /api/v1/runs/{id}/regression-diff`).

### GitLab (`/settings/gitlab`)

Per-project GitLab integration for self-managed instances and gitlab.com. One **base URL** (defaults to `https://gitlab.com`; the API root is `{base}/api/v4`), one **project path** (`group/project`, or a numeric project id), and one **PAT** (stored encrypted, never returned; needs `api` scope, or a project/group access token with the same). Gated by the `gitlab` feature flag (on for a new install; an upgraded install keeps it off until an administrator turns it on) and `AI_OFFLINE_MODE`. Two surfaces, both posted server-side after a run finalizes (no GitLab token in your CI):

- **MR note** — when a run arrives with merge-request context (`CI_PROJECT_PATH` + `CI_MERGE_REQUEST_IID`, [auto-detected in GitLab CI](getting-results-in.md#ci-context-prs)) matching the configured project path, TestLookup keeps **one sticky note** on that MR with the same body, baseline and classification as the GitHub PR comment. Mode selector: `off`, `failures_only` (default) or `always`.
- **Commit status** — when enabled (on by default), every ingested run with a commit SHA posts a pipeline commit status (`success` when green, `failed` on any failure) with a link back to the run.

An MR IID is project-scoped, so a run's `ci_repo` must equal the configured project path (case-insensitive) before anything is posted. **Test connection** confirms the base URL and PAT resolve the project. CI recipe: [`reference/testlookup-gitlab-ci.yml`](reference/testlookup-gitlab-ci.yml).

## Operating the instance

- **AI configuration, AI evaluation, LLM cost budget** — see [AI configuration](ai-features.md).
- **Feature flags** (`/settings/feature-flags`, administrators) — every flag row, with a global switch, rollout percentage and optional project and role lists. Values are cached for about 30 seconds. `flaky_auto_quarantine` is **on** unless an administrator changed it, and `manual_upload` (dashboard upload), `ask_ai_chat`, `llm_cost_budget`, `release_phase_gate_enforcement` (a reason is asked for when a phase is completed over a failing gate or skipped), `release_compliance_pack`, `outbound_webhooks`, `github_checks` and `gitlab` are **on** for a new install. An instance upgraded from a release where one of these was seeded off keeps that value; turn it on here. The full list and evaluation rules: [feature-flag reference](../docs/operations/feature-flags.md).
- **Audit dashboard** (`/settings/audit`) — who did what, when: gate overrides, quarantine decisions, settings and identity changes, report exports. Filter by category (each event is listed once, under one category: report exports and share-link views are under **report**) and by the last 7, 14, 30 or 90 days; the count is the number of matching events. **Export CSV** needs an administrator.
- **Activity log** (`/activity`) — the per-project event ledger (runs, analysis, releases, configuration, membership, integrations, agents), searchable and filterable by actor type, with a before/after diff per event. **Export CSV** needs `QA_LEAD` on the project. **Live** (off until a viewer turns it on; remembered per browser) puts each new event at the top of the list about a second after it is committed, over the signed-in connection (`GET /api/v1/projects/{project_id}/activity/stream`, Server-Sent Events with the bearer token in the `Authorization` header, never in the URL; API keys are refused and keep reading `GET /api/v1/projects/{project_id}/activity`). A live view lasts at most 15 minutes or until the sign-in token expires, then reconnects and resumes from the last event it showed (`Last-Event-ID`); one person can hold 3 live views per API server, 200 in all. A live view holds no database connection, and reads the cache (Redis) with short non-blocking reads once a second. When the cache is unavailable the page says *Live updates are unavailable right now; the feed still refreshes every 30 seconds.* and keeps refreshing; an event larger than 64 KiB is not streamed and shows on the next refresh. Behind a reverse proxy, keep response buffering off for the stream (the API sends `X-Accel-Buffering: no`) and the idle timeout above 15 seconds (a heartbeat is sent after 15 quiet seconds). `testlookup_activity_live_published_total{result}` (`published`, `dropped_error`, `dropped_oversize`, `dropped_no_loop`, `skipped_rolled_back`) tells a quiet tail from a broken one. Every role also has **Inbox › Activity** (`/my-failures?tab=activity`, `GET /api/v1/activity/mine`): what you did and what involves you across your projects (`/docs/inbox`).
- **Data & storage** (`/settings/storage`) — connection status for PostgreSQL, MongoDB and the cache, the object-storage target (endpoint, bucket, SSL) and the vector store (host, port, **Collection prefix**). Values saved here override the environment defaults; QA leads read, administrators save. The **Collection prefix** (up to 8 lower-case letters, digits or `-`; empty = none) starts every vector collection's name, so two deployments can share one ChromaDB; changing it re-embeds every index into new collections while search keeps the current ones until that finishes ([Changing the embedder](ai-features.md#changing-the-embedder)). The stored setting is still `chroma_collection`: the old default `testlookup_embeddings`, or any value that is not a valid prefix, reads as no prefix.
- **Project data** (`/settings/project-data`) — export a project's settings, catalogue and (optionally) run history, import an export as a NEW project, or reset a project. Field by field: the in-app guide's [Project data](../frontend/src/content/guide/administration.md#project-data).
  - **Export** (QA lead or administrator with the project; `POST /api/v1/projects/{project_id}/export`) — a background job writes a signed ZIP (`manifest.json` + `signature.json`, JSONL parts per table, `directory/users.jsonl` with usernames only, `README.txt`) to the object store under `compliance-packs/project-exports/`, re-reads and verifies it, and offers it for 72 hours (`GET /api/v1/project-data-jobs/{data_job_id}/download`); an hourly sweep removes it after that. Included: the settings and catalogue (29 tables — suites, managed test cases and versions, the canonical catalogue, plans, strategies, releases and phases, gate policies, notification and quarantine policies, team channels, webhooks, the Git integrations' settings, ownership rules, retention policy, workflow definitions, agent settings, cadences and the rest of the per-project settings); without history the archive is `schema_version` 1, which a deployment that predates run history still imports. **Include members** (`"include_members": true`, off by default, independent of history) adds `directory/members.jsonl` (each member's id and project role — people only: never a service account, the synthetic QA lead, an erased or an inactive account), `directory/suite_owners.jsonl`, and the e-mail address on those people's `directory/users.jsonl` lines; **Include reviews** (`"include_reviews": true`, off by default) adds the managed test cases' reviews and comments (review notes and comment text scrubbed). Either one makes the archive `schema_version` 3 (without a history block). Never included: API keys, SCIM rows, members, roles and e-mail addresses unless **Include members** is ticked, reviews unless **Include reviews** is, audit / activity logs, knowledge sources and retention holds.
  - **Export with run history** (ADM-05 phase 2; the optional JSON body `{"include_history": true, "history_days": 30 | 90 | 365 | null, "max_runs": 2000}` — `null` = all history; no body = the catalogue export above; **One release**: `{"include_history": true, "history_release_id": "<release id>", "max_runs": 2000}` without `history_days` exports the runs linked to that release of the project — primary and secondary links, the runs its release page lists — instead of a day window, and a release of another project, an unknown or a deleted one is refused `422` `Choose a release of this project.`): the archive is `schema_version` 3 (archives of the previous format, 2, are still read) and adds the test plans' execution results (status, who ran it and when, notes, duration, the case version, and the run result it points at when that run travelled — the copy's plan counters are recomputed from them; an export without history keeps leaving them out), plus the 27 history tables of the window's runs (runs, test results, steps, AI analyses and versions, failure clusters, finished AI pipelines with their stage results — lease columns dropped —, decision reports, release links and gate decisions), the run-scoped MongoDB documents of 10 collections as relaxed Extended JSON (`documents/<collection>/part-*.jsonl`: raw Allure results, HTTP exchanges, live events, run summaries, AI run versions and payloads, decision evidence, decision reports and attempts, the pipeline event log) and the objects under each run's `minio_prefix`, byte for byte (`objects/<run>/<n>.bin` + `objects/index/`). Only runs with status `PASSED` / `FAILED` / `STOPPED` travel, newest first, at most **2,000**; a run `IN_PROGRESS`, an AI pipeline still running, a run past the cap and an object over 256 MB are left out and counted in the manifest's `history` block. **Not exported with history**: raw report uploads (`uploads/<project>/<run>/` — ingest input, which an import must never re-ingest), pipeline scratch (the `pipeline-artifacts` bucket), defects and defect candidates (tickets in the source's Jira), retention holds, AI feedback, share links, outboxes and live-ingest machinery. **Consequence for runs uploaded through the web page:** such a run keeps its attachment files ONLY inside the raw report ZIP under `uploads/<project>/<run>/`, so its attachment ROWS travel but the attachment BYTES do not — the copy lists them without their files. Runs streamed from CI or uploaded with separate result files keep their bytes (they live under the run's `minio_prefix`). Rows and documents pass the same scrubbers (HTTP exchange headers, documents through `redact_tree`, log text); **attachments are copied unscanned** — binaries cannot be scanned. An attachment is whatever the project's CI uploaded (a screenshot, a trace, a log file); the application itself serves no route that returns attachment bytes, so the export is the one place they leave the object store. Check what your suites attach before handing an export with history to someone else. Caps: **2 GB** per archive (the same as the import's), at most **40,000** members (both verifiers' 10 MB manifest limit), 256 MB per object. `GET /api/v1/projects/{project_id}/export-estimate?include_history=true&history_days=90` (or `&history_release_id=<release id>` for One release; QA lead / administrator with the project; writes nothing) answers the expected runs, documents per collection, objects and bytes, with `measured.<store> = false` and null counts when MongoDB or the object store could not be read (never 0) and `over_limit` past 2 GB. A history job has its own 3-hour time limit; the export reads one read-only snapshot and streams every member (cursor batches, objects in 1 MiB chunks), so the worker's memory stays bounded — but its **disk** holds the archive twice (built, then re-read and verified): plan up to about 4 GB of temporary space per history job on the worker. **No secret is exported**: no `secret_refs` or `api_keys` row; typed secret columns are stripped and free-text / JSON columns pass the redaction scrubbers (`[REDACTED]`), so a token someone typed into a byte-exact match pattern is the one thing the scrubbers cannot see. One export per project runs at a time (`409` names the running job).
  - **Import** (administrators, a person or an administrator's personal API key; `POST /api/v1/projects/import`, multipart `file` + `client_token` + optional `name`, and `add_members` / `keep_reviews` = `true` only when chosen — the parted start body takes the same two booleans) — always a NEW project, never a merge. That single upload is capped at **50 MB** (every bundled nginx refuses a body over 55 MB; a catalogue export that would exceed 50 MB fails `export_too_large` instead). A larger archive (up to **2 GB**) is uploaded in **parts of at most 32 MB** — under every proxy, so no proxy limit changes: `POST /api/v1/project-imports/uploads` (`client_token`, `name`, `bytes`, `parts`, the whole file's `sha256`) opens the job in `uploading`; `PUT /api/v1/project-imports/uploads/{data_job_id}/parts/{n}` sends each part as `application/octet-stream` with its `X-Part-Sha256` (a part over 32 MB is refused `413`, a digest mismatch `422`); `POST /api/v1/project-imports/uploads/{data_job_id}/complete` queues it, and the worker assembles the parts and checks the whole file's SHA-256 before anything else. Re-sending the start with the same token answers the open job with the parts it already has, so an interrupted upload **resumes** (the page asks for the same file again; the CLI finds the job by the file's hash); an upload left unfinished for 24 hours is failed and its parts removed. In the worker, BEFORE the first row is written: the safe ZIP scan (paths, nesting, ratio, size, entry count), the manifest chain, the signature (`valid`, or `unknown_key` — signed by another deployment — or unsigned are accepted; an invalid signature is refused), the format and `schema_version`, and every row against its table's model. The whole import is ONE transaction: a failure leaves no project, no member and no synthetic user. The same `client_token` from the same administrator returns the same job (the page mints one per chosen file; the CLI derives it from the file's hash and the name), so the same upload twice creates one project.
  - **An import sends nothing.** It creates no run, so no ingest, AI pipeline, digest, cadence alert, webhook delivery, PR comment or Jira call can follow from it. Webhooks, team channels, the GitHub / GitLab integrations, notification transitions and quarantine auto-defects arrive switched off (*Secret required — add it, then switch this on.*); expected-run cadences arrive paused for 90 days (the product's pause cap); digests and notification preferences are not copied. An archive never grants access by default: the new project's members are the importer, the service accounts and its synthetic QA lead; authorship maps by USERNAME to an active user (else NULL); assignments are cleared. **Add members** (`add_members`, off by default; the file must have been exported with **Include members**) adds each archived member whose e-mail address matches exactly ONE active, non-erased, non-synthetic, non-service account here (case-insensitive) with the archived project role, never above that person's own role, each with a `member_added` access-audit entry in the same transaction; two matching accounts are never guessed (skipped, `more than one account here has this e-mail address`), none or an unknown role are skipped too, and the suite owners follow only when they are QA leads of the new project (or administrators). **Keep reviews** (`keep_reviews`, off by default; exported with **Include reviews**) brings the reviews and comments: a case waiting for review keeps that state when its open review travelled, a claimed review stays claimed only when the claimant is a reviewing member of the new project and otherwise returns to Review requested (`returned to Review requested — the reviewer is not a member here`); without it, cases in review arrive as drafts as before. An option the file cannot honour is reported (`Add members: this file lists no members — export it again with Include members.`), never an error. A catalogue test that no run of the copy has reported yet is recorded as first seen in the first run on this deployment that reports it.
  - **An import with history** (schema 3 with a `history` block, or an earlier schema-2 archive; an older deployment meeting a format it does not read refuses with `schema_newer` — a small archive; a larger one meets that deployment's own size or entry-count sentence first) runs every check — the central directory's entry count, the manifest, the schema, the safe scan with schema 2's caps, the signature and every member's SHA-256, every row, every stored document (no `$` or dotted keys, no `_id`, at most 32 levels deep) and every attachment's index line — **before the first write in any store**. History rows get new ids and KEEP their timestamps (an imported run is history, not a new run); documents are inserted with every id field rewritten to the copy's ids; inside decision reports the evidence references are rewritten too (evidence artifacts, runs, test results, pipelines), so the copy's retention keeps the artifacts its published reports cite; attachments are written under the copy's own prefix. A failure anywhere (a row, a document, an attachment, the commit) leaves no project, no document and no object: what was written outside PostgreSQL is listed on the job before it is written and removed by the worker, with the hourly sweep as a backstop. **Nothing is triggered**: no ingest, finalisation, AI / LLM call, notification, digest, webhook, gate, defect, flaky, performance, Jira or Git call; imported pipelines are terminal and unleased, so no sweep claims one. The copy's **retention purge is paused for 90 days** (`purge_paused_until`, the Retention page's *Paused until …*; resume it there), and the report counts the runs older than the copy's retention window. **Digests**: an all-projects digest selects runs by their `created_at`, so imported runs newer than a subscriber's last delivery can be listed — the report counts the runs from the last 7 days. **Search**: after the commit the worker queues ONE full rebuild of the new project's search index (`reindex_search(project_id=<copy>, full=True)` — the hourly incremental indexer would never reach the preserved dates); it uses the deployment's configured embedder, and if it cannot be queued the report says to use **Reindex** on the Search page. The import holds the assembled archive once on the worker's disk, plus its parts in the object store until the job ends.
  - **CLI** (0.4.0): `testlookup projects export <project> [-o FILE] [--history] [--days 30|90|365|all] [--release ID] [--max-runs N] [--include-members] [--include-reviews] [--wait/--no-wait] [--timeout SECONDS]` (with `--history` the default timeout is 3 hours; `--release` needs `--history` and replaces `--days`) and `testlookup projects import FILE [--name NAME] [--new-copy] [--add-members] [--keep-reviews] [--wait/--no-wait] [--timeout SECONDS]` — a file over 50 MB uploads in 32 MB parts; re-running after an interruption prints `Resuming upload: 7 of 12 parts already received.` and sends only the missing parts; re-running a finished import prints `Already imported as <name>` (with the same options — choosing `--add-members` or `--keep-reviews` makes it a new import). Large archives download straight to your disk in the browser too: above 512 MB the page asks for a one-time link (`POST /api/v1/project-data-jobs/{data_job_id}/download-ticket`, valid 60 seconds, single use) and the browser saves the file directly; the CLI also works.
  - **Reset** (administrators, the Danger zone): **Delete test runs**, or **Wipe project data** (also the catalogue, releases, policies, baselines, test cases, plans, strategies and knowledge sources; the project, members, API keys, AI and SSO configuration and flag overrides stay). Both require typing the project name. Both also delete the runs' stored documents in MongoDB (raw results, HTTP exchanges, live events, run summaries, AI versions and payloads, decision evidence, decision reports and the pipeline event log); a reset does not remove the runs' files in the object store or their search-index entries. An export — even with run history — is not a backup (raw uploads, defects, members and the instance's settings stay behind); for that use [backups](#backup-restore--upgrades).
- **Performance** (`/settings/performance`) — read-only latency budgets, search and pool configuration, and reference scale scenarios.
- **Seed data** — loads demo data; only in development builds against a backend with `APP_ENV=development`. In production use `make quickstart` on a separate demo instance instead.

## AI agents — autonomy, budgets, and the activity ledger

Two agents can act on a project's failures beyond the analysis that classifies every run: the **Investigator** (reasons about failure clusters) and the **Fixer** (proposes a code change for a flaky test). Their analysis-mode settings are in [AI configuration](ai-features.md).

**Defaults**: the Investigator is **enabled in Shadow mode** (it reasons and records what it would do, changing nothing); the Fixer is **disabled**. Moving either further is a deliberate decision.

### `/settings/ai-agents` — policy and budgets

Per project, per agent (saving needs `QA_LEAD`):

| Control | What it does |
|---|---|
| **Enabled** | Whether the agent runs at all |
| **Autonomy mode** | **Shadow** — run and record what it *would* have done; proposes nothing. **Suggest** — files typed proposals (quarantine, reassign, internal defect) to **Inbox › Approvals › Agent actions** (`/my-failures?tab=approvals&source=actions`, `QA_LEAD`); nothing executes. **Act** (Investigator only) — an approved proposal of a ticked action type runs within a minute: **Quarantine flaky offenders** (needs quarantine on for the project), **Reassign failures to the suite owner**, **Promote an internal defect** (never Jira). Each type is off until a QA lead ticks it. A QA lead approves each action from an interactive login (API keys are refused), the AI report must be accepted first, and the person who requested the investigation cannot approve its effects. Every run is audited and can be undone. The same queue is served by `/api/v1/projects/{id}/agent-actions` |
| **Budgets** | Investigator: max runs a day, LLM calls, tokens and seconds per run (defaults 10 runs a day, 30 calls, 60,000 tokens, 300 seconds). Fixer: max tests per run, attempts per test, validation reruns, open PRs |
| **Schedule** (Fixer) | **Off (manual only)**, **Daily** or **Weekly** |

**Start in Shadow.** The agent does its full reasoning and records the actions it *would* have taken, so you can compare proposed-vs-taken over real failures before granting more. The page shows how many shadow runs have completed.

### `/settings/agent-activity` — what actually happened

Every agent run is ledgered: agent, mode, trigger, status, **actions proposed vs actions taken**, tokens, cost and duration, with the Fixer's attempts below. In Shadow mode, taken is always zero — the gap is the evidence for promoting the agent. Each run also records the digest of the prompt set that produced it, so a decision can be reproduced against the prompts as they were.

### Agent identities — an AI agent as an accountable principal (`/settings/ai-agents?tab=identities`)

An AI agent that calls TestLookup (a CI bot, a scheduled triage job, an assistant) gets **its own identity**
instead of a borrowed person's account. On **Settings › AI agents › Agent identities**, an administrator
registers it: a name, what it is for, the **sponsor** (the person accountable for it), the projects it works
in, the permissions it gets there, and when it stops working (default 90 days, at most 365).

- **Never more than its sponsor.** Each permission must be one the sponsor holds in each project, and the
  check repeats on every request: when the sponsor loses a permission, the agent loses it at once.
- **Some things are never an agent's.** Signing, deciding, approving, overriding, administering, deleting and
  creating keys stay with people; the form shows those permissions disabled and the server refuses them.
- **Keys only, always bound.** An agent never signs in (password, SSO, dev or demo sign-in all refuse it).
  The sponsor or an administrator creates its keys: each is bound to one of its projects, has scopes
  (`project:read`, `project:write`, `stream:write`; never `project:admin`) and expires (default 7 days, at
  most 30). The key is shown once. An agent cannot create keys, and `POST /api/v1/keys` does not create keys
  for one.
- **Its role is a viewer's.** On any route that names no permission, an agent gets what a viewer gets.
- **Revoking.** **Revoke** (sponsor or administrator) stops the agent and every key at once, with a reason.
  Deactivating or erasing the sponsor (in Users, by SCIM or by erasure) revokes their agents in the same step.
  **Revoke all agents** is the incident switch. Every change is recorded with who made it and the grants
  before and after (identity events), and in each project's activity feed.
- **Kill switch.** The `agent_principals` flag (on by default) turns the whole feature off: every agent key is
  refused and the page's routes answer 404. Agents and grants are kept for when it is turned back on.

Agents are left out of the user directory, and the user and member routes refuse to change one; manage them
here (API: `/api/v1/agent-principals`). The MCP server does not accept agent keys yet; until it does, an MCP
client signs in as a dedicated user, as the [agent cookbook](agent-cookbook.md) describes.

### The Fixer never merges

When enabled, the Fixer proposes a test-code-only patch and validates it by **re-running the failing test in an ephemeral sandbox**; only in **Suggest** mode, and only for a validated patch, does it open a **draft** pull request. It cannot merge, and a patch that fails validation is recorded as a failed attempt. See [Fixer](fixer.md).

> **Needs a reachable language model.** With no model the Investigator's hypothesis stages stay `pending` and the run reports `failed` — an honest unavailable state rather than a silent no-op.

## Commit attribution & TIA readiness

Every run can carry a **commit range** — the commits that landed between a baseline and the run's own commit. It powers suspect ranking on a failure (**Suspects** on the Failures page) and the commit list of the run's **Changes** tab, and it is the raw material for any future test-impact analysis.

**Where the range comes from** (`source`):

| `source` | Meaning |
|---|---|
| `supplied` | Your CI/SDK pushed the commit list on ingest. No outbound VCS call — the air-gapped path. Always wins over the connector. |
| `connector` | Fetched from the configured GitHub integration (subject to `AI_OFFLINE_MODE` and the `github_checks` flag). |
| `unavailable` | Neither path yielded anything. Recorded explicitly, with no invented range. |

**What the range is measured *from*** (`base_source`):

| `base_source` | Strength | Meaning |
|---|---|---|
| `supplied` | strong | You told us the base ref. |
| `green_baseline` | strong | The last fully-green prior run on the branch. |
| `last_completed_run` | **weak** | The last *completed* prior run, pass or fail, used when the project has no all-green run. Treat it as "roughly the window", not a clean before/after. |
| `unavailable` | — | No base could be determined. |

The API exposes `base_anchor_is_strong` alongside the label.

**Changed-file detail.** `COMMIT_RANGE_FILE_FETCH_LIMIT` (default **25**) caps how many commits in a connector-fetched range get their changed-file list, because each is a separate GitHub API call. An authenticated PAT allows 5,000 GitHub REST calls an hour and one resolve costs `1 + limit` calls, so 25 supports about 190 runs an hour. Raise it only if you are deliberately building a test-impact corpus.

**Is there enough data to model with yet?** `GET /api/v1/metrics/tia-readiness?project_id=…&days=90` answers that for one project from its own runs: `available: true`, or `available: false` with an `insufficient_data_reason` naming the single thing to fix next. The thresholds it applies are returned with the answer.

## Data retention & purge

Per-project retention policies keep disk usage bounded without giving up your audit trail. Policies are **off by default** — nothing is ever purged until an administrator enables a project's policy under **Settings → Project → Retention & purge**. The API is `GET/PUT /api/v1/projects/{id}/retention-policy` plus the `preview` and `purge` sub-endpoints.

Four retention classes, each with its own clock (days):

| Class | Default | What it covers |
|---|---|---|
| Raw events | 90 | Live-stream event archives on runs (`event_archive`), raw ingest payloads (Allure/TestNG/REST) and live event documents in MongoDB. |
| Runs | 365 | Test runs and everything that hangs off them in PostgreSQL (test cases, analyses and their versions, clusters, decisions — the full cascade), plus run-scoped MongoDB documents (execution logs, pod events, run summaries and their versions, AI analysis traces). |
| Artifacts | 180 | Object storage: raw report uploads under the run's prefix and pipeline intermediate artifacts. |
| Audit | 2555 (~7 y) | Access and test-management audit rows, the activity ledger, decision reports and their attempts, terminal deletion jobs, the immutable pipeline event log, and **expired** compliance packs. Must be ≥ the runs window. |

Bounds: raw events/artifacts 7–3650, runs 30–3650, audit 365–3650 days.

**Search index.** A purge removes the search-index documents of the runs it deletes, and nothing else: the project's other tests stay searchable. Only a **deleted** project's purge removes every document the project has in the index (the preview's "Search-index documents" counts what the purge would remove).

**AI history.** Every re-analysis of a run keeps the earlier answers as versions: the run's analysis digest and run summary (MongoDB `ai_run_versions`) and each test result's analysis (PostgreSQL `ai_analysis_versions`). They are on the **runs** clock — they go when their run goes, by the policy purge or a single-run delete. Two caps bound them on the runs you keep:

| Cap | Default | Bounds | What it limits |
|---|---|---|---|
| `ai_versions_per_run` | 20 | 1–100 | Versions kept per run, per kind (analysis digest, run summary) |
| `ai_versions_per_test` | 10 | 1–100 | Versions kept per test result |

When a cap is exceeded the **oldest** versions go first, with two exceptions that are never pruned: **version 1** (the first answer) and **any version a published decision report cites**. If the decision reports cannot be read at that moment, nothing is pruned (the next sweep tries again). The caps apply as versions are written, whether or not the policy is enabled; the scheduled purge (enabled projects only) catches up on versions over the cap, for example after you lower one. The preview counts them as **AI history versions**: the versions of runs past the runs window, plus the versions over a cap. Set a cap back to 20 / 10 to restore the defaults.

**Preview-first workflow (recommended):**
1. **Preview purge** (`POST .../retention-policy/preview`) — a dry run returning the per-class cutoffs and exactly what a purge would delete now. It works while the policy is still disabled and writes nothing.
2. Tune the windows and enable the policy (**Save policy**).
3. Wait for the scheduled purge (hourly, each enabled project in its own [purge window](#purge-window-and-pause) — 02:00 UTC unless you change it) or **Purge now**, typing the project's name to confirm (`confirmation_name`; a mismatch is `422`, a disabled policy `409`). The purge runs in the background worker.

Every purge — scheduled or manual — writes a **purge-audit record** (`settings_audit_log`, key `retention_purge:<project_id>`) with the cutoffs, per-store deletion counts, duration and errors; the latest is `last_purge` on the policy.

**Search usage rows** (`search_query_events`: one row per search run on the Search page, with a keyed hash of the query and no query text, no user) are on a fixed 30-day window that no policy changes: a nightly task (02:40 UTC) deletes older rows in every project, and for rows with no project (searches in All Projects). A project's preview also lists its own rows past 30 days as **Search usage rows (kept 30 days)** (`search_usage_rows`), and its purge deletes them.

**Unlabelled shadow pairs** (`ai_eval_shadow_pairs` still `pending`: the incumbent and candidate outputs a shadow-mode agent recorded for labelling on **AI evaluation › Tiers**) are also on a fixed 30-day window: a nightly task (02:50 UTC) deletes older pending pairs in every project. A labelled pair is G2 evidence and is never deleted by this rule. A project's preview lists its own as **Unlabelled shadow pairs (kept 30 days)** (`shadow_pairs_unlabelled`), and its purge deletes them.

**What is never purged:** `settings_audit_log` itself; anything a live [retention hold](#retention-holds) covers; the [keep-last floor](#keep-last-floor)'s runs; compliance packs before their own `retention_expires_at` (default ~7 years); labelled shadow pairs; anything in a project whose policy is disabled (except search usage rows and unlabelled shadow pairs past 30 days, above).

The purge is re-entrant — an interrupted sweep is completed by the next run. Setting the raw-events window below 15 days strips live-run event archives that the live-run recovery safety net could otherwise still replay. For a full, immediate wipe of a project use **Project data** instead — retention is for steady-state ageing, not resets.

### Retention holds

A **retention hold** stops every purge and every deletion of what it covers until an administrator releases it. Holds are absolute: no role, flag or API key gets past a live hold — the only way past one is an administrator releasing it, with a reason.

- **Who.** QA leads and administrators place holds; only administrators release them. Both need a signed-in person — an API key (a CI key included) can only list holds. Any project member can see them.
- **Where.** A **project** hold from **Settings → Retention & purge** (the **Holds** card); a **release** or **compliance pack** hold from the release page. **Run** holds are API-only: `POST /api/v1/projects/{id}/retention-holds` with `{"entity_type": "run", "entity_id": "<run id>", "reason": "…"}`. List with `GET /api/v1/projects/{id}/retention-holds?state=live|expired|released|all`; release with `POST /api/v1/projects/{id}/retention-holds/{hold_id}/release` and `{"reason": "…"}`.
- **What a hold covers** (one hop):

| Hold on | Also keeps |
|---|---|
| The project | Everything in the project |
| A release | Every run linked to it (primary or not), its compliance packs, those runs' decision reports, and each linked run's baseline run |
| A run | The run and its baseline run — not the baseline's own baseline |
| A compliance pack | That pack only |

- A reason (3–500 characters) is required; an optional expiry is up to 3650 days ahead. An **expired** hold stops applying immediately, moves to **Expired**, and cannot be released. Several holds may cover one thing (two matters can hold one release); each is released on its own.
- **What refuses while a hold is live** — every refusal names it first as `Held: <reason>`: the scheduled and manual purge (the preview shows what each hold keeps), criteria deletion (the preview lists the held run under blocked; the background job checks again), `DELETE /api/v1/runs/{id}` (`409 {"run_id", "blockers": ["Held: …", …]}`; a hold placed after the `202` fails the job), compliance-pack **Retire** and **Delete**, **deleting a release**, **unlinking a run from a release** (it would drop the run out of the hold), and **Project data** reset — refused while *any* live hold exists in the project.
- **What a hold does not cover:** analysis caches, search-index documents and expired agent-memory vectors (all rebuildable), search usage rows and unlabelled shadow pairs past their fixed 30 days (above). AI-history versions over a cap are still trimmed as new versions are written (never version 1 or a cited version); the nightly catch-up sweep skips held runs.
- **Audit.** Placing and releasing each write a settings audit row (`retention_hold:<project_id>`) and an activity entry; hold rows are never deleted. Holds send no notification. A deletion job that met a hold records it (`holds_honoured`: which holds, how many runs and packs they kept).
- **Fail-closed.** If the holds cannot be read, deletions refuse and the preview fails rather than reporting "no holds".

### Keep-last floor

The scheduled purge always keeps the newest **`keep_last_runs`** runs of the project (**Always keep the last N runs**, default **10**, 0–1000), the project's **newest passing run** (the next run's comparison baseline), and the **newest passing run of each suite**. `0` keeps only the passing runs. The floor applies to the **runs** clock only: a kept run still loses its raw events and audit rows on their own clocks, and its uploads once the artifacts window passes. Existing policies get 10 on upgrade, so purges keep more than before. Explicit deletions (a single run, criteria deletion) are not limited by the floor, and their answers say so (`floor_note`). The preview reports what the floor keeps (`floor`).

### Links a deletion breaks

Some rows point at a run with a link that is **cleared, not deleted**, when the run goes — a later run's baseline link, a run diff's baseline, a compliance pack's run link, and the other such links in the schema. The purge preview, the criteria preview and `DELETE /api/v1/runs/{id}` list them (`references_broken`, e.g. `3 runs lose their baseline link`). They are **warnings, never blocks**; when the count cannot be taken the answer says *not measured* (`references_measured: false`), never "none". The deletion job records them (`references_broken`). A run whose baseline was purged says so on its **Changes** tab (`Baseline build 4471 was purged on …`), keeping the build number.

### Purge window and pause

The scheduled purge runs **every hour** and purges each enabled project only in its **purge window** — one UTC hour, **Purge window (UTC)** on the policy card (`purge_window_start_utc`, 0–23, default **02:00**; a deployment that changes nothing purges at the same hour as before). The status line under it reads `Next scheduled purge Oct 29, 2026, 03:00 UTC`, or `Scheduled purging is off for this project.` while the policy is disabled.

- **Pause 7 days** stops the scheduled purge of the project for a week (`{"pause_days": 7}`, 1–90 through the API); the card shows `Paused until …` and **Resume** (`{"resume": true}`) ends it early. Pause and Resume save at once; finish or discard other edits first. Pausing and resuming are audited (who and when).
- **Purge now** ignores the window and the pause — it is explicit, typed and admin-only.
- Only one purge of a project runs at a time: a purge that finds another one of the same project still running is **skipped** (`already_running`), not failed. If the lock store (Redis) cannot be reached, the scheduled purge **skips** the project (`lock_unavailable`) rather than risk two purges at once; the next window retries.

### Instance defaults

Every retention field a project leaves unset — **enabled**, the four windows, the keep-last floor and the purge window — reads the **instance default**, resolved field by field: the project's own value, else the instance default, else the built-in default. Explicit project values always win; the AI-history caps and the pause are per project only.

- The policy card marks each field by where its value comes from: `180 days (instance default) · Override`, `365 days (default) · Override`, or `Project value · Reset to inherited`. An inherited field shows its value disabled; **Override** makes it the project's own value on **Save policy**; **Reset to inherited** clears the project's value (the PUT's `"inherit": ["runs_days"]`).
- **Settings → Retention & purge → Instance defaults** (administrators; it loads nothing until you **Open** it) sets the instance values — an empty field means the built-in default — and shows how many projects use each (`Used by 4 projects`). API: `GET` / `PUT /api/v1/settings/retention-defaults`.
- **The instance default is off.** Turning it on (**Turn on for every project without its own setting…**) first lists every project it would switch on — projects with no policy, or no explicit **enabled** (an explicit *off* stays off), active or not — with the runs past their window (before the keep-last floor and holds). You then type the phrase shown, e.g. `enable retention for 7 projects`, and **Turn on**. If the set of projects changed since the preview, you are asked to preview again. API: `GET /api/v1/settings/retention-defaults/enable-preview`, then `POST /api/v1/settings/retention-defaults/enable` with `{"confirmation", "preview_hash"}`. **Turn off** is a plain, audited save. Every instance change is audited (`retention_instance_policy`); API keys can only read it.
- Changing an instance window moves the purge of every project that inherits it; check `Used by N projects` before saving.

### Export before delete

A **Delete by criteria** can build an archive of the runs first. After **Preview**, the export step offers:

| Choice | What happens |
|---|---|
| **Delete without an archive** (default) | Today's deletion. |
| **Download an archive first** (`collect`) | The archive is built, stored, read back and verified; the job then waits as **Awaiting collection**. Nothing is deleted until an administrator downloads it and confirms. |
| **Keep an archive in storage** (`retain`) | The archive is built and verified, kept in this deployment's object store, then the runs are deleted. Only the difference is reclaimed. |

Three tiers, each with a size estimate (`not measured` when a store could not be read, never 0) beside **Reclaims ≈ …**:

- **Summary** — the runs and their test results (names, statuses, durations); no error text.
- **Evidence** — Summary plus failure messages and stack traces, decision reports, evidence metadata and the AI run report, sanitised.
- **Full** — Evidence plus raw payloads and text attachments after secret redaction; binary attachments such as screenshots and ZIP files are listed, not copied. It can be large.

**Archive, not a backup — it cannot be re-imported.** An archive is a signed record of what was deleted (verify it offline with `testlookup compliance-pack verify <zip> --manifest-sha256 <digest>`), not something TestLookup can restore from. Limits: 2000 runs and 512 MB per archive (a larger tier is disabled with `Over the 512 MB limit`; narrow the criteria or choose a smaller tier). Runs under a live [hold](#retention-holds) are left out of the archive and the deletion.

**Collecting.** The **Deletion jobs** card (same page) lists every deletion with its status, archive (tier · target, verified), and the bytes reclaimed (`not measured` when the store could not be listed; for a retained archive also the net and the archive-to-reclaimed ratio). On an **Awaiting collection** job: **Collect** → **Download archive** (the archive streams through TestLookup; there is no shareable link) → **I have saved it**, which is enabled only once the whole archive has downloaded, and sends the archive's manifest checksum. The deletion then runs. Collect within **72 hours**: after that the job reads `Not collected within 72 hours — nothing was deleted; the archive was removed.` Collecting and confirming need a signed-in administrator; API keys cannot. A failed or unverifiable archive ends the job **Failed** (`Export failed — nothing was deleted: …`). Every step is audited (`deletion_export:<project_id>`), and the confirmation appears in the activity log.

## Backup, restore & upgrades

Day-2 operations on Docker Compose are one command each — the scripts live in `scripts/ops/` and drive everything through `docker compose exec/run`, so the host needs nothing beyond docker and bash (on Windows, run them through `make`, which uses Git Bash). For how much machine and disk to plan for, see [Sizing & capacity](sizing.md). On Kubernetes, see the backup component in [k8s/components/backup/README.md](../k8s/components/backup/README.md).

### Backup — `make backup`

Produces **one timestamped archive** under `./backups/` (gitignored) containing a `pg_dump` of PostgreSQL, a `mongodump` of MongoDB, a tar of the object-storage data volume (the `minio` service), and a `manifest.json` recording the app version, git SHA and Alembic migration head. **The cache/queue broker (Valkey) and ChromaDB are excluded by design** — the broker holds queue entries that must not be replayed into a restored database (it also holds each user's recent searches, which are not carried over), and ChromaDB is not a copy of the database. After a restore, its test-result index is rebuilt from PostgreSQL by **Re-index now** on the Search page (one project at a time; or `POST /api/v1/search/reindex?full=true` as an administrator for all of them) — the hourly job only adds results newer than what it last indexed. Knowledge chunks and agent memory exist only in ChromaDB: they survive a restore only if ChromaDB's volume is kept (back that volume up separately if you depend on them).

```bash
make backup                      # → backups/testlookup-backup-<UTC>.tar.gz
QUIESCE=1 make backup            # stop the app layer during the backup (maximally consistent)
BACKUP_DIR=/mnt/nas make backup  # custom destination
```

The database dumps are transactionally consistent even while the stack is live. The object-storage tar is file-level — if CI is actively uploading attachments, prefer a quiet moment or `QUIESCE=1`. Copy the archives off-host on your own schedule.

### Restore — `make restore`

```bash
make restore FILE=backups/testlookup-backup-<ts>.tar.gz
```

Restore stops the app containers, replaces the PostgreSQL, MongoDB and object-storage data, flushes the broker, restarts the stack (the backend applies any pending migrations on boot), waits for readiness, runs the smoke check, and prints a verdict plus a post-restore checklist (ChromaDB reindexes itself within the hour; the checklist includes the command to trigger it immediately).

**The migration-safety gate:** restore *refuses to run* when the deployed code's migration head is **newer** than the backup's, and when the backup's head is unknown to the deployed code (a backup from a newer version — upgrade first). Both refusals explain themselves and can be overridden with `FORCE=1` when the rollback is intentional:

```bash
make restore FILE=backups/<name>.tar.gz FORCE=1 CONFIRM=yes   # non-interactive override
```

### Upgrade — `make preflight` then `make upgrade`

```bash
make preflight TAG=v0.2.0   # read-only: current vs target images, pending migrations, disk headroom, newest backup
make backup                 # your rollback path — do not skip this
make upgrade TAG=v0.2.0     # pull, migrate, restart in dependency order, health-check, smoke-test
```

`make upgrade` pulls the target images (`TAG=` applies to the release stack, `docker-compose.release.yml`; the dev stack rebuilds from source instead), runs `alembic upgrade head` *before* replacing the app containers so a migration failure is loud and early, recreates services in dependency order, and verifies health with the same smoke check as `make smoke`. On failure it prints step-by-step rollback instructions referencing your pre-upgrade backup. **There is deliberately no automatic rollback**: data migrations are not safely auto-reversible, so the trustworthy rollback is the pre-upgrade backup restored onto the previous image tag. Version-specific notes are in [UPGRADING.md](../UPGRADING.md).

## Admin checklists

**New instance** (after [GETTING_STARTED](../GETTING_STARTED.md)):
1. Sign in as the first administrator and change the generated password.
2. Decide on outbound access: leave `AI_OFFLINE_MODE` on until you deliberately need integrations or a hosted model.
3. Create your project(s) (**Projects → New Project**) and add users with the right roles (**Users**, **Members & access**). Self-registration stays off unless you set `REGISTRATION_ENABLED=true` (see [People & projects](#people--projects)).
4. Create API keys for CI (**Streaming API keys**, or a CI user's **My API keys**) and hand teams [Connecting CI and test frameworks](getting-results-in.md).
5. Configure suite owners and ownership rules so triage routes to people ([Test catalog governance and ownership](test-management.md)).
6. Review the default release-gate policy (**Releases → Gate policies**) and adjust bands and rules ([Gate policies and CI gating](release-gates.md)).
7. Turn on the off-by-default workflows you want (quarantine, webhooks, budgets, GitHub/GitLab) under **Feature flags**.
8. Set retention per project, and schedule `make backup` off-host.

**Something isn't arriving?** Integration health → Audit dashboard → [Troubleshooting](troubleshooting.md#a-webhook-jira-issue-or-chat-notification-did-not-fire), in that order.
