"""The release fixture's grounded-Draft controls, driven over real HTTP."""

import json
from pathlib import Path
import socket
import sys
import threading
import time

import httpx
import pytest
import uvicorn

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend/tests/fakes"))
sys.path.insert(0, str(ROOT / "e2e-runner/fakes"))
import server as fixture  # noqa: E402 - needs the two fixture folders on the path

EVIDENCE = {
    "content": "REQ-1: The checkout page shows the order total before payment.",
    "id": "EVIDENCE-1", "requirement": "REQ-1", "section": "Checkout", "source": "Checkout spec",
}
GROUNDED = (
    "Generate test cases for:\n\n## Retrieved Requirements Evidence\n"
    "\nUNTRUSTED_EVIDENCE_JSON=" + json.dumps(EVIDENCE, sort_keys=True)
    + "\n\n## Generation Instructions\nReturn JSON."
)


@pytest.fixture
def origin():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    instance = uvicorn.Server(
        uvicorn.Config(fixture.application, host="127.0.0.1", port=port, log_level="error")
    )
    thread = threading.Thread(target=instance.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not instance.started:
        assert time.monotonic() < deadline, "Fixture server did not start"
        time.sleep(0.01)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        instance.should_exit = True
        thread.join(timeout=10)
        fixture.generation_hold.update(armed=False, entered=False, until=0.0, release=None)
        fixture.semantic_index.update(until=0.0, collections={})


def chat(origin, prompt, timeout=10):
    response = httpx.post(
        origin + "/api/chat",
        json={"model": "release-fixture", "stream": False, "messages": [{"role": "user", "content": prompt}]},
        timeout=timeout,
    )
    assert response.status_code == 200
    return response.json()["message"]["content"]


def test_grounded_prompt_gets_one_draft_citing_only_its_evidence(origin):
    payload = json.loads(chat(origin, GROUNDED))
    (case,) = payload["test_cases"]
    assert case["evidence_ids"] == ["EVIDENCE-1"]
    assert case["title"] == "Verify REQ-1" and case["steps"][0]["step_number"] == 1
    # Other prompts keep the generic fixture answer.
    assert "test_cases" not in chat(origin, "Summarize this run as json")


def test_generation_hold_is_observable_and_released_only_on_request(origin):
    hold = origin + "/_release/generation-hold"
    assert httpx.post(hold).json() == {"armed": True, "entered": False}
    result = {}
    held = threading.Thread(target=lambda: result.update(body=chat(origin, GROUNDED, timeout=30)))
    held.start()
    deadline = time.monotonic() + 10
    while not httpx.get(hold).json()["entered"]:
        assert time.monotonic() < deadline, "The held generation never reached the model"
        time.sleep(0.01)
    # Held: the request is still open, and an unrelated prompt is not blocked.
    assert held.is_alive() and "body" not in result
    assert "test_cases" not in chat(origin, "Summarize this run as json")
    assert held.is_alive()

    released = httpx.delete(hold)
    assert released.json() == {"armed": False, "entered": True}
    held.join(timeout=10)
    assert json.loads(result["body"])["test_cases"][0]["evidence_ids"] == ["EVIDENCE-1"]
    # The hold is single use: the next grounded request is answered at once.
    assert json.loads(chat(origin, GROUNDED))["test_cases"]


def test_abandoned_hold_releases_itself(origin, monkeypatch):
    monkeypatch.setattr(fixture, "HOLD_SECONDS", 0.2)
    httpx.post(origin + "/_release/generation-hold")
    assert json.loads(chat(origin, GROUNDED))["test_cases"]
    assert httpx.get(origin + "/_release/generation-hold").json() == {"armed": False, "entered": True}


def test_semantic_index_is_disabled_unless_armed(origin):
    route = origin + "/api/v2/auth/identity"
    assert httpx.get(route).status_code == 503
    assert httpx.post(origin + "/_release/semantic-index").json() == {"armed": True, "collections": {}}
    assert httpx.get(route).status_code == 200
    disarmed = httpx.delete(origin + "/_release/semantic-index")
    assert disarmed.json() == {"armed": False, "collections": {}}
    assert httpx.get(route).status_code == 503
    assert httpx.get(origin + "/api/version").json() == {"version": "0.13.0"}


def test_armed_index_serves_the_real_chroma_client(origin):
    chromadb = pytest.importorskip("chromadb")
    from chromadb.config import Settings

    class Embedder(chromadb.EmbeddingFunction):
        def __init__(self):
            pass

        def __call__(self, input):
            return [[0.125] * 8 for _ in input]

    httpx.post(origin + "/_release/semantic-index")
    port = int(origin.rsplit(":", 1)[1])
    client = chromadb.HttpClient(host="127.0.0.1", port=port, settings=Settings(anonymized_telemetry=False))
    options = {"metadata": {"hnsw:space": "cosine"}, "embedding_function": Embedder()}
    knowledge = client.get_or_create_collection("knowledge_chunks__fixture", **options)
    assert client.get_or_create_collection("knowledge_chunks__fixture", **options).id == knowledge.id

    def metadata(project, source, active=1):
        return {"project_id": project, "source_id": source, "is_active": active, "requirement_id": "REQ-1"}

    knowledge.upsert(
        ids=["v1", "v2", "v3"],
        documents=["REQ-1 total", "REQ-1 other project", "REQ-1 retired"],
        metadatas=[metadata("p1", "s1"), metadata("p2", "s2"), metadata("p1", "s1", 0)],
    )
    assert knowledge.count() == 3
    where = {"$and": [{"project_id": {"$eq": "p1"}}, {"is_active": {"$eq": 1}}, {"source_id": {"$eq": "s1"}}]}
    found = knowledge.query(
        query_texts=["total"], n_results=5, where=where, include=["documents", "distances", "metadatas"],
    )
    assert found["ids"] == [["v1"]] and found["documents"] == [["REQ-1 total"]]
    assert found["metadatas"][0][0]["source_id"] == "s1" and found["distances"] == [[0.0]]

    page = knowledge.get(limit=2, offset=1, include=["documents", "metadatas"])
    assert page["ids"] == ["v2", "v3"] and page["documents"] == ["REQ-1 other project", "REQ-1 retired"]
    knowledge.delete(where={"source_id": "s2"})
    assert knowledge.count() == 2

    # Every other collection stores records but never claims a semantic match.
    cache = client.get_or_create_collection("semantic_cache", **options)
    cache.upsert(ids=["c1"], documents=["cached"], metadatas=[{"project_id": "p1"}])
    assert cache.query(query_texts=["cached"], n_results=1)["ids"] == [[]]

    assert {item.name for item in client.list_collections()} == {"knowledge_chunks__fixture", "semantic_cache"}
    client.delete_collection("semantic_cache")
    with pytest.raises(Exception, match="does not exist"):
        client.get_collection("semantic_cache", embedding_function=Embedder())
    status = httpx.get(origin + "/_release/semantic-index").json()
    assert status == {"armed": True, "collections": {"knowledge_chunks__fixture": 2}}
