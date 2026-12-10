# Authentication API

[Documentation home](../../README.md) · [Regeneration](../../maintainers/maintenance.md)

Generated from tracked source by `scripts/generate_reference.py`. Do not edit by hand. What the checks cover is recorded in [verification](../../maintainers/verification.md).

## POST `/api/v1/auth/change-password`

Change Password

Change the current user's password. Interactive sessions only: an API key gets 403.

A wrong current password counts toward the same account lockout as a failed
sign-in, and a locked account answers 429 whatever was typed. Without that,
a stolen access token could be used to guess the password with no limit.

Source: [backend/app/routers/auth.py:1327](../../../backend/app/routers/auth.py#L1327).

Dependency chain: `OAuth2PasswordBearer`, `get_current_active_user`, `get_current_user_or_api_key`, `get_db`, `require_interactive_session`.

Declared Python handler arguments (includes exact role/guard options):

```python
payload: ChangePasswordRequest, request: Request, current_user: User=Depends(require_interactive_session), db: AsyncSession=Depends(get_db)
```

Direct handler error branches (dependency/service errors can add others):

```python
HTTPException(status_code=503, detail='Token revocation store unavailable; password change was not applied')
HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail='Current password is incorrect')
```

### Declared wire contract

References such as `#/components/schemas/...` resolve in [schemas](../schemas.md) or [OpenAPI JSON](../openapi.json).

```json
{
  "operationId": "change_password_api_v1_auth_change_password_post",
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
          "$ref": "#/components/schemas/ChangePasswordRequest"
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

## POST `/api/v1/auth/demo-login`

Demo Login

Public read-only demo: sign the visitor in as ``DEMO_USERNAME``, no password.

Returns 404 unless ``DEMO_MODE`` is on and ``DEMO_USERNAME`` is set, so the
route does not exist on a normal deployment. Refuses (403) an admin, a
service account or an account with MFA: the demo account must be an
ordinary user, because everyone on the internet signs in as it. Answers
503 while the account is missing, which is the nightly reset window.
Rate-limited per IP (``_AUTH_RATE_LIMITS``); the demo-mode middleware keeps
the session read-only.

Source: [backend/app/routers/auth.py:873](../../../backend/app/routers/auth.py#L873).

Dependency chain: `get_db`.

Declared Python handler arguments (includes exact role/guard options):

```python
db: AsyncSession=Depends(get_db)
```

Direct handler error branches (dependency/service errors can add others):

```python
HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=DEMO_ACCOUNT_REFUSED)
HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Not found')
HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=DEMO_UNAVAILABLE)
```

### Declared wire contract

References such as `#/components/schemas/...` resolve in [schemas](../schemas.md) or [OpenAPI JSON](../openapi.json).

```json
{
  "operationId": "demo_login_api_v1_auth_demo_login_post",
  "responses": {
    "200": {
      "content": {
        "application/json": {
          "schema": {
            "$ref": "#/components/schemas/TokenResponse"
          }
        }
      },
      "description": "Successful Response"
    }
  }
}
```

## POST `/api/v1/auth/dev-login`

Dev Login

Development-only: issue a JWT for a seeded user without credentials.

Enabled only when APP_ENV=development AND DEV_AUTO_LOGIN_ENABLED=true.
Returns 404 in all other environments so it is invisible in staging/prod.

Query param:
  role — one of: admin, qa_lead, qa_engineer, tester, viewer (default: admin)
  username — optional active username to authenticate as directly

If the requested user does not exist yet (seed not run), a temporary account
is created on the fly so developers can always access the UI after `make dev`.

