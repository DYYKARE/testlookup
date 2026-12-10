"""Slack notifications via incoming webhooks (Block Kit)."""

import logging


logger = logging.getLogger(__name__)

_EVENT_EMOJI = {
    "run_failed": ":rotating_light:",
    "run_passed": ":white_check_mark:",
    "high_failure_rate": ":warning:",
    "ai_analysis_complete": ":robot_face:",
    "quality_gate_failed": ":red_circle:",
    "flaky_test_detected": ":ocean:",
    # Transition events (PMF US-7.1)
    "test.newly_failing": ":small_red_triangle:",
    "test.recovered": ":large_green_circle:",
    "test.newly_flaky": ":yellow_circle:",
    "test.quarantined": ":lock:",
    "test.unquarantined": ":unlock:",
    # Quarantine lifecycle events (PMF US-5.4 / US-5.5)
    "test.quarantine_stale": ":alarm_clock:",
    "test.ready_to_unquarantine": ":white_check_mark:",
    # Duration regressions (EXEC-05)
    "test.newly_slow": ":turtle:",
    "suite.newly_slow": ":turtle:",
    # Expected run cadence (TRND-03; opt-in, no default preference subscribes)
    "run.missed": ":hourglass:",
}

_EVENT_COLOUR = {
    "run_failed": "#ef4444",
    "run_passed": "#22c55e",
    "high_failure_rate": "#f97316",
    "ai_analysis_complete": "#3b82f6",
    "quality_gate_failed": "#dc2626",
    "flaky_test_detected": "#a855f7",
    # Transition events (PMF US-7.1)
    "test.newly_failing": "#ef4444",
    "test.recovered": "#22c55e",
    "test.newly_flaky": "#eab308",
    "test.quarantined": "#f97316",
    "test.unquarantined": "#22c55e",
    # Quarantine lifecycle events (PMF US-5.4 / US-5.5)
    "test.quarantine_stale": "#f59e0b",
    "test.ready_to_unquarantine": "#22c55e",
    # Duration regressions (EXEC-05)
    "test.newly_slow": "#f59e0b",
    "suite.newly_slow": "#f59e0b",
    # Expected run cadence (TRND-03)
    "run.missed": "#f59e0b",
}


# Block Kit limits. Slack refuses the WHOLE message (400 invalid_blocks) when
# one block is over its limit, so an AI summary longer than one section used to
# cost the notification entirely (found against the contract fake, 2026-10-10).
_HEADER_MAX = 150
_SECTION_MAX = 3000
_MAX_BODY_SECTIONS = 10
_TRUNCATED = "\n_…truncated. Open TestLookup for the full text._"


def slack_escape(value: object) -> str:
    """``value`` as literal text inside Slack ``mrkdwn``.

    Slack's control sequences all start with ``<``: ``<!channel>``, ``<!here>``, ``<@U123>`` and
    ``<https://host|label>``. Titles, bodies and fields carry test names, build numbers and project names, which
    whoever holds an ingest key chooses, so an unescaped value could page a whole channel or show a link whose
    label hides where it goes. Escaping ``&``, ``<`` and ``>`` (Slack's own rule for literal text) disarms every
    one of them and leaves the composers' ``*bold*`` / ``_italic_`` formatting and line breaks as they are.
    """
    return str(value).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _body_sections(body: str) -> list[str]:
    """``body`` as section texts within Slack's limit, split at line breaks
    where possible. An empty body has no section (Slack refuses empty text)."""
    rest = (body or "").strip()
    chunks: list[str] = []
    while rest:
        if len(chunks) == _MAX_BODY_SECTIONS - 1 and len(rest) > _SECTION_MAX:
            chunks.append(rest[: _SECTION_MAX - len(_TRUNCATED)].rstrip() + _TRUNCATED)
            break
        if len(rest) <= _SECTION_MAX:
            chunks.append(rest)
            break
        cut = rest.rfind("\n", 0, _SECTION_MAX)
        if cut < _SECTION_MAX // 2:
            cut = _SECTION_MAX
        chunks.append(rest[:cut].rstrip())
        rest = rest[cut:].strip()
    return chunks


