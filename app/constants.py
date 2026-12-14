"""Names and route paths shared across routers and templates.

Paths use FastAPI's ``{param}`` syntax, so the same string works in a route
decorator and with ``str.format`` when building a link.
"""

SESSION_COOKIE_NAME = "mangarr_session"

CSRF_HEADER_NAME = "X-CSRF-Token"
CSRF_FORM_FIELD = "csrf_token"
# Holds the CSRF_Token of the sign-in and setup forms, which are submitted before any Session exists.
PRE_SESSION_COOKIE_NAME = "mangarr_pre_session"

SEARCH = "/search"

LIBRARY_ADD = "/library/add"
LIBRARY_BULK_ADD = "/library/bulk-add"
LIBRARY_BULK_ADD_STATUS = "/library/bulk-add/{batch_id}"

# The scope (one, missing, all, convert) and an optional volume label travel as form fields.
DOWNLOAD_ENQUEUE = "/downloads/manga/{manga_id}"
DOWNLOAD_CANCEL = "/downloads/jobs/{job_id}/cancel"
DOWNLOAD_RETRY = "/downloads/jobs/{job_id}/retry"

ACTIVITY = "/activity"

CHECK_NOW_LIBRARY = "/checks/now"
CHECK_NOW_MANGA = "/checks/now/{manga_id}"

MANGA_DETAIL = "/manga/{manga_id}"
MANGA_VOLUME_FILE = "/manga/{manga_id}/volumes/{volume_id}/file"
# A copy of the volume file in the signed-in user's preferred format, made by the Background_Worker.
MANGA_VOLUME_DEVICE_COPY = "/manga/{manga_id}/volumes/{volume_id}/device-copy"
MANGA_VOLUME_DEVICE_COPY_FILE = MANGA_VOLUME_DEVICE_COPY + "/file"

MANAGE_DELETE_MANGA = "/manage/manga/{manga_id}/delete"
MANAGE_CUSTOM_TITLE = "/manage/manga/{manga_id}/custom-title"
MANAGE_FORMAT_OVERRIDE = "/manage/manga/{manga_id}/format-override"
MANAGE_DELETE_VOLUME_FILE = "/manage/volumes/{volume_id}/delete-file"

SETTINGS = "/settings"

IMPORT = "/import"

BACKUPS = "/backups"

TASKS = "/tasks"

USERS = "/users"

PROFILE = "/profile"

HEALTH = "/health"
