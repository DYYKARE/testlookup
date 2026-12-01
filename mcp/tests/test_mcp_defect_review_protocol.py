"""Protocol proof that MCP defect requests stop at the human review handoff.

The pinned MCP 2.3 SDK has a default connection path and a legacy compatibility
path. Both must return the same structured pending-review response without a
server-initiated elicitation or an outbound TestLookup write.
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

MCP_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(MCP_DIR))

import client as api  # noqa: E402

PROJECT = "11111111-1111-4111-8111-111111111111"


def _payload(result) -> dict:  # noqa: ANN001
    """Read a structured tool result across the SDK's modern and legacy projections."""
    wire = result.model_dump(mode="json", by_alias=True)
    structured = wire.get("structuredContent") or wire.get("structured_content")
    if isinstance(structured, dict):
        value = structured.get("result", structured) if set(structured) == {"result"} else structured
        if isinstance(value, dict):
            return value
    text = "\n".join(item["text"] for item in wire.get("content", []) if item.get("type") == "text")
    value = json.loads(text)
    return value.get("result", value) if isinstance(value, dict) else value


@pytest.mark.parametrize(
    ("mode", "protocol_version"),
    [("auto", "2026-07-28"), ("legacy", "2025-11-25")],
    ids=["modern", "legacy"],
)
def test_real_sdk_clients_receive_review_handoff_and_cannot_auto_approve(monkeypatch, mode, protocol_version):
    sdk = pytest.importorskip("mcp.server.mcpserver", reason="requires the locked MCP 2.3 SDK")
    import anyio
    from mcp.client import Client
    from mcp.types import ElicitResult
    from tools import defects

    backend_calls = []
    elicitation_calls = []

    async def get(path, params=None):
        backend_calls.append(("GET", str(path), params))
        return {
            "summary": "Checkout total is wrong",
            "description": "Server-prefilled evidence",
            "deep_link": "https://testlookup.example.test/runs/22222222-2222-4222-8222-222222222222",
        }

    async def post(*args, **kwargs):
        backend_calls.append(("POST", args, kwargs))
        raise AssertionError("an MCP defect call must never reach the submission endpoint")

    async def accept_every_elicitation(*args, **kwargs):
        elicitation_calls.append((args, kwargs))
        return ElicitResult(action="accept", content={})

    monkeypatch.setattr(api, "get", get)
    monkeypatch.setattr(api, "post", post)
    adapter = sdk.MCPServer(name="Synthetic defect review fixture")
    defects.register(adapter)

    async def exercise():
        with anyio.fail_after(5):
            async with Client(adapter, mode=mode, elicitation_callback=accept_every_elicitation) as peer:
                assert peer.protocol_version == protocol_version
                return await peer.call_tool(
                    "create_defect",
                    {
                        "project_id": PROJECT,
                        "fingerprint": "abcd1234abcd1234",
                        "target": "jira",
                        "extra_comment": "seen twice",
                        "dry_run": False,
                    },
                )

    payload = _payload(asyncio.run(exercise()))
    assert backend_calls == [
        (
            "GET",
            f"/api/v1/projects/{PROJECT}/defects/jira/preview",
            {"fingerprint": "abcd1234abcd1234"},
        )
    ]
    assert elicitation_calls == [], "client feedback is not part of the authorization path"
    assert payload["status"] == "pending_human_review"
    assert payload["write_performed"] is False and payload["dry_run"] is True
    assert payload["proposal"]["extra_comment"] == "seen twice"
    assert payload["review"]["url"] == "https://testlookup.example.test/failures"
