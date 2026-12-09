"""SagaProtocol base classes and decorators."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

from quadkit.contracts.workflow.steps import SagaStep

if TYPE_CHECKING:
    from collections.abc import Callable


def saga_step(
    name: str,
    *,
    compensation: bool = False,
    max_retries: int = 3,
    retry_delay: float = 1.0,
) -> Callable:
    """Decorator to mark saga step methods."""

    def decorator(func: Callable) -> Callable:
        cast("Any", func)._saga_step_name = name
        cast("Any", func)._saga_is_compensation = compensation
        cast("Any", func)._saga_max_retries = max_retries
        cast("Any", func)._saga_retry_delay = retry_delay
        return func

    return decorator


class SagaBase:
    """Base class for defining sagas."""

    name: str = ""

    def _get_steps(self) -> list[SagaStep]:
        """Discover ordered step definitions from decorated methods."""
        actions: dict[str, Callable] = {}
        compensations: dict[str, Callable] = {}
        retries: dict[str, int] = {}
        delays: dict[str, float] = {}
        order: list[str] = []

        for attr_name in dir(self):
            method = getattr(self.__class__, attr_name, None)
            if method is None:
                continue
            if not hasattr(method, "_saga_step_name"):
                continue
            step_name = method._saga_step_name
            if type(step_name) is not str or not step_name.strip():
                raise ValueError("Invalid saga step name")
            is_compensation = getattr(method, "_saga_is_compensation", False)
            if type(is_compensation) is not bool:
                raise ValueError("Invalid saga compensation flag")
            if is_compensation:
                if step_name in compensations:
                    raise ValueError("Duplicate saga compensation")
                compensations[step_name] = getattr(self, attr_name)
            else:
                if step_name in actions:
                    raise ValueError("Duplicate saga action")
                actions[step_name] = getattr(self, attr_name)
                retries[step_name] = getattr(method, "_saga_max_retries", 3)
                delays[step_name] = getattr(method, "_saga_retry_delay", 1.0)
                order.append(step_name)

        if compensations.keys() - actions.keys():
            raise ValueError("Saga compensation has no matching action")

        return [
            SagaStep(
                name=sn,
                action=actions[sn],
                compensation=compensations.get(sn),
                max_retries=retries.get(sn, 3),
                retry_delay=delays.get(sn, 1.0),
            )
            for sn in order
        ]
