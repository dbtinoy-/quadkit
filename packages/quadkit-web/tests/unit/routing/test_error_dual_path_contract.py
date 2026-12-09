"""Pin the dual-path error contract: one error type, one status code.

`quadkit-web` maps errors two ways. A route returning ``Err(e)`` goes through
``ResultResponseMapper``; a route *raising* ``e`` goes through the exception
filter pipeline. Both read the shared table in ``quadkit.web.errors.mapping``,
which is what keeps them in step.

`result_bridge` and `DefaultExceptionFilter` both claim this -- "the single
source of truth for the error gateway", "always agree on status codes" -- but
only one of the seven built-in error families was ever compared in a test. A
docstring is not a contract, and a drift here is invisible: each path is tested
against its own expectation, so the day one table changes the suite stays green
and a caller's 404 silently becomes a 400 depending on whether the handler
returned or raised.

There is exactly one sanctioned divergence, and it is deliberate: a *custom*
mapping registered with ``ResultResponseMapper.register`` applies to the
Result-return path only, because a raised custom error resolves through its
nearest contract base class. That is documented behaviour, so these tests pin
it rather than forbid it -- the risk is not the divergence, it is the divergence
being accidental. The last test here is the registerable-mapping case: it fails
if someone changes the filter to start honouring custom mappings without saying
so, and it fails if the mapper stops honouring them.
"""

from __future__ import annotations

from typing import Any

import pytest

from quadkit.contracts.core.result import Err
from quadkit.contracts.exceptions import (
    AuthenticationError,
    AuthorizationError,
    ConflictError,
    DomainError,
    NotFoundError,
    PermissionDeniedError,
    RateLimitError,
    ValidationError,
)
from quadkit.web.errors.mapping import get_status_for_error
from quadkit.web.filters.builtin import DefaultExceptionFilter
from quadkit.web.routing.result_bridge import ResultResponseMapper

#: The seven built-in families the two docstrings promise agreement on, plus
#: the ``DomainError`` base and a non-domain error on either side of the
#: client/server fault split.
BUILTIN_ERRORS: tuple[type[Exception], ...] = (
    NotFoundError,
    ValidationError,
    PermissionDeniedError,
    AuthorizationError,
    AuthenticationError,
    ConflictError,
    RateLimitError,
    DomainError,
    ValueError,
)


def _status_from_result_path(exc: Exception) -> int:
    return ResultResponseMapper().to_response(Err(exc)).status_code


async def _status_from_exception_path(exc: Exception) -> int:
    return (
        await DefaultExceptionFilter(debug=False).handle(exc=exc, request=None)
    ).status_code


@pytest.mark.parametrize("error_type", BUILTIN_ERRORS, ids=lambda t: t.__name__)
@pytest.mark.asyncio
async def test_both_paths_agree_with_the_shared_table(
    error_type: type[Exception],
) -> None:
    """Result path == exception path == the shared mapping.

    All three, not just the two: ``get_status_for_error`` is the table both
    are supposed to read, so a path that agrees with the other path but not
    with the table is still wrong.
    """
    exc = error_type("boom")

    from_result = _status_from_result_path(exc)
    from_exception = await _status_from_exception_path(exc)
    from_table = get_status_for_error(exc)

    assert from_result == from_exception, (
        f"{error_type.__name__}: Result-return path says {from_result}, "
        f"raised path says {from_exception}"
    )
    assert from_result == from_table


@pytest.mark.asyncio
async def test_custom_mapping_applies_to_the_result_path_only() -> None:
    """The one documented divergence, pinned in place.

    A custom domain error with a registered 402 answers 402 when *returned* and
    falls back to its contract base (400 for ``DomainError``) when *raised*.
    Stated in `DefaultExceptionFilter`'s docstring; nothing tested it, so
    "documented" and "true" were the same claim on trust.
    """

    class InsufficientFundsError(DomainError):
        """Application-specific, not part of the contract table."""

    mapper = ResultResponseMapper()
    mapper.register(InsufficientFundsError, 402)
    exc = InsufficientFundsError("balance too low")

    assert mapper.to_response(Err(exc)).status_code == 402
    assert await _status_from_exception_path(exc) == 400


@pytest.mark.asyncio
async def test_unregistered_custom_error_agrees_on_both_paths() -> None:
    """Without a custom mapping there is no divergence to have."""

    class CustomDomainFailureError(DomainError):
        """No ``register`` call for this one."""

    exc = CustomDomainFailureError("nope")

    assert _status_from_result_path(exc) == await _status_from_exception_path(exc)


@pytest.mark.parametrize("error_type", BUILTIN_ERRORS, ids=lambda t: t.__name__)
def test_shared_table_is_the_only_source(error_type: type[Exception]) -> None:
    """The table resolves every built-in family to its documented status.

    Guards the table itself: if a family fell out of it, both paths would
    silently inherit the fallback and the agreement test above would still
    pass while every error of that family answered 500. A *non-domain* error
    answering 500 is the documented behaviour, not a gap -- the client/server
    fault split is the point of the table.
    """
    status: Any = get_status_for_error(error_type("boom"))
    assert isinstance(status, int)
    # Domain faults are 4xx; anything else is a server fault, which is the
    # table's deliberate split rather than an absence of a mapping.
    expected = (
        400 <= status <= 499 if issubclass(error_type, DomainError) else status == 500
    )
    assert expected, f"{error_type.__name__} mapped to {status}"