def _build_blocks(
    title: str,
    body: str,
    event_type: str,
    metadata: dict,
) -> list:
    emoji = _EVENT_EMOJI.get(event_type, ":bell:")
    blocks: list = [
        {
            "type": "header",
            "text": {"type": "plain_text", "text": _clip(f"{emoji}  {title}", _HEADER_MAX), "emoji": True},
        },
    ]
    blocks += [
        {"type": "section", "text": {"type": "mrkdwn", "text": chunk}}
        # Escaped BEFORE splitting, so no section can end inside an entity.
        for chunk in _body_sections(slack_escape(body or ""))
    ]

    # Stats fields
    fields = []
    if metadata.get("project_name"):
        fields.append(
            {"type": "mrkdwn", "text": f"*Project*\n{slack_escape(metadata['project_name'])}"}
        )
    if metadata.get("build_number"):
        fields.append(
            {"type": "mrkdwn", "text": f"*Build*\n#{slack_escape(metadata['build_number'])}"}
        )
    if metadata.get("pass_rate") is not None:
        fields.append(
            {"type": "mrkdwn", "text": f"*Pass rate*\n{metadata['pass_rate']:.1f}%"}
        )
    if metadata.get("total_tests"):
        fields.append(
            {"type": "mrkdwn", "text": f"*Total tests*\n{slack_escape(metadata['total_tests'])}"}
        )
    if metadata.get("failed_tests"):
        fields.append(
            {"type": "mrkdwn", "text": f"*Failed*\n{slack_escape(metadata['failed_tests'])}"}
        )

    if fields:
        # Slack supports max 10 fields per section; chunk if needed
        for i in range(0, len(fields), 10):
            blocks.append({"type": "section", "fields": fields[i : i + 10]})

    dashboard_url = metadata.get("dashboard_url")
    if dashboard_url and dashboard_url != "#":
        blocks.append({"type": "divider"})
        blocks.append(
            {
                "type": "actions",
                "elements": [
                    {
                        "type": "button",
                        "text": {
                            "type": "plain_text",
                            "text": "View in Dashboard",
                            "emoji": True,
                        },
                        "url": dashboard_url,
                        "style": "primary",
                    }
                ],
            }
        )

    return blocks


async def send_notification(
    webhook_url: str,
    title: str,
    body: str,
    event_type: str,
    metadata: dict | None = None,
    delivery_id: str | None = None,
    *,
    deployment_wide: bool = False,
) -> None:
    """
    POST a Block Kit message to a Slack incoming webhook URL.
    Raises httpx.HTTPStatusError on non-2xx response.

    ``deployment_wide`` is True only for the deployment's own webhook, the
    global Slack setting an admin configures. Only that one may use
    ``OFFLINE_NOTIFICATION_ALLOWED_HOSTS``: every Slack workspace shares
    hooks.slack.com, so a user's or a team's webhook is judged by residency
    alone (code review of H10).
    """
    from app.services.notification.egress import assert_delivery_allowed_async

    # Re-audit H10: offline mode is documented as an egress ceiling, and
    # this path posted notification content to a caller-configured URL
    # without checking it. Residency, not channel name: a self-hosted
    # webhook on the LAN is still a legitimate offline destination.
    await assert_delivery_allowed_async("Slack", webhook_url, deployment_wide=deployment_wide)

    meta = metadata or {}
    colour = _EVENT_COLOUR.get(event_type, "#3b82f6")
    blocks = _build_blocks(title, body, event_type, meta)

    payload = {
        # The top-level text and the fallback are mrkdwn too (notification-only clients show them).
        "text": slack_escape(title),
        "attachments": [
            {
                "color": colour,
                "blocks": blocks,
                "fallback": slack_escape(title),
            }
        ],
    }

    from app.services.notification.egress import delivery_http_client

    # Offline, pinned to the on-box address the gate approved (re-audit N8).
    client = delivery_http_client(webhook_url, deployment_wide=deployment_wide)
    headers = {"X-TestLookup-Delivery": delivery_id} if delivery_id else None
    from app.core.http_client import bounded_request

    # The receiver is an address a user typed: keep an acknowledgement's worth
    # of its answer and no more.
    response = await bounded_request(
        client,
        "POST",
        webhook_url,
        json=payload,
        headers=headers,
        timeout=10.0,
        follow_redirects=False,
    )
    response.raise_for_status()

    logger.info("Slack notification sent — event=%s", event_type)
