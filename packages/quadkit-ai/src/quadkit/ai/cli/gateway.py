"""Gateway CLI helpers: config loading and runnable gateway assembly.

The orchestrator package discovers the relay, http, and web modules
through their entry-point groups (never direct imports), so the served
application is the same composition a user's own ``Application`` would
build: ``RelayModule`` + ``RelayGatewayModule`` (with the file-backed
configuration) + ``HTTPModule`` + ``WebModule``.
"""

from __future__ import annotations

from importlib import import_module, metadata
from pathlib import Path
from typing import Any

__all__ = ["build_gateway_app", "load_gateway_config", "serve_gateway"]


def _relay_gateway_config_cls() -> Any:
    """The relay-gateway config class when its distribution is installed.

    The aggregator must never import the held relay-gateway package
    directly (release runbook 15), so the module name travels in a
    string through ``importlib``: a tree without that distribution
    degrades to ``None`` and the loader reports a clear error instead
    of shipping a broken module.
    """
    try:
        module = import_module("the optional provider module")
    except ImportError:
        return None
    return getattr(module, "RelayGatewayConfig", None)


def load_gateway_config(path: str | Path) -> Any:
    """Load and validate a gateway configuration file (JSON or TOML).

    The file is parsed with the stdlib JSON/TOML parsers and validated
    through ``RelayGatewayConfig.from_mapping``.

    Args:
        path: Path to the configuration file.

    Returns:
        The validated ``RelayGatewayConfig``.

    Raises:
        ValueError: When the file is unreadable or the content is not a
            valid gateway configuration. Validation needs the
            relay-gateway support package; without it the loader raises
            rather than returning unvalidated data.
    """
    from quadkit.logging import safe_error_type

    file_path = Path(path).expanduser()
    try:
        raw = file_path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        raise ValueError("Gateway config could not be read.") from None
    suffix = file_path.suffix.lower()
    if suffix == ".json":
        from quadkit.serialization import loads

        try:
            data = loads(raw)
        except ValueError:
            raise ValueError("Gateway config is invalid JSON.") from None
    elif suffix in (".toml", ".tml"):
        import tomllib

        try:
            data = tomllib.loads(raw)
        except tomllib.TOMLDecodeError:
            raise ValueError("Gateway config is invalid TOML.") from None
    else:
        raise ValueError("gateway config must be a .json or .toml file")
    if not isinstance(data, dict):
        raise TypeError("Gateway config must be an object.")
    config_cls = _relay_gateway_config_cls()
    if config_cls is None:
        raise ValueError(
            "Gateway config validation requires the relay-gateway support package."
        )
    try:
        return config_cls.from_mapping(data)
    except Exception as exc:  # noqa: BLE001 — validation errors may contain input data
        raise ValueError(
            f"Gateway config validation failed ({safe_error_type(exc)})."
        ) from None


def build_gateway_app(config: Any, host: str = "127.0.0.1") -> Any:
    """Assemble the runnable gateway ``Application`` for *config*.

    The relay, relay-gateway, http, and web modules are loaded from the
    ``quadkit.ai.modules`` and ``quadkit.modules`` entry-point groups;
    a missing module raises ``ModuleNotFoundError`` naming the group and
    entry.

    Args:
        config: The validated ``RelayGatewayConfig`` to serve.
        host: Bind host forwarded to ``WebModule.configure``.

    Returns:
        A composed, not-yet-started ``Application``.

    Raises:
        ModuleNotFoundError: When a required module entry point is not
            installed.
    """
    from quadkit.app.base import Application

    relay_module = _load_module("quadkit.ai.modules", "relay")
    gateway_module = _load_module("quadkit.ai.modules", "relay-gateway")
    http_module = _load_module("quadkit.modules", "http")
    web_module = _load_module("quadkit.modules", "web")

    app = Application(name="quadkit-relay-gateway")
    app.add_modules(
        [
            relay_module.configure(),
            gateway_module.configure(config=config),
            http_module.configure(),
            web_module.configure(host=host),
        ]
    )
    return app


def serve_gateway(
    config_path: str | Path, host: str = "127.0.0.1", port: int = 8000
) -> None:
    """Load the gateway config and serve the composed application.

    The server runner is loaded from the ``quadkit.servers`` entry-point
    group (name ``"web"``, provided by ``quadkit-web``) — never imported
    directly, mirroring the module composition in :func:`build_gateway_app`.

    Args:
        config_path: Path to the gateway configuration file.
        host: Bind address.
        port: Bind port.

    Raises:
        ModuleNotFoundError: When no ``quadkit.servers`` runner named
            ``"web"`` is installed.
    """
    run_server = _load_module("quadkit.servers", "web")

    config = load_gateway_config(config_path)
    app = build_gateway_app(config, host=host)
    run_server(app, host=host, port=port)


def _load_module(group: str, name: str) -> Any:
    """Load one module class from *group* by entry-point *name*.

    Args:
        group: The entry-point group to inspect.
        name: The entry-point name to load.

    Returns:
        The loaded module class.

    Raises:
        ModuleNotFoundError: When the entry point is not registered.
    """
    matches = [ep for ep in metadata.entry_points(group=group) if ep.name == name]
    if not matches:
        raise ModuleNotFoundError(
            f"module entry point {name!r} not found in group {group!r}; "
            "is the package installed?"
        )
    return matches[0].load()
