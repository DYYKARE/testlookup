"""Every cache key that names a person is in the personal-data registry.

Was: the registry's completeness checks looked at Postgres columns only. Two
user-keyed Redis keys had been missed (recent searches, live-view markers), and
a scan for the rest found two more: the bulk-job request marker and the index of
a person's open live sessions. The second was a real gap: the erasure's
``*user:{id}*`` sweep deleted the INDEX of those sessions and left the session
tokens themselves valid, and no longer revocable, for up to 24 hours.

Now this test reads every key format in ``app/`` that interpolates a person's
id, username or e-mail, and each must be classified below: bound to a registry
location, or stated not to be a Redis key. A new format fails until someone
decides what an erasure and an export do with it. The erasure also ends the
person's live sessions.
"""
from __future__ import annotations

import ast
import fnmatch
import re
import uuid
from pathlib import Path
from typing import Any

from app.services import stream_service
from app.services import subject_erasure_service as erasure
from app.services.subject_data_inventory import INVENTORY

APP = Path(__file__).resolve().parents[2] / "app"
_PERSON = re.compile(r"user_id|\buid\b|user\.id|username|email|account_id|subject_id|actor_id|owner_id|current_user")
_KEY_SHAPE = re.compile(r"^[A-Za-z_][\w.\-]*:\S*$")

#: key format (as written in the source) -> the registry location that covers it.
REGISTERED = {
    "membership:{user_id}": "redis:membership:{id}",
    "user:{uid}": "redis:user:{id}",
    "user:{user.id}": "redis:user:{id}",
    "user:{user_id}": "redis:user:{id}",
    "search:recent:{user_id}": "redis:search:recent:{id}",
    "testlookup:ws_audit:{user_id}:{project_id}": "redis:testlookup:ws_audit:{id}:*",
    "auth:tokens_valid_from:{user_id}": "redis:auth:tokens_valid_from:{id}",
    "testlookup:idempotency:{user_id}:{project_id}:POST:/api/v1/agents/{agent_id}/invoke:{digest}":
        "redis:testlookup:idempotency:{id}:*",
    "live:session-tokens:user:{user_id}": "redis:live:session-tokens:*:{id}",
    "live:session-tokens:member:{project_id}:{user_id}": "redis:live:session-tokens:*:{id}",
    "testlookup:bulk-job:client:{user_id}:{token}": "redis:testlookup:bulk-job:client:{id}:*",
    "testlookup:dedup:notify_owner:{project_id}:{to_email}:{hashlib.sha256(test_name.encode()).hexdigest()[:16]}":
        "redis:testlookup:dedup:notify_owner:*",
}
#: key-shaped strings that interpolate a person's id but are not Redis keys, and why.
NOT_REDIS = {
    "cutoff:{user_id}": "the jti of a row in auth_token_revocations (Postgres), registered there",
    "mention:{comment_id}:{user_id}": "a notification delivery key stored in Postgres, on a row the erasure deletes",
    "UID:{uid}": "an iCalendar UID line in the release schedule export; uid is an event id",
    "testlookup:investigation:{subject_id}": "subject_id is the investigated test or run, not a person",
}


def _key_formats() -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    for path in sorted(APP.rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        for node in ast.walk(ast.parse(source)):
            text = None
            if isinstance(node, ast.JoinedStr):
                parts, names = [], []
                for value in node.values:
                    if isinstance(value, ast.Constant):
                        parts.append(str(value.value))
                    else:
                        segment = ast.get_source_segment(source, value.value) or "?"
                        parts.append("{" + segment + "}")
                        names.append(segment)
                if any(_PERSON.search(name) for name in names):
                    text = "".join(parts)
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                if re.search(r"\{(user_id|uid|username|email)\}", node.value):
                    text = node.value
            if text and _KEY_SHAPE.match(text):
                found.setdefault(text, []).append(f"{path.relative_to(APP.parent)}:{node.lineno}")
    return found


def test_the_scan_finds_the_keys_it_exists_for() -> None:
    found = _key_formats()
    for known in ("search:recent:{user_id}", "membership:{user_id}", "live:session-tokens:user:{user_id}"):
        assert known in found, f"the scan no longer sees {known}: it is broken, not the code"


def test_every_user_keyed_key_format_is_classified() -> None:
    found = _key_formats()
    unclassified = {text: sites for text, sites in found.items() if text not in REGISTERED and text not in NOT_REDIS}
    assert unclassified == {}, (
        "a key format interpolates a person's id, username or e-mail and is not classified. Add a "
        "`redis:` location to subject_data_inventory.py (deciding what an erasure does with it) and bind it "
        f"in REGISTERED, or explain it in NOT_REDIS: {unclassified}"
    )
    gone = sorted((set(REGISTERED) | set(NOT_REDIS)) - set(found))
    assert gone == [], f"classified formats that no longer exist in app/: remove them: {gone}"


def test_every_binding_names_a_real_registry_location() -> None:
    redis_locations = {location.key for location in INVENTORY if location.store == "redis"}
    assert set(REGISTERED.values()) <= redis_locations, sorted(set(REGISTERED.values()) - redis_locations)


class _Redis:
    def __init__(self, data: dict[str, Any]) -> None:
        self.data = dict(data)

    async def smembers(self, key: str) -> set[Any]:
        value = self.data.get(key, set())
        return set(value) if isinstance(value, set) else set()

    async def delete(self, key: str) -> int:
        return 1 if self.data.pop(key, None) is not None else 0

    async def scan_iter(self, match: str, count: int = 10):  # noqa: ANN201
        for key in [k for k in self.data if fnmatch.fnmatchcase(k, match)]:
            yield key


async def test_an_erasure_ends_the_persons_live_sessions_and_nobody_elses() -> None:
    user, other, project = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    token = stream_service.SESSION_TOKEN_KEY.format
    redis = _Redis({
        stream_service._TOKENS_BY_USER.format(user_id=user): {"tok-a", b"tok-b"},
        stream_service._TOKENS_BY_MEMBER.format(project_id=project, user_id=user): {"tok-a"},
        token(token="tok-a"): "{}", token(token="tok-b"): "{}",
        stream_service._TOKENS_BY_USER.format(user_id=other): {"tok-c"},
        stream_service._TOKENS_BY_MEMBER.format(project_id=project, user_id=other): {"tok-c"},
        token(token="tok-c"): "{}",
    })
    counts = await erasure.run_redis_phase(user_id=user, redis=redis)
    assert counts["redis:live:session-tokens:*:{id}"] == 2
    assert [key for key in redis.data if str(user) in key] == []
    assert token(token="tok-a") not in redis.data and token(token="tok-b") not in redis.data
    assert token(token="tok-c") in redis.data                      # someone else's session keeps running
    assert stream_service._TOKENS_BY_USER.format(user_id=other) in redis.data