Source: [backend/app/routers/auth.py:793](../../../backend/app/routers/auth.py#L793).

Dependency chain: `get_db`.

Declared Python handler arguments (includes exact role/guard options):

```python
role: str='admin', username: str | None=None, db: AsyncSession=Depends(get_db)
```

Direct handler error branches (dependency/service errors can add others):

```python
HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Unknown role '{role}'. Valid values: {', '.join(_DEV_ROLE_MAP)}")
HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail='dev-login cannot be used for an account with MFA enabled. Sign in with the password + authenticator flow.')
HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Not found')
```

### Declared wire contract

References such as `#/components/schemas/...` resolve in [schemas](../schemas.md) or [OpenAPI JSON](../openapi.json).

```json
{
  "operationId": "dev_login_api_v1_auth_dev_login_post",
  "parameters": [
    {
      "in": "query",
      "name": "role",
      "required": false,
      "schema": {
        "default": "admin",
        "title": "Role",
        "type": "string"
      }
    },
    {
      "in": "query",
      "name": "username",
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
        "title": "Username"
      }
    }
  ],
  "responses": {
    "200": {
      "content": {
        "application/json": {
          "schema": {
            "$ref": "#/components/schemas/TokenResponse"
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
  }
}
```

## POST `/api/v1/auth/first-time-reset`

First Time Reset

Forced password reset for self-registered users on first login.

- Requires an interactive session (a JWT). An API key is refused with 403.
- Only permitted when must_change_password=True on the account.
- Does NOT require the current/registration password.
- Clears the must_change_password flag after a successful change.

Source: [backend/app/routers/auth.py:924](../../../backend/app/routers/auth.py#L924).

Dependency chain: `OAuth2PasswordBearer`, `get_current_active_user`, `get_current_user_or_api_key`, `get_db`, `require_interactive_session`.

Declared Python handler arguments (includes exact role/guard options):

```python
payload: FirstTimeResetRequest, current_user: User=Depends(require_interactive_session), db: AsyncSession=Depends(get_db)
```

Direct handler error branches (dependency/service errors can add others):

```python
HTTPException(status_code=503, detail='Token revocation store unavailable; password reset was not applied')
HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail='Passwords do not match')
HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail='Password reset not required for this account. Use change-password instead.')
```

### Declared wire contract

References such as `#/components/schemas/...` resolve in [schemas](../schemas.md) or [OpenAPI JSON](../openapi.json).

```json
{
  "operationId": "first_time_reset_api_v1_auth_first_time_reset_post",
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
          "$ref": "#/components/schemas/FirstTimeResetRequest"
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

## POST `/api/v1/auth/invitations/accept`

Accept Invitation

Redeem an invitation: create the account with the invited role and projects, sign in.

Works with ``REGISTRATION_ENABLED=false`` — the invitation is the
authorisation. Single use under ``SELECT … FOR UPDATE``. When the workspace
requires MFA for the role, answers the login flow's enrollment shape instead
of tokens (an invite never skips the second factor).

Source: [backend/app/routers/auth.py:184](../../../backend/app/routers/auth.py#L184).

Dependency chain: `get_db`.

Declared Python handler arguments (includes exact role/guard options):

```python
payload: AcceptInvitationRequest, db: AsyncSession=Depends(get_db)
```

Direct handler error branches (dependency/service errors can add others):

```python
HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail='SSO is required for this workspace. Sign in with SSO instead of setting a password.')
HTTPException(status_code=status.HTTP_409_CONFLICT, detail='An account with this email already exists. Sign in instead.')
HTTPException(status_code=status.HTTP_409_CONFLICT, detail='That username is taken. Choose another.')
```

### Declared wire contract

References such as `#/components/schemas/...` resolve in [schemas](../schemas.md) or [OpenAPI JSON](../openapi.json).

```json
{
  "operationId": "accept_invitation_api_v1_auth_invitations_accept_post",
  "requestBody": {
    "content": {
      "application/json": {
        "schema": {
          "$ref": "#/components/schemas/AcceptInvitationRequest"
        }
      }
    },
    "required": true
  },
  "responses": {
    "201": {
      "content": {
        "application/json": {
          "schema": {
            "anyOf": [
              {
                "$ref": "#/components/schemas/TokenResponse"
              },
              {
                "$ref": "#/components/schemas/MfaEnrollmentRequiredResponse"
              }
            ],
            "title": "Response Accept Invitation Api V1 Auth Invitations Accept Post"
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
  }
}
```

## POST `/api/v1/auth/invitations/preview`

Preview Invitation

Who invited whom, as what — read by the accept page before the form. Public.

Source: [backend/app/routers/auth.py:158](../../../backend/app/routers/auth.py#L158).

Dependency chain: `get_db`.

Declared Python handler arguments (includes exact role/guard options):

```python
payload: InvitationTokenRequest, db: AsyncSession=Depends(get_db)
```

### Declared wire contract

References such as `#/components/schemas/...` resolve in [schemas](../schemas.md) or [OpenAPI JSON](../openapi.json).

```json
{
  "operationId": "preview_invitation_api_v1_auth_invitations_preview_post",
  "requestBody": {
    "content": {
      "application/json": {
        "schema": {
          "$ref": "#/components/schemas/InvitationTokenRequest"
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
            "$ref": "#/components/schemas/InvitationPreviewResponse"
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
  }
}
```

## POST `/api/v1/auth/login`

Login

Authenticate and return JWT access + refresh tokens.

Three success shapes, all HTTP 200 (see ``models/schemas.py``):

* :class:`TokenResponse` — fully authenticated.
* :class:`MfaChallengeResponse` — password accepted, second factor owed.
* :class:`MfaEnrollmentRequiredResponse` — password accepted, workspace
  policy requires MFA and this account has none yet.

The last two carry interstitial tokens with their own ``type`` claim. They
are **not** access tokens and are rejected by ``get_current_user``: see
``core/security.create_mfa_token`` for why a claim on a real access token
would have been a complete bypass.

Source: [backend/app/routers/auth.py:513](../../../backend/app/routers/auth.py#L513).

Dependency chain: `OAuth2PasswordRequestForm`, `get_db`.

Declared Python handler arguments (includes exact role/guard options):

```python
request: Request, form_data: OAuth2PasswordRequestForm=Depends(), db: AsyncSession=Depends(get_db)
```

Direct handler error branches (dependency/service errors can add others):

```python
HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail='Incorrect username or password', headers={'WWW-Authenticate': 'Bearer'})
HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail='Account disabled')
HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail='SSO is required for this account. Please use the SSO login option.')
HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=mfa_service.SEED_UNREADABLE_DETAIL)
```

### Declared wire contract

References such as `#/components/schemas/...` resolve in [schemas](../schemas.md) or [OpenAPI JSON](../openapi.json).

```json
{
  "operationId": "login_api_v1_auth_login_post",
  "requestBody": {
    "content": {
      "application/x-www-form-urlencoded": {
        "schema": {
          "$ref": "#/components/schemas/Body_login_api_v1_auth_login_post"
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
            "anyOf": [
              {
                "$ref": "#/components/schemas/TokenResponse"
              },
              {
                "$ref": "#/components/schemas/MfaChallengeResponse"
              },
              {
                "$ref": "#/components/schemas/MfaEnrollmentRequiredResponse"
              }
            ],
            "title": "Response Login Api V1 Auth Login Post"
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
  }
}
```

## POST `/api/v1/auth/logout`

Logout

Server-side logout — revokes the caller's access-token jti until its
natural expiry and revokes all live refresh tokens for the user so the
session cannot be re-minted via /auth/refresh. Interactive sessions only:
an API key gets 403.

``?all=true`` is "sign out everywhere": it also writes the per-user cutoff,
so every access token already issued to the user stops working at once.
Plain logout leaves the user's other access tokens to expire on their own
(they cannot be refreshed).

Source: [backend/app/routers/auth.py:1227](../../../backend/app/routers/auth.py#L1227).

Dependency chain: `OAuth2PasswordBearer`, `get_current_active_user`, `get_current_user_or_api_key`, `get_db`, `require_interactive_session`.

Declared Python handler arguments (includes exact role/guard options):

```python
everywhere: bool=Query(False, alias='all', description='Sign out everywhere: also end every other access token of this user, on every device. Without it only the access token that made the call ends.'), current_user: User=Depends(require_interactive_session), token: str=Depends(oauth2_scheme), db: AsyncSession=Depends(get_db)
```

Direct handler error branches (dependency/service errors can add others):

```python
HTTPException(status_code=503, detail='Token revocation store unavailable; logout was not applied')
HTTPException(status_code=503, detail='Token revocation store unavailable; you were not signed out. Try again.')
```

### Declared wire contract

References such as `#/components/schemas/...` resolve in [schemas](../schemas.md) or [OpenAPI JSON](../openapi.json).

```json
{
  "operationId": "logout_api_v1_auth_logout_post",
  "parameters": [
    {
      "description": "Sign out everywhere: also end every other access token of this user, on every device. Without it only the access token that made the call ends.",
      "in": "query",
      "name": "all",
      "required": false,
      "schema": {
        "default": false,
        "description": "Sign out everywhere: also end every other access token of this user, on every device. Without it only the access token that made the call ends.",
        "title": "All",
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

## GET `/api/v1/auth/me`

Get Me

Return the authenticated user's profile.

Source: [backend/app/routers/auth.py:1121](../../../backend/app/routers/auth.py#L1121).

Dependency chain: `OAuth2PasswordBearer`, `get_current_active_user`, `get_current_user_or_api_key`, `get_db`.

Declared Python handler arguments (includes exact role/guard options):

```python
current_user: User=Depends(get_current_active_user)
```

### Declared wire contract

References such as `#/components/schemas/...` resolve in [schemas](../schemas.md) or [OpenAPI JSON](../openapi.json).

```json
{
  "operationId": "get_me_api_v1_auth_me_get",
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
  "responses": {
    "200": {
      "content": {
        "application/json": {
          "schema": {
            "$ref": "#/components/schemas/UserResponse"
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

## PATCH `/api/v1/auth/me`

Update Me

Self-service profile update — any authenticated user can update their own
full_name and avatar_color.  Email and username are read-only here.

Source: [backend/app/routers/auth.py:1158](../../../backend/app/routers/auth.py#L1158).

Dependency chain: `OAuth2PasswordBearer`, `get_current_active_user`, `get_current_user_or_api_key`, `get_db`.

Declared Python handler arguments (includes exact role/guard options):

```python
payload: SelfUpdateProfileRequest, current_user: User=Depends(get_current_active_user), db: AsyncSession=Depends(get_db)
```

### Declared wire contract

References such as `#/components/schemas/...` resolve in [schemas](../schemas.md) or [OpenAPI JSON](../openapi.json).

```json
{
  "operationId": "update_me_api_v1_auth_me_patch",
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
          "$ref": "#/components/schemas/SelfUpdateProfileRequest"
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
            "$ref": "#/components/schemas/UserResponse"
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

## GET `/api/v1/auth/me/dismissals`

List My Dismissals

UI prompts this user has dismissed. Read-only; no project scope — a
dismissal is a property of the person, not of a project.

Source: [backend/app/routers/auth.py:1127](../../../backend/app/routers/auth.py#L1127).

Dependency chain: `OAuth2PasswordBearer`, `get_current_active_user`, `get_current_user_or_api_key`, `get_db`.

Declared Python handler arguments (includes exact role/guard options):

```python
current_user: User=Depends(get_current_active_user), db: AsyncSession=Depends(get_db)
```

### Declared wire contract

References such as `#/components/schemas/...` resolve in [schemas](../schemas.md) or [OpenAPI JSON](../openapi.json).

```json
{
  "operationId": "list_my_dismissals_api_v1_auth_me_dismissals_get",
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
  "responses": {
    "200": {
      "content": {
        "application/json": {
          "schema": {
            "$ref": "#/components/schemas/UIDismissalListResponse"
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

## POST `/api/v1/auth/me/dismissals`

Dismiss Prompt

Dismiss a UI prompt for this user. Idempotent — dismissing twice is a
no-op and still returns 201 with the full list.

Source: [backend/app/routers/auth.py:1138](../../../backend/app/routers/auth.py#L1138).

Dependency chain: `OAuth2PasswordBearer`, `get_current_active_user`, `get_current_user_or_api_key`, `get_db`.

Declared Python handler arguments (includes exact role/guard options):

```python
payload: UIDismissalCreate, current_user: User=Depends(get_current_active_user), db: AsyncSession=Depends(get_db)
```

### Declared wire contract

References such as `#/components/schemas/...` resolve in [schemas](../schemas.md) or [OpenAPI JSON](../openapi.json).

```json
{
  "operationId": "dismiss_prompt_api_v1_auth_me_dismissals_post",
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
          "$ref": "#/components/schemas/UIDismissalCreate"
        }
      }
    },
    "required": true
  },
  "responses": {
    "201": {
      "content": {
        "application/json": {
          "schema": {
            "$ref": "#/components/schemas/UIDismissalListResponse"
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

## POST `/api/v1/auth/mfa/disable`

Disable Mfa

Turn MFA off. Requires the password **and** a live second factor.

A wrong password or a wrong second factor counts toward the account
lockout; a locked account answers 429.

Source: [backend/app/routers/mfa.py:545](../../../backend/app/routers/mfa.py#L545).

Dependency chain: `OAuth2PasswordBearer`, `_require_interactive_user`, `get_current_active_user`, `get_current_user_or_api_key`, `get_db`.

Declared Python handler arguments (includes exact role/guard options):

```python
payload: MfaDisableRequest, request: Request, current_user: User=Depends(_require_interactive_user), db: AsyncSession=Depends(get_db)
```

Direct handler error branches (dependency/service errors can add others):

```python
HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail='A valid authenticator code or recovery code is required to disable MFA.')
HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail='Password is incorrect')
HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail='Workspace policy requires MFA for your role, so it cannot be disabled. Ask an administrator to change the policy or reset your device.')
HTTPException(status_code=status.HTTP_409_CONFLICT, detail='MFA is not enabled for this account.')
```

### Declared wire contract

References such as `#/components/schemas/...` resolve in [schemas](../schemas.md) or [OpenAPI JSON](../openapi.json).

```json
{
  "operationId": "disable_mfa_api_v1_auth_mfa_disable_post",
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
          "$ref": "#/components/schemas/MfaDisableRequest"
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

## POST `/api/v1/auth/mfa/enroll/confirm`

Confirm Enrollment

Verify a code against the staged seed, then enable MFA.

Recovery codes are minted in the same unit of work as the flag flip — an
account must never reach ``mfa_enabled=True`` without a way back in. They
are returned once and only digests are kept. Every older session is ended
in that unit of work and one MFA-assured replacement is returned.

Source: [backend/app/routers/mfa.py:354](../../../backend/app/routers/mfa.py#L354).

Dependency chain: `_optional_session_user`, `get_db`.

Declared Python handler arguments (includes exact role/guard options):

```python
payload: MfaEnrollConfirmRequest, request: Request, session_user: Optional[User]=Depends(_optional_session_user), db: AsyncSession=Depends(get_db)
```

Direct handler error branches (dependency/service errors can add others):

```python
HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail='That code did not match. Check your authenticator and try again.')
HTTPException(status_code=status.HTTP_409_CONFLICT, detail='MFA is already enabled for this account.')
HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail='Token revocation store unavailable; MFA was not enabled. Try again.')
```

### Declared wire contract

References such as `#/components/schemas/...` resolve in [schemas](../schemas.md) or [OpenAPI JSON](../openapi.json).

