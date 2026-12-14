"""Manual import: the files waiting in the import folder or an upload, name matching and volume choice.

Web-safe: the Web_App lists and matches entries here, and the Background_Worker's
import handler resolves the same entries again before it moves anything.
"""
from __future__ import annotations

import math
import re
import secrets
import shutil
import time
import zipfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import BinaryIO, Iterable, Optional, Sequence

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.validators import ValidationError
from config.paths import PathLike, UnsafePathError, import_dir, import_upload_dir, safe_join
from models.models import DownloadJob, Volume
from services.errors import NotFoundError
from services.file_registration import EBOOK_EXTENSIONS
from services.library_common import NON_NUMERIC_SORT_KEY, UNKNOWN_VOLUME_LABEL, volume_sort_key

IMAGE_EXTENSIONS = frozenset({".jpg", ".jpeg", ".png", ".webp", ".gif"})

ORIGIN_FOLDER = "folder"
ORIGIN_UPLOAD = "upload"
KIND_EBOOK = "ebook"
KIND_IMAGES = "images"

UPLOAD_CHUNK_BYTES = 1024 * 1024
IMPORT_UPLOAD_RETENTION_DAYS = 7
VOLUME_SPEC_MAX = 200
# secrets.token_hex(8), so a source can never name another folder of the Data_Directory.
_TOKEN_RE = re.compile(r"[0-9a-f]{16}")
ACTIVE_JOB_STATES = ("queued", "downloading", "converting")
FILE_DOWNLOADED = "downloaded"

NO_USABLE_FILE_MESSAGE = "None of the uploaded files is an ebook or a page image."
BAD_NAME_MESSAGE = "The upload holds a file name Mangarr cannot use: {name}"
TOO_DEEP_MESSAGE = (
    "Only files at the top of an uploaded folder, or in one folder inside it, can be imported: {name}"
)
DUPLICATE_NAME_MESSAGE = "Two uploaded files have the same name: {name}"
TOO_LARGE_MESSAGE = "The upload is larger than {limit} MB, so nothing was kept."
VOLUMES_EMPTY_MESSAGE = "Enter the volume or volumes this file holds, or choose Whole manga."
VOLUMES_UNKNOWN_MESSAGE = "This manga has no volume {item}."
VOLUMES_RANGE_MESSAGE = (
    "A range runs from a lower to a higher volume number that this manga has, such as 1-3."
)
VOLUMES_TOO_LONG_MESSAGE = f"Enter at most {VOLUME_SPEC_MAX} characters of volumes."

_BRACKETS_RE = re.compile(r"\[[^\]]*\]|\([^)]*\)|\{[^}]*\}")
_NUMBER = r"\d+(?:\.\d+)?"
# The first volume or chapter marker ends the title part of names like "Blue Sky v03 c012 (2019)".
_MARKER_RE = re.compile(
    rf"(?i)(?:\b(?:vol(?:ume)?|v|ch(?:apter)?|c)\.?\s*{_NUMBER}(?:\s*-\s*{_NUMBER})?\b|#\s*{_NUMBER})"
)
_TRAILING_NUMBER_RE = re.compile(rf"\s-\s*{_NUMBER}\s*$")
_RANGE_RE = re.compile(rf"({_NUMBER})\s*-\s*({_NUMBER})")


class UploadError(ValueError):
    """An upload was refused; nothing of it was kept."""

    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


@dataclass(frozen=True)
class ImportEntry:
    """One file, or one folder of page images, waiting to be imported as one Library file."""

    source: str
    origin: str
    root: Path
    # Posix path below ``root``: "<file>", "<folder>/<file>" or "<images folder>".
    relative: str
    path: Path
    kind: str
    size: int
    modified: float
    images: tuple[Path, ...] = field(default=(), repr=False)

    @property
    def name(self) -> str:
        return PurePosixPath(self.relative).name

    @property
    def folder(self) -> Optional[str]:
        """Top-level folder the entry sits in (or is, for page images); None for a file at the top."""
        parts = PurePosixPath(self.relative).parts
        if self.kind == KIND_IMAGES:
            return parts[0]
        return parts[0] if len(parts) > 1 else None

    @property
    def suffix(self) -> str:
        return ".cbz" if self.kind == KIND_IMAGES else self.path.suffix.lower()


@dataclass(frozen=True)
class Conflicts:
    # Chosen labels with a queued or running Download_Job.
    busy: tuple[str, ...] = ()
    # (label, file name) of chosen volumes that already have a file.
    existing: tuple[tuple[str, str], ...] = ()


def _hidden(name: str) -> bool:
    return name.startswith(".")


