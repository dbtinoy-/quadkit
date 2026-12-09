"""Private atomic-publication helpers shared by quadkit packages.

This module is not public API and may change or move at any time.

``os.replace`` is atomic on POSIX. On Windows the destination may be held
open without delete-sharing — by real-time AV scanners, indexers, or a
concurrent reader — and the call raises ``PermissionError`` even though the
rename itself is valid. A brief bounded retry covers that transient window;
a persistent failure re-raises unchanged after at most ``attempts`` tries.
"""

from __future__ import annotations

from pathlib import Path
import time

__all__ = ["replace_with_retry"]

_DEFAULT_ATTEMPTS = 10
_DEFAULT_DELAY_SECONDS = 0.025


def replace_with_retry(
    source: str | Path,
    target: str | Path,
    *,
    attempts: int = _DEFAULT_ATTEMPTS,
    delay_seconds: float = _DEFAULT_DELAY_SECONDS,
) -> Path:
    """``os.replace`` with a bounded retry on transient ``PermissionError``.

    Args:
        source: Existing file to move.
        target: Destination path (replaced atomically where the OS supports it).
        attempts: Total tries before re-raising (minimum 1).
        delay_seconds: Sleep between tries. Worst-case added latency is
            ``(attempts - 1) * delay_seconds`` (~0.22s by default).

    Returns:
        The destination path on success.

    Raises:
        PermissionError: When the destination is still locked after all tries.
    """
    if attempts < 1:
        raise ValueError("attempts must be >= 1")
    target_path = Path(target)
    for attempt in range(1, attempts + 1):
        try:
            Path(source).replace(target_path)
            return target_path
        except PermissionError:
            if attempt >= attempts:
                raise
            time.sleep(delay_seconds)
    raise PermissionError("unreachable: attempts is >= 1")  # pragma: no cover - RET503
