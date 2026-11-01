

from services.database_utils import create_database_in_user_files, ingest_manga
import os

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
