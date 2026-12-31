"""Pure comparison keys; the original paths remain the approved I/O paths."""
from __future__ import annotations

import unicodedata


def path_key(path: str | None, *, case_sensitive: bool | None) -> str | None:
    """Fold canonical case aliases only when a location proves insensitivity."""
    if path is None or case_sensitive is not False:
        return path
    return unicodedata.normalize("NFC", path).casefold()


def protection_key(path: str | None, *, case_sensitive: bool | None) -> str | None:
    """Protect canonical aliases even on case-sensitive, normalizing volumes.

    This conservative key may stop an overwrite. Never use it to infer that
    two source files are interchangeable or that a COPY has been completed.
    """
    if path is None:
        return None
    normalized = unicodedata.normalize("NFC", path)
    return normalized if case_sensitive is not False else normalized.casefold()
