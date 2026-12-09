"""Refresh-token rotation seam for :class:`~quadkit.auth.authn.jwt.JWTTokenManager`.

This module is an internal implementation detail; import
:class:`~quadkit.auth.authn.jwt.JWTTokenManager` directly.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

import jwt

from quadkit.auth.authn._jwt_revocation import _JWTRevocationMixin
from quadkit.auth.models import AuthToken
from quadkit.auth.models.user import User
from quadkit.contracts.auth.exceptions import TokenError as ContractsTokenError

if TYPE_CHECKING:
    from quadkit.auth.types import TokenPair
    from quadkit.contracts.auth.token import VerifiedToken
    from quadkit.logging import LoggerProtocol as Logger
    from quadkit.result import Result


class _JWTRefreshMixin(_JWTRevocationMixin):
    """Mixin providing refresh-token rotation for :class:`JWTTokenManager`.

    Extends the revocation seam (which itself extends verification), so
    refresh flows reuse verification, hook emission, and blacklist
    plumbing. All public attributes referenced here are initialised by
    ``JWTTokenManager.__init__``; they are declared below as class-level
    annotations solely to satisfy static type checkers.
    """

    # ── Attributes set by JWTTokenManager.__init__ ───────────────────────────
    logger: Logger

    def create_token_pair(  # pragma: no cover
        self,
        user: User,
        additional_claims: dict[str, Any] | None = None,
        binding_context: dict[str, str] | None = None,
    ) -> AuthToken:
        """Create token pair — provided by _JWTCreationMixin."""
        raise NotImplementedError

    async def refresh_token(
        self, refresh_token: str
    ) -> Result[AuthToken, ContractsTokenError]:
        """Refresh an access token using a refresh token.

        Delegates to :meth:`refresh_access_token`.  Satisfies the updated
        ``TokenManagerProtocol`` protocol from ``quadkit.contracts.auth.token``.

        Args:
            refresh_token: The refresh token string.

        Returns:
            ``Ok(AuthToken)`` if the refresh token is valid, or
            ``Err(TokenError)`` for expected domain failures
            (expired, blacklisted, invalid).
        """
        from quadkit.auth.exceptions import (
            BlacklistedTokenError,
            TokenBlacklistedError,
        )
        from quadkit.auth.exceptions import TokenError as AuthTokenError
        from quadkit.result import Err, Ok

        try:
            return Ok(await self.refresh_access_token(refresh_token))
        except BlacklistedTokenError as e:
            return Err(TokenBlacklistedError(str(e)))
        except AuthTokenError as e:
            return Err(ContractsTokenError(str(e)))

    async def refresh_with_rotation(
        self, refresh_token: str
    ) -> Result[TokenPair, ContractsTokenError]:
        """Rotate a refresh token and return a new access + refresh token pair.

        Implements one-time-use refresh token rotation (RTR).  The incoming
        refresh token is verified, immediately blacklisted, and a fresh token
        pair is issued. A token already blacklisted at verification triggers
        a best-effort account-wide revocation; an atomic-claim race loser is
        denied without that additional revocation.

        Args:
            refresh_token: The current refresh token JWT string to exchange.

        Returns:
            ``Ok(TokenPair)`` with fresh ``access`` and ``refresh`` tokens on
            success, or ``Err(ContractsTokenError)`` for any expected domain
            failure (expired, invalid signature, already revoked).

        Raises:
            RuntimeError: On cache / infrastructure failures.
            OSError: On network-level failures.
            ConnectionError: On connection failures.
        """
        from quadkit.auth.exceptions import (
            BlacklistedTokenError,
            TokenBlacklistedError,
        )
        from quadkit.auth.exceptions import TokenError as AuthTokenError
        from quadkit.auth.types import TokenPair
        from quadkit.result import Err, Ok

        try:
            auth_token = await self.refresh_access_token(refresh_token)
            return Ok(
                TokenPair(
                    access=auth_token.token,
                    refresh=auth_token.refresh_token or "",
                )
            )
        except BlacklistedTokenError as e:
            return Err(TokenBlacklistedError(str(e)))
        except AuthTokenError as e:
            return Err(ContractsTokenError(str(e)))

    async def refresh_access_token(
        self,
        refresh_token: str,
        *,
        resolve_user: Callable[[str], Awaitable[User | None]] | None = None,
    ) -> AuthToken:
        """Create new access token from refresh token with rotation.

        The used refresh token is consumed before a replacement is issued.
        Cross-process single-winner semantics require a blacklist backend with
        AtomicTokenClaimProtocol. Legacy backends still use verify then revoke;
        they do not gain distributed atomicity from this method.

        When a trusted ``resolve_user`` is supplied, the verified subject is
        resolved after the refresh token is consumed; missing, inactive, or
        mismatched identities are refused and new claims come from the current
        user, not stale token claims. This check is not atomic with the identity
        store. Without a resolver this low-level API is stateless and cannot
        enforce account lifecycle; use AuthenticationService for managed users.

        If verification finds a blacklisted refresh token, account-wide
        revocation is attempted on a best-effort basis. An atomic-claim race
        loser is denied but does not attempt account-wide revocation. Revocation
        failures never turn denial into success. This is not family-scoped
        refresh lineage or a browser-session recovery protocol.

        Raises:
            TokenBlacklistedError: If token reuse is detected (domain failure).
            TokenError: For other domain failures (expired, invalid).
            RuntimeError: On infrastructure failures (cache, network).
        """
        from quadkit.auth.exceptions import (
            BlacklistedTokenError,
            TokenBlacklistedError,
        )
        from quadkit.auth.exceptions import TokenError as AuthTokenError

        result = await self.verify_token(refresh_token, "refresh")
        if result.is_err():
            error = result.unwrap_err()
            if isinstance(error, TokenBlacklistedError):
                # verify_token reached the blacklist only after validating the
                # signature, type, expiry and audience of this exact token.
                # A blacklisted token may also reflect an account-wide sentinel,
                # not necessarily reuse; revocation is best-effort in either case.
                try:
                    unverified_payload = jwt.decode(
                        refresh_token, options={"verify_signature": False}
                    )
                    user_id = unverified_payload.get("sub")
                    if user_id:
                        self.logger.warning(
                            "Refresh token reuse detected for user %s. Revoking all sessions.",
                            user_id,
                        )
                        revoked = await self.logout_all_user_tokens(user_id)
                        if revoked.is_err():
                            raise RuntimeError("User token revocation failed")
                except Exception:  # noqa: BLE001 — revocation is best-effort; the BlacklistedTokenError below must still be raised
                    self.logger.error(
                        "Failed to revoke user tokens after reuse detection",
                    )
                raise BlacklistedTokenError(
                    "Refresh token reuse detected; refresh denied.",
                ) from None
            # Other domain errors (expired, invalid)
            raise AuthTokenError(str(error)) from error

        verified = result.unwrap()

        # A durable backend can make verify/consume races single-winner across
        # processes. Legacy cache backends retain their existing rotation path,
        # but a failed revocation must never mint replacement credentials.
        claimed = await self._blacklist_mgr.claim_verified_refresh(
            refresh_token, verified.expires_at.timestamp()
        )
        if claimed is False:
            raise BlacklistedTokenError("Refresh token already consumed")
        if claimed is None:
            revoked = await self.logout(refresh_token)
            if revoked.is_err():
                raise AuthTokenError("Refresh token revocation failed")

        if resolve_user is not None:
            # Consumed first: an inactive/deleted identity cannot later reuse the
            # same refresh token merely because the account is reactivated.
            # Store errors propagate; no credentials are minted on lookup failure.
            if not verified.user_id:
                raise AuthTokenError("Refresh identity unavailable or inactive")
            user = await resolve_user(verified.user_id)
            # None always failed the identity match below (verified.user_id
            # is non-empty here); the explicit check just names it and
            # narrows the type for create_token_pair.
            if user is None:
                raise AuthTokenError("Refresh identity unavailable or inactive")
            if (
                getattr(user, "user_id", None) != verified.user_id
                or getattr(user, "is_active", None) is not True
            ):
                raise AuthTokenError("Refresh identity unavailable or inactive")
        else:
            # Legacy low-level stateless path. It has no live identity check.
            user = User(
                user_id=verified.user_id,
                name=verified.name,
                email=verified.email,
                roles=verified.roles,
                permissions=verified.permissions,
            )

        # The token can expire while a blacklist write or identity lookup is in
        # progress. Do not issue a replacement after its verified expiry.
        from quadkit.primitives import clock as ambient_clock

        if ambient_clock.now() >= verified.expires_at:
            raise AuthTokenError("Refresh token expired during exchange")

        from quadkit.auth.hooks import AuthTokenRefreshedHook

        token_pair = self.create_token_pair(user)
        await self._emit_action(
            "token.refreshed",
            AuthTokenRefreshedHook(user_id=verified.user_id, token_type="access"),  # noqa: S106  # token KIND string, not a credential
        )
        return token_pair

    async def get_user_from_token(
        self, token: str
    ) -> Result[VerifiedToken, ContractsTokenError]:
        """Extract user information from access token.

        Returns:
            ``Ok(VerifiedToken)`` if the token is a valid access token, or
            ``Err(TokenError)`` for expected domain failures.
        """
        return await self.verify_token(token, "access")
