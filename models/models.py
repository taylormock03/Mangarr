"""Database models for Manga management web application using SQLAlchemy."""
from datetime import datetime, timezone
from sqlalchemy import (
    Boolean, CheckConstraint, Column, DateTime, Float, ForeignKey, Index, Integer, String, Text,
    UniqueConstraint, JSON
)
from sqlalchemy.orm import declarative_base, relationship
Base = declarative_base()
def utc_now() -> datetime:
    # Naive UTC: the DateTime columns are timezone-naive, and aware values would not compare with existing rows.
    return datetime.now(timezone.utc).replace(tzinfo=None)
class User(Base):
    """User account for authentication."""
    __tablename__ = "users"
    id = Column(Integer, primary_key=True, autoincrement=True)
    username = Column(String(100), unique=True, nullable=False)
    # Optional; SQLite UNIQUE allows any number of NULLs, so only real addresses must differ.
    email = Column(String(255), unique=True, nullable=True)
    password_hash = Column(String(255), nullable=False)
    is_active = Column(Boolean, default=True)
    is_superuser = Column(Boolean, default=False)
    # Format Save to device hands this user; NULL gives the Library file as it is.
    preferred_format = Column(String(20))
    created_at = Column(DateTime, default=utc_now)
    updated_at = Column(DateTime, default=utc_now, onupdate=utc_now)
    sessions = relationship("UserSession", back_populates="user", cascade="all, delete-orphan")
    # No delete cascade: manga added by a deleted user stay in the Library.
    manga = relationship("Manga", back_populates="user")
    search_history = relationship("UserMangaSearch", back_populates="user", cascade="all, delete-orphan")
    manga_history = relationship("UserMangaHistory", back_populates="user", cascade="all, delete-orphan")
class UserSession(Base):
    """Active user session management."""
    __tablename__ = "user_sessions"
    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    token_hash = Column(String(255), unique=True, nullable=False)  # SHA-256 of the cookie token
    csrf_token = Column(String(255))
    ip_address = Column(String(45))  # IPv6 support
    is_valid = Column(Boolean, default=True)
    expires_at = Column(DateTime, nullable=False)
    # Relationships
    user = relationship("User", back_populates="sessions")
class LoginAttempt(Base):
    """Sign-in attempt, stored in the database so lockout is shared by every web worker."""
    __tablename__ = "login_attempts"
    __table_args__ = (
        Index("ix_login_attempts_username_created_at", "username", "created_at"),
    )
    id = Column(Integer, primary_key=True, autoincrement=True)
    # Plain username rather than a foreign key, so attempts on unknown names are counted too.
    username = Column(String(100), nullable=False)
    ip_address = Column(String(45))
    succeeded = Column(Boolean, default=False, nullable=False)
    created_at = Column(DateTime, default=utc_now, nullable=False)
class AppSettings(Base):
    """Global application settings shared by all users."""
    __tablename__ = "app_settings"
    __table_args__ = (
        CheckConstraint("id = 1", name="ck_app_settings_singleton"),
    )
    # Fixed primary key ensures only one settings record.
    id = Column(Integer, primary_key=True, default=1)
    default_format = Column(String(20), default="epub", nullable=False)
    preferred_language = Column(String(50), default="en", nullable=False)
    title_preference = Column(String(20), default="english", nullable=False)  # original, english, romanized
    # Unset until the Settings_Service resolves a default inside the Data_Directory.
    library_root = Column(String(1000))
    check_interval = Column(Integer, default=6, nullable=False)  # hours
    auto_download = Column(Boolean, default=True, nullable=False)
    image_quality = Column(String(20), default="original", nullable=False)  # original, data-saver
    # Every process re-reads these through the revision below, so a change needs no restart.
    log_level = Column(String(20), default="info", nullable=False)  # error, warning, info, verbose
    log_max_size_mb = Column(Integer, default=4, nullable=False)
    log_file_count = Column(Integer, default=5, nullable=False)
    # Bumped on every save so the Background_Worker can detect changes by polling.
    revision = Column(Integer, default=0, nullable=False)
    updated_at = Column(
        DateTime,
        default=utc_now,
        onupdate=utc_now
    )
