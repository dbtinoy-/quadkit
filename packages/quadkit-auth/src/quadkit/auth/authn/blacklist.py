"""JWT token blacklist management.

Provides :class:`JWTBlacklist` for revoking individual tokens and all tokens
for a user. Supports both in-process (fallback) and cache-backed storage.

Key schema:
- Individual token: ``jwt:blacklist:{sha256_hex}``
- User-level block:  ``jwt:blacklist:user:{user_id}``
"""

from __future__ import annotations

import hashlib
import inspect
import math
from typing import TYPE_CHECKING, Any

import jwt

from quadkit.logging import get_logger
from quadkit.primitives import clock as ambient_clock

if TYPE_CHECKING:
    from quadkit.contracts.audit import AuditLoggerProtocol
    from quadkit.contracts.auth.exceptions import TokenError as ContractsTokenError
    from quadkit.contracts.infra.cache import CacheBackendProtocol
    from quadkit.result import Result

__all__ = ["JWTBlacklist"]

def _issued_at_or_before(issued_at: object, revoked_at: object) -> bool:
    """Return whether a token issued at *issued_at* was revoked at *revoked_at*.

    Revocation marks an instant; a token is revoked when it was minted before
    it. Comparing instants rather than testing for the presence of a sentinel
    is what lets a user obtain a working token again right after a password
    change, instead of being locked out for the rest of the token lifetime.

    Args:
        issued_at: The token's precise issue time, in seconds since the epoch.
            Callers pass the private ``_iatf`` claim when the token carries it
            (see :meth:`_token_issue_instant`) and fall back to whole-second
            ``iat`` otherwise.
        revoked_at: The revocation watermark, in seconds since the epoch.

    Returns:
        ``True`` when the token must be treated as revoked.

    Anything unreadable is treated as revoked — failing closed is the only safe
    direction for a revocation check.
    """
    try:
        issued = float(issued_at)  # type: ignore[arg-type]
        revoked = float(revoked_at)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return True
    return issued < revoked


#: Watermarks are stored as integer **milliseconds** since the epoch. The
#: revocation stores accept integers only, and a seconds value would be read
#: back as an expiry by the SQLite store; milliseconds round-trip losslessly
#: through every backend and stay well clear of that interpretation.
_MS_THRESHOLD = 100_000_000_000  # year 5138 in seconds — anything above is ms


