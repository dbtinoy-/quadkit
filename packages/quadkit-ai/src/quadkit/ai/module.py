"""AI orchestration module for dependency injection."""

from __future__ import annotations

from typing import Any

from quadkit.contracts.ai import AIProviderProtocol
from quadkit.di.module import DynamicModule, Module, module
from quadkit.logging import get_logger, safe_error_type

logger = get_logger(__name__)


@module()
class AIModule(Module):
    """Core AI layer: LLM orchestration, RAG pipelines, and governance.

    Call :meth:`configure` to configure the AI subsystem.  Sub-modules such as
    :class:`~quadkit.ai.llm.LLMModule` and
    :class:`~quadkit.ai.rag.RAGModule` may be imported independently
    for more granular control.

    Usage::

        from quadkit.ai.config import AIConfig
        from quadkit.ai.llm.config import ClientConfig

        @module(
            imports=[
                AIModule.configure(
                    AIConfig(llm=ClientConfig(provider="openai", model="gpt-4o"))
                )
            ]
        )
        class AppModule(Module):
            pass
    """

    @classmethod
    def configure(cls, config: Any | None = None, **kwargs: Any) -> DynamicModule:
        """Create an AIModule with explicit configuration.

        Args:
            config: :class:`~quadkit.ai.config.AIConfig` or ``None``
                for framework defaults.
            **kwargs: Additional keyword arguments forwarded to
                :class:`~quadkit.ai.di.provider.AIProvider`.

        Returns:
            A :class:`~quadkit.di.module.DynamicModule` descriptor.
        """
        from quadkit.ai.di.provider import AIProvider

        return DynamicModule(
            module=cls,
            providers=[AIProvider(config=config, **kwargs)],
            exports=[AIProviderProtocol],
        )

    @classmethod
    def stub(cls, config: Any = None, *, strict: bool = False) -> DynamicModule:
        """Return a no-op AIModule for testing.

        Registers all AI sub-modules with their testing stubs: agents,
        LLM, RAG, memory, prompts, skills, sessions, feedback, governance,
        and guards with minimal side effects.

        Discovery is best-effort by design: a partially installed AI family
        should still give a usable test module. Silently dropping a subsystem
        made a missing or broken install indistinguishable from a working one,
        so every skipped candidate is now logged with the entry point or
        package that failed. Pass ``strict=True`` in CI to turn each skip into
        an error instead.

        Args:
            config: Unused; accepted for symmetry with :meth:`configure`.
            strict: Raise on any discovery failure instead of logging it.

        Returns:
            A DynamicModule with all AI sub-modules in testing configuration.

        Raises:
            RuntimeError: With ``strict=True``, when a candidate cannot load.
        """
        from importlib import import_module
        from importlib.metadata import entry_points
        from pkgutil import iter_modules

        from quadkit.di.module import DynamicModule, Module

        stub_imports: list[Any] = []
        for ep in entry_points(group="quadkit.ai.modules"):
            try:
                module_cls = ep.load()
                stub_imports.append(module_cls.stub())
            except (AttributeError, ImportError, RuntimeError) as exc:
                _discovery_failed(
                    "entry point",
                    f"{ep.name} = {ep.value}",
                    exc,
                    strict=strict,
                )

        # Source checkouts and some editable installs expose package sources
        # without distribution entry-point metadata. Discover AI subpackages
        # as a fallback so ``stub()`` still gives a useful test module there.
        if not stub_imports:
            import quadkit.ai as ai_namespace

            for package in sorted(
                iter_modules(ai_namespace.__path__), key=lambda item: item.name
            ):
                if not package.ispkg:
                    continue
                origin = f"quadkit.ai.{package.name}.module"
                try:
                    submodule = import_module(origin)
                except (AttributeError, ImportError, RuntimeError) as exc:
                    _discovery_failed("package", origin, exc, strict=strict)
                    continue

                module_cls = next(
                    (
                        value
                        for value in vars(submodule).values()
                        if isinstance(value, type)
                        and issubclass(value, Module)
                        and value is not Module
                        and value.__module__ == submodule.__name__
                        and "stub" in value.__dict__
                    ),
                    None,
                )
                if module_cls is None:
                    logger.debug(
                        "package exposes no stub-able module; skipping",
                        package=origin,
                    )
                    continue
                try:
                    stub_imports.append(module_cls.stub())
                except (AttributeError, ImportError, RuntimeError) as exc:
                    _discovery_failed(
                        "stub",
                        f"{module_cls.__module__}.{module_cls.__name__}",
                        exc,
                        strict=strict,
                    )

        return DynamicModule(
            module=cls,
            imports=stub_imports,
            exports=[AIProviderProtocol],
        )


__all__ = ["AIModule"]


def _discovery_failed(
    kind: str, identity: str, exc: BaseException, *, strict: bool
) -> None:
    """Report a subsystem that could not be discovered during ``stub()``.

    A skipped subsystem is only harmless when an operator can see that it
    happened, so the failure is logged with the candidate's identity. ``strict``
    converts the same signal into a hard error for CI, where a missing
    subsystem should fail the build rather than quietly shrink the test matrix.

    Args:
        kind: What was being resolved (``"entry point"``, ``"package"``, ...).
        identity: The entry point or module path that failed.
        exc: The failure. Only its type name is logged, never its message.
        strict: When true, re-raise as ``RuntimeError``.

    Raises:
        RuntimeError: If ``strict`` is set.
    """
    if strict:
        raise RuntimeError(
            f"AI subsystem discovery failed for {kind} {identity}: "
            f"{safe_error_type(exc)}"
        )
    logger.warning(
        "AI subsystem discovery failed; skipping",
        kind=kind,
        candidate=identity,
        error_type=safe_error_type(exc),
    )
