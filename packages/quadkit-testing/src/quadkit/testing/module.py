"""Testing module for dependency injection."""

from __future__ import annotations

from typing import Never

from quadkit.di.module import DynamicModule, Module, module


@module()
class TestingModule(Module):
    """Testing utilities and fixtures module.

    Provides test doubles, container overrides, and lifecycle trackers
    for use in tests.

    Usage::

        @module(imports=[TestingModule.configure()])
        class TestAppModule(Module):
            pass
    """

    @classmethod
    def configure(cls, /, **kwargs: Never) -> DynamicModule:
        """Create a TestingModule for use in test suites.

        Contributes no providers -- the fakes a test app needs (event bus,
        repository, unit of work, audit logger) are registered by
        :class:`~quadkit.testing.providers.MemoryProvider`. Adding this module
        alone therefore changes nothing, which the docs say explicitly.

        It used to accept ``**kwargs`` described as "forwarded to provider
        setup" and forward them nowhere: ``TestingModule.configure(foo=1)``
        was accepted and silently discarded, so a caller who believed they had
        configured something had configured nothing.

        Raises:
            TypeError: If any argument is supplied. Positional use is also
                rejected, since there is nothing to configure.

        Returns:
            A :class:`~quadkit.di.module.DynamicModule` descriptor.
        """
        if kwargs:
            raise TypeError(
                "TestingModule.configure() takes no arguments: it registers no "
                "providers. The testing fakes come from MemoryProvider(); add "
                f"that instead. Got: {', '.join(sorted(kwargs))}"
            )
        return DynamicModule(
            module=cls,
            providers=[],
            exports=[],
        )


__all__ = ["TestingModule"]
