"""Log lines of mangadex-downloader 3.1.4 as the runner hands them on, with colours and control characters removed.
Each line is the output of the format string named next to it, in the package's own source.
"""

FETCHING_CHAPTERS = "[INFO] Fetching all chapters..."  # main.py:85
GETTING_IMAGES = "[INFO] Getting images from chapter 1"  # format/base.py:98
CHAPTER_1 = "[Group A & Group B] Volume. 1 Chapter. 1"
PAGE_1 = f"[INFO] Downloading {CHAPTER_1} page 1"  # format/base.py:146
PAGE_2 = f"[INFO] Downloading {CHAPTER_1} page 2"  # format/base.py:146
PAGE_3 = f"[INFO] Downloading {CHAPTER_1} page 3"  # format/base.py:146
NETWORK_FAILING = "[ERROR] One of MangaDex network is failing, re-fetching the images..."  # format/base.py:159
RATE_LIMITED = "[INFO] We being rate limited, sleeping for 120.00 (attempt: 1)"  # network.py:253
VOLUME_1_DONE = "[INFO] Vol. 1 has finished download, converting chapters to .epub file..."  # format/base.py:684
VOLUME_2_KEPT = "[INFO] 'Blue Sky Vol. 2.epub' is exist and replace is False, cancelling download..."  # format/base.py:659
NO_VOLUME_VERIFIED = "[INFO] \"It's Vol. None.epub\" is verified and no need to re-download"  # format/base.py:790
NO_VOLUME_DONE = "[INFO] No Volume has finished download, converting chapters to .epub file..."  # format/base.py:684
# A group name that itself contains " page ".
ODD_GROUP_CHAPTER = "[page 4 Scans] Chapter. 2"
ODD_GROUP_PAGE = f"[INFO] Downloading {ODD_GROUP_CHAPTER} page 7"  # format/base.py:146

RECORDED_3_1_4_LINES = [
    FETCHING_CHAPTERS,
    GETTING_IMAGES,
    PAGE_1,
    PAGE_2,
    PAGE_3,
    NETWORK_FAILING,
    PAGE_1,
    PAGE_2,
    PAGE_3,
    RATE_LIMITED,
    VOLUME_1_DONE,
    VOLUME_2_KEPT,
    NO_VOLUME_VERIFIED,
    NO_VOLUME_DONE,
    ODD_GROUP_PAGE,
]