```json
{
  "operationId": "confirm_enrollment_api_v1_auth_mfa_enroll_confirm_post",
  "requestBody": {
    "content": {
      "application/json": {
        "schema": {
          "$ref": "#/components/schemas/MfaEnrollConfirmRequest"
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
            "$ref": "#/components/schemas/MfaEnrollConfirmResponse"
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
  }
}
```

## POST `/api/v1/auth/mfa/enroll/start`

Start Enrollment

Generate a TOTP seed and provisioning URI. Does **not** enable MFA.

The seed is stored immediately so ``/enroll/confirm`` has something to
verify against, but ``users.mfa_enabled`` stays false until a code proves
the authenticator actually holds it. An abandoned enrollment therefore
changes nothing about how the account authenticates.

A signed-in caller must also send the account password; the forced path
(``enrollment_token``) follows a password check and needs none.

Source: [backend/app/routers/mfa.py:292](../../../backend/app/routers/mfa.py#L292).

Dependency chain: `_optional_session_user`, `get_db`.

Declared Python handler arguments (includes exact role/guard options):

```python
payload: MfaEnrollStartRequest, request: Request, session_user: Optional[User]=Depends(_optional_session_user), db: AsyncSession=Depends(get_db)
```

Direct handler error branches (dependency/service errors can add others):

```python
HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail='Enter your password to set up two-factor authentication.')
HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail='Password is incorrect')
HTTPException(status_code=status.HTTP_409_CONFLICT, detail='MFA is already enabled. Disable it first to enroll a new device.')
```

### Declared wire contract

References such as `#/components/schemas/...` resolve in [schemas](../schemas.md) or [OpenAPI JSON](../openapi.json).

```json
{
  "operationId": "start_enrollment_api_v1_auth_mfa_enroll_start_post",
  "requestBody": {
    "content": {
      "application/json": {
        "schema": {
          "$ref": "#/components/schemas/MfaEnrollStartRequest"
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
            "$ref": "#/components/schemas/MfaEnrollStartResponse"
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
  }
}
```

## POST `/api/v1/auth/mfa/recovery-codes`

Reissue Recovery Codes

Replace the recovery-code set. The previous codes stop working.

A wrong password or a wrong second factor counts toward the account
lockout; a locked account answers 429.

Source: [backend/app/routers/mfa.py:606](../../../backend/app/routers/mfa.py#L606).

Dependency chain: `OAuth2PasswordBearer`, `_require_interactive_user`, `get_current_active_user`, `get_current_user_or_api_key`, `get_db`.

Declared Python handler arguments (includes exact role/guard options):

```python
payload: MfaRecoveryCodesRequest, request: Request, current_user: User=Depends(_require_interactive_user), db: AsyncSession=Depends(get_db)
```

Direct handler error branches (dependency/service errors can add others):

```python
HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail='A valid authenticator code or recovery code is required.')
HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail='Password is incorrect')
HTTPException(status_code=status.HTTP_409_CONFLICT, detail='MFA is not enabled for this account.')
```

### Declared wire contract

References such as `#/components/schemas/...` resolve in [schemas](../schemas.md) or [OpenAPI JSON](../openapi.json).

```json
{
  "operationId": "reissue_recovery_codes_api_v1_auth_mfa_recovery_codes_post",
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
          "$ref": "#/components/schemas/MfaRecoveryCodesRequest"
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
            "$ref": "#/components/schemas/MfaRecoveryCodesResponse"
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

## GET `/api/v1/auth/mfa/status`

Mfa Status

Current MFA state for the caller.

Readable with an API key (unlike the mutating endpoints) so a CI job can
report on its owner's posture without being able to change it.

Source: [backend/app/routers/mfa.py:652](../../../backend/app/routers/mfa.py#L652).

Dependency chain: `OAuth2PasswordBearer`, `get_current_active_user`, `get_current_user_or_api_key`, `get_db`.

Declared Python handler arguments (includes exact role/guard options):

```python
current_user: User=Depends(get_current_active_user), db: AsyncSession=Depends(get_db)
```

### Declared wire contract

References such as `#/components/schemas/...` resolve in [schemas](../schemas.md) or [OpenAPI JSON](../openapi.json).

```json
{
  "operationId": "mfa_status_api_v1_auth_mfa_status_get",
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
  "responses": {
    "200": {
      "content": {
        "application/json": {
          "schema": {
            "$ref": "#/components/schemas/MfaStatusResponse"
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

## POST `/api/v1/auth/mfa/verify`

Verify Mfa

Exchange a challenge token plus a second factor for a real session.

Source: [backend/app/routers/mfa.py:423](../../../backend/app/routers/mfa.py#L423).

Dependency chain: `get_db`.

Declared Python handler arguments (includes exact role/guard options):

```python
payload: MfaVerifyRequest, request: Request, db: AsyncSession=Depends(get_db)
```

Direct handler error branches (dependency/service errors can add others):

```python
HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail='Provide either code or recovery_code.')
HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail='Invalid verification code.', headers={'WWW-Authenticate': 'Bearer'})
```

### Declared wire contract

References such as `#/components/schemas/...` resolve in [schemas](../schemas.md) or [OpenAPI JSON](../openapi.json).

