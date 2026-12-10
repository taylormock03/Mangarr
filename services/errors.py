"""Typed errors raised by services and mapped to HTTP responses by the Web_App."""

from __future__ import annotations


class MangaDexError(Exception):
    """Base for MangaDex_Client failures, so routers can show one "unavailable" message."""


class MangaDexTimeoutError(MangaDexError):
    """No complete MangaDex response arrived within the request timeout."""


class MangaDexDataError(MangaDexError):
    """A MangaDex response did not match the expected structure."""

    def __init__(self, message: str, path: str | None = None, status: int | None = None):
        super().__init__(message)
        self.path = path
        self.status = status


class MangaDexNotFoundError(MangaDexError):
    """MangaDex reports that the requested resource does not exist."""


class MangaDexUnavailableError(MangaDexError):
    """MangaDex could not be reached or kept failing after the allowed retries."""


class NotFoundError(Exception):
    """A requested local record does not exist."""


class ConflictError(Exception):
    """The operation clashes with existing data, such as a duplicate MangaDex_ID."""

    def __init__(self, message: str, existing_id: int | None = None):
        super().__init__(message)
        # Lets the caller link to the record that already exists.
        self.existing_id = existing_id


class DownloadError(Exception):
    """The Downloader failed or timed out."""


class ConversionError(Exception):
    """The Converter failed or timed out."""


class DatabaseBusyError(Exception):
    """A write still found the database locked after the busy timeout and retries."""


class StartupError(Exception):
    """A process cannot start safely; the message names the cause."""
