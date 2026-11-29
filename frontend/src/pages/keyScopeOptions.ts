// The scopes the server enforces (backend/app/core/deps.py; re-audit N20,
// QA-R3-11, QA round 4, N31/N32): project:read for a read-only key (enterprise
// roles E01: it holds no write scope, so every write is refused), stream:write for
// live streaming, project:write for writes, project:admin for project
// administration (it implies project:write). A key with no scopes keeps full
// access. The server refuses any other scope name, so this list must match its
// vocabulary exactly (backend/tests/test_spa_permission_parity.py).
export const AVAILABLE_SCOPES = ['project:read', 'stream:write', 'project:write', 'project:admin']
