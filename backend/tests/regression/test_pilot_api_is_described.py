"""The pilot's read routes say what they do in the API reference.

The generated reference (``docs/reference``) is built from the application's
OpenAPI document. Five of these routes reached it with FastAPI's default text:
a summary made from the function name ("Get Release Advisory Evidence",
"Compare Run Advisory", "Test Connector", "List Test Cases") and response
fields with no description, so a reader could not tell which run is the
baseline, what ``payload_state`` means or that 50 signals is a cap.

These tests fail when a listed route loses its written summary or description,
when a listed query parameter loses its description, or when a field of a
listed response schema is added without one.
"""
from __future__ import annotations

import pytest
from fastapi.routing import APIRoute

ROUTES = (
    ("GET", "/api/v1/analyze/{test_case_id}/triage-evidence"),
    ("GET", "/api/v1/ingest/uploads/{task_id}"),
    ("GET", "/api/v1/releases/{release_id}/gate/evidence"),
    ("GET", "/api/v1/runs/compare/advisory"),
    ("GET", "/api/v1/runs/{run_id}/tests"),
    ("POST", "/api/v1/knowledge-sources/connectors/test"),
    ("POST", "/api/v1/test-management/cases/rag-generate"),
    ("POST", "/api/v1/test-management/cases/rag-retrieve"),
)

DESCRIBED_PARAMETERS = {
    ("GET", "/api/v1/releases/{release_id}/gate/evidence"): (
        "project_id", "commit", "environment", "suite", "max_age_hours",
    ),
    ("GET", "/api/v1/runs/compare/advisory"): ("right", "left", "suite_name"),
}

# Every property of these schemas carries a description.
FULLY_DESCRIBED_SCHEMAS = (
    "TriageEvidenceResponse",
    "TriageEvidenceSource",
    "RunAdvisoryScope",
    "RunAdvisoryDenominators",
    "RagRetrieveRequest",
    "RagGenerateRequest",
    "RagGenerateResponse",
)

# The named properties of these schemas carry a description.
DESCRIBED_PROPERTIES = {
    "RunAdvisoryResponse": ("state", "reason", "denominators", "signals", "total_signals"),
    "RunAdvisorySignal": (
        "suite_name", "baseline_test_id", "target_test_id", "baseline_status", "target_status",
        "source_id", "observed_at", "affected_tests", "retry_count",
    ),
    "UploadStatusResponse": ("state", "payload_state", "accepted_at", "payload_ready_at", "completed_at"),
}


@pytest.fixture(scope="module")
def app():
    from app.main import app as application

    return application


@pytest.fixture(scope="module")
def spec(app):
    return app.openapi()


def _default_summary(app, method: str, path: str) -> str:
    """The summary FastAPI writes when a route gives none: its function name, title-cased."""
    for route in app.routes:
        if isinstance(route, APIRoute) and route.path == path and method in route.methods:
            return route.name.replace("_", " ").title()
    raise AssertionError(f"{method} {path} is not a route of the application")


@pytest.mark.parametrize(("method", "path"), ROUTES)
def test_route_has_a_written_summary_and_description(app, spec, method, path):
    operation = spec["paths"][path][method.lower()]
    assert operation["summary"] != _default_summary(app, method, path), (
        f"{method} {path} shows FastAPI's default summary; pass summary= on the route"
    )
    assert len(operation.get("description", "").strip()) >= 60, (
        f"{method} {path} has no description; write the route's docstring"
    )


@pytest.mark.parametrize(("method", "path"), sorted(DESCRIBED_PARAMETERS))
def test_query_parameters_are_described(spec, method, path):
    parameters = {item["name"]: item for item in spec["paths"][path][method.lower()]["parameters"]}
    missing = [
        name for name in DESCRIBED_PARAMETERS[(method, path)]
        if not parameters[name].get("description", "").strip()
    ]
    assert not missing, f"{method} {path}: parameters without a description: {missing}"


@pytest.mark.parametrize("schema", FULLY_DESCRIBED_SCHEMAS)
def test_every_field_of_the_schema_is_described(spec, schema):
    properties = spec["components"]["schemas"][schema]["properties"]
    missing = sorted(name for name, field in properties.items() if not field.get("description", "").strip())
    assert not missing, f"{schema}: fields without a description: {missing}"


@pytest.mark.parametrize("schema", sorted(DESCRIBED_PROPERTIES))
def test_named_fields_of_the_schema_are_described(spec, schema):
    properties = spec["components"]["schemas"][schema]["properties"]
    missing = [
        name for name in DESCRIBED_PROPERTIES[schema]
        if not properties[name].get("description", "").strip()
    ]
    assert not missing, f"{schema}: fields without a description: {missing}"


def test_rag_status_documents_the_flag_the_route_answers(spec):
    """The schema default was the retired environment variable's name; the route answers the flag key."""
    from app.services.feature_flags import LEGACY_ENV_VAR_MAP

    default = spec["components"]["schemas"]["RagStatusResponse"]["properties"]["feature_flag"]["default"]
    assert default == "knowledge_rag"
    assert default in LEGACY_ENV_VAR_MAP
    assert default not in LEGACY_ENV_VAR_MAP.values()
