"""Log file settings shared by the settings page and every process that writes logs."""

# Standard library only: the Supervisor imports this before anything else is loaded.

LOG_LEVELS = ("error", "warning", "info", "verbose")
LOG_LEVEL_LABELS = {
    "error": "Errors",
    "warning": "Warnings",
    "info": "Info",
    "verbose": "Verbose (debug, includes the downloader's output)",
}
DEFAULT_LOG_LEVEL = "info"

DEFAULT_LOG_MAX_SIZE_MB = 4
LOG_MAX_SIZE_MB_MIN, LOG_MAX_SIZE_MB_MAX = 1, 1024

# Counts the file being written as well as the rotated ones.
DEFAULT_LOG_FILE_COUNT = 5
LOG_FILE_COUNT_MIN, LOG_FILE_COUNT_MAX = 1, 50
