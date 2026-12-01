"""MCP tools for defects — reads via ``/api/v1/analytics/defects``.

Defects are the output of the defect_commander pipeline and represent
failure clusters promoted into actionable bugs with optional Jira ticket
links. An AI assistant can use these tools to answer "what's open for
this project" and "which defects have the highest severity" without
driving the UI.

PMF US-14.1 adds ``create_defect``. MCP keeps that operation preview-only:
the backend assembles the trusted preview and the tool returns a locator into
the one-click TestLookup flow (US-6.1/US-6.3), where the signed-in person's
independent browser session supplies authorization and the backend applies
dedup-first semantics.
"""
from __future__ import annotations

import uuid
from typing import Optional
from urllib.parse import urlsplit, urlunsplit

import client as api  # type: ignore[import]
import untrusted  # type: ignore[import]


def _review_url(preview: object) -> Optional[str]:
    """Turn the backend's trusted application deep link into its failure-review page.

    The link is only a locator. It carries no proposal values, credentials, or
    approval proof; the browser flow re-reads the preview and submits under the
    signed-in person's independent application session.
    """
    raw = preview.get("deep_link") if isinstance(preview, dict) else None
    if not isinstance(raw, str):
        return None
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return None
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return None
    if parsed.username is not None or parsed.password is not None:
        return None

    path = parsed.path.rstrip("/")
    if "/runs/" in path:
        base_path = path.split("/runs/", 1)[0]
    elif path.endswith("/failures"):
        base_path = path[: -len("/failures")]
    else:
        return None
    return urlunsplit((parsed.scheme, parsed.netloc, f"{base_path}/failures", "", ""))


def _signature_params(
    fingerprint: Optional[str], cluster_id: Optional[str]
) -> dict:
    """Validate the failure-signature pair: exactly one must be set."""
    if bool(fingerprint) == bool(cluster_id):
        raise ValueError(
            "Provide exactly one of `fingerprint` or `cluster_id` to "
            "identify the failure signature."
        )
    return {"fingerprint": fingerprint} if fingerprint else {"cluster_id": cluster_id}