def _revoked_at_seconds(value: object) -> float | None:
    """Normalise a stored revocation marker to seconds since the epoch.

    Markers written by this version are integer milliseconds; an entry from an
    earlier version is either a seconds instant or a seconds expiry, both of
    which fall below :data:`_MS_THRESHOLD`. An unreadable value is returned as
    ``None`` so the caller fails closed instead of comparing garbage.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or number <= 0:
        return None
    return number / 1000.0 if number > _MS_THRESHOLD else number


def _token_issue_instant(payload: dict[str, Any]) -> float | None:
    """Return a token's precise issue time, newest signal first.

    ``_iatf`` is what this library mints. ``iat`` is the RFC 7519 claim and
    is whole-second, so it can only order a token against a revocation that
    happened in a *different* second. A token with neither is unverifiable for
    revocation purposes and the caller fails closed.
    """
    precise = payload.get("_iatf")
    if isinstance(precise, (int, float)) and not isinstance(precise, bool):
        return float(precise)
    coarse = payload.get("iat")
    if isinstance(coarse, (int, float)) and not isinstance(coarse, bool):
        # A legacy token: treat it as issued at the end of its second, so the
        # comparison neither invents an age it does not have nor rejects a
        # session established in the revocation second.
        return float(math.floor(coarse)) + 1.0
    return None


logger = get_logger(__name__)


class JWTBlacklist:
    """Hash-based JWT blacklist supporting both cache and in-process storage.

    When a :class:`~quadkit.contracts.cache.CacheBackendProtocol` is provided,
    revocation entries are persisted with a TTL derived from the token's own
    expiry time.  Without a cache the in-process ``_blacklist`` set is used as
    a fallback (entries are lost on process restart).

    Args:
        cache: Optional cache backend for distributed blacklist storage.
        algorithm: JWT signing algorithm string (used in audit entries).
        current_key_id: Callable that returns the active signing key ID.
        access_expiration_hours: Access token lifetime in hours.
        refresh_expiration_days: Refresh token lifetime in days.
        audit_logger: Optional audit logger for revocation events.
    """

    def __init__(
        self,
        cache: CacheBackendProtocol | None,
        algorithm: str,
        current_key_id_fn: Any,
        access_expiration_hours: float,
        refresh_expiration_days: float,
        audit_logger: AuditLoggerProtocol | None = None,
        cache_resolver: Any = None,
    ) -> None:
        self._cache = cache
        self._algorithm = algorithm
        self._current_key_id_fn = current_key_id_fn
        self._access_expiration_hours = access_expiration_hours
        self._refresh_expiration_days = refresh_expiration_days
        self._audit_logger = audit_logger
        self._fallback: set[str] = set()
        self._fallback_users: dict[str, int] = {}
        # Optional late-binding source for the cache when none was supplied
        # at construction (DI ordering: auth boots before cache providers).
        self._cache_resolver: Any = cache_resolver

    def attach_cache(self, cache: Any) -> None:
        """Attach an explicit cache backend immediately."""
        """Attach a cache backend after construction.

        Lets DI providers supply the application cache during ``boot()``
        when it was not available at construction time, enabling
        cache-backed revocation without rebuilding the token manager.

        Args:
            cache: Cache backend implementing the blacklist operations used
                here (``exists``/``set`` semantics of CacheBackendProtocol).
        """
        self._cache = cache

    def attach_cache_resolver(self, resolver: Any) -> None:
        """Attach a deferred cache source invoked on first revocation use.

        Ordering-proof alternative to :meth:`attach_cache`: providers that
        boot before the cache layer can hand over a zero-arg callable
        returning the backend (or ``None``) once it exists.

        Args:
            resolver: Zero-argument callable returning a cache backend or
                ``None``.
        """
        self._cache_resolver = resolver

    async def _effective_cache(self) -> Any:
        """Return the cache backend, resolving lazily when configured.

        Delegates to the attached resolver with
        ``CacheBackendProtocol`` on first use, caching the result.
        """
        if self._cache is not None:
            return self._cache
        if self._cache_resolver is None:
            return None
        try:
            resolved = self._call_resolver()
            if inspect.isawaitable(resolved):
                resolved = await resolved
        except Exception as exc:  # noqa: BLE001 — resolution failure must not fall back
            # An absent optional backend is different from a configured backend
            # failing to resolve. Do not silently accept tokens or report a
            # successful process-local revocation when the resolver fails.
            raise RuntimeError("Blacklist cache resolution failed") from exc
        if resolved is None:
            # Not registered yet (DI ordering). Ask again next time rather
            # than pinning ``None`` for the life of the process.
            return None
        self._cache = resolved
        return self._cache

    def _call_resolver(self) -> Any:
        """Invoke the attached resolver with the signature it was given.

        :meth:`attach_cache_resolver` documents a **zero-argument**
        callable; an earlier revision of this method called it with
        ``CacheBackendProtocol`` as a positional argument, so the
        provider-supplied lambda raised ``TypeError`` on every request and
        revocation silently stayed in the per-process fallback set. Both
        shapes are accepted so an application that already passed a
        one-argument resolver keeps working.
        """
        resolver = self._cache_resolver
        try:
            params = inspect.signature(resolver).parameters
        except (TypeError, ValueError):
            return resolver()
        if any(
            p.default is inspect.Parameter.empty
            and p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)
            for p in params.values()
        ):
            from quadkit.contracts.infra.cache import CacheBackendProtocol

            return resolver(CacheBackendProtocol)
        return resolver()

    @staticmethod
    def _flag(result: Any) -> bool:
        """Normalise a cache operation to a plain boolean.

        Backends return ``Result[bool, CacheError]``; some compatible
        backends return a plain bool. An error or malformed result must not
        be mistaken for an absent revocation. The caller fails closed.
        """
        unwrap = getattr(result, "unwrap", None)
        value = unwrap() if callable(unwrap) else result
        if type(value) is not bool:
            raise ValueError("Invalid blacklist cache response")
        return value

    @staticmethod
    def _value(result: Any) -> Any:
        """Normalise a cache **read** to its stored value.

        ``CacheBackendProtocol.get`` returns ``Result[Any | None, CacheError]``;
        compatible backends (and the stubs in tests) may return the bare value.
        An error result propagates so :meth:`is_blacklisted` fails closed
        rather than reading a failed lookup as "no revocation".
        """
        unwrap = getattr(result, "unwrap", None)
        if not callable(unwrap):
            return result
        is_err = getattr(result, "is_err", None)
        if callable(is_err) and is_err():
            # Error *and* absence are both ``unwrap()``-able in some Result
            # implementations; a failed lookup must never look like "clean".
            get_err = getattr(result, "unwrap_err", None)
            raise ValueError(
                f"Blacklist cache read failed: {type(get_err()).__name__ if callable(get_err) else 'unknown'}"
            )
        return unwrap()

    @staticmethod
    def _written(result: Any) -> bool:
        """Normalise a cache **write** to a plain boolean.

        ``CacheBackendProtocol.set`` returns ``Ok(None)`` on success —
        there is no payload to unwrap — so :meth:`_flag` (which exists for
        ``exists``/``get`` and reads the *inner* value) reported every
        successful write as a failure the moment a real backend was
        attached: the key was set, the token was revoked, and the caller
        still got ``Err("Token revocation failed")``. Found by qk-erp:
        ``POST /logout`` answered 401 for a logout that had worked.
        """
        if result is None:
            return False
        is_ok = getattr(result, "is_ok", None)
        if callable(is_ok):
            return bool(is_ok())
        return bool(result)

    # ── Public API ────────────────────────────────────────────────────────

    async def claim_verified_refresh(
        self, token: str, expires_at: float
    ) -> bool | None:
        """Use an explicitly supported atomic backend, or report no capability.

        Call only after signature/type/audience verification. None preserves the
        legacy backend path; it is not evidence of cross-process rotation safety.
        """
        from quadkit.contracts.auth.token import AtomicTokenClaimProtocol

        cache = await self._effective_cache()
        if not isinstance(cache, AtomicTokenClaimProtocol):
            return None
        ttl = expires_at - ambient_clock.timestamp()
        if ttl <= 0:
            return False
        key = "jwt:blacklist:" + hashlib.sha256(token.encode()).hexdigest()
        result = await cache.claim_token_once(key, ttl)
        if type(result) is not bool:
            raise RuntimeError("Atomic token claim returned an invalid result")
        return result

    async def revoke(self, token: str) -> Result[None, ContractsTokenError]:
        """Add *token* to the blacklist.

        Args:
            token: The raw JWT string to revoke.

        Returns:
            ``Ok(None)`` on success or if the token is already expired.
            ``Err(TokenError)`` if the cache write fails.

        Raises:
            RuntimeError: On cache-level infrastructure failures.
            OSError: On network-level failures.
            ConnectionError: On connection failures.
        """
        from quadkit.contracts.auth.exceptions import TokenError as ContractsTokenError
        from quadkit.result import Err, Ok

        token_hash = hashlib.sha256(token.encode()).hexdigest()
        cache = await self._effective_cache()

        if cache is None:
            self._fallback.add(token_hash)
            return Ok(None)

        try:
            unverified_payload = jwt.decode(token, options={"verify_signature": False})
            exp = unverified_payload.get("exp", 0)
            now = int(ambient_clock.timestamp())
            ttl = max(0, exp - now)

            if ttl <= 0:
                return Ok(None)

            blacklist_key = f"jwt:blacklist:{token_hash}"
            success = self._written(
                await cache.set(key=blacklist_key, value="1", ttl=ttl)
            )

            if success and self._audit_logger is not None:
                from quadkit.contracts.audit import AuditEntry

                actor_id = str(unverified_payload.get("sub", "unknown"))
                await self._audit_logger.log(
                    AuditEntry(
                        action="token.revoked",
                        actor_id=actor_id,
                        resource_type="Token",
                        resource_id=token_hash[:16],
                        outcome="success",
                        metadata={
                            "algorithm": self._algorithm,
                            "key_id": self._current_key_id_fn(),
                        },
                    )
                )

            return (
                Ok(None)
                if success
                else Err(ContractsTokenError("Token revocation failed"))
            )

        except Exception as exc:  # noqa: BLE001 — log any revocation failure, then re-raise
            logger.error("token_revoke_failed", error_type=type(exc).__name__)
            raise

    async def revoke_all_for_user(
        self, user_id: str
    ) -> Result[None, ContractsTokenError]:
        """Blacklist all tokens for *user_id* by writing a user-level sentinel.

        Args:
            user_id: The subject (``sub``) claim of the tokens to revoke.

        Returns:
            ``Ok(None)`` on success. ``Err(TokenError)`` if the write fails.

        The stored value is the revocation *instant* (seconds since the
        epoch): a token is revoked when its ``iat`` claim is at or before it,
        so sessions established afterwards stay valid. ``ttl`` only bounds
        how long the marker is worth keeping — every token it could still
        apply to has expired by then.

        Without a cache backend the same watermark lives in-process and is
        lost on restart, like every other fallback entry.
        """
        from quadkit.contracts.auth.exceptions import TokenError as ContractsTokenError
        from quadkit.result import Err, Ok

        cache = await self._effective_cache()
        max_token_ttl = max(
            1,
            math.ceil(
                max(
                    self._access_expiration_hours * 3600,
                    self._refresh_expiration_days * 86400,
                )
            ),
        )
        if cache is None:
            # The value is the revocation *instant*, not how long it lasts:
            # a token is only revoked when it was issued at or before it.
            # Storing an expiry here instead made every token minted after a
            # password change unverifiable until the whole token lifetime
            # passed -- the user was locked out right after changing it.
            self._fallback_users[str(user_id)] = math.ceil(
                ambient_clock.timestamp() * 1000
            )
            return Ok(None)

        try:
            blacklist_key = f"jwt:blacklist:user:{user_id}"
            success = self._written(
                await cache.set(
                    key=blacklist_key,
                    value=math.ceil(ambient_clock.timestamp() * 1000),
                    ttl=max_token_ttl,
                )
            )
            return (
                Ok(None)
                if success
                else Err(ContractsTokenError("Failed to revoke all user tokens"))
            )
        except Exception as exc:  # noqa: BLE001 — log any revocation failure, then re-raise
            logger.error("token_revoke_all_failed", error_type=type(exc).__name__)
            raise

    async def is_blacklisted(self, token: str) -> bool:
        """Return ``True`` if *token* has been revoked.

        Checks both the individual token hash and the user-level sentinel.
        Fails closed on cache errors (returns ``True``).

        Args:
            token: The raw JWT string to check.

        Returns:
            ``True`` if the token should be rejected, ``False`` otherwise.
        """
        token_hash = hashlib.sha256(token.encode()).hexdigest()
        try:
            # A late cache attachment must not make revocations recorded in
            # this process's fallback disappear. The fallback is still local,
            # ephemeral and is not automatically copied to the shared cache.
            if token_hash in self._fallback:
                return True
            payload = jwt.decode(token, options={"verify_signature": False})
            user_id = payload.get("sub")
            issued_at = _token_issue_instant(payload)
            if user_id:
                revoked_at = _revoked_at_seconds(
                    self._fallback_users.get(str(user_id))
                )
                if revoked_at is not None:
                    # Revocation is a watermark on *issue time*: tokens minted
                    # after it are new sessions and must stay valid, or a
                    # password change locks the user out of their own account.
                    if _issued_at_or_before(issued_at, revoked_at):
                        return True
                    self._fallback_users.pop(str(user_id), None)

            cache = await self._effective_cache()
            if cache is None:
                return False
            if self._flag(await cache.exists(f"jwt:blacklist:{token_hash}")):
                return True
            if not user_id:
                return False
            user_key = f"jwt:blacklist:user:{user_id}"
            # ``exists`` first: it is the operation every backend and every
            # cache stub implements, and the overwhelmingly common answer is
            # "no revocation". Only a present marker is worth a read — and if
            # its value cannot be interpreted, the token is revoked, which is
            # the same fail-closed behaviour a bare ``exists`` check had.
            if not self._flag(await cache.exists(user_key)):
                return False
            revoked_at = _revoked_at_seconds(self._value(await cache.get(user_key)))
            if revoked_at is None:
                # A marker is present but its value is unreadable: fail closed,
                # which is what a bare existence check did before.
                return True
            return _issued_at_or_before(issued_at, revoked_at)
        except Exception as exc:  # noqa: BLE001 — fail closed: any blacklist-check failure means "treat as revoked"
            # Cache exceptions may contain sensitive backend details or keys:
            # log the class name only, never the message.
            logger.warning(
                "token_blacklist_check_failed", error_type=type(exc).__name__
            )
            return True  # Fail closed