class Manga(Base):
    """Manga entry in user's library."""
    __tablename__ = "manga"
    id = Column(Integer, primary_key=True, autoincrement=True)
    # Which user added this manga; cleared rather than cascaded when that user is deleted.
    user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"))
    # Metadata - from mangadex
    mangadex_id = Column(String(36), unique=True, nullable=False)
    mangadex_url = Column(String(500))
    title = Column(String(500), nullable=False)  # Cached Display_Title
    titles = Column(JSON, default=dict)  # language code -> title
    original_language = Column(String(16))
    artists = Column(JSON, default=list)
    authors = Column(JSON, default=list)
    tags = Column(JSON, default=list)  # JSON array string for SQLite: e.g., '["action", "adventure"]'
    status = Column(String(20), default="ongoing")  # ongoing, completed, hiatus
    monitored = Column(Boolean, default=True)  # Whether to monitor for new chapters
    # Additional metadata
    description = Column(Text)
    website_url = Column(String(500))
    cover_path = Column(String(1000))
    cover_retry_pending = Column(Boolean, default=False, nullable=False)
    custom_title = Column(String(500))
    format_override = Column(String(20))
    # Folder inside the Library_Root that holds the files; it can differ from the Safe_Name
    # after a collision suffix, and NULL means "derive it from the Display_Title".
    folder_name = Column(String(500))
    # Publisher link shown when no chapter in the Preferred_Language is hosted on MangaDex.
    external_chapters_url = Column(String(1000))
    latest_new_volume_at = Column(DateTime)
    created_at = Column(DateTime, default=utc_now)
    updated_at = Column(DateTime, default=utc_now, onupdate=utc_now)
    # Relationships
    user = relationship("User", back_populates="manga")
    volumes = relationship("Volume", back_populates="manga", cascade="all, delete-orphan")
    chapters = relationship("Chapter", back_populates="manga", cascade="all, delete-orphan")
    download_jobs = relationship("DownloadJob", back_populates="manga", cascade="all, delete-orphan")
    manga_history = relationship("UserMangaHistory", back_populates="manga", cascade="all, delete-orphan")
class Volume(Base):
    """Manga volume in the collection."""
    __tablename__ = "volumes"
    __table_args__ = (
        UniqueConstraint("manga_id", "volume_label", name="uq_volumes_manga_label"),
    )
    id = Column(Integer, primary_key=True, autoincrement=True)
    manga_id = Column(Integer, ForeignKey("manga.id", ondelete="CASCADE"), nullable=False)
    # Volume information
    volume_label = Column(String(50), nullable=False)  # verbatim from MangaDex: "1", "10.5", "Unknown"
    sort_key = Column(Float, nullable=False)  # Unknown is +inf so it sorts last
    chapter_count = Column(Integer, default=0, nullable=False)
    earliest_chapter_at = Column(DateTime)
    latest_chapter_at = Column(DateTime)
    # File information
    # Relative so changing the Library_Root does not invalidate stored paths.
    file_path = Column(String(1000))
    file_format = Column(String(20))
    file_state = Column(String(20), default="missing", nullable=False)  # missing, queued, downloaded, file-not-found
    created_at = Column(DateTime, default=utc_now)
    updated_at = Column(DateTime, default=utc_now, onupdate=utc_now)
    # Relationships
    manga = relationship("Manga", back_populates="volumes")
class Chapter(Base):
    """Chapter listed by MangaDex for a manga."""
    __tablename__ = "chapters"
    __table_args__ = (
        UniqueConstraint("manga_id", "mangadex_chapter_id", name="uq_chapters_manga_chapter"),
    )
    id = Column(Integer, primary_key=True, autoincrement=True)
    manga_id = Column(Integer, ForeignKey("manga.id", ondelete="CASCADE"), nullable=False)
    mangadex_chapter_id = Column(String(36), nullable=False)
    chapter_number = Column(String(50))  # text, e.g. "12.5"
    title = Column(String(500))
    volume_label = Column(String(50))
    language = Column(String(16))
    publish_date = Column(DateTime)
    # Page count MangaDex reports, used to size the download progress bar.
    pages = Column(Integer)
    # Relationships
    manga = relationship("Manga", back_populates="chapters")
