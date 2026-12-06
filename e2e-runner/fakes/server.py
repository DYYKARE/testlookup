"""Internal-only release-test fixture service. Contains synthetic data exclusively."""

import asyncio
import json
import re
import threading
import time
import uuid

import uvicorn
from fake_integrations import app as integrations
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route


probe_timeout_until = 0.0


async def delay_model_probe(request: Request):
    global probe_timeout_until
    # Automatically restore the test provider if a test runner exits mid-control.
    probe_timeout_until = time.monotonic() + 20 if request.method == "POST" else 0.0
    return JSONResponse({"delay_enabled": request.method == "POST"})


# A release test can hold the next grounded generation at the model, observe
# that it is held, and release it. An abandoned hold releases itself.
HOLD_SECONDS = 120.0
generation_hold = {"armed": False, "entered": False, "until": 0.0, "release": None}


def _hold_status():
    return {key: generation_hold[key] for key in ("armed", "entered")}


async def generation_hold_control(request: Request):
    if request.method == "POST":
        generation_hold.update(
            armed=True, entered=False, until=time.monotonic() + HOLD_SECONDS, release=asyncio.Event(),
        )
    elif request.method == "DELETE":
        if generation_hold["release"] is not None:
            generation_hold["release"].set()
        generation_hold.update(armed=False)
    return JSONResponse(_hold_status())


async def _wait_at_generation_hold():
    if not generation_hold["armed"] or generation_hold["entered"]:
        return
    generation_hold["entered"] = True
    remaining = generation_hold["until"] - time.monotonic()
    try:
        await asyncio.wait_for(generation_hold["release"].wait(), max(remaining, 0))
    except asyncio.TimeoutError:
        # Nobody released the hold in time: let the generation continue.
        pass
    generation_hold["armed"] = False


def grounded_cases(prompt):
    """One Draft per evidence item that names a requirement, each citing only that item."""
    cases = []
    for raw in re.findall(r"UNTRUSTED_EVIDENCE_JSON=(\{.*\})", prompt):
        try:
            evidence = json.loads(raw)
        except ValueError:
            continue
        requirement = str(evidence.get("requirement") or evidence.get("section") or "")
        if not requirement:
            continue
        cases.append(
            {
                "title": f"Verify {requirement}"[:200],
                "description": "Synthetic Draft produced by the release fixture.",
                "steps": [
                    {
                        "step_number": 1,
                        "action": f"Exercise the behaviour described by {requirement}",
                        "expected_result": "The recorded requirement holds",
                    }
                ],
                "test_type": "functional",
                "priority": "high",
                "severity": "major",
                "evidence_ids": [str(evidence.get("id"))],
            }
        )
    return {"test_cases": cases, "coverage_summary": "", "gaps_noted": []}


# The semantic index stays disabled (503) unless a release test arms it. Armed,
# it is a minimal in-memory stand-in for the Chroma v2 HTTP API that stores what
# the application's client sends. It never embeds anything itself.
INDEX_SECONDS = 600.0
INDEX_ROOT = "/api/v2/tenants/default_tenant/databases/default_database"
KNOWLEDGE_PREFIX = "knowledge_chunks"
semantic_index = {"until": 0.0, "collections": {}}


def _index_armed():
    return time.monotonic() < semantic_index["until"]


async def semantic_index_control(request: Request):
    if request.method == "POST":
        semantic_index["until"] = time.monotonic() + INDEX_SECONDS
    elif request.method == "DELETE":
        semantic_index.update(until=0.0, collections={})
    return JSONResponse(
        {
            "armed": _index_armed(),
            "collections": {
                item["name"]: len(item["records"])
                for item in semantic_index["collections"].values()
            },
        }
    )


def _collection_json(item):
    return {
        "id": item["id"], "name": item["name"], "tenant": "default_tenant",
        "database": "default_database", "metadata": item["metadata"],
        "configuration_json": {}, "dimension": None,
    }


def _not_found():
    return JSONResponse(
        {"error": "NotFoundError", "message": "Collection does not exist"}, status_code=404,
    )


