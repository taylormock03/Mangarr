import subprocess
import os
import re
import json
import tempfile
import asyncio

def parse_options(text):
    """Parse mangadex option lines and return structured data."""
    options = []
    
    for line in text.split('\n'):
        # Match title options: (N). [Language]: Title
        option_match = re.search(r'^\((\d+)\)\.\s*\[([^\]]+)\]:\s*(.*)$', line)
        if option_match:
            options.append({
                'id': int(option_match.group(1)),
                'language': option_match.group(2).strip(),
                'text': option_match.group(3).strip()
            })
    
    return options

def pick_preferred_language(language: str, options: list) -> bytes:
    """
    Return the byte string of the preferred language option for mangadex-downloader.

    Args:
        language (str): The preferred language to select.
        options (list): A list of available options.

    Returns:
        bytes: The byte string to send to the subprocess.
    """
    backup_option = None
    for option in options:
        if option['language'].lower() == language.lower():
            return f"{option['id']}\n".encode('utf-8')
    
        elif option['language'].lower() == 'romanizedjapanese':
            backup_option = option['id']

    return f"{backup_option}\n".encode('utf-8') if backup_option else b"1\n"  # Default to first option if no match


def parse_metadata_from_json(manga_name: str = None) -> dict:
    # Path where mangadex saves the manga_info.json
    info_path = os.path.join("./user-files", manga_name, "manga_info.json")
    
    # Read and parse the JSON metadata file
    with open(info_path, 'r', encoding='utf-8') as f:
        metadata = json.load(f)
    return metadata[0]

async def download_manga_metadata(manga_url: str) -> dict:
    """
    Fetch manga metadata from MangaDex using the mangadex-downloader package.

    Args:
        manga_url (str): The ID of the manga to fetch metadata for.

    Returns:
        dict: A dictionary containing manga metadata.
    """
    # Construct the command to run the mangadex-downloader
    command = [
        "mangadex-downloader",
        "--create-manga-info",
        "--manga-info-only",
        "--path", "./user-files/{manga.title}",
        "--manga-info-format", "json",
        manga_url,
    ]

    # Run the command and capture output (mangadex outputs INFO to stderr)
    result = subprocess.run(
        command, 
        capture_output=True, 
        text=True, 
        check=True
    )
    stderr = result.stderr
    
    # Extract manga name from: [INFO] Download finished for manga "<manga>"
    match = re.search(r'\[INFO\] Download finished for manga "([^"]+)"', stderr)
    
    if not match:
        raise ValueError(f"Could not find manga in output:\n{stderr}")
    
    manga_name = match.group(1).rstrip('.')  # Remove trailing period if present

    return parse_metadata_from_json(manga_name)


async def download_manga(manga_url: str, language: str = "english") -> tuple:
    """
    Download manga from MangaDex using the mangadex-downloader package with user input for options.

    Args:
        manga_url (str): The URL of the manga to download.
        language (str, optional): The preferred language for the manga. Defaults to "english".

    Returns:
        tuple: A tuple containing the name of the downloaded manga and its language.
    """
    # Construct the command to run the mangadex-downloader
    command = [
        "mangadex-downloader",
        manga_url,
        "--path", "./user-files/{manga.title}",
        "--save-as" , "epub-volume",
        "--filename-volume", "{manga.title} Vol. {chapter.volume}{file_ext}",
        "--filename-chapter", "{manga.title} Vol. {chapter.volume}{file_ext}",
        "--replace",
        "--create-manga-info",
        "--manga-info-format", "json",
        "--use-alt-details",

    ]

    process = await asyncio.create_subprocess_exec(
        *command,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE
    )

    await asyncio.sleep(5)
    inputs = (await process.stdout.read(65536)).decode('utf-8', errors='ignore') # type: ignore
    titles = parse_options(inputs)
    process.stdin.write(pick_preferred_language(language, titles))   # type: ignore
    await process.stdin.drain()  # type: ignore

    await asyncio.sleep(2)

    inputs = (await process.stdout.read(65536)).decode('utf-8', errors='ignore') # type: ignore
    desc = parse_options(inputs)
    process.stdin.write(pick_preferred_language(language, desc))  # type: ignore
    await process.stdin.drain()  # type: ignore

    await process.wait()
    print(titles)
    print(desc)
    def extract_manga_name(titles: list, language: str) -> str:
        """
        Extract the manga name from the titles list.

        Args:
            titles (list): A list of title options.
            language (str): The preferred language for the manga.
        Returns:
            str: The extracted manga name.
        """
        id = pick_preferred_language(language, titles).decode('utf-8').strip()
        for title in titles:
            if str(title['id']) == id:
                return title['text']

    return extract_manga_name(titles, language), language 

def get_volume_info(manga_name: str) -> list:
    """
    Retrieve volume information for a given manga.

    Args:
        manga_name (str): The name of the manga.
    """

    # Path where mangadex saves the manga_info.json
    files = [f for f in os.listdir(os.path.join("./user-files", manga_name))]
    volumes = []
    accepted_volume_formats = ['.epub', '.pdf', '.cbz', '.cbr', 'azw3', '.mobi']


    for x in files:
        if any(x.endswith(ext) for ext in accepted_volume_formats):
            volumes.append(x)

    def format_volume_info(volume: list) -> list:
        volume_info = []
        for vol in volume:
            dict = {}
            matches = re.search(r'^(.+?) Vol\. (\d+|Unknown)\.[^.]+$', vol)
            if matches:
                title = matches.group(1).strip()
                volume_number = matches.group(2).strip()

                if volume_number.isdigit():
                    volume_number = int(volume_number)
                else:
                    volume_number = 1
                dict['title'] = title
                dict["volume_number"] = volume_number
                dict["file_path"] = vol
                volume_info.append(dict)

        return volume_info
        
    return format_volume_info(volumes)
    

if __name__ == "__main__":
    # asyncio.run(download_manga("https://mangadex.org/title/7a5e0831-b020-48e5-a8da-261d0b0f6aed/the-restaurant-of-fulfilled-orders"))
    print(get_volume_info("The Restaurant Where Wish Come True"))