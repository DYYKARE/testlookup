# Run Compare API

[Documentation home](../../README.md) · [Regeneration](../../maintainers/maintenance.md)

Generated from tracked source by `scripts/generate_reference.py`. Do not edit by hand. What the checks cover is recorded in [verification](../../maintainers/verification.md).

## GET `/api/v1/runs/compare`

Compare Two Runs

Compare two test runs and return per-test + aggregate deltas.

Classifies every test whose status or duration differed between
the two runs into buckets like ``new_failure``, ``fixed``,
``regressed``, ``duration_spike``. The response is sorted with
the most urgent deltas first so the UI's default view surfaces
regressions before wins.

Args:
    left: UUID of the baseline ("before") run.
    right: UUID of the target ("after") run.

Source: [backend/app/routers/run_compare.py:95](../../../backend/app/routers/run_compare.py#L95).

Dependency chain: `OAuth2PasswordBearer`, `get_current_active_user`, `get_current_user_or_api_key`, `get_db`.

Declared Python handler arguments (includes exact role/guard options):

```python
left: uuid.UUID, right: uuid.UUID, suite_name: Optional[str]=Query(None, description='Optional suite scope; matched case-insensitively'), include_ai_report: bool=Query(True, description='Attach an existing cached or queued AI comparison report; on a cache miss, ai_report is null. This GET never starts generation.'), db: AsyncSession=Depends(get_db), current_user: User=Depends(get_current_active_user)
```

### Declared wire contract

References such as `#/components/schemas/...` resolve in [schemas](../schemas.md) or [OpenAPI JSON](../openapi.json).

```json
{
  "operationId": "compare_two_runs_api_v1_runs_compare_get",
  "parameters": [
    {
      "in": "query",
      "name": "left",
      "required": true,
      "schema": {
        "format": "uuid",
        "title": "Left",
        "type": "string"
      }
    },
    {
      "in": "query",
      "name": "right",
      "required": true,
      "schema": {
        "format": "uuid",
        "title": "Right",
        "type": "string"
      }
    },
    {
      "description": "Optional suite scope; matched case-insensitively",
      "in": "query",
      "name": "suite_name",
      "required": false,
      "schema": {
        "anyOf": [
          {
            "type": "string"
          },
          {
            "type": "null"
          }
        ],
        "description": "Optional suite scope; matched case-insensitively",
        "title": "Suite Name"
      }
    },
    {
      "description": "Attach an existing cached or queued AI comparison report; on a cache miss, ai_report is null. This GET never starts generation.",
      "in": "query",
      "name": "include_ai_report",
      "required": false,
      "schema": {
        "default": true,
        "description": "Attach an existing cached or queued AI comparison report; on a cache miss, ai_report is null. This GET never starts generation.",
        "title": "Include Ai Report",
        "type": "boolean"
      }
    },
    {
      "in": "header",
      "name": "X-API-Key",
      "required": false,
      "schema": {
        "anyOf": [
          {
            "type": "string"
          },
          {
            "type": "null"
          }
        ],
        "title": "X-Api-Key"
      }
    }
  ],
  "responses": {
    "200": {
      "content": {
        "application/json": {
          "schema": {
            "$ref": "#/components/schemas/RunCompareResponse"
          }
        }
      },
      "description": "Successful Response"
    },
    "422": {
      "content": {
        "application/json": {
          "schema": {
            "$ref": "#/components/schemas/HTTPValidationError"
          }
        }
      },
      "description": "Validation Error"
    }
  },
  "security": [
    {
      "JWT": []
    }
  ]
}
```

## GET `/api/v1/runs/compare/advisory`

Read advisory evidence for two runs: skips, missing results, retries and recorded lifecycle changes

Compare the stored results of a baseline run and a target run.

Tests are matched by exact fingerprint within each suite. Quarantine
approvals, quarantine releases and confirmed catalog retirements recorded
after the baseline finished and up to the target's finish are added. The
caller needs access to the project of each run (403 otherwise); an unknown
run id is 404. Nothing is written and no model is called. The response is
sent with `Cache-Control: private, no-store`.

`state` is `ready` (signals found), `no_signals` or `insufficient`.
`insufficient` carries one `reason` and no signals or denominators. Each run
may hold at most 5,000 results. At most 50 signals are returned;
`total_signals` is the full count.

Source: [backend/app/routers/run_compare.py:41](../../../backend/app/routers/run_compare.py#L41).

Dependency chain: `OAuth2PasswordBearer`, `get_current_active_user`, `get_current_user_or_api_key`, `get_db`.

Declared Python handler arguments (includes exact role/guard options):

```python
response: Response, right: uuid.UUID=Query(..., description='Target run: the later of the two runs.'), left: Optional[uuid.UUID]=Query(None, description='Baseline run. When omitted, the answer is `insufficient` with reason `baseline_required`.'), suite_name: Optional[str]=Query(None, max_length=500, description='Optional suite scope; matched case-insensitively.'), db: AsyncSession=Depends(get_db), current_user: User=Depends(get_current_active_user)
```

Direct handler error branches (dependency/service errors can add others):

```python
HTTPException(status_code=404, detail='Comparison run not found')
```

### Declared wire contract

References such as `#/components/schemas/...` resolve in [schemas](../schemas.md) or [OpenAPI JSON](../openapi.json).

```json
{
  "operationId": "compare_run_advisory_api_v1_runs_compare_advisory_get",
  "parameters": [
    {
      "description": "Target run: the later of the two runs.",
      "in": "query",
      "name": "right",
      "required": true,
      "schema": {
        "description": "Target run: the later of the two runs.",
        "format": "uuid",
        "title": "Right",
        "type": "string"
      }
    },
    {
      "description": "Baseline run. When omitted, the answer is `insufficient` with reason `baseline_required`.",
      "in": "query",
      "name": "left",
      "required": false,
      "schema": {
        "anyOf": [
          {
            "format": "uuid",
            "type": "string"
          },
          {
            "type": "null"
          }
        ],
        "description": "Baseline run. When omitted, the answer is `insufficient` with reason `baseline_required`.",
        "title": "Left"
      }
    },
    {
      "description": "Optional suite scope; matched case-insensitively.",
      "in": "query",
      "name": "suite_name",
      "required": false,
      "schema": {
        "anyOf": [
          {
            "maxLength": 500,
            "type": "string"
          },
          {
            "type": "null"
          }
        ],
        "description": "Optional suite scope; matched case-insensitively.",
        "title": "Suite Name"
      }
    },
    {
      "in": "header",
      "name": "X-API-Key",
      "required": false,
      "schema": {
        "anyOf": [
          {
            "type": "string"
          },
          {
            "type": "null"
          }
        ],
        "title": "X-Api-Key"
      }
    }
  ],
  "responses": {
    "200": {
      "content": {
        "application/json": {
          "schema": {
            "$ref": "#/components/schemas/RunAdvisoryResponse"
          }
        }
      },
      "description": "Successful Response"
    },
    "422": {
      "content": {
        "application/json": {
          "schema": {
            "$ref": "#/components/schemas/HTTPValidationError"
          }
        }
      },
      "description": "Validation Error"
    }
  },
  "security": [
    {
      "JWT": []
    }
  ]
}
```

## GET `/api/v1/runs/compare/latest`

Compare Latest Suite Runs

Compare the latest completed run for a suite against the previous latest
completed run for the same suite and branch.

Source: [backend/app/routers/run_compare.py:142](../../../backend/app/routers/run_compare.py#L142).

Dependency chain: `OAuth2PasswordBearer`, `get_current_active_user`, `get_current_user_or_api_key`, `get_db`.

Declared Python handler arguments (includes exact role/guard options):

```python
suite_name: str=Query(..., min_length=1, description='Suite name; matched case-insensitively'), project_id: Optional[uuid.UUID]=Query(None), include_ai_report: bool=Query(True, description='Attach an existing cached or queued AI comparison report; on a cache miss, ai_report is null. This GET never starts generation.'), db: AsyncSession=Depends(get_db), current_user: User=Depends(get_current_active_user)
```

Direct handler error branches (dependency/service errors can add others):

```python
HTTPException(status_code=404, detail=str(exc))
HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail='project_id is required when multiple projects are accessible')
HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
```

### Declared wire contract

References such as `#/components/schemas/...` resolve in [schemas](../schemas.md) or [OpenAPI JSON](../openapi.json).

```json
{
  "operationId": "compare_latest_suite_runs_api_v1_runs_compare_latest_get",
  "parameters": [
    {
      "description": "Suite name; matched case-insensitively",
      "in": "query",
      "name": "suite_name",
      "required": true,
      "schema": {
        "description": "Suite name; matched case-insensitively",
        "minLength": 1,
        "title": "Suite Name",
        "type": "string"
      }
    },
    {
      "in": "query",
      "name": "project_id",
      "required": false,
      "schema": {
        "anyOf": [
          {
            "format": "uuid",
            "type": "string"
          },
          {
            "type": "null"
          }
        ],
        "title": "Project Id"
      }
    },
    {
      "description": "Attach an existing cached or queued AI comparison report; on a cache miss, ai_report is null. This GET never starts generation.",
      "in": "query",
      "name": "include_ai_report",
      "required": false,
      "schema": {
        "default": true,
        "description": "Attach an existing cached or queued AI comparison report; on a cache miss, ai_report is null. This GET never starts generation.",
        "title": "Include Ai Report",
        "type": "boolean"
      }
    },
    {
      "in": "header",
      "name": "X-API-Key",
      "required": false,
      "schema": {
        "anyOf": [
          {
            "type": "string"
          },
          {
            "type": "null"
          }
        ],
        "title": "X-Api-Key"
      }
    }
  ],
  "responses": {
    "200": {
      "content": {
        "application/json": {
          "schema": {
            "$ref": "#/components/schemas/RunCompareResponse"
          }
        }
      },
      "description": "Successful Response"
    },
    "422": {
      "content": {
        "application/json": {
          "schema": {
            "$ref": "#/components/schemas/HTTPValidationError"
          }
        }
      },
      "description": "Validation Error"
    }
  },
  "security": [
    {
      "JWT": []
    }
  ]
}
```

## POST `/api/v1/runs/compare/report`

Generate Run Compare Report

Explicitly generate or retrieve the AI comparison report for two runs.

A signed-in user needs effective ``analysis.trigger`` permission in the
target project. A scoped API key additionally needs ``project:write`` (or
``project:admin``); legacy empty-scope keys keep their full-access behavior.
Existing cached or queued reports are returned without starting duplicate
work.

Source: [backend/app/routers/run_compare.py:215](../../../backend/app/routers/run_compare.py#L215).

Dependency chain: `OAuth2PasswordBearer`, `get_current_active_user`, `get_current_user_or_api_key`, `get_db`, `require_role.<locals>._check`.

Declared Python handler arguments (includes exact role/guard options):

```python
left: uuid.UUID, right: uuid.UUID, suite_name: Optional[str]=Query(None, description='Optional suite scope; matched case-insensitively'), db: AsyncSession=Depends(get_db), current_user: User=Depends(require_permission(Permission.ANALYSIS_TRIGGER))
```

### Declared wire contract

References such as `#/components/schemas/...` resolve in [schemas](../schemas.md) or [OpenAPI JSON](../openapi.json).

```json
{
  "operationId": "generate_run_compare_report_api_v1_runs_compare_report_post",
  "parameters": [
    {
      "in": "query",
      "name": "left",
      "required": true,
      "schema": {
        "format": "uuid",
        "title": "Left",
        "type": "string"
      }
    },
    {
      "in": "query",
      "name": "right",
      "required": true,
      "schema": {
        "format": "uuid",
        "title": "Right",
        "type": "string"
      }
    },
    {
      "description": "Optional suite scope; matched case-insensitively",
      "in": "query",
      "name": "suite_name",
      "required": false,
      "schema": {
        "anyOf": [
          {
            "type": "string"
          },
          {
            "type": "null"
          }
        ],
        "description": "Optional suite scope; matched case-insensitively",
        "title": "Suite Name"
      }
    },
    {
      "in": "header",
      "name": "X-API-Key",
      "required": false,
      "schema": {
        "anyOf": [
          {
            "type": "string"
          },
          {
            "type": "null"
          }
        ],
        "title": "X-Api-Key"
      }
    }
  ],
  "responses": {
    "200": {
      "content": {
        "application/json": {
          "schema": {
            "$ref": "#/components/schemas/RunCompareResponse"
          }
        }
      },
      "description": "Successful Response"
    },
    "422": {
      "content": {
        "application/json": {
          "schema": {
            "$ref": "#/components/schemas/HTTPValidationError"
          }
        }
      },
      "description": "Validation Error"
    }
  },
  "security": [
    {
      "JWT": []
    }
  ]
}
```
