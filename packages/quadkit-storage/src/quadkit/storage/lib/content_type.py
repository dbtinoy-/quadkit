"""Content type detection utilities for Quadkit Storage.

Functions here detect MIME types from file paths (via extension) or raw byte
data (via ``python-magic``).  The byte-data path degrades gracefully when
``python-magic`` / ``libmagic`` is unavailable, emitting a single
:class:`ImportWarning` so operators know they can install the optional
dependency to get accurate byte-level MIME detection.
"""

from __future__ import annotations

import mimetypes
import warnings


def get_content_type(file_path: str) -> str:
    """Detect the MIME type for *file_path* using its extension.

    Args:
        file_path: Path or filename whose extension drives MIME detection.

    Returns:
        MIME type string, e.g. ``"image/png"``.  Falls back to
        ``"application/octet-stream"`` when the extension is unknown.
    """
    content_type, _ = mimetypes.guess_type(file_path)
    return content_type or "application/octet-stream"


def get_content_type_from_data(data: bytes) -> str:
    """Detect the MIME type from raw byte *data* using ``python-magic``.

    Requires the optional ``python-magic`` package (which in turn requires the
    system ``libmagic`` shared library).  When unavailable the function falls
    back to ``"application/octet-stream"`` and emits a single
    :class:`ImportWarning` to indicate that more accurate detection is possible.

    Args:
        data: Raw bytes to inspect (the first few kilobytes are sufficient).

    Returns:
        MIME type string detected from the byte signature, or
        ``"application/octet-stream"`` when ``python-magic`` is not installed.
    """
    try:
        import magic

        return str(magic.from_buffer(data, mime=True))
    except (ImportError, NameError, OSError) as exc:
        # Three distinct ways this degrades, all of which must land here:
        #   * ImportError  -- python-magic is not installed at all;
        #   * OSError      -- the package is installed but libmagic.so is not;
        #   * NameError    -- python-magic imported but libmagic failed to load,
        #                     so ``Magic.__init__`` references an undefined
        #                     ``MAGIC_NONE`` and raises NameError.
        # Only ImportError was caught, so the third case crashed with a
        # NameError from inside a third-party module -- which then surfaced as
        # a generic "Upload failed" on every upload. The function's whole point
        # is to degrade, so it degrades.
        warnings.warn(
            "Byte-level MIME detection is unavailable "
            f"({type(exc).__name__}: {exc}); falling back to "
            "'application/octet-stream'. Install python-magic and libmagic "
            "for accurate detection.",
            ImportWarning,
            stacklevel=2,
        )
        return "application/octet-stream"


def content_type_matches(sniffed: str, declared: str) -> bool:
    """Return ``True`` when a sniffed MIME type is consistent with a declared one.

    Browsers and clients routinely mislabel uploads, and a mismatch between
    what a caller *says* a file is and what its bytes *are* is the mechanism
    behind content-type confusion: a ``text/html`` payload declared as
    ``image/png`` gets stored, served back with an image content type, and
    interpreted as HTML by a browser that sniffs.

    The comparison ignores parameters (``text/plain; charset=utf-8``) and
    treats the two wildcards the storage config already understands:

    * ``*/*`` matches anything, on either side.
    * ``image/*`` matches ``image/png``, on either side.

    It is deliberately *not* strict about the top-level type being
    interchangeable: ``image/png`` and ``application/octet-stream`` are treated
    as compatible only when one side is a wildcard, because
    ``application/octet-stream`` is what the sniffer returns when it cannot
    identify the bytes at all -- refusing that would reject legitimate uploads
    of formats libmagic does not know.

    Args:
        sniffed: MIME type detected from the bytes.
        declared: MIME type the caller supplied or that was guessed from the
            filename.

    Returns:
        ``True`` when the two are consistent.
    """
    left = sniffed.split(";", 1)[0].strip().lower()
    right = declared.split(";", 1)[0].strip().lower()
    if not left or not right:
        return False
    if left == right or left in {"*/*", right} or right == "*/*":
        return True
    # ``application/octet-stream`` means "unidentified", not "different".
    if left == "application/octet-stream" or right == "application/octet-stream":
        return True
    left_type, _, _ = left.partition("/")
    right_type, _, _ = right.partition("/")
    return left_type == right_type


def matches_any(mime: str, allowed: list[str] | tuple[str, ...]) -> bool:
    """Return ``True`` when *mime* is permitted by the *allowed* list.

    An empty ``allowed`` list permits nothing -- the storage config documents
    ``[]`` as "blocks ALL uploads", and a permissive reading of "no rules means
    no restrictions" would silently invert a deliberately closed default.

    Args:
        mime: MIME type to test.
        allowed: Permitted MIME types; entries may be exact, ``type/*`` or
            ``*/*``.

    Returns:
        ``True`` when the type is allowed.
    """
    return any(content_type_matches(mime, entry) for entry in allowed)
