import os
import sqlite3
from contextlib import contextmanager
from typing import Optional, Any, Iterator
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from models.models import AppSettings, Base, Volume, Manga
from services.mangadex import parse_metadata_from_json, get_volume_info


def init_database(db_path: str = "user-files/mangarr.db") -> object:
    """
    Initialize SQLite database with all tables from the schema.
    
    Args:
        db_path: Path to the SQLite database file (default: user-files/mangarr.db)
    
    Returns:
        SQLAlchemy engine for the database
    
    Example usage:
        >>> init_database("./user-files/manga.db")
        <sqlalchemy.engine.base.Engine object at ...>
    """
    # Ensure directory exists
    db_dir = os.path.dirname(db_path)
    if db_dir and not os.path.exists(db_dir):
        os.makedirs(db_dir, exist_ok=True)
    
    # Create engine with SQLite
    db_url = f"sqlite:///{db_path}"
    engine = create_engine(db_url, connect_args={"check_same_thread": False})
    
    # Create all tables (SQLAlchemy handles foreign keys automatically)
    Base.metadata.create_all(engine)
    
    # Verify tables were created
    with engine.connect() as conn:
        result = conn.execute(text("SELECT name FROM sqlite_master WHERE type='table'"))
        tables = [row[0] for row in result.fetchall()]
    
    print(f"Database initialized at: {db_path}")
    print(f"Created tables: {', '.join(sorted(tables))}")
    
    return engine


def get_session(engine) -> sessionmaker:
    """
    Get a database session factory.
    
    Args:
        engine: SQLAlchemy engine
    
    Returns:
        Session factory bound to the engine
    """
    return sessionmaker(bind=engine)


def ensure_database_exists(db_path: str = "user-files/mangarr.db") -> Optional[object]:
    """
    Ensure database exists and is initialized. If it doesn't exist, create it.
    
    Args:
        db_path: Path to the SQLite database file
    
    Returns:
        SQLAlchemy engine if successful, None otherwise
    
    Example usage:
        >>> engine = ensure_database_exists("./user-files/manga.db")
        >>> session = get_session(engine)()
    """
    db_dir = os.path.dirname(db_path)
    if db_dir and not os.path.exists(db_dir):
        os.makedirs(db_dir, exist_ok=True)
    
    db_url = f"sqlite:///{db_path}"
    engine = create_engine(db_url, connect_args={"check_same_thread": False})
    
    # Create tables if they don't exist
    Base.metadata.create_all(engine)
    
    return engine


def get_user_data_path() -> str:
    """
    Get the default user data directory path.
    
    Returns:
        Absolute path to user-files directory
    
    Example usage:
        >>> init_database(get_user_data_path())
        Database initialized at: /full/path/to/user-files/mangarr.db
    """
    default_path = os.path.join(os.getcwd(), "user-files", "mangarr.db")
    return default_path

def initialize_settings(engine) -> None:
    """
    Initialize the application settings in the database.
    
    Args:
        engine: SQLAlchemy engine
    """
    session = get_session(engine)()
    try:
        # Check if settings already exist
        existing_settings = session.query(AppSettings).first()
        if not existing_settings:
            # Create default settings
            default_settings = AppSettings()
            session.add(default_settings)
            session.commit()
    except Exception as e:
        session.rollback()
        raise e
    finally:
        session.close()

# Convenience function for quick database creation
def create_database_in_user_files(db_filename: str = "mangarr.db") -> object:
    """
    Create a fresh SQLite database in the ./user-files folder with all schema tables.
    
    This is the main entry point for initializing the manga library database.
    
    Args:
        db_filename: Name of the database file (default: mangarr.db)
    
    Returns:
        SQLAlchemy engine for the newly created database
    
    Example usage:
        # Simple initialization
        >>> engine = create_database_in_user_data()
        
        # With custom filename
        >>> engine = create_database_in_user_data("my_library.db")
        
        # Using full path
        >>> engine = create_database_in_user_data("/path/to/my-db.db")
    
    Example session usage:
        >>> from models.models import User, Manga
        >>> 
        >>> engine = create_database_in_user_data()
        >>> session = get_session(engine)()
        >>> user = User(username="admin", email="admin@example.com")
        >>> session.add(user)
        >>> session.commit()
        
    """
    db_path = os.path.join("user-files", db_filename)
    
    # Ensure directory exists
    db_dir = os.path.dirname(db_path)
    if db_dir and not os.path.exists(db_dir):
        os.makedirs(db_dir, exist_ok=True)
    
    # Initialize database with all tables
    engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)


    initialize_settings(engine)  # Ensure default settings are created
    return engine


@contextmanager
def ingest_manga(manga_url: str, user_id: int, manga_name: str):
    """
    Create a database session and provide it for manga-related operations.
    
    Args:
        manga_url: The URL of the manga being ingested
        user_id: The ID of the user performing the operation
        manga_name: The name of the manga being ingested
    
    Yields:
        A SQLAlchemy session for use within a `with` block
    
    Example usage:
        >>> engine = create_database_in_user_files()
        >>> with ingest_manga("manga-123", 1) as session:
        ...     # Your logic here - add/update manga records
        ...     from models.models import Manga
        ...     manga = Manga(title="Test")
        ...     session.add(manga)
        ...     session.commit()
    
    """
    db_path = os.path.join("user-files", "mangarr.db")
    engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
    
    # Create tables if they don't exist
    Base.metadata.create_all(engine)
    
    session_factory = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    session = session_factory()
    
    try:
        # Yield control to user - they perform operations here
        manga_metadata = parse_metadata_from_json(manga_name)
        manga = Manga(
                      title=manga_metadata.get("title"), 
                      artists=manga_metadata.get("artists"),
                      authors=manga_metadata.get("authors"),
                      tags=manga_metadata.get("tags"),
                      description=manga_metadata.get("description"),
                      website_url=manga_url,
                      user_id=user_id
                      )  
        session.add(manga)
        session.flush()  # Flush to get manga.id for volume insertion

        volume_metadata = get_volume_info(manga_name)
        for vol in volume_metadata:
            volume = Volume(
                            manga_id=manga.id,
                            volume_number=vol.get("volume_number"),
                            file_path=vol.get("file_path")
                            )
            session.add(volume)
        # Commit transaction at the end (user decides when to commit)
        session.commit()
        
    except Exception:
        session.rollback()
        raise
        
    finally:
        session.close()


if __name__ == "__main__":
    # Example: Create database when script is run directly
    engine = create_database_in_user_files()
    
    from models.models import User, Manga
    
    # Example usage
    print("\nDatabase created successfully!")
    print(f"Database path: {os.path.abspath('user-files/mangarr.db')}")
    print("\nYou can now use this engine to interact with the database:")
    print("  engine = create_database_in_user_data()")
    print("  session = get_session(engine)()")

    ingest_manga("https://mangadex.org/title/7a5e0831-b020-48e5-a8da-261d0b0f6aed/the-restaurant-of-fulfilled-orders", user_id=1, manga_name="The Restaurant Where Wish Come True")



