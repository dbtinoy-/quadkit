# quadkit-auth

Authentication and authorization for the Quadkit Framework — JWT, OAuth2, SAML, RBAC, and multi-tenancy.

---

## Overview

Complete authentication and authorization stack for Quadkit — JWT, OAuth2, RBAC,
SAML, passkeys, and MFA. Provides a production-ready auth layer with multiple
authentication strategies, policy-based access control, session management, and
seamless integration with `quadkit-web` middleware.

Use `AuthModule.configure()` to register the auth bundle and protect routes with
`@require_auth`, `@require_roles`, and `@require_permissions` decorators.


> Full documentation: [oridecon.dev/quadkit](https://oridecon.dev/quadkit)
## Guard documentation

The public Web `require_roles` and `require_permissions` decorators, like
`require_auth`, declare immutable bearer-documentation metadata through
Contracts. The authorization guard's non-optional `require_auth` variant does
so too. Web can therefore document credentials without inspecting guard names
or importing Auth. Optional authorization does not declare a bearer requirement.
This metadata documents existing enforcement; it does not grant permissions or
change guard decisions.

The non-optional authorization decorator additionally declares its direct 403
`application/json` rejection (`error: "forbidden"`, string `message`) when roles or
permissions are required. These primitive declarations are deeply immutable and
Web consumes them through Contracts. No 401 body is declared: outer authentication
middleware can answer first with a different envelope. Auth-only, optional and
DI-replaceable guard bodies remain unspecified. Existing enforcement and rejection
rendering are unchanged; custom guards/middleware must own their response docs.

## Install

```bash
uv add quadkit-auth
# Optional extras
uv add "quadkit-auth[oauth2,saml]"
```

| Extra | Contents |
| --- | --- |
| `[oauth2]` | `authlib` — OAuth2 flows |
| `[saml]` | `pysaml2` + `xmlsec` — SAML flows |
| `[ldap]` | `ldap3` — LDAP directory auth |
| `[cli]` | `typer` + `jinja2` — auth codegen commands |
| `[all]` | every auth extra above |
| `[dev]` / `[test]` | tooling bundles |

## Quick Start

```python
from quadkit import Application
from quadkit.di.module import Module, module
from quadkit.auth import AuthModule, AuthConfig, JWTConfig


@module(
    imports=[
        AuthModule.configure(
            config=AuthConfig(
                secret_key="your-secret-key",
                token=JWTConfig(secret_key="your-jwt-secret"),
            )
        )
    ]
)
class AppModule(Module):
    pass


async def main() -> None:
    async with Application.boot(modules=[AppModule]) as app:
        # app is running — resolve services from app.container
        ...


if __name__ == "__main__":
    import asyncio

    asyncio.run(main())
```

## Configuration

> **Note:** `AuthConfig` requires both `secret_key` and `token.secret_key` — pass an explicit config via `AuthModule.configure()`.

### Option 1 — YAML file

```yaml
# application.yaml
auth:
  secret_key: "your-secret-key"
  token:
    secret_key: "your-jwt-secret"
    algorithm: "HS256"
    access_token_expire: "30m"
  rbac:
    enabled: true
    default_role: "viewer"
```

### Option 2 — Profiles + Environment Variables *(recommended)*

```bash
export QK_AUTH__SECRET_KEY=your-secret-key
export QK_AUTH__TOKEN__SECRET_KEY=your-jwt-secret
export QK_AUTH__TOKEN__ALGORITHM=HS256
export QK_AUTH__RBAC__DEFAULT_ROLE=viewer
```

### Option 3 — Python

```python
from quadkit.auth import AuthModule, AuthConfig, JWTConfig
from quadkit.contracts.core import Duration

config = AuthConfig(
    secret_key="your-secret-key",
    token=JWTConfig(
        secret_key="your-jwt-secret",
        algorithm="HS256",
        access_token_expire=Duration.minutes(30),
    ),
)
AuthModule.configure(config)
```

### Config reference

| Field | Default | Env var | Description |
|-------|---------|---------|-------------|
| `secret_key` | — | `QK_AUTH__SECRET_KEY` | Top-level signing secret (**required**) |
| `token.secret_key` | — | `QK_AUTH__TOKEN__SECRET_KEY` | JWT signing secret (**required**) |
| `token.algorithm` | `HS256` | `QK_AUTH__TOKEN__ALGORITHM` | JWT algorithm: HS256, RS256, ES256 |
| `token.access_token_expire` | `30m` | `QK_AUTH__TOKEN__ACCESS_TOKEN_EXPIRE` | Access token lifetime (duration string, e.g. `30m`, `1h30m`) |
| `rbac.enabled` | `True` | `QK_AUTH__RBAC__ENABLED` | Enable RBAC |
| `rbac.default_role` | `viewer` | `QK_AUTH__RBAC__DEFAULT_ROLE` | Default role for new users |

### Externally managed SQL identity schema

`SQLUserStore` defaults to creating its table and unique indexes on initialization.
For deployments where migrations run under a separate privileged identity, a host
can create and initialize a store with `create_schema=False` and pass that instance
through `AuthModule.configure(config, user_store=store)`:

```python
from quadkit.auth.storage import SQLUserStore

# `database` is the host-owned, already-connected runtime database provider.
store = SQLUserStore(database, table_name="users", create_schema=False)
await store.initialize()
auth_module = AuthModule.configure(config, user_store=store)
```

The read-only initialization checks that the table and required columns can be
selected. It does **not** verify column types, unique indexes, schema version or
write permissions; the host must provision and validate them separately and own
the connection lifecycle. The automatic `user_store="sql"` path still uses the
default DDL behavior. This option is not an authentication or deployment safety
approval.

## Module Factory Methods

| Method | Description |
|--------|-------------|
| `AuthModule.configure(...)` | Configure with explicit AuthConfig |
| `AuthModule.stub()` | Minimal config for testing |

## Key Features

- **JWT authentication** — HS256/RS256, key rotation, token blacklisting
- **OAuth2 / OIDC** — authlib-backed: Google, GitHub, custom providers
- **SAML 2.0** — Enterprise SSO via pysaml2
- **Passkeys (WebAuthn)** — FIDO2 device-based authentication
- **MFA (TOTP)** — Time-based one-time passwords
- **RBAC** — Role/permission inheritance with policy expressions
- **Session management** — Device-aware sessions with concurrency limits
- **Token binding** — IP address binding to prevent token theft

## Testing

```python
async with Application.boot(modules=[AuthModule.stub()]) as app:
    # your test code
    ...
```

## Key Source Files

| File | What it contains |
|------|-----------------|
| `src/quadkit/auth/module.py` | AuthModule definition |
| `src/quadkit/auth/config.py` | AuthConfig, JWTConfig, RBACConfig |
| `src/quadkit/auth/di/bundle_provider.py` | AuthBundleProvider wiring |
| `src/quadkit/auth/di/sub_providers/token_provider.py` | TokenProvider (boots policy) |
| `src/quadkit/auth/authn/jwt.py` | JWTTokenManager implementation |
| `src/quadkit/auth/authn/_jwt_lifecycle.py` | verify_token (enforces policy) |
| `src/quadkit/auth/authz/service.py` | AuthorizationService |

## JWT revocation storage

JWT blacklist lookups reject tokens when a configured cache fails to resolve,
returns an error or gives an invalid `exists` result. Revocation writes also fail
rather than claiming success when a configured resolver raises. A resolver that
returns `None` means no backend is available and still uses the legacy
**process-local, non-durable fallback**. A logout recorded in that fallback is
checked by that process even after a cache becomes available, but is not copied
to the cache, visible to other processes or preserved across restart. Switching
or replacing an attached cache also does not transfer its previous entries. Supply a
shared durable backend before accepting requests if those guarantees are required;
verify its availability and deployment behavior independently. This change does
not make fallback revocation durable, revoke sessions on account changes, or
prevent old tokens becoming usable again after account reactivation.

### Managed-user refresh

`AuthenticationService.refresh_token` consumes a verified refresh token, then
looks up its subject in its configured user store. A missing, inactive or
mismatched user is denied; successful replacements use the user's current
name, email, roles and permissions from that lookup. Expected token failures
return `Err(TokenError)`; infrastructure errors can propagate after consumption,
requiring the user to authenticate again. Activity is recorded only on success.
Refresh verification now requires an explicit `type: refresh`, a nonempty
string subject and a finite numeric expiry. Untyped external JWTs remain accepted
on the access-verification path where supported, but cannot be exchanged as
refresh tokens. These are compatibility changes.

The configured user store may itself cache or lag; configure and verify its
consistency before relying on this check. Identity lookup is not atomic with
account changes or issuance, and already-issued access/refresh tokens are not
revoked by this change. Reactivation before a refresh is attempted can still
allow an old token. The low-level `JWTTokenManager.refresh_token`,
`refresh_with_rotation` and `refresh_access_token` without a resolver remain
stateless and do **not** check account state or fetch current identity claims.
Applications handling managed users should use the service, not these stateless
paths. No generated web refresh route is added here. Account-wide revocation on
observed blacklisted-token reuse remains best-effort; an atomic-claim race loser
is denied without performing account-wide revocation.

### Explicit local SQLite blacklist

For a single POSIX host with multiple local processes, a host can explicitly
provision a dedicated SQLite JWT blacklist and pass it to Auth:

```python
from pathlib import Path
from quadkit.auth import AuthModule
from quadkit.auth.storage import SQLiteTokenBlacklist

path = Path("/protected/app/jwt-blacklist.sqlite")
# Once, as an explicit provisioning step (refuses existing files/sidecars):
await SQLiteTokenBlacklist.create_new(path)
# At each application startup, open the existing database without creating it:
blacklist = await SQLiteTokenBlacklist.open_existing(path)
auth_module = AuthModule.configure(config=auth_config, cache_service=blacklist)
```

This backend supports Auth's blacklist `set`/`exists` calls and atomic, single-winner
refresh-token claims; it is not a general cache or session store. It stores hashes
of keys, not raw JWTs or usernames, though low-entropy identifiers may be guessed
from hashes. Schema mismatch, missing files and storage errors are refused rather
than recreated or treated as misses. Creation is exclusive and sets mode 0600;
a failure can leave a file requiring inspection before retrying. Each operation
uses SQLite transactions. There is **no automatic pruning**: expired entries are
retained as tombstones and disk usage grows. Monitor capacity; a full or unavailable
store causes authentication to fail closed. Do not delete entries as a routine
cleanup without a reviewed retention/recovery policy. A cancellation, crash or
lost response can occur after a revocation or refresh claim commits; the outcome
may be unknown. A consumed refresh token may require the user to authenticate
again rather than retrying it.

Protect the database, its SQLite sidecars and parent directory from replacement;
all processes should use the same path, not hard-link aliases. Use a local
filesystem with reliable SQLite locking and a consistent, trusted clock.
It is not a tamper-proof store or a multi-host network-filesystem guarantee.
Use SQLite-consistent backups and do not restore an old copy without considering
revocations and consumed refresh tokens lost since that backup. Consistent JWT
signing keys and token lifetimes are also required across processes: account-wide
blacklist entries expire after the configured maximum token lifetime and block
new tokens too until expiry. A cache/blacklist being available does not itself
lock accounts or revoke sessions on identity/profile changes. The Playground
self-profile generator does not yet configure this backend automatically.

## JWT verification policy

`quadkit-auth` enforces **verified-only** JWT decoding — signature verification
cannot be disabled.

| Environment | Secret present | Behaviour |
|-------------|---------------|-----------|
| `PRODUCTION` / `STAGING` | yes | Verified-only. Boot succeeds. |
| `PRODUCTION` / `STAGING` | **no** | **Raises `ConfigurationError` at boot.** |
| `DEVELOPMENT` | yes | Verified-only. Boot succeeds. |
| `DEVELOPMENT` | **no** | Verified-only. Boots with a generated **ephemeral secret** (tokens invalidated on restart). |

### Stable development secret

For multi-service development, set a stable secret via environment variable:
```bash
export QK_AUTH__TOKEN__SECRET_KEY="a-stable-dev-secret-at-least-32-chars"
```

Via Python config:
```python
from quadkit.auth.config import AuthConfig, JWTConfig

config = AuthConfig(
    secret_key="a-stable-dev-secret-at-least-32-chars",
    token=JWTConfig(
        secret_key="a-stable-dev-secret-at-least-32-chars",
    ),
)
```

This prevents the common mistake of silently trusting unverified tokens
in production when a secret env-var is missing.

## Explicit durable session storage

`SQLSessionStore` provides encrypted SQLite persistence through the database
contract, with insert-only IDs, revocation tombstones, expiry and conditional
updates that cannot resurrect logged-out sessions. Hosts must provision a stable
Fernet key and explicitly migrate the store, then pass it with
`AuthModule.configure(..., session_store=store)`; nothing enables browser
cookies or silently replaces an in-memory manager. The SQL store is tested for
SQLite, not all providers. Keep the key separate from the database, retain it
across restarts, and plan key rotation and recovery; owner ID, expiry and
activity state remain plaintext metadata. No automatic purge is provided.

## Revocation and persistence contract

- **Durable session revocation is explicit**: revoked SQL sessions become tombstones; stale updates cannot reactivate them. No automatic purge - deployments define retention/backup/recovery policy.
- **Logout scope is bounded**: `delete_all_for_user` revokes existing owner sessions but does not block fresh login, does not model refresh-token family lineage, and in-flight authorized requests may complete.
- **Backup restore can resurrect revoked sessions**: reconcile revocations or invalidate all sessions during recovery.
- **Cache visibility is not immediate global revocation**: middleware token cache and distributed workers can delay deactivation/revocation visibility until TTL/invalidation reaches every worker.
- **Production/staging must fail fast on ephemeral stores/missing secrets**: no silent in-memory fallback for durable auth state.

### OAuth callback responsibility

`OAuth2Manager.get_authorization_url()` returns state and a verifier; it does
not store either or validate callback state. The host must securely bind them
to the initiating browser flow, verify and consume state before exchange, and
protect the verifier. PKCE S256 is advertised and the verifier required only
when `require_pkce` is enabled (the default); the authorization server must
actually enforce it. Configure and validate trusted redirect URIs with the host
and provider; do not assume this manager rejects wildcards or validates callback
origins. Test the complete callback and session flow in the deployment.
