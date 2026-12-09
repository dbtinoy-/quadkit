"""Controller registration utilities for Quadkit Web Framework.

This module provides the ControllerRegistry.

Note: ControllerRegistry is the canonical source for controller classes.
RouteRegistry (in registry.py) extends this concept to track route metadata.
Both registries work together: ControllerRegistry stores the controller classes
while RouteRegistry stores the resolved route paths and methods.
"""

from __future__ import annotations

from typing import Any, overload

from quadkit.logging import get_logger
from quadkit.primitives.registry import Registry

logger = get_logger(__name__)


class ControllerRegistry(Registry[str, type]):
    """Registry for managing controller registrations.

    Canonical source for controllers: ControllerRegistry.
    Use ControllerRegistry for controller-level operations (class registration).
    Use RouteRegistry for route-level operations (path, method, handler).
    """

    def __init__(self) -> None:
        super().__init__(name="controllers")

    def register(
        self,
        key: str | type,
        value: type | None = None,
        *,
        allow_overwrite: bool | None = None,
    ) -> type | Any:
        """Register a controller class.

        Args:
            key: Component key or class
            value: The controller class to register
            allow_overwrite: Whether to allow overwriting an existing registration

        Returns:
            The registered controller class
        """
        controller_class: type | None
        if isinstance(key, type):
            controller_class = key
            name = getattr(controller_class, "__name__", str(controller_class))
        else:
            name = key
            controller_class = value

        if controller_class is None:
            # Decorator usage: @registry.register("name")
            def decorator(cls: type) -> type:
                super(ControllerRegistry, self).register(name, cls)
                return cls

            return decorator

        super().register(name, controller_class)
        return controller_class

    @overload
    def get(self, key: str) -> type | None: ...

    @overload
    def get(self, key: str, default: type) -> type: ...

    def get(self, key: str, default: type | None = None) -> type | None:
        """Get a controller class by key."""
        if default is None:
            return super().get(key)
        return super().get(key, default)

    def list_controllers(self) -> list[str]:
        """List all registered controller names."""
        return list(super().keys())

    def get_all_controllers(self) -> list[type]:
        """Get all registered controller classes."""
        return list(super().values())

    def clear(self) -> None:
        """Clear all registrations.

        Use in tests only to prevent test pollution between test cases.
        """
        super().clear()


def controller(name: str | None = None) -> Any:
    """Decorator to register a controller class with the app being configured.

    Registers the class by name in the active application's
    ControllerRegistry (plans/09172026 H-04: registries are per-application
    instances — there is no module-level global to write to). When no
    registration context is active the class is returned unchanged and a
    warning is logged; declare controllers via ``WebProvider(controllers=...)``
    or ``@module(controllers=...)`` to have them mounted.

    Args:
        name: Optional controller name, defaults to class name

    Example:
        @controller()
        class UserController(Controller):
            @get("/users")
            async def get_users(self):
                return {"users": []}
    """

    def decorator(cls: type) -> type:
        from quadkit.web.routing.registry import active_registration_context

        controller_name = name or cls.__name__
        ctx = active_registration_context()
        if ctx is not None and ctx.controller_registry is not None:
            ctx.controller_registry.register(controller_name, cls)
            logger.debug(
                "Auto-registered controller %s from %s.%s",
                controller_name,
                cls.__module__,
                cls.__name__,
            )
        else:
            logger.warning(
                "controller_registration_skipped_no_context",
                controller=controller_name,
                hint="registries are per-application; pass controllers= to "
                "WebProvider or @module, or register inside a "
                "registration_context",
            )
        return cls

    return decorator
