"""Library_Service: one import point for adding, registering, renaming and deleting manga."""
from services.file_registration import (
    is_ebook_file,
    parse_volume_label,
    refresh_file_states,
    register_files,
)
from services.library_add import add_manga, bulk_add_status, enqueue_bulk_add
from services.library_common import (
    default_folder_name,
    display_title,
    group_chapters,
    is_converted_format,
    manga_folder,
    save_main_cover,
    target_format,
    volume_sort_key,
)
from services.library_manage import (
    apply_rename,
    delete_manga,
    delete_volume_file,
    set_custom_title,
    set_format_override,
    unique_folder_name,
)

__all__ = [
    "add_manga",
    "apply_rename",
    "bulk_add_status",
    "default_folder_name",
    "delete_manga",
    "delete_volume_file",
    "display_title",
    "enqueue_bulk_add",
    "group_chapters",
    "is_converted_format",
    "is_ebook_file",
    "manga_folder",
    "parse_volume_label",
    "refresh_file_states",
    "register_files",
    "save_main_cover",
    "set_custom_title",
    "set_format_override",
    "target_format",
    "unique_folder_name",
    "volume_sort_key",
]