def _matches(metadata, where):
    if not where:
        return True
    for key, expected in where.items():
        if key == "$and":
            if not all(_matches(metadata, clause) for clause in expected):
                return False
        elif key == "$or":
            if not any(_matches(metadata, clause) for clause in expected):
                return False
        elif isinstance(expected, dict):
            if set(expected) != {"$eq"} or metadata.get(key) != expected["$eq"]:
                return False
        elif metadata.get(key) != expected:
            return False
    return True


def _select(item, body):
    ids = body.get("ids")
    return [
        record for key, record in item["records"].items()
        if (ids is None or key in ids) and _matches(record["metadata"] or {}, body.get("where"))
    ]


async def chroma(request: Request):
    path, method = request.url.path, request.method
    collections = semantic_index["collections"]
    if path == "/api/v2/auth/identity":
        return JSONResponse(
            {"user_id": "", "tenant": "default_tenant", "databases": ["default_database"]}
        )
    if path == "/api/v2/heartbeat":
        return JSONResponse({"nanosecond heartbeat": time.time_ns()})
    if path == "/api/v2/pre-flight-checks":
        return JSONResponse({"max_batch_size": 1000, "supports_base64_encoding": False})
    if path == "/api/v2/tenants/default_tenant":
        return JSONResponse({"name": "default_tenant"})
    if path == INDEX_ROOT:
        return JSONResponse(
            {"id": "00000000-0000-0000-0000-000000000001", "name": "default_database",
             "tenant": "default_tenant"}
        )
    if not path.startswith(INDEX_ROOT + "/collections"):
        return JSONResponse({"error": "NotFoundError", "message": "unknown fixture route"}, status_code=404)
    parts = [part for part in path[len(INDEX_ROOT + "/collections"):].split("/") if part]
    body = await request.json() if method in ("POST", "PUT") else {}
    if not parts:
        if method == "GET":
            return JSONResponse([_collection_json(item) for item in collections.values()])
        item = next((c for c in collections.values() if c["name"] == body["name"]), None)
        if item is None:
            item = {"id": str(uuid.uuid4()), "name": body["name"],
                    "metadata": body.get("metadata"), "records": {}}
            collections[item["id"]] = item
        return JSONResponse(_collection_json(item))
    item = collections.get(parts[0]) or next(
        (c for c in collections.values() if c["name"] == parts[0]), None
    )
    if item is None:
        return _not_found()
    if len(parts) == 1:
        if method == "DELETE":
            del collections[item["id"]]
            return JSONResponse({})
        if method == "PUT":
            item["name"] = body.get("new_name") or item["name"]
            item["metadata"] = body.get("new_metadata") or item["metadata"]
            return JSONResponse({})
        return JSONResponse(_collection_json(item))
    action = parts[1]
    if action == "count":
        return JSONResponse(len(item["records"]))
    if action in ("upsert", "add", "update"):
        documents = body.get("documents") or [None] * len(body["ids"])
        metadatas = body.get("metadatas") or [None] * len(body["ids"])
        for key, document, metadata in zip(body["ids"], documents, metadatas):
            item["records"][key] = {"id": key, "document": document, "metadata": metadata}
        return JSONResponse({})
    if action == "delete":
        selected = _select(item, body)
        for record in selected:
            del item["records"][record["id"]]
        return JSONResponse({"deleted": len(selected)})
    if action == "get":
        selected = _select(item, body)
        offset = body.get("offset") or 0
        limit = body.get("limit")
        selected = selected[offset: offset + limit if limit is not None else None]
        include = body.get("include") or []
        return JSONResponse(
            {
                "ids": [record["id"] for record in selected],
                "documents": [record["document"] for record in selected] if "documents" in include else None,
                "metadatas": [record["metadata"] for record in selected] if "metadatas" in include else None,
                "embeddings": None, "uris": None, "include": include,
            }
        )
    if action == "query":
        # Only the knowledge index answers. Identical fixture vectors would
        # otherwise read as a perfect match to every other semantic feature.
        selected = _select(item, body) if item["name"].startswith(KNOWLEDGE_PREFIX) else []
        selected = selected[: body.get("n_results") or 10]
        queries = len(body.get("query_embeddings") or [None])
        return JSONResponse(
            {
                "ids": [[record["id"] for record in selected]] * queries,
                "documents": [[record["document"] for record in selected]] * queries,
                "metadatas": [[record["metadata"] for record in selected]] * queries,
                "distances": [[0.0 for _ in selected]] * queries,
                "embeddings": None, "uris": None,
                "include": body.get("include") or [],
            }
        )
    return JSONResponse({"error": "NotFoundError", "message": "unknown fixture route"}, status_code=404)


