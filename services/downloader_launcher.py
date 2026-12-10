"""Runs mangadex-downloader with external chapters left out of its chapter feed.

The Downloader keeps only the first copy of each chapter it sees, newest first, so an
external copy (a link to the publisher's site) could win over a copy hosted on
MangaDex and be saved as a one-page placeholder. Dropping external items from the
feed before that choice lets the hosted copy win.

Started by path as its own process, so it imports no Mangarr modules.
"""
from __future__ import annotations

import sys
from typing import Any, Callable, Iterable, Iterator

FEED_FUNCTION = "iter_chapters_feed"
FALLBACK_WARNING = (
    "[WARNING] Mangarr launcher: mangadex-downloader has no iter_chapters_feed, "
    "so external chapters are not filtered out"
)


def _is_external(item: Any) -> bool:
    attributes = item.get("attributes") if isinstance(item, dict) else None
    return isinstance(attributes, dict) and bool(attributes.get("externalUrl"))


def hosted_only(feed: Callable[..., Iterable[Any]]) -> Callable[..., Iterator[Any]]:
    def iter_hosted_chapters(*args: Any, **kwargs: Any) -> Iterator[Any]:
        for item in feed(*args, **kwargs):
            if not _is_external(item):
                yield item

    return iter_hosted_chapters


def install() -> bool:
    """Wrap the Downloader's chapter feed; False when this Downloader version has no such function."""
    from mangadex_downloader import chapter

    feed = getattr(chapter, FEED_FUNCTION, None)
    if not callable(feed):
        print(FALLBACK_WARNING, file=sys.stderr, flush=True)
        return False
    # The feed is looked up as a module global at call time, so replacing the attribute is enough.
    setattr(chapter, FEED_FUNCTION, hosted_only(feed))
    return True


def main(argv: list[str] | None = None) -> None:
    install()
    from mangadex_downloader import cli

    # Exits through sys.exit with the Downloader's own status.
    cli.main(list(sys.argv[1:] if argv is None else argv))


if __name__ == "__main__":
    # A script run by path puts services/ first on sys.path, where errors.py, scheduler.py and the rest
    # could shadow top-level modules the Downloader imports.
    script_dir = sys.path[0]
    sys.path[:] = [entry for entry in sys.path if entry != script_dir]
    main()