def natural_key(name: str) -> list:
    # Strings and numbers alternate after re.split, so two keys always compare position by position.
    return [int(part) if part.isdigit() else part.casefold() for part in re.split(r"(\d+)", name)]


def _inside(root: Path, relative: str) -> Optional[Path]:
    """The path below ``root``, or None when it is a link or resolves anywhere else."""
    try:
        path = safe_join(root, relative)
    except UnsafePathError:
        return None
    # A link that stays inside the root would still list one file twice, so every link is skipped.
    return path if path == root.resolve() / relative else None


def _stat(path: Path) -> tuple[int, float]:
    info = path.stat()
    return info.st_size, info.st_mtime


def _ebook_entry(root: Path, origin: str, prefix: str, relative: str, path: Path) -> ImportEntry:
    size, modified = _stat(path)
    return ImportEntry(f"{prefix}{relative}", origin, root, relative, path, KIND_EBOOK, size, modified)


def _scan_root(root: Path, origin: str, prefix: str) -> list[ImportEntry]:
    if not root.is_dir():
        return []
    entries: list[ImportEntry] = []
    for child in sorted(root.iterdir(), key=lambda p: natural_key(p.name)):
        if _hidden(child.name):
            continue
        path = _inside(root, child.name)
        if path is None:
            continue
        if path.is_file():
            if path.suffix.lower() in EBOOK_EXTENSIONS:
                entries.append(_ebook_entry(root, origin, prefix, child.name, path))
            continue
        if not path.is_dir():
            continue
        ebooks: list[tuple[str, Path]] = []
        images: list[Path] = []
        for inner in sorted(path.iterdir(), key=lambda p: natural_key(p.name)):
            if _hidden(inner.name):
                continue
            relative = f"{child.name}/{inner.name}"
            inner_path = _inside(root, relative)
            if inner_path is None or not inner_path.is_file():
                continue
            suffix = inner_path.suffix.lower()
            if suffix in EBOOK_EXTENSIONS:
                ebooks.append((relative, inner_path))
            elif suffix in IMAGE_EXTENSIONS:
                images.append(inner_path)
        if ebooks:
            entries.extend(_ebook_entry(root, origin, prefix, rel, p) for rel, p in ebooks)
        elif images:
            entries.append(
                ImportEntry(
                    f"{prefix}{child.name}",
                    origin,
                    root,
                    child.name,
                    path,
                    KIND_IMAGES,
                    sum(image.stat().st_size for image in images),
                    path.stat().st_mtime,
                    tuple(images),
                )
            )
    return entries


def _upload_roots(data_dir: PathLike) -> list[Path]:
    base = import_upload_dir(data_dir)
    if not base.is_dir():
        return []
    roots = [p for p in base.iterdir() if _TOKEN_RE.fullmatch(p.name) and not p.is_symlink() and p.is_dir()]
    # Oldest upload first, so the list keeps its order as new uploads arrive.
    return sorted(roots, key=lambda p: (p.stat().st_mtime, p.name))


def list_entries(data_dir: PathLike) -> list[ImportEntry]:
    """Every entry of the import folder, then every entry of each upload."""
    entries = _scan_root(import_dir(data_dir), ORIGIN_FOLDER, f"{ORIGIN_FOLDER}:")
    for root in _upload_roots(data_dir):
        entries.extend(_scan_root(root, ORIGIN_UPLOAD, f"{ORIGIN_UPLOAD}:{root.name}/"))
    return entries


def _clean_parts(relative: str) -> Optional[list[str]]:
    parts = relative.split("/")
    if not parts or any(not part or part in (".", "..") or "\\" in part or "\x00" in part for part in parts):
        return None
    return parts


def resolve_entry(data_dir: PathLike, source: str) -> ImportEntry:
    """The waiting entry ``source`` names; NotFoundError when it is not (or no longer) there."""
    origin, _, rest = (source or "").partition(":")
    if origin == ORIGIN_FOLDER:
        root, prefix, relative = import_dir(data_dir), f"{ORIGIN_FOLDER}:", rest
    elif origin == ORIGIN_UPLOAD:
        token, _, relative = rest.partition("/")
        if not _TOKEN_RE.fullmatch(token):
            raise NotFoundError("unknown import source")
        root, prefix = import_upload_dir(data_dir) / token, f"{ORIGIN_UPLOAD}:{token}/"
    else:
        raise NotFoundError("unknown import source")
    parts = _clean_parts(relative)
    if parts is None or len(parts) > 2 or PurePosixPath(relative).is_absolute():
        raise NotFoundError("unknown import source")
    # Listed again with the same rules, so a source can only ever name what the page offered.
    for entry in _scan_root(root, origin, prefix):
        if entry.source == source:
            return entry
    raise NotFoundError("the import source is gone")


