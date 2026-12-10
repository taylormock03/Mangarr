"""Input_Validator: pure validation for every untrusted value before it reaches a service."""
import re
import unicodedata
from urllib.parse import urlsplit

USERNAME_MIN = 3
USERNAME_MAX = 32
PASSWORD_MIN_CHARS = 8
# bcrypt ignores everything past 72 bytes, so longer passwords would give a false sense of strength.
PASSWORD_MAX_BYTES = 72
EMAIL_MAX = 254
SEARCH_QUERY_MAX = 200
CUSTOM_TITLE_MAX = 200
SAFE_NAME_MAX = 150
WEB_WORKERS_MIN, WEB_WORKERS_MAX = 1, 8
WORKER_NICE_MIN, WORKER_NICE_MAX = 0, 19

STATUSES = ("ongoing", "completed", "hiatus", "cancelled")
MANGADEX_HOST = "mangadex.org"

# Explicit ASCII classes: \w and \d would also admit non-ASCII letters and digits.
_USERNAME_RE = re.compile(r"[A-Za-z0-9_.\-]+")
_UUID_PATTERN = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
_UUID_RE = re.compile(_UUID_PATTERN)
_EMAIL_RE = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
_WHOLE_NUMBER_RE = re.compile(r"[0-9]+")
_UNSAFE_NAME_CHARS = set('/\\:*?"<>|')


class ValidationError(ValueError):
    """A submitted value broke its rule; `field` names the input so the form can show the error."""

    def __init__(self, field: str, message: str) -> None:
        super().__init__(message)
        self.field = field
        self.message = message


def is_uuid(value: object) -> bool:
    # fullmatch, not match with $, so a trailing newline cannot slip through.
    return isinstance(value, str) and _UUID_RE.fullmatch(value) is not None


def validate_username(raw: str) -> str:
    if not (USERNAME_MIN <= len(raw) <= USERNAME_MAX) or not _USERNAME_RE.fullmatch(raw):
        raise ValidationError(
            "username",
            f"Username must be {USERNAME_MIN} to {USERNAME_MAX} characters using only "
            "letters, digits, underscore, full stop and hyphen.",
        )
    return raw


def validate_password(raw: str) -> str:
    if len(raw) < PASSWORD_MIN_CHARS or len(raw.encode("utf-8")) > PASSWORD_MAX_BYTES:
        raise ValidationError(
            "password",
            f"Password must be at least {PASSWORD_MIN_CHARS} characters and at most "
            f"{PASSWORD_MAX_BYTES} bytes long.",
        )
    return raw


def validate_email(raw: str | None) -> str | None:
    """Email is optional: blank input means no email address."""
    value = (raw or "").strip()
    if not value:
        return None
    if len(value) > EMAIL_MAX or not _EMAIL_RE.fullmatch(value):
        raise ValidationError("email", "Enter a valid email address.")
    return value


def validate_search_query(raw: str) -> str:
    value = raw.strip()
    if not (1 <= len(value) <= SEARCH_QUERY_MAX):
        raise ValidationError(
            "query", f"Search query must be 1 to {SEARCH_QUERY_MAX} characters."
        )
    return value


def validate_mangadex_ref(raw: str) -> str:
    """Return the lower-case MangaDex_ID from a bare UUID or a mangadex.org URL."""
    value = raw.strip()
    if is_uuid(value):
        return value.lower()
    error = ValidationError(
        "ref", "Enter a MangaDex ID or a mangadex.org link that contains one."
    )
    try:
        parts = urlsplit(value)
        host = parts.hostname
    except ValueError:
        raise error from None
    if parts.scheme.lower() not in ("http", "https") or host != MANGADEX_HOST:
        raise error
    for segment in parts.path.split("/"):
        if is_uuid(segment):
            return segment.lower()
    raise error


def validate_tags(values: list[str], offered: set[str]) -> list[str]:
    for value in values:
        if value not in offered:
            raise ValidationError("tags", f"Unknown tag filter: {value}")
    return list(values)


def validate_status(values: list[str]) -> list[str]:
    for value in values:
        if value not in STATUSES:
            raise ValidationError("status", f"Unknown status filter: {value}")
    return list(values)


def validate_custom_title(raw: str) -> str:
    value = raw.strip()
    if not (1 <= len(value) <= CUSTOM_TITLE_MAX):
        raise ValidationError(
            "custom_title", f"Custom title must be 1 to {CUSTOM_TITLE_MAX} characters."
        )
    return value


def _validate_whole_number(raw: str, name: str, low: int, high: int) -> int:
    value = raw.strip()
    if _WHOLE_NUMBER_RE.fullmatch(value) and low <= int(value) <= high:
        return int(value)
    raise ValidationError(name, f"{name} must be a whole number from {low} to {high}.")


def validate_web_workers(raw: str) -> int:
    return _validate_whole_number(raw, "MANGARR_WEB_WORKERS", WEB_WORKERS_MIN, WEB_WORKERS_MAX)


def validate_worker_nice(raw: str) -> int:
    return _validate_whole_number(raw, "MANGARR_WORKER_NICE", WORKER_NICE_MIN, WORKER_NICE_MAX)


def safe_name(display_title: str) -> str:
    """Derive a file or folder name from untrusted title text."""
    kept = "".join(
        ch
        for ch in display_title
        if ch not in _UNSAFE_NAME_CHARS and unicodedata.category(ch) != "Cc"
    )
    # Strip again after truncating so the cut cannot leave a trailing dot or space.
    return kept.strip(". ")[:SAFE_NAME_MAX].strip(". ")