class DownloadJob(Base):
    """Queued download or conversion of one or more volumes, run by the Background_Worker."""
    __tablename__ = "download_jobs"
    __table_args__ = (
        Index("ix_download_jobs_state_created_at", "state", "created_at"),
    )
    id = Column(Integer, primary_key=True, autoincrement=True)
    manga_id = Column(Integer, ForeignKey("manga.id", ondelete="CASCADE"), nullable=False)
    scope = Column(String(20), nullable=False)  # one, missing, all, convert
    volume_labels = Column(JSON, default=list)
    # queued, downloading, converting, completed, failed, cancelled
    state = Column(String(20), default="queued", nullable=False)
    # Set by the Web_App when the job was already claimed, so the worker stops it.
    cancel_requested = Column(Boolean, default=False, nullable=False)
    error_message = Column(Text)
    # Last progress the worker reported; kept after a failure or cancel so users see where it stopped.
    progress = Column(JSON)
    created_at = Column(DateTime, default=utc_now, nullable=False)
    updated_at = Column(DateTime, default=utc_now, onupdate=utc_now)
    # Relationships
    manga = relationship("Manga", back_populates="download_jobs")
class WorkerRequest(Base):
    """Work handed from the Web_App to the Background_Worker."""
    __tablename__ = "worker_requests"
    __table_args__ = (
        Index("ix_worker_requests_state_created_at", "state", "created_at"),
    )
    id = Column(Integer, primary_key=True, autoincrement=True)
    # bulk_add, check_now, rename, device_copy, resync, import, run_task
    kind = Column(String(20), nullable=False)
    scope = Column(String(100))
    payload = Column(JSON, default=dict)
    state = Column(String(20), default="pending", nullable=False)  # pending, running, completed, failed
    result_message = Column(Text)
    created_at = Column(DateTime, default=utc_now, nullable=False)
    updated_at = Column(DateTime, default=utc_now, onupdate=utc_now)
class WorkerHeartbeat(Base):
    """Liveness record of the single Background_Worker, read by the Web_App."""
    __tablename__ = "worker_heartbeat"
    __table_args__ = (
        CheckConstraint("id = 1", name="ck_worker_heartbeat_singleton"),
    )
    id = Column(Integer, primary_key=True, default=1)
    last_seen_at = Column(DateTime)
    worker_pid = Column(Integer)
    worker_started_at = Column(DateTime)
    current_activity = Column(String(100))
class ScheduledTask(Base):
    """Run tracking for scheduled jobs; the interval lives only in AppSettings."""
    __tablename__ = "scheduled_tasks"
    id = Column(Integer, primary_key=True, autoincrement=True)
    # Task configuration
    task_type = Column(String(20), default="check_chapters")  # check_chapters, download_manga
    enabled = Column(Boolean, default=True)
    # Last execution tracking
    last_run_at = Column(DateTime)
    next_run_at = Column(DateTime)
    # Set while a run is in progress so the Web_App can tell users a check is already running.
    running_since = Column(DateTime)
    failure_count = Column(Integer, default=0)
    created_at = Column(DateTime, default=utc_now)
    updated_at = Column(DateTime, default=utc_now, onupdate=utc_now)
class TaskRun(Base):
    """One run of a scheduled task, kept for the run history on the scheduled tasks page."""
    __tablename__ = "task_runs"
    __table_args__ = (
        Index("ix_task_runs_task_started_at", "task_key", "started_at"),
    )
    id = Column(Integer, primary_key=True, autoincrement=True)
    task_key = Column(String(40), nullable=False)
    trigger = Column(String(20), nullable=False)  # scheduled, manual
    started_at = Column(DateTime, nullable=False)
    finished_at = Column(DateTime)
    duration_seconds = Column(Float)
    outcome = Column(String(20), default="running", nullable=False)  # running, succeeded, failed, interrupted
    message = Column(Text)
class UserMangaSearch(Base):
    """History of manga searches performed by users."""
    __tablename__ = "user_manga_searches"
    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    # Search info
    search_query = Column(String(500), nullable=False)
    filters_applied = Column(Text)  # JSON: {"genres": ["action"], "status": "completed"}
    results_count = Column(Integer)
    created_at = Column(DateTime, default=utc_now)
    # Relationships
    user = relationship("User", back_populates="search_history")
class UserMangaHistory(Base):
    """Manga viewed by users (analytics)."""
    __tablename__ = "user_manga_history"
    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    manga_id = Column(Integer, ForeignKey("manga.id", ondelete="CASCADE"), nullable=False)
    # View tracking
    viewed_at = Column(DateTime, default=utc_now)
    spent_seconds = Column(Integer, default=0)
    is_favorite = Column(Boolean, default=False)
    # Relationships
    user = relationship("User", back_populates="manga_history")
    manga = relationship("Manga", back_populates="manga_history")
