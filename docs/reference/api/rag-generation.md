# Rag Generation API

[Documentation home](../../README.md) · [Regeneration](../../maintainers/maintenance.md)

Generated from tracked source by `scripts/generate_reference.py`. Do not edit by hand. What the checks cover is recorded in [verification](../../maintainers/verification.md).

## GET `/api/v1/test-management/batches/{batch_id}`

Read one generation batch

One generation batch: its mode, status, model, coverage score and the
counts of generated, accepted and rejected cases. For members of its
project.

Source: [backend/app/routers/rag_generation.py:194](../../../backend/app/routers/rag_generation.py#L194).

Dependency chain: `OAuth2PasswordBearer`, `get_current_active_user`, `get_current_user_or_api_key`, `get_db`, `require_generation_batch_access.<locals>._check`.

Declared Python handler arguments (includes exact role/guard options):

```python
batch_id: uuid.UUID, db: AsyncSession=Depends(get_db), current_user: User=Depends(get_current_active_user), _: User=Depends(require_generation_batch_access())
```

### Declared wire contract

References such as `#/components/schemas/...` resolve in [schemas](../schemas.md) or [OpenAPI JSON](../openapi.json).

```json
{
  "operationId": "get_batch_api_v1_test_management_batches__batch_id__get",
  "parameters": [
    {
      "in": "path",
      "name": "batch_id",
      "required": true,
      "schema": {
        "format": "uuid",
        "title": "Batch Id",
        "type": "string"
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
            "$ref": "#/components/schemas/GenerationBatchResponse"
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

## POST `/api/v1/test-management/batches/{batch_id}/accept`

Accept several generated cases of one batch; they stay Drafts

Record that the caller accepts several generated cases of one batch.
Each case stays in Draft; activation goes through the case lifecycle.
Needs QA_ENGINEER and access to the batch's project.

Source: [backend/app/routers/rag_generation.py:256](../../../backend/app/routers/rag_generation.py#L256).

Dependency chain: `OAuth2PasswordBearer`, `get_current_active_user`, `get_current_user_or_api_key`, `get_db`, `require_generation_batch_access.<locals>._check`, `require_role.<locals>._check`.

Declared Python handler arguments (includes exact role/guard options):

```python
batch_id: uuid.UUID, payload: BatchAcceptRequest, db: AsyncSession=Depends(get_db), current_user: User=Depends(get_current_active_user)
```

### Declared wire contract

References such as `#/components/schemas/...` resolve in [schemas](../schemas.md) or [OpenAPI JSON](../openapi.json).

```json
{
  "operationId": "batch_accept_api_v1_test_management_batches__batch_id__accept_post",
  "parameters": [
    {
      "in": "path",
      "name": "batch_id",
      "required": true,
      "schema": {
        "format": "uuid",
        "title": "Batch Id",
        "type": "string"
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
  "requestBody": {
    "content": {
      "application/json": {
        "schema": {
          "$ref": "#/components/schemas/BatchAcceptRequest"
        }
      }
    },
    "required": true
  },
  "responses": {
    "200": {
      "content": {
        "application/json": {
          "schema": {}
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

Handler return expressions (source excerpts, not an inferred wire schema):

```python
[{'id': str(c.id), 'title': c.title, 'status': c.status} for c in cases]
```

Contract limit: at least one response has an unstructured schema. Read the linked handler/serializer for emitted fields; the empty schema is not a promise of an empty JSON object.

## POST `/api/v1/test-management/batches/{batch_id}/cases/{case_id}/accept`

Accept one generated case; it stays a Draft

Record that the caller accepts this generated case, with optional
edits. The case stays in Draft; activation goes through the case
lifecycle. 409 if the case already has a disposition.

Source: [backend/app/routers/rag_generation.py:284](../../../backend/app/routers/rag_generation.py#L284).

Dependency chain: `OAuth2PasswordBearer`, `get_current_active_user`, `get_current_user_or_api_key`, `get_db`, `require_generation_batch_access.<locals>._check`, `require_role.<locals>._check`.

Declared Python handler arguments (includes exact role/guard options):

```python
batch_id: uuid.UUID, case_id: uuid.UUID, payload: AcceptCaseRequest, db: AsyncSession=Depends(get_db), current_user: User=Depends(get_current_active_user)
```

### Declared wire contract

References such as `#/components/schemas/...` resolve in [schemas](../schemas.md) or [OpenAPI JSON](../openapi.json).

```json
{
  "operationId": "accept_case_api_v1_test_management_batches__batch_id__cases__case_id__accept_post",
  "parameters": [
    {
      "in": "path",
      "name": "batch_id",
      "required": true,
      "schema": {
        "format": "uuid",
        "title": "Batch Id",
        "type": "string"
      }
    },
    {
      "in": "path",
      "name": "case_id",
      "required": true,
      "schema": {
        "format": "uuid",
        "title": "Case Id",
        "type": "string"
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
  "requestBody": {
    "content": {
      "application/json": {
        "schema": {
          "$ref": "#/components/schemas/AcceptCaseRequest"
        }
      }
    },
    "required": true
  },
  "responses": {
    "200": {
      "content": {
        "application/json": {
          "schema": {}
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

Handler return expressions (source excerpts, not an inferred wire schema):

```python
{'id': str(case.id), 'title': case.title, 'status': case.status}
```

Contract limit: at least one response has an unstructured schema. Read the linked handler/serializer for emitted fields; the empty schema is not a promise of an empty JSON object.

## POST `/api/v1/test-management/batches/{batch_id}/cases/{case_id}/reject`

Reject one generated case

Reject this generated case: it moves to ``rejected``. 409 if the case
already has a disposition.

Source: [backend/app/routers/rag_generation.py:307](../../../backend/app/routers/rag_generation.py#L307).

Dependency chain: `OAuth2PasswordBearer`, `get_current_active_user`, `get_current_user_or_api_key`, `get_db`, `require_generation_batch_access.<locals>._check`, `require_role.<locals>._check`.

Declared Python handler arguments (includes exact role/guard options):

```python
batch_id: uuid.UUID, case_id: uuid.UUID, payload: RejectCaseRequest, db: AsyncSession=Depends(get_db), current_user: User=Depends(get_current_active_user)
```

### Declared wire contract

References such as `#/components/schemas/...` resolve in [schemas](../schemas.md) or [OpenAPI JSON](../openapi.json).

```json
{
  "operationId": "reject_case_api_v1_test_management_batches__batch_id__cases__case_id__reject_post",
  "parameters": [
    {
      "in": "path",
      "name": "batch_id",
      "required": true,
      "schema": {
        "format": "uuid",
        "title": "Batch Id",
        "type": "string"
      }
    },
    {
      "in": "path",
      "name": "case_id",
      "required": true,
      "schema": {
        "format": "uuid",
        "title": "Case Id",
        "type": "string"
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
  "requestBody": {
    "content": {
      "application/json": {
        "schema": {
          "$ref": "#/components/schemas/RejectCaseRequest"
        }
      }
    },
    "required": true
  },
  "responses": {
    "204": {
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

## GET `/api/v1/test-management/batches/{batch_id}/coverage`

List the requirement coverage of one generation batch

Requirement coverage recorded for one generation batch, for members of
its project. A requirement is ``covered`` only when a distinct generated
case carries a validated citation to it; ``proposed`` means the citing
candidates were not saved, and ``uncovered`` has no such citation.

Source: [backend/app/routers/rag_generation.py:169](../../../backend/app/routers/rag_generation.py#L169).

Dependency chain: `OAuth2PasswordBearer`, `get_current_active_user`, `get_current_user_or_api_key`, `get_db`, `require_generation_batch_access.<locals>._check`.

Declared Python handler arguments (includes exact role/guard options):

```python
batch_id: uuid.UUID, db: AsyncSession=Depends(get_db), _: User=Depends(require_generation_batch_access())
```

### Declared wire contract

References such as `#/components/schemas/...` resolve in [schemas](../schemas.md) or [OpenAPI JSON](../openapi.json).

```json
{
  "operationId": "get_batch_coverage_api_v1_test_management_batches__batch_id__coverage_get",
  "parameters": [
    {
      "in": "path",
      "name": "batch_id",
      "required": true,
      "schema": {
        "format": "uuid",
        "title": "Batch Id",
        "type": "string"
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
            "items": {
              "$ref": "#/components/schemas/RequirementCoverageSchema"
            },
            "title": "Response Get Batch Coverage Api V1 Test Management Batches  Batch Id  Coverage Get",
            "type": "array"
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

## GET `/api/v1/test-management/batches/{batch_id}/eval`

Batch Eval



Source: [backend/app/routers/rag_generation.py:441](../../../backend/app/routers/rag_generation.py#L441).

Dependency chain: `OAuth2PasswordBearer`, `get_current_active_user`, `get_current_user_or_api_key`, `get_db`, `require_generation_batch_access.<locals>._check`.

Declared Python handler arguments (includes exact role/guard options):

```python
batch_id: uuid.UUID, db: AsyncSession=Depends(get_db), _: User=Depends(require_generation_batch_access())
```

### Declared wire contract

References such as `#/components/schemas/...` resolve in [schemas](../schemas.md) or [OpenAPI JSON](../openapi.json).

```json
{
  "operationId": "batch_eval_api_v1_test_management_batches__batch_id__eval_get",
  "parameters": [
    {
      "in": "path",
      "name": "batch_id",
      "required": true,
      "schema": {
        "format": "uuid",
        "title": "Batch Id",
        "type": "string"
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
          "schema": {}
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

Handler return expressions (source excerpts, not an inferred wire schema):

```python
await run_eval_for_batch(db, batch_id)
```

Contract limit: at least one response has an unstructured schema. Read the linked handler/serializer for emitted fields; the empty schema is not a promise of an empty JSON object.

## GET `/api/v1/test-management/cases/needs-review`

Cases Needing Review

Generated cases held back for human review, lowest faithfulness first.

Populated by the faithfulness gate (Tier 2 item 9). When the
``rag_faithfulness_gate`` flag is off nothing sets ``needs_review_reason``,
so this returns an empty list rather than an error — "nothing is queued"
and "the gate is not running" look the same here on purpose, because the
queue itself cannot tell them apart. `/settings/ai` is where the flag state
is reported.

Source: [backend/app/routers/rag_generation.py:213](../../../backend/app/routers/rag_generation.py#L213).

Dependency chain: `OAuth2PasswordBearer`, `get_current_active_user`, `get_current_user_or_api_key`, `get_db`.

Declared Python handler arguments (includes exact role/guard options):

```python
project_id: str=Query(..., description='Project to list — never a fleet view'), limit: int=Query(100, ge=1, le=500), db: AsyncSession=Depends(get_db), current_user: User=Depends(get_current_active_user)
```

Direct handler error branches (dependency/service errors can add others):

```python
HTTPException(status_code=400, detail='Invalid project ID')
```

### Declared wire contract

References such as `#/components/schemas/...` resolve in [schemas](../schemas.md) or [OpenAPI JSON](../openapi.json).

```json
{
  "operationId": "cases_needing_review_api_v1_test_management_cases_needs_review_get",
  "parameters": [
    {
      "description": "Project to list — never a fleet view",
      "in": "query",
      "name": "project_id",
      "required": true,
      "schema": {
        "description": "Project to list — never a fleet view",
        "title": "Project Id",
        "type": "string"
      }
    },
    {
      "in": "query",
      "name": "limit",
      "required": false,
      "schema": {
        "default": 100,
        "maximum": 500,
        "minimum": 1,
        "title": "Limit",
        "type": "integer"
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
          "schema": {}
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

Handler return expressions (source excerpts, not an inferred wire schema):

```python
[{'id': str(r.id), 'title': r.title, 'status': r.status, 'faithfulness_score': r.faithfulness_score, 'faithfulness_evaluator': r.faithfulness_evaluator, 'faithfulness_evaluated_at': r.faithfulness_evaluated_at.isoformat() if r.faithfulness_evaluated_at else None, 'needs_review_reason': r.needs_review_reason, 'generation_batch_id': str(r.generation_batch_id) if r.generation_batch_id else None} for r in rows]
```

Contract limit: at least one response has an unstructured schema. Read the linked handler/serializer for emitted fields; the empty schema is not a promise of an empty JSON object.

## POST `/api/v1/test-management/cases/rag-generate`

Generate Draft test cases from the project's synced knowledge sources

Generate test cases from the selected knowledge sources.

Needs QA_ENGINEER and membership of ``project_id`` (403 otherwise). With
``persist`` true every returned case is saved as a Draft, with the
citations the model gave that match retrieved evidence. With it false no
case is saved; the generation batch is still recorded.

404: a selected source is archived, missing or in another project.
409: the selected sources returned no usable evidence.
503: ``knowledge_rag`` is off for the project, or retrieval or the model
is unavailable or timed out. Nothing is saved on any refusal. The flag is
read once, on admission: a request admitted before it is turned off
completes.

Source: [backend/app/routers/rag_generation.py:105](../../../backend/app/routers/rag_generation.py#L105).

Dependency chain: `OAuth2PasswordBearer`, `get_current_active_user`, `get_current_user_or_api_key`, `get_db`, `require_role.<locals>._check`.

Declared Python handler arguments (includes exact role/guard options):

```python
payload: RagGenerateRequest, db: AsyncSession=Depends(get_db), current_user: User=Depends(get_current_active_user)
```

Direct handler error branches (dependency/service errors can add others):

```python
HTTPException(status_code=404, detail=str(exc))
HTTPException(status_code=409, detail=str(exc))
HTTPException(status_code=503, detail=str(exc))
```

### Declared wire contract

References such as `#/components/schemas/...` resolve in [schemas](../schemas.md) or [OpenAPI JSON](../openapi.json).

```json
{
  "operationId": "rag_generate_api_v1_test_management_cases_rag_generate_post",
  "parameters": [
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
  "requestBody": {
    "content": {
      "application/json": {
        "schema": {
          "$ref": "#/components/schemas/RagGenerateRequest"
        }
      }
    },
    "required": true
  },
  "responses": {
    "200": {
      "content": {
        "application/json": {
          "schema": {
            "$ref": "#/components/schemas/RagGenerateResponse"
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

## POST `/api/v1/test-management/cases/rag-retrieve`

Preview the evidence a grounded generation would use (no model call, nothing saved)

Preview the evidence a grounded generation would use. No model call.

Needs QA_ENGINEER and membership of ``project_id`` (403 otherwise). 404
when a selected source is archived, missing or in another project. 503
when the knowledge index times out or is unreachable. Returns no chunks
while ``knowledge_rag`` is off for the project.

Source: [backend/app/routers/rag_generation.py:53](../../../backend/app/routers/rag_generation.py#L53).

Dependency chain: `OAuth2PasswordBearer`, `get_current_active_user`, `get_current_user_or_api_key`, `get_db`, `require_role.<locals>._check`.

Declared Python handler arguments (includes exact role/guard options):

```python
payload: RagRetrieveRequest, db: AsyncSession=Depends(get_db), current_user: User=Depends(get_current_active_user)
```

Direct handler error branches (dependency/service errors can add others):

```python
HTTPException(status_code=404, detail=str(exc))
HTTPException(status_code=503, detail=str(exc))
```

### Declared wire contract

References such as `#/components/schemas/...` resolve in [schemas](../schemas.md) or [OpenAPI JSON](../openapi.json).

```json
{
  "operationId": "rag_retrieve_api_v1_test_management_cases_rag_retrieve_post",
  "parameters": [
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
  "requestBody": {
    "content": {
      "application/json": {
        "schema": {
          "$ref": "#/components/schemas/RagRetrieveRequest"
        }
      }
    },
    "required": true
  },
  "responses": {
    "200": {
      "content": {
        "application/json": {
          "schema": {
            "$ref": "#/components/schemas/RagRetrieveResponse"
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

## GET `/api/v1/test-management/cases/stale`

List generated cases whose cited source changed after generation

Generated cases of one project whose cited source changed after
generation, with the reason. For members of the project.

Source: [backend/app/routers/rag_generation.py:364](../../../backend/app/routers/rag_generation.py#L364).

Dependency chain: `OAuth2PasswordBearer`, `get_current_active_user`, `get_current_user_or_api_key`, `get_db`.

Declared Python handler arguments (includes exact role/guard options):

```python
project_id: uuid.UUID=Query(...), page: int=Query(1, ge=1), size: int=Query(20, ge=1, le=100), db: AsyncSession=Depends(get_db), current_user: User=Depends(get_current_active_user)
```

### Declared wire contract

References such as `#/components/schemas/...` resolve in [schemas](../schemas.md) or [OpenAPI JSON](../openapi.json).

```json
{
  "operationId": "list_stale_cases_api_v1_test_management_cases_stale_get",
  "parameters": [
    {
      "in": "query",
      "name": "project_id",
      "required": true,
      "schema": {
        "format": "uuid",
        "title": "Project Id",
        "type": "string"
      }
    },
    {
      "in": "query",
      "name": "page",
      "required": false,
      "schema": {
        "default": 1,
        "minimum": 1,
        "title": "Page",
        "type": "integer"
      }
    },
    {
      "in": "query",
      "name": "size",
      "required": false,
      "schema": {
        "default": 20,
        "maximum": 100,
        "minimum": 1,
        "title": "Size",
        "type": "integer"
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
          "schema": {}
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

Handler return expressions (source excerpts, not an inferred wire schema):

```python
{'items': [{'id': str(c.id), 'title': c.title, 'stale_reason': c.stale_reason} for c in items], 'total': total, 'page': page, 'size': size}
```

Contract limit: at least one response has an unstructured schema. Read the linked handler/serializer for emitted fields; the empty schema is not a promise of an empty JSON object.

## GET `/api/v1/test-management/cases/{case_id}/citations`

List the saved citations of a generated case

The citations saved when the case was generated, for members of its
project (403 otherwise; 404 for an unknown case). ``is_stale`` is true
when the source's content changed after generation.

Source: [backend/app/routers/rag_generation.py:332](../../../backend/app/routers/rag_generation.py#L332).

Dependency chain: `OAuth2PasswordBearer`, `get_current_active_user`, `get_current_user_or_api_key`, `get_db`.

Declared Python handler arguments (includes exact role/guard options):

```python
case_id: uuid.UUID, db: AsyncSession=Depends(get_db), current_user: User=Depends(get_current_active_user)
```

### Declared wire contract

References such as `#/components/schemas/...` resolve in [schemas](../schemas.md) or [OpenAPI JSON](../openapi.json).

```json
{
  "operationId": "get_case_citations_api_v1_test_management_cases__case_id__citations_get",
  "parameters": [
    {
      "in": "path",
      "name": "case_id",
      "required": true,
      "schema": {
        "format": "uuid",
        "title": "Case Id",
        "type": "string"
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
          "schema": {}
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

Handler return expressions (source excerpts, not an inferred wire schema):

```python
[{'source_id': str(c.source_id), 'chunk_vector_id': c.chunk_vector_id, 'section_heading': c.section_heading, 'chunk_text_preview': c.chunk_text_preview, 'relevance_score': c.relevance_score, 'is_stale': c.is_stale} for c in citations]
```

Contract limit: at least one response has an unstructured schema. Read the linked handler/serializer for emitted fields; the empty schema is not a promise of an empty JSON object.

## POST `/api/v1/test-management/cases/{case_id}/dismiss-stale`

Clear the stale mark of a generated case

Clear the stale mark on a generated case after a person has rechecked
it against the current source. Needs QA_ENGINEER in the case's project.

Source: [backend/app/routers/rag_generation.py:385](../../../backend/app/routers/rag_generation.py#L385).

Dependency chain: `OAuth2PasswordBearer`, `get_current_active_user`, `get_current_user_or_api_key`, `get_db`, `require_role.<locals>._check`.

Declared Python handler arguments (includes exact role/guard options):

```python
case_id: uuid.UUID, db: AsyncSession=Depends(get_db), current_user: User=Depends(get_current_active_user)
```

### Declared wire contract

References such as `#/components/schemas/...` resolve in [schemas](../schemas.md) or [OpenAPI JSON](../openapi.json).

```json
{
  "operationId": "dismiss_stale_api_v1_test_management_cases__case_id__dismiss_stale_post",
  "parameters": [
    {
      "in": "path",
      "name": "case_id",
      "required": true,
      "schema": {
        "format": "uuid",
        "title": "Case Id",
        "type": "string"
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
    "204": {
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

## GET `/api/v1/test-management/rag/status`

Rag Status

RAG feature status plus adoption counts **for the caller's projects**.

The counts were previously unscoped ``COUNT(*)`` across every tenant, on an
endpoint with no role or project guard, so any authenticated user could
read the whole install's totals. ``get_accessible_project_ids`` returns
``None`` for an ADMIN (sees everything) and a membership set otherwise.

``project_id`` scopes ``enabled`` only (the generate tab passes its
project, so it says "not enabled" exactly when generation would 503); a
non-member is refused before anything is read.

Source: [backend/app/routers/rag_generation.py:407](../../../backend/app/routers/rag_generation.py#L407).

Dependency chain: `OAuth2PasswordBearer`, `get_current_active_user`, `get_current_user_or_api_key`, `get_db`.

Declared Python handler arguments (includes exact role/guard options):

```python
project_id: uuid.UUID | None=Query(None, description="The project the page is about: `enabled` is then that project's answer for the caller (project and role allow-lists applied)."), db: AsyncSession=Depends(get_db), current_user: User=Depends(get_current_active_user)
```

### Declared wire contract

References such as `#/components/schemas/...` resolve in [schemas](../schemas.md) or [OpenAPI JSON](../openapi.json).

```json
{
  "operationId": "rag_status_api_v1_test_management_rag_status_get",
  "parameters": [
    {
      "description": "The project the page is about: `enabled` is then that project's answer for the caller (project and role allow-lists applied).",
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
        "description": "The project the page is about: `enabled` is then that project's answer for the caller (project and role allow-lists applied).",
        "title": "Project Id"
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
            "$ref": "#/components/schemas/RagStatusResponse"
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