def register(mcp) -> None:  # noqa: ANN001

    @mcp.tool()
    async def list_defects(
        project_id: str,
        resolution_status: Optional[str] = None,
        limit: int = 20,
    ) -> str:
        """
        List defects for a project.

        Args:
            project_id: The project UUID to scope the listing.
            resolution_status: Optional filter — one of OPEN, IN_PROGRESS,
                RESOLVED, INVALID, or ACTIVE (OPEN and IN_PROGRESS together).
                Default returns all statuses.
            limit: Max rows to return (default 20, cap 100).
        """
        params = {
            "project_id": project_id,
            "resolution_status": resolution_status,
            "page": 1,
            "size": min(max(1, limit), 100),
        }
        data = await api.get(api.path("/api/v1/analytics/defects"), params=params)
        items = (data or {}).get("items", [])
        if not items:
            return f"No defects found for project `{project_id}` with the given filter."

        lines = [
            f"## Defects — project `{project_id}`"
            + (f" ({resolution_status})" if resolution_status else ""),
            f"_Showing {len(items)} of {data.get('total', len(items))}_\n",
        ]
        # Render only fields ``/api/v1/analytics/defects`` actually returns:
        # among them the title, severity and priority a person entered (O-12).
        # A defect filed by hand has no test, so its title is its name.
        for d in items:
            status = d.get("resolution_status") or "OPEN"
            category = d.get("failure_category") or "UNKNOWN"
            jira = d.get("jira_ticket_id")
            jira_url = d.get("jira_ticket_url")
            if jira and jira_url:
                jira_note = f" · Jira: [{jira}]({jira_url})"
            elif jira:
                jira_note = f" · Jira: `{jira}`"
            else:
                jira_note = " · Jira: unlinked"
            name = untrusted.inline(d.get("title") or d.get("test_name"), limit=120, missing="Untitled defect")
            lines.append(f"- **{name}** · {category} · status `{status}`{jira_note}")
            detail = []
            if d.get("title") and d.get("test_name"):
                detail.append(f"test {untrusted.inline(d['test_name'], limit=80)}")
            if d.get("severity"):
                detail.append(f"severity {untrusted.short(d['severity'])}")
            if d.get("priority"):
                detail.append(f"priority {untrusted.short(d['priority'])}")
            if d.get("suite_name"):
                detail.append(f"suite {untrusted.inline(d['suite_name'])}")
            confidence = d.get("ai_confidence_score")
            if confidence is not None:
                detail.append(f"AI confidence {confidence}%")
            if d.get("created_at"):
                detail.append(f"opened {str(d['created_at'])[:10]}")
            if d.get("resolved_at"):
                detail.append(f"resolved {str(d['resolved_at'])[:10]}")
            if d.get("release_name"):
                detail.append(f"release {untrusted.inline(d['release_name'])}")
            if d.get("jira_status"):
                detail.append(f"Jira status `{untrusted.short(d['jira_status'])}`")
            if d.get("external_status_conflict"):
                detail.append("Jira status conflicts with TestLookup")
            if detail:
                lines.append("  - " + " · ".join(detail))
        return "\n".join(untrusted.with_notice(lines))

    # ── Write path (PMF US-14.1) ───────────────────────────────────────────

    @mcp.tool()
    async def create_defect(
        project_id: str,
        fingerprint: Optional[str] = None,
        cluster_id: Optional[str] = None,
        target: str = "jira",
        issue_type: str = "Bug",
        jira_project_key: Optional[str] = None,
        assignee: Optional[str] = None,
        extra_comment: Optional[str] = None,
        dry_run: bool = False,
        confirm_not_filed: bool = False,
    ) -> dict:
        """
        READ-ONLY from MCP: previews a Jira issue (target="jira") or outbound
        webhook proposal (target="webhook") for a failure signature. It never
        files, emits, links, or comments on a defect.

        ALWAYS call with dry_run=True first and show the human the returned
        preview (summary, description, dedup verdict) before creating
        anything. dry_run=True has no side effects. For compatibility,
        dry_run=False returns the same server preview plus the normalized
        proposal and a TestLookup review locator. A signed-in person must open
        the application, review its freshly assembled proposal, and submit
        there; MCP client feedback or forwarded credentials never approve it.

        Dedup-first: if an open defect is already linked to the same
        signature, the preview identifies it. The direct TestLookup browser
        flow applies the existing deduplication, authorization, routing, and
        unknown-outcome confirmation controls when the person submits.

        Args:
            project_id: Project UUID.
            fingerprint: Test fingerprint identifying the failure. Provide
                exactly one of `fingerprint` / `cluster_id`.
            cluster_id: Failure-cluster id (from get_failure_clusters).
            target: Requested browser-flow target shown for comparison:
                "jira" or "webhook". The person selects the actual target.
            issue_type: Requested Jira issue type shown for comparison (default "Bug").
            jira_project_key: Requested Jira project shown for comparison. The
                application independently restricts the signed-in person to
                keys allowed for this TestLookup project.
            assignee: Requested Jira accountId shown for comparison.
            extra_comment: Requested extra context shown for comparison.
            dry_run: True = return only the server's preview payload. False =
                return a pending human-review handoff; still no MCP write.
            confirm_not_filed: Included in the normalized proposal for review,
                but never acted on by MCP. Confirm unknown outcomes only in the
                authenticated TestLookup application.
        """
        try:
            sig = _signature_params(fingerprint, cluster_id)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}

        try:
            preview = await api.get(
                api.path(
                    "/api/v1/projects/{project_id}/defects/jira/preview",
                    project_id=api.uuid_id(project_id),
                ),
                params=sig,
            )
            normalized_project_id = str(uuid.UUID(str(project_id).strip()))
        except Exception as exc:
            return api.error_payload(exc)

        if dry_run:
            return {
                "ok": True,
                "dry_run": True,
                # The preview's summary and description are built from the failing test's output.
                "content_notice": untrusted.DATA_NOTICE,
                "preview": preview,
                "note": (
                    "No issue was created. Show this preview to the user; "
                    "re-run with dry_run=False to receive the TestLookup review handoff."
                ),
            }

        body = {
            **sig,
            "target": target,
            "issue_type": issue_type,
            "jira_project_key": jira_project_key,
            "assignee": assignee,
            "extra_comment": extra_comment,
            "confirm_not_filed": True if confirm_not_filed else None,
        }
        normalized_body = {k: v for k, v in body.items() if v is not None}
        return {
            "ok": True,
            "dry_run": True,
            "submission_requested": True,
            "write_performed": False,
            "status": "pending_human_review",
            "content_notice": untrusted.DATA_NOTICE,
            "preview": preview,
            "proposal": {"project_id": normalized_project_id, **normalized_body},
            "review": {
                "url": _review_url(preview),
                "reference": {"project_id": normalized_project_id, **sig},
                "instructions": (
                    "Sign in to TestLookup, open the referenced failure or cluster, choose "
                    "Create Jira issue, compare the application preview with this proposal, "
                    "and submit there. The link is a locator, not approval."
                ),
            },
            "note": (
                "No issue or webhook was created. MCP defect creation is preview-only; "
                "client elicitation or an automated acceptance cannot authorize the write."
            ),
        }
