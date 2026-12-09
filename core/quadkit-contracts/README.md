# quadkit-contracts

![Quadkit](https://raw.githubusercontent.com/dbtinoy-/quadkit/main/banner.jpg)

[![PyPI](https://img.shields.io/pypi/v/quadkit-contracts?color=%2322c55e&label=pypi)](https://pypi.org/project/quadkit-contracts/)
[![Python](https://img.shields.io/pypi/pyversions/quadkit-contracts?color=%2322c55e)](https://pypi.org/project/quadkit-contracts/)
[![License](https://img.shields.io/pypi/l/quadkit-contracts?color=%2322c55e)](https://github.com/dbtinoy-/quadkit/blob/main/LICENSE)

Protocols, shared types, and the exception hierarchy for Quadkit —
with **zero runtime dependencies** beyond `typing-extensions`. Every
published package depends on contracts; no implementation package
defines a protocol another package depends on.

For integration authors who need to bind against Quadkit interfaces
without pulling in the framework — thin adapters import only this
package.

## The quadkit family

| Package | Role |
| --- | --- |
| [`quadkit-contracts`](https://pypi.org/project/quadkit-contracts/) | zero-dependency protocols, types, exception hierarchy |
| [`quadkit`](https://pypi.org/project/quadkit/) | the framework core — DI container, modules, config, logging, `Result` |
| [`quadkit-web`](https://pypi.org/project/quadkit-web/) | ASGI layer — controllers, routing, middleware, OpenAPI docs |
| [`quadkit-cli`](https://pypi.org/project/quadkit-cli/) | project scaffolding and code generators |
| [`quadkit-testing`](https://pypi.org/project/quadkit-testing/) | in-process test beds, fakes, fixtures |

## Installation

```bash
uv add quadkit-contracts
```

Requires **Python >= 3.11**.

## Minimal working example

Protocols are structural: implement the shape, and the container binds
your implementation to the contract.

```python
from typing import Protocol

from quadkit.contracts.core.result import Err, Ok, Result


class UserNotFound(Exception):
    """A domain failure the caller is expected to handle."""


class UserRepository(Protocol):
    async def find_name(self, user_id: str) -> Result[str, UserNotFound]: ...


async def find_name_or_unknown(repo: UserRepository, user_id: str) -> str:
    result = await repo.find_name(user_id)
    return result.match(ok=lambda name: name, err=lambda e: "unknown")
```

The domain-model side — pydantic-based entities and events:

```python
from quadkit.contracts.domain.aggregates import AggregateRootProtocol
from quadkit.contracts.domain.events import DomainEvent


class UserCreated(DomainEvent):
    user_id: str
    email: str


class User(AggregateRootProtocol):
    email: str
```

## The Result type

`Result` is this package's flagship: expected failures become values the
type system can see. The **type** lives here — `Ok`, `Err`, `UnwrapError`
and the `Result[T, E]` they form:

```python
from quadkit.contracts.core.result import Err, Ok, Result


def parse_port(raw: str) -> Result[int, ValueError]:
    try:
        port = int(raw)
    except ValueError as exc:
        return Err(exc)
    if not 1 <= port <= 65535:
        return Err(ValueError(f"port out of range: {port}"))
    return Ok(port)


result = parse_port("8080")
message = result.match(ok=lambda port: f"listening on :{port}", err=str)
```

That is all this package can offer, and it is deliberate: `quadkit-contracts`
depends on nothing but `typing-extensions`, so a contract that referenced a
framework helper would drag the framework into every consumer.

### The toolkit that goes with it

`as_result()` (exception-raising calls become `Err`), `pipeline()` (fluent
chaining), `collect()` and `partition()` are conveniences built *on* the type,
not part of it. They live in the `quadkit` package, which re-exports the type
above unchanged:

```python
from quadkit.result import Err, Ok, as_result, pipeline


@as_result(ValueError, TypeError)  # only these become Err
async def load_setting(raw: str) -> int:
    return int(raw)


result = pipeline("8080").then(parse_port).map(str).finalize()
```

So: import `Result` from `quadkit.contracts.core.result` when you are defining
a contract, and from `quadkit.result` when you also want the helpers — they are
the same class either way. Full walkthrough:
[contracts — errors as values](https://oridecon.dev/quadkit/fundamentals/container-protocols/).

## Optional extras

| Extra | Contents |
| --- | --- |
| `quadkit-contracts[dev]` / `[test]` | development / test tooling |

## Public API entry points

Two import styles, and they mean different things:

- **Domain modules are canonical.** `quadkit.contracts.core.result`,
  `quadkit.contracts.web.protocols`, and so on are the stable paths — narrow,
  greppable, and never ambiguous about which domain a name belongs to. Prefer
  them in library code.
- **The top-level `quadkit.contracts` namespace is curated convenience only.**
  It re-exports 175 names through a lazy table so application code can
  `from quadkit.contracts import Result` without hunting for the domain module.
  Every name in it resolves to exactly one domain module, and that mapping is
  snapshotted by `dev/checks/public_api_surface.py`: a name cannot be removed,
  added, or repointed at another module without appearing in a reviewed diff.
  Treat it as a convenience index, never as the definition of what exists.

| Module | Contents |
| --- | --- |
| `quadkit.contracts.core.result` | `Result[T, E]`, `Ok`, `Err`, `UnwrapError` |
| `quadkit.contracts.core.di` | `ContainerRegistrarProtocol`, `ContainerResolverProtocol` |
| `quadkit.contracts.core.provider` | `ProviderProtocol`, `ProviderPriority` |
| `quadkit.contracts.core.registry` | `RegistryProtocol`, `StrategyRegistryProtocol`, `BackendRegistryProtocol` |
| `quadkit.contracts.domain.base` | `DomainModelProtocol`, `ID` |
| `quadkit.contracts.domain.events` | `DomainEvent` |
| `quadkit.contracts.exceptions` | `QuadkitError` and the full hierarchy |
| `quadkit.contracts.infra.cache` | `CacheBackendProtocol` |
| `quadkit.contracts.data` | `DatabaseProviderProtocol` |
| `quadkit.contracts.security.secrets` | `SecretStoreProtocol` |

Deep-dive: [contracts](https://oridecon.dev/quadkit/fundamentals/container-protocols/) in the docs
set.

## Configuration

None — this package carries types, not behavior.

## Error handling

The taxonomy lives here: `QuadkitError` is the root; `DomainError`
subclasses describe expected business failures (`NotFoundError`,
`ValidationError`, `ConflictError`, `PermissionDeniedError`, ...). The
web layer maps them to HTTP problem responses — see
[error handling](https://oridecon.dev/quadkit/fundamentals/result-pattern/).

## Testing

Protocols are tested by conformance: implement the shape, run your
implementation through the behavior callers rely on. `quadkit-testing`
ships the fakes used by the framework's own tests.

## Security

This package ships interfaces and types only — no network, no I/O, no
runtime dependencies. Report vulnerabilities privately per
[SECURITY.md](https://github.com/dbtinoy-/quadkit/blob/main/SECURITY.md).

## Stability

This source-tree version may not yet be published; verify availability on
PyPI before using the example pins below.

Version `0.0.60` in the `0.x` series, versioned independently of the
other distributions. **These protocols carry no compatibility
guarantee yet**: minor releases may add, rename, or remove members
while the framework is pre-1.0. Because this package is published
whole, protocols for not-yet-released areas are the most likely to
change; the settled ones are those exercised by `quadkit`,
`quadkit-web`, `quadkit-testing`, and `quadkit-cli`. Pin an exact
version (`quadkit-contracts==0.0.60`) when you depend on these types
directly. Full policy:
[stability and compatibility](https://oridecon.dev/quadkit/ecosystem/compatibility/).

## Links

- **Documentation** — <https://oridecon.dev/quadkit/>
- **Getting started** — <https://oridecon.dev/quadkit/getting-started/installation/>
- **Changelog** — <https://github.com/dbtinoy-/quadkit/blob/main/CHANGELOG.md>
- **Issues** — <https://github.com/dbtinoy-/quadkit/issues>
- **Security** — report privately per [SECURITY.md](https://github.com/dbtinoy-/quadkit/blob/main/SECURITY.md)
- **Contributing** — [CONTRIBUTING.md](https://github.com/dbtinoy-/quadkit/blob/main/CONTRIBUTING.md)

Apache-2.0 — see [LICENSE](https://github.com/dbtinoy-/quadkit/blob/main/LICENSE). "Quadkit" and the
Quadkit logo are trademarks of the project — see
[TRADEMARK.md](https://github.com/dbtinoy-/quadkit/blob/main/TRADEMARK.md).

### HTTP guard documentation values

`quadkit.contracts.web.security_metadata` provides `HttpBearerDocumentation` and
optional tuples of frozen primitive `HttpErrorMessageDocumentation` declarations.
The latter commits to one status and a JSON error/message envelope with a literal
error discriminator. Producers own those wire claims; consumers validate/render
them. Defaults preserve bearer-only metadata without rejection inference. These
values have no runtime framework dependencies, execute no authentication, and grant
no permissions. Other bodies/media types require explicit operation documentation.