# --- Name matching ------------------------------------------------------------


def _clean_title(raw: str) -> str:
    text = _BRACKETS_RE.sub(" ", raw)
    text = text.replace("_", " ")
    marker = _MARKER_RE.search(text)
    if marker is not None:
        before = text[: marker.start()]
        text = before if before.strip(" -–._,") else _MARKER_RE.sub(" ", text)
    text = _TRAILING_NUMBER_RE.sub(" ", text)
    text = text.replace(".", " ")
    return " ".join(text.split()).strip(" -–_,")


def guess_title(entry: ImportEntry) -> str:
    """Title to search MangaDex for: the folder name for a file in a folder, else the file name."""
    raw = entry.folder if entry.folder is not None else Path(entry.name).stem
    return _clean_title(raw) or raw


# --- Volume choice --------------------------------------------------------------


def _numeric(text: str) -> Optional[float]:
    key = volume_sort_key(text)
    return None if math.isinf(key) or key == NON_NUMERIC_SORT_KEY else key


def parse_volume_spec(text: str, whole: bool, volumes: Sequence[tuple[str, float]]) -> list[str]:
    """Labels of the volumes a file holds, in volume order; ``volumes`` is (label, sort key) in that order.

    ``text`` is a comma-separated list of labels, numbers and ranges such as "1-3".
    """
    if whole:
        return [label for label, _ in volumes]
    if len(text or "") > VOLUME_SPEC_MAX:
        raise ValidationError("volumes", VOLUMES_TOO_LONG_MESSAGE)
    items = [item.strip() for item in (text or "").split(",") if item.strip()]
    if not items:
        raise ValidationError("volumes", VOLUMES_EMPTY_MESSAGE)
    labels = [label for label, _ in volumes]
    chosen: set[str] = set()
    for item in items:
        if item in labels:
            chosen.add(item)
            continue
        if item.casefold() in ("unknown", "none"):
            if UNKNOWN_VOLUME_LABEL not in labels:
                raise ValidationError("volumes", VOLUMES_UNKNOWN_MESSAGE.format(item=item))
            chosen.add(UNKNOWN_VOLUME_LABEL)
            continue
        number = _numeric(item)
        if number is not None:
            match = [label for label, key in volumes if key == number]
            if not match:
                raise ValidationError("volumes", VOLUMES_UNKNOWN_MESSAGE.format(item=item))
            chosen.add(match[0])
            continue
        span = _RANGE_RE.fullmatch(item)
        if span is None:
            raise ValidationError("volumes", VOLUMES_UNKNOWN_MESSAGE.format(item=item))
        low, high = float(span.group(1)), float(span.group(2))
        inside = [label for label, key in volumes if low <= key <= high and _numeric(label) is not None]
        if low > high or not inside:
            raise ValidationError("volumes", VOLUMES_RANGE_MESSAGE)
        chosen.update(inside)
    return [label for label in labels if label in chosen]


def volume_names(labels: Sequence[str]) -> str:
    """"Volume 2", "The Unknown volume" or "Volumes 1, 2 and 3", for messages."""
    if len(labels) == 1:
        return "The Unknown volume" if labels[0] == UNKNOWN_VOLUME_LABEL else f"Volume {labels[0]}"
    names = ["Unknown" if label == UNKNOWN_VOLUME_LABEL else label for label in labels]
    return "Volumes " + ", ".join(names[:-1]) + " and " + names[-1]


def busy_message(labels: Sequence[str]) -> str:
    """Why chosen volumes a download job is working on cannot be imported yet."""
    verb = "is" if len(labels) == 1 else "are"
    return (
        f"{volume_names(labels)} {verb} queued or downloading. "
        "Import after that download ends or is cancelled."
    )


def existing_message(labels: Sequence[str]) -> str:
    """Why an import without overwrite of volumes that already have a file did nothing."""
    has = "already has a file" if len(labels) == 1 else "already have files"
    return f"{volume_names(labels)} {has}, so nothing was imported."


