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

Source: [backend/app/routers/run_compare.py:72](../../../backend/app/routers/run_compare.py#L72).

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

Compare Run Advisory

Read exact-identity execution and recorded lifecycle evidence for two runs.

Source: [backend/app/routers/run_compare.py:40](../../../backend/app/routers/run_compare.py#L40).

Dependency chain: `OAuth2PasswordBearer`, `get_current_active_user`, `get_current_user_or_api_key`, `get_db`.

Declared Python handler arguments (includes exact role/guard options):

```python
response: Response, right: uuid.UUID, left: Optional[uuid.UUID]=None, suite_name: Optional[str]=Query(None, max_length=500), db: AsyncSession=Depends(get_db), current_user: User=Depends(get_current_active_user)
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
        "title": "Left"
      }
    },
    {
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

Source: [backend/app/routers/run_compare.py:119](../../../backend/app/routers/run_compare.py#L119).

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

Source: [backend/app/routers/run_compare.py:192](../../../backend/app/routers/run_compare.py#L192).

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
