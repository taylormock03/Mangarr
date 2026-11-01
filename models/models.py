"""Database models for Manga management web application using SQLAlchemy."""

from datetime import datetime
from decimal import Decimal
import uuid

from sqlalchemy import (
    Boolean, CheckConstraint, Column, DateTime, Float, ForeignKey, Integer, String, Text, Enum, LargeBinary, JSON
)
from sqlalchemy.orm import declarative_base, relationship, Session


Base = declarative_base()


class User(Base):
    """User account for authentication."""
    __tablename__ = "users"

    id = Column(Integer, primary_key=True, autoincrement=True)
    username = Column(String(100), unique=True, nullable=False)
    email = Column(String(255), unique=True, nullable=False)
    password_hash = Column(String(255), nullable=False)
    is_active = Column(Boolean, default=True)
    is_superuser = Column(Boolean, default=False)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    sessions = relationship("UserSession", back_populates="user")
    manga = relationship("Manga", back_populates="user")
    search_history = relationship("UserMangaSearch", back_populates="user")
    manga_history = relationship("UserMangaHistory", back_populates="user")


class UserSession(Base):
    """Active user session management."""
    __tablename__ = "user_sessions"

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    token_hash = Column(String(255), unique=True, nullable=False)
    ip_address = Column(String(45))  # IPv6 support
    is_valid = Column(Boolean, default=True)
    expires_at = Column(DateTime, nullable=False)

    # Relationships
    user = relationship("User", back_populates="sessions")




class AppSettings(Base):
    """Global application settings shared by all users."""
    __tablename__ = "app_settings"

    __table_args__ = (
        CheckConstraint("id = 1", name="ck_app_settings_singleton"),
    )

    # Fixed primary key ensures only one settings record.
    id = Column(Integer, primary_key=True, default=1)

    default_format = Column(String(20), default="epub-volume", nullable=False)
    preferred_language = Column(String(50), default="english", nullable=False)
    download_directory = Column(String(500), default="./user-files", nullable=False)

    check_frequency_hours = Column(Integer, default=6, nullable=False)
    auto_download = Column(Boolean, default=False, nullable=False)
    quality_preference = Column(String(20), default="high", nullable=False)

    updated_at = Column(
        DateTime,
        default=datetime.utcnow,
        onupdate=datetime.utcnow
    )



class Manga(Base):
    """Manga entry in user's library."""
    __tablename__ = "manga"

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False) # which user requested this manga to be added

    # Metadata - from mangadex
    title = Column(String(500), nullable=False)  # Title in user's preferred language
    
    artists = Column(JSON, default=list)
    authors = Column(JSON, default=list)
    tags = Column(JSON, default=list)  # JSON array string for SQLite: e.g., '["action", "adventure"]'
    status = Column(String(20), default="ongoing")  # ongoing, completed, hiatus
    monitored = Column(Boolean, default=True)  # Whether to monitor for new chapters
    
    # Additional metadata
    description = Column(Text)
    website_url = Column(String(500))
    
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    # Relationships
    user = relationship("User", back_populates="manga")
    volumes = relationship("Volume", back_populates="manga", cascade="all, delete-orphan")
    manga_history = relationship("UserMangaHistory", back_populates="manga", cascade="all, delete-orphan")


class Volume(Base):
    """Manga volume/chapter in the collection."""
    __tablename__ = "volumes"

    id = Column(Integer, primary_key=True, autoincrement=True)
    manga_id = Column(Integer, ForeignKey("manga.id"), nullable=False)
    
    # Volume information
    volume_number = Column(Integer, nullable=False)  # 1, 2, 3...
    
    # File information
    file_path = Column(String(1000))  # Path to the downloaded ebook
    
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    # Relationships
    manga = relationship("Manga", back_populates="volumes")


class ScheduledTask(Base):
    """Scheduled tasks for automatic chapter checks."""
    __tablename__ = "scheduled_tasks"

    id = Column(Integer, primary_key=True, autoincrement=True)
    
    # Task configuration
    task_type = Column(String(20), default="check_chapters")  # check_chapters, download_manga
    
    # Cron-like schedule (APScheduler compatible)
    schedule_interval_hours = Column(Integer, default=12)  # Check every N hours
    enabled = Column(Boolean, default=True)
    
    # Last execution tracking
    last_run_at = Column(DateTime)
    next_run_at = Column(DateTime)
    failure_count = Column(Integer, default=0)
    
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)



class UserMangaSearch(Base):
    """History of manga searches performed by users."""
    __tablename__ = "user_manga_searches"

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    
    # Search info
    search_query = Column(String(500), nullable=False)
    filters_applied = Column(Text)  # JSON: {"genres": ["action"], "status": "completed"}
    results_count = Column(Integer)
    
    created_at = Column(DateTime, default=datetime.utcnow)

    # Relationships
    user = relationship("User", back_populates="search_history")


class UserMangaHistory(Base):
    """Manga viewed by users (analytics)."""
    __tablename__ = "user_manga_history"

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    manga_id = Column(Integer, ForeignKey("manga.id"), nullable=False)
    
    # View tracking
    viewed_at = Column(DateTime, default=datetime.utcnow)
    spent_seconds = Column(Integer, default=0)
    is_favorite = Column(Boolean, default=False)

    # Relationships
    user = relationship("User", back_populates="manga_history")
    manga = relationship("Manga", back_populates="manga_history")