```json
{
  "operationId": "verify_mfa_api_v1_auth_mfa_verify_post",
  "requestBody": {
    "content": {
      "application/json": {
        "schema": {
          "$ref": "#/components/schemas/MfaVerifyRequest"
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
            "$ref": "#/components/schemas/TokenResponse"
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
  }
}
```

## GET `/api/v1/auth/options`

Auth Options

What the sign-in page may offer. Public: it is read before anyone signs in.

``password_reset_email`` (W17b ADM-02) is true when SMTP is configured, so
the login page offers the email form; it reveals nothing about any account.
``demo_mode`` is true on the public read-only demo: the login page offers
one-click demo sign-in and the app shows the demo banner.

Source: [backend/app/routers/auth.py:91](../../../backend/app/routers/auth.py#L91).

Dependency chain: .

Declared Python handler arguments (includes exact role/guard options):

```python

```

### Declared wire contract

References such as `#/components/schemas/...` resolve in [schemas](../schemas.md) or [OpenAPI JSON](../openapi.json).

```json
{
  "operationId": "auth_options_api_v1_auth_options_get",
  "responses": {
    "200": {
      "content": {
        "application/json": {
          "schema": {
            "additionalProperties": true,
            "title": "Response Auth Options Api V1 Auth Options Get",
            "type": "object"
          }
        }
      },
      "description": "Successful Response"
    }
  }
}
```

## POST `/api/v1/auth/password/forgot`

Forgot Password

Always 202 with the same body. The lookup and the mail run after the response.

Source: [backend/app/routers/auth.py:299](../../../backend/app/routers/auth.py#L299).

Dependency chain: .

Declared Python handler arguments (includes exact role/guard options):

```python
payload: ResetLinkRequest, request: Request, background_tasks: BackgroundTasks
```

### Declared wire contract

References such as `#/components/schemas/...` resolve in [schemas](../schemas.md) or [OpenAPI JSON](../openapi.json).

```json
{
  "operationId": "forgot_password_api_v1_auth_password_forgot_post",
  "requestBody": {
    "content": {
      "application/json": {
        "schema": {
          "$ref": "#/components/schemas/ResetLinkRequest"
        }
      }
    },
    "required": true
  },
  "responses": {
    "202": {
      "content": {
        "application/json": {
          "schema": {
            "additionalProperties": true,
            "title": "Response Forgot Password Api V1 Auth Password Forgot Post",
            "type": "object"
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
  }
}
```

## POST `/api/v1/auth/password/reset`

Reset Password

Redeem a reset link: set the password, clear lockout, sign out everywhere.

MFA is untouched — the next sign-in still asks for the code.

Source: [backend/app/routers/auth.py:336](../../../backend/app/routers/auth.py#L336).

Dependency chain: `get_db`.

Declared Python handler arguments (includes exact role/guard options):

```python
payload: RedeemResetLinkRequest, db: AsyncSession=Depends(get_db)
```

Direct handler error branches (dependency/service errors can add others):

```python
HTTPException(status_code=503, detail='Token revocation store unavailable; password reset was not applied')
HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=INVALID_LINK_DETAIL)
```

### Declared wire contract

References such as `#/components/schemas/...` resolve in [schemas](../schemas.md) or [OpenAPI JSON](../openapi.json).

```json
{
  "operationId": "reset_password_api_v1_auth_password_reset_post",
  "requestBody": {
    "content": {
      "application/json": {
        "schema": {
          "$ref": "#/components/schemas/RedeemResetLinkRequest"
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
  }
}
```

## POST `/api/v1/auth/refresh`

Refresh Tokens

Exchange a valid refresh token for a new access + refresh token pair (rotation).
The old refresh token is not reusable after this call.

Source: [backend/app/routers/auth.py:967](../../../backend/app/routers/auth.py#L967).

Dependency chain: `get_db`.

Declared Python handler arguments (includes exact role/guard options):

```python
payload: RefreshRequest, db: AsyncSession=Depends(get_db)
```

Direct handler error branches (dependency/service errors can add others):

```python
HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail='Invalid or expired refresh token', headers={'WWW-Authenticate': 'Bearer'})
HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail='SSO is required for this account. Sign in again with SSO.', headers={'WWW-Authenticate': 'Bearer'})
HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail='Your session has reached its maximum length. Sign in again.', headers={'WWW-Authenticate': 'Bearer'})
HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=detail, headers={'WWW-Authenticate': 'Bearer'})
HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=mfa_service.SEED_UNREADABLE_DETAIL, headers={'X-Refresh-Retry-Safe': '1'})
```

### Declared wire contract

References such as `#/components/schemas/...` resolve in [schemas](../schemas.md) or [OpenAPI JSON](../openapi.json).

```json
{
  "operationId": "refresh_tokens_api_v1_auth_refresh_post",
  "requestBody": {
    "content": {
      "application/json": {
        "schema": {
          "$ref": "#/components/schemas/RefreshRequest"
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
            "$ref": "#/components/schemas/TokenResponse"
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
  }
}
```

## POST `/api/v1/auth/register`

Register

Self-service registration, when the deployment allows it.

Off unless ``REGISTRATION_ENABLED`` (an open sign-up lets anyone who can
reach the server make an account). A new account is a VIEWER -- what the
sign-up form promises -- with no project membership and
must_change_password=True. It used to be QA_ENGINEER, which can create
API keys.

Source: [backend/app/routers/auth.py:387](../../../backend/app/routers/auth.py#L387).

Dependency chain: `get_db`.

Declared Python handler arguments (includes exact role/guard options):

```python
payload: UserCreate, db: AsyncSession=Depends(get_db)
```

Direct handler error branches (dependency/service errors can add others):

```python
HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=REGISTRATION_DISABLED)
HTTPException(status_code=status.HTTP_409_CONFLICT, detail='Email or username already registered')
```

### Declared wire contract

References such as `#/components/schemas/...` resolve in [schemas](../schemas.md) or [OpenAPI JSON](../openapi.json).

```json
{
  "operationId": "register_api_v1_auth_register_post",
  "requestBody": {
    "content": {
      "application/json": {
        "schema": {
          "$ref": "#/components/schemas/UserCreate"
        }
      }
    },
    "required": true
  },
  "responses": {
    "201": {
      "content": {
        "application/json": {
          "schema": {
            "$ref": "#/components/schemas/UserResponse"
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
  }
}
```

## GET `/api/v1/auth/sessions`

List My Sessions

The caller's live sessions, most recently used first. Interactive sessions only.

Source: [backend/app/routers/auth.py:1187](../../../backend/app/routers/auth.py#L1187).

Dependency chain: `OAuth2PasswordBearer`, `get_current_active_user`, `get_current_user_or_api_key`, `get_db`, `require_interactive_session`.

Declared Python handler arguments (includes exact role/guard options):

```python
limit: int=Query(50, ge=1, le=200, description='The most recently used sessions to return.'), current_user: User=Depends(require_interactive_session), db: AsyncSession=Depends(get_db)
```

### Declared wire contract

References such as `#/components/schemas/...` resolve in [schemas](../schemas.md) or [OpenAPI JSON](../openapi.json).

```json
{
  "operationId": "list_my_sessions_api_v1_auth_sessions_get",
  "parameters": [
    {
      "description": "The most recently used sessions to return.",
      "in": "query",
      "name": "limit",
      "required": false,
      "schema": {
        "default": 50,
        "description": "The most recently used sessions to return.",
        "maximum": 200,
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
          "schema": {
            "items": {
              "$ref": "#/components/schemas/SessionRead"
            },
            "title": "Response List My Sessions Api V1 Auth Sessions Get",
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

## DELETE `/api/v1/auth/sessions/{sign_in_id}`

End My Session

End one of the caller's sessions: that device cannot refresh again and signs in anew.

Its current access token runs out its remaining minutes; use
``POST /auth/logout?all=true`` to end everything at once. 404 for an id
that is not one of the caller's live sessions.

Source: [backend/app/routers/auth.py:1201](../../../backend/app/routers/auth.py#L1201).

Dependency chain: `OAuth2PasswordBearer`, `get_current_active_user`, `get_current_user_or_api_key`, `get_db`, `require_interactive_session`, `require_role.<locals>._check`.

Declared Python handler arguments (includes exact role/guard options):

```python
sign_in_id: _uuid.UUID, current_user: User=Depends(require_interactive_session), db: AsyncSession=Depends(get_db)
```

Direct handler error branches (dependency/service errors can add others):

```python
HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Session not found')
```

### Declared wire contract

References such as `#/components/schemas/...` resolve in [schemas](../schemas.md) or [OpenAPI JSON](../openapi.json).

```json
{
  "operationId": "end_my_session_api_v1_auth_sessions__sign_in_id__delete",
  "parameters": [
    {
      "in": "path",
      "name": "sign_in_id",
      "required": true,
      "schema": {
        "format": "uuid",
        "title": "Sign In Id",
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

## GET `/api/v1/auth/users`

List Users

Return active users for assignee dropdowns (bounded).

Only the people the caller works with: users in projects the credential
can access, and themselves. An unrestricted admin sees everyone; a
project-bound API key sees only members of its bound project.

Source: [backend/app/routers/auth.py:1294](../../../backend/app/routers/auth.py#L1294).

Dependency chain: `OAuth2PasswordBearer`, `get_current_active_user`, `get_current_user_or_api_key`, `get_db`.

Declared Python handler arguments (includes exact role/guard options):

```python
limit: int=Query(100, ge=1, le=500, description='Max users to return'), db: AsyncSession=Depends(get_db), current_user: User=Depends(get_current_active_user)
```

### Declared wire contract

References such as `#/components/schemas/...` resolve in [schemas](../schemas.md) or [OpenAPI JSON](../openapi.json).

```json
{
  "operationId": "list_users_api_v1_auth_users_get",
  "parameters": [
    {
      "description": "Max users to return",
      "in": "query",
      "name": "limit",
      "required": false,
      "schema": {
        "default": 100,
        "description": "Max users to return",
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
          "schema": {
            "items": {
              "$ref": "#/components/schemas/UserResponse"
            },
            "title": "Response List Users Api V1 Auth Users Get",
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