def find_conflicts(session: Session, manga_id: int, labels: Sequence[str]) -> Conflicts:
    """Chosen volumes a download job is working on, and chosen volumes that already have a file."""
    wanted = set(labels)
    busy: set[str] = set()
    for job_labels in session.scalars(
        select(DownloadJob.volume_labels).where(
            DownloadJob.manga_id == manga_id, DownloadJob.state.in_(ACTIVE_JOB_STATES)
        )
    ):
        busy.update(wanted.intersection(job_labels or ()))
    existing = []
    rows = session.execute(
        select(Volume.volume_label, Volume.file_path)
        .where(
            Volume.manga_id == manga_id,
            Volume.volume_label.in_(list(wanted)),
            Volume.file_state == FILE_DOWNLOADED,
            Volume.file_path.is_not(None),
        )
    ).all()
    for label, file_path in rows:
        existing.append((label, PurePosixPath(file_path).name))
    order = {label: index for index, label in enumerate(labels)}
    return Conflicts(
        busy=tuple(sorted(busy, key=order.__getitem__)),
        existing=tuple(sorted(existing, key=lambda item: order[item[0]])),
    )


# --- Uploads --------------------------------------------------------------------


def _upload_relative(name: str) -> Optional[str]:
    """The cleaned relative path of an uploaded part, or None for a part that is skipped."""
    parts = re.split(r"[/\\]", name)
    if any(not part or part in (".", "..") or "\x00" in part for part in parts):
        raise UploadError(BAD_NAME_MESSAGE.format(name=name))
    if any(_hidden(part) for part in parts[:-1]):
        raise UploadError(BAD_NAME_MESSAGE.format(name=name))
    # Hidden files such as .DS_Store come along with folder uploads and are not import entries.
    if _hidden(parts[-1]):
        return None
    suffix = PurePosixPath(parts[-1]).suffix.lower()
    if suffix not in EBOOK_EXTENSIONS and suffix not in IMAGE_EXTENSIONS:
        return None
    if len(parts) > 2:
        raise UploadError(TOO_DEEP_MESSAGE.format(name=name))
    return "/".join(parts)


def save_upload(data_dir: PathLike, parts: Iterable[tuple[str, BinaryIO]], max_bytes: int) -> str:
    """Write uploaded ``(file name, file)`` parts into a new upload folder and return its token.

    A part with an empty name (an unused file input) is skipped, as are files that are
    neither ebooks nor page images. Raises UploadError; nothing is kept then.
    """
    kept: list[tuple[str, BinaryIO]] = []
    for name, handle in parts:
        if not name:
            continue
        relative = _upload_relative(name)
        if relative is not None:
            kept.append((relative, handle))
    if not kept:
        raise UploadError(NO_USABLE_FILE_MESSAGE)
    token = secrets.token_hex(8)
    base = import_upload_dir(data_dir)
    # Written under a hidden name and renamed once complete, so the page never lists half an upload.
    root = base / f".{token}.part"
    root.mkdir(parents=True)
    total = 0
    try:
        for relative, handle in kept:
            target = safe_join(root, relative)
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                out = open(target, "xb")
            except FileExistsError:
                raise UploadError(DUPLICATE_NAME_MESSAGE.format(name=relative)) from None
            with out:
                while True:
                    chunk = handle.read(UPLOAD_CHUNK_BYTES)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > max_bytes:
                        raise UploadError(TOO_LARGE_MESSAGE.format(limit=max_bytes // (1024 * 1024)), 413)
                    out.write(chunk)
        root.rename(base / token)
    except BaseException:
        shutil.rmtree(root, ignore_errors=True)
        raise
    return token


def sweep_uploads(data_dir: PathLike, now: float, days: int = IMPORT_UPLOAD_RETENTION_DAYS) -> int:
    """Delete upload folders older than ``days``; returns how many went."""
    cutoff = now - days * 86400
    base = import_upload_dir(data_dir)
    # Half-written uploads too, which a web process stopped mid-upload leaves behind.
    partial = [
        p for p in base.glob(".*.part")
        if _TOKEN_RE.fullmatch(p.name[1:-5]) and not p.is_symlink() and p.is_dir()
    ]
    removed = 0
    for root in [*_upload_roots(data_dir), *partial]:
        if root.stat().st_mtime < cutoff:
            shutil.rmtree(root, ignore_errors=True)
            removed += 1
    return removed


# --- Page images ----------------------------------------------------------------


def pack_images(images: Sequence[Path], target: Path) -> int:
    """Write the page images into a CBZ at ``target`` in natural name order; returns the page count."""
    ordered = sorted(images, key=lambda p: natural_key(p.name))
    width = max(4, len(str(len(ordered))))
    target.parent.mkdir(parents=True, exist_ok=True)
    # Stored, not deflated: the images are already compressed.
    with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_STORED) as archive:
        for number, image in enumerate(ordered, start=1):
            archive.write(image, f"{number:0{width}d}{image.suffix.lower()}")
    return len(ordered)


def upload_age_days(entry: ImportEntry, now: Optional[float] = None) -> float:
    return ((now or time.time()) - entry.root.stat().st_mtime) / 86400
