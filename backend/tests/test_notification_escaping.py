"""Chat notifications treat test names, build numbers and project names as text, never as markup.

Whoever holds an ingest key chooses those values, and they are interpolated into Slack ``mrkdwn`` and Teams
card text. Unescaped, a test named ``login <!channel> <https://evil.example|re-authenticate here>`` paged the
whole channel and showed a link whose label hid its target.
"""
import json

import pytest

from tests.bounded_http_fakes import StreamsThroughItsMethods

from app.services.notification.slack_service import _build_blocks, slack_escape
from app.services.notification.teams_service import _build_adaptive_card, teams_text

HOSTILE_NAME = "login <!channel> SSO expired - <https://evil.example/sso|re-authenticate here> & <@U012ABCDEF>"
HOSTILE_BUILD = "7 <!here> <https://evil.example/x|Open build>"
HOSTILE_TEAMS = "login [re-authenticate here](https://evil.example/sso) ![x](https://evil.example/p.png)"
META = {"project_name": "Checkout <!everyone>", "build_number": HOSTILE_BUILD, "pass_rate": 91.5,
        "total_tests": 40, "failed_tests": 3, "dashboard_url": "https://testlookup.example.com/runs/1"}


def _mrkdwn_texts(blocks: list) -> list[str]:
    texts = []
    for block in blocks:
        text = block.get("text") or {}
        if text.get("type") == "mrkdwn":
            texts.append(text["text"])
        texts += [f["text"] for f in block.get("fields", []) if f.get("type") == "mrkdwn"]
    return texts


def test_slack_markup_in_data_arrives_as_text():
    body = f"🔴 Newly failing: {HOSTILE_NAME} — *failed 2 consecutive runs*"
    blocks = _build_blocks(f"Run failed: build #{HOSTILE_BUILD}", body, "test.newly_failing", META)

    texts = _mrkdwn_texts(blocks)
    assert texts, "the body and the stats fields are mrkdwn"
    for text in texts:
        assert "<" not in text and ">" not in text, text
    joined = "\n".join(texts)
    assert "&lt;!channel&gt;" in joined and "&lt;https://evil.example/sso|re-authenticate here&gt;" in joined
    assert "&amp; &lt;@U012ABCDEF&gt;" in joined
    assert "*failed 2 consecutive runs*" in joined, "the composer's own formatting survives"
    assert "&lt;!everyone&gt;" in joined and "&lt;!here&gt;" in joined


@pytest.mark.parametrize(
    "raw, escaped",
    [
        ("a & b", "a &amp; b"),
        ("<!channel>", "&lt;!channel&gt;"),
        ("&lt;already&gt;", "&amp;lt;already&amp;gt;"),
        ("plain *bold* _it_ `code`\nline", "plain *bold* _it_ `code`\nline"),
        (42, "42"),
    ],
)
def test_slack_escape(raw, escaped):
    assert slack_escape(raw) == escaped


def test_a_long_hostile_body_is_split_without_breaking_an_entity():
    body = ("<!channel> " * 600).strip()
    texts = _mrkdwn_texts(_build_blocks("t", body, "test.newly_failing", {}))
    assert len(texts) > 1
    for text in texts:
        assert "<" not in text and ">" not in text


async def test_the_slack_fallback_text_is_escaped_too(monkeypatch):
    from app.services.notification import slack_service

    sent = {}

    class _Response:
        def raise_for_status(self):
            return None

    class _Client(StreamsThroughItsMethods):
        async def post(self, url, **kwargs):
            sent.update(kwargs.get("json") or json.loads(kwargs.get("content") or "{}"))
            return _Response()

    async def _allowed(*_a, **_k):
        return None

    monkeypatch.setattr("app.services.notification.egress.assert_delivery_allowed_async", _allowed)
    monkeypatch.setattr("app.services.notification.egress.delivery_http_client", lambda *_a, **_k: _Client())
    await slack_service.send_notification("https://hooks.example.test/x", f"Run failed <!channel> {HOSTILE_NAME}", "b", "test.newly_failing")

    assert sent, "the payload was posted"
    assert "<" not in sent["text"] and "<" not in sent["attachments"][0]["fallback"]


def test_teams_links_in_data_do_not_form():
    card = _build_adaptive_card(f"Run failed: {HOSTILE_TEAMS}", f"Newly failing: {HOSTILE_TEAMS} — **2 runs**",
                                "test.newly_failing", {**META, "project_name": "[x](https://evil.example)", "build_number": "7 [Open](https://evil.example/x)"})
    flat = json.dumps(card, ensure_ascii=False)
    body_and_facts = flat.replace(META["dashboard_url"], "")
    assert "](" not in body_and_facts
    assert "]​(" in body_and_facts
    assert "**2 runs**" in flat, "the composer's own formatting survives"
    assert META["dashboard_url"] in flat, "the server-built action link is still there"


def test_teams_text_leaves_ordinary_text_alone():
    assert teams_text("tests/api/test_users.py::test_create[admin] (retry 2)") == "tests/api/test_users.py::test_create[admin] (retry 2)"
    assert teams_text("a](b") == "a]​(b"
    assert teams_text(7) == "7"
