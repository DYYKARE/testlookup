"""Tools: list_projects, get_project, create_project."""

from __future__ import annotations

from typing import Optional

import client as api  # type: ignore[import]
import untrusted  # type: ignore[import]


def register(mcp) -> None:  # noqa: ANN001

    @mcp.tool()
    async def list_projects() -> str:
        """
        List all active QA projects registered in TestLookup.
        Returns project names, slugs, integration keys (Jira, OCP, Splunk),
        and unique IDs needed for other tool calls.
        """
        data = await api.get(api.path("/api/v1/projects"))
        if not data:
            return "No active projects found."

        lines = ["## Active Projects\n"]
        for p in data:
            lines.append(
                f"### {untrusted.inline(p['name'])} "
                f"({untrusted.inline(p['slug'])})"
            )
            lines.append(f"- **ID:** `{p['id']}`")
            if p.get("description"):
                lines.append(f"- **Description:** {untrusted.inline(p['description'])}")
            if p.get("jira_project_key"):
                lines.append(f"- **Jira Key:** {untrusted.inline(p['jira_project_key'])}")
            if p.get("ocp_namespace"):
                lines.append(f"- **OCP Namespace:** {untrusted.inline(p['ocp_namespace'])}")
            lines.append(f"- **Created:** {p.get('created_at', 'N/A')[:10]}")
            lines.append("")
        return "\n".join(untrusted.with_notice(lines))

    @mcp.tool()
    async def get_project(project_id: str) -> str:
        """
        Get full details for a specific project including all integration configuration.

        Args:
            project_id: The project UUID (from list_projects).
        """
        data = await api.get(api.path("/api/v1/projects/{project_id}", project_id=api.uuid_id(project_id)))

        lines = [
            f"## Project: {untrusted.inline(data['name'])}",
            f"- **ID:** `{data['id']}`",
            f"- **Slug:** {untrusted.inline(data['slug'])}",
            f"- **Active:** {data.get('is_active', True)}",
            f"- **Description:** {untrusted.inline(data.get('description'), missing='None')}",
            "",
            "### Integrations",
            f"- **Jira Project Key:** {untrusted.inline(data.get('jira_project_key'), missing='Not configured')}",
            f"- **Splunk Index:** {untrusted.inline(data.get('splunk_index'), missing='Not configured')}",
            f"- **OCP Namespace:** {untrusted.inline(data.get('ocp_namespace'), missing='Not configured')}",
            "- **Jenkins Job Pattern (not used):** "
            f"{untrusted.inline(data.get('jenkins_job_pattern'), missing='Not configured')}",
            "",
            f"- **Created:** {data.get('created_at', 'N/A')}",
            f"- **Updated:** {data.get('updated_at', 'N/A')}",
        ]
        return "\n".join(untrusted.with_notice(lines))

    @mcp.tool()
    async def create_project(
        name: str,
        slug: str,
        description: Optional[str] = None,
        jira_project_key: Optional[str] = None,
        splunk_index: Optional[str] = None,
        ocp_namespace: Optional[str] = None,
        jenkins_job_pattern: Optional[str] = None,
    ) -> str:
        """
        Register a new project in TestLookup for test monitoring.

        Args:
            name: Human-readable project name (e.g., "Payments Service").
            slug: URL-safe identifier, lowercase, hyphens (e.g., "payments-service").
            description: Optional description of the project.
            jira_project_key: Jira project key for auto-ticket creation (e.g., "PAY"). Only an
                administrator's credential that is not bound to a project may set it.
            splunk_index: Splunk index the AI log lookups use for this project (empty: the deployment's index).
            ocp_namespace: OpenShift namespace used for a run that names a pod but no namespace.
            jenkins_job_pattern: Stored for older clients; TestLookup does not use it.
        """
        body = {
            "name": name,
            "slug": slug,
            "description": description,
            "jira_project_key": jira_project_key,
            "splunk_index": splunk_index,
            "ocp_namespace": ocp_namespace,
            "jenkins_job_pattern": jenkins_job_pattern,
        }
        # Remove None values
        body = {k: v for k, v in body.items() if v is not None}

        data = await api.post(api.path("/api/v1/projects"), json_body=body)

        lines = [
            f"Project **{untrusted.inline(data['name'])}** created successfully.",
            f"- **ID:** `{data['id']}`",
            f"- **Slug:** {untrusted.inline(data['slug'])}",
            f"- **Created:** {data.get('created_at', 'N/A')}",
            "",
            f"Use this project_id in other tools: `{data['id']}`",
        ]
        return "\n".join(untrusted.with_notice(lines))