async def ollama(request: Request):
    if request.url.path.startswith("/api/v2/") and _index_armed():
        return await chroma(request)
    if request.url.path.startswith(("/api/v2/", "/api/v1/")):
        return JSONResponse(
            {"error": "Semantic index disabled for this release fixture"},
            status_code=503,
        )
    if request.method not in ("GET", "POST"):
        return JSONResponse({"error": "unknown fixture route"}, status_code=405)
    if request.url.path == "/api/tags":
        if time.monotonic() < probe_timeout_until:
            await asyncio.sleep(5)
        return JSONResponse(
            {"models": [{"name": "release-fixture", "model": "release-fixture"}]}
        )
    if request.url.path == "/api/show":
        return JSONResponse({"model_info": {}, "capabilities": ["completion", "tools"]})
    if request.url.path == "/api/version":
        return JSONResponse({"version": "0.13.0"})
    payload = await request.json()
    messages = payload.get("messages", [])
    prompt = "\n".join(str(msg.get("content", "")) for msg in messages)
    if request.url.path == "/api/embed":
        return JSONResponse(
            {"embeddings": [[0.125] * 384 for _ in payload.get("input", [])]}
        )
    if request.url.path not in ("/api/chat", "/api/generate"):
        return JSONResponse({"error": "unknown fixture route"}, status_code=404)
    grounded = "UNTRUSTED_EVIDENCE_JSON=" in prompt
    if grounded:
        await _wait_at_generation_hold()
    # Only repeat fixture case names explicitly present in the evidence sent by the app.
    leaves = sorted(set(re.findall(r"journey_[a-z0-9]+_failure_[ab]\b", prompt)))
    response = (
        "Recorded failing cases: " + ", ".join(leaves)
        if leaves
        else "Synthetic analysis of the supplied test evidence."
    )
    if grounded:
        response = json.dumps(grounded_cases(prompt))
    elif payload.get("format") or "json" in prompt.lower() and not leaves:
        response = json.dumps(
            {
                "summary": response,
                "root_cause": "Fixture assertion mismatch",
                "failure_category": "TEST_BUG",
                "confidence_score": 85,
                "recommended_action": "Check the recorded assertion",
                "recommendations": ["Review the failing test"],
                "verdict": "accept",
                "findings": [],
                "anomalies": [],
                "risks": [],
            }
        )
    event = {
        "model": payload.get("model", "release-fixture"),
        "created_at": "2026-01-01T00:00:00Z",
        "done": True,
        "done_reason": "stop",
        "prompt_eval_count": 12,
        "eval_count": 8,
    }
    if request.url.path == "/api/chat":
        event["message"] = {"role": "assistant", "content": response}
    else:
        event["response"] = response
    if payload.get("stream", True):
        return Response(json.dumps(event) + "\n", media_type="application/x-ndjson")
    return JSONResponse(event)


application = Starlette(
    routes=[
        Route(
            "/_release/model-probe-delay", delay_model_probe, methods=["POST", "DELETE"]
        ),
        Route("/_release/generation-hold", generation_hold_control, methods=["GET", "POST", "DELETE"]),
        Route("/_release/semantic-index", semantic_index_control, methods=["GET", "POST", "DELETE"]),
        Route("/api/{path:path}", ollama, methods=["GET", "POST", "PUT", "DELETE"]),
    ]
)
application.mount("/", integrations)


if __name__ == "__main__":
    # Both listeners use the same fake state. The application trusts only this
    # test-run certificate for Jira. The test runner reads the ledger over HTTP.
    tls = threading.Thread(
        target=uvicorn.run,
        args=(application,),
        kwargs={
            "host": "0.0.0.0",
            "port": 8443,
            "ssl_certfile": "/fixture-tls/ca.pem",
            "ssl_keyfile": "/fixture-tls/key.pem",
            "access_log": False,
        },
        daemon=True,
    )
    tls.start()
    uvicorn.run(application, host="0.0.0.0", port=8080, access_log=False)
