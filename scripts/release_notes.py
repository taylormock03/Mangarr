#!/usr/bin/env python3
"""Write the Markdown notes for a GitHub release from the commits since the previous release.

Usage: scripts/release_notes.py --tag v0.1.5 --image ghcr.io/owner/mangarr:0.1.5 [--image ...] [--target SHA] [--repo DIR]
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
from typing import Optional, Sequence

FEATURES = "Features"
BUG_FIXES = "Bug fixes"
OTHER_CHANGES = "Other changes"
SECTIONS = (FEATURES, BUG_FIXES, OTHER_CHANGES)

_SECTION_BY_TYPE = {"feat": FEATURES, "fix": BUG_FIXES}
_CONVENTIONAL = re.compile(r"^(?P<type>[A-Za-z]+)(?:\((?P<scope>[^)]*)\))?!?: (?P<desc>.+)$")
# Control characters cannot appear in a subject, so they split git's output safely.
_FIELD = "\x1f"
_RECORD = "\x1e"


class GitError(RuntimeError):
    """A git command failed; the message is git's own error output."""


def _git(repo: str, *args: str) -> str:
    try:
        completed = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=False)
    except OSError as exc:
        raise GitError(f"could not run git: {exc}") from exc
    if completed.returncode != 0:
        raise GitError(completed.stderr.strip() or f"git {args[0]} exited with {completed.returncode}")
    return completed.stdout


def previous_tag(repo: str, target: str, new_tag: str) -> Optional[str]:
    """The highest version tag reachable from the target, other than the tag being created."""
    output = _git(repo, "tag", "--merged", target, "--list", "v*", "--sort=-v:refname")
    for name in output.splitlines():
        name = name.strip()
        # A rerun of a release job may find its own tag already on the target.
        if name and name != new_tag:
            return name
    return None


def commits(repo: str, target: str, since: Optional[str]) -> list[tuple[str, str]]:
    """(short hash, subject) of every commit after `since` up to the target, newest first."""
    revision = f"{since}..{target}" if since else target
    # Merges are left out because the commits they bring in are listed themselves.
    output = _git(repo, "log", "--no-merges", f"--format=%h{_FIELD}%s{_RECORD}", revision)
    found = []
    for record in output.split(_RECORD):
        record = record.strip()
        if record:
            short_hash, _, subject = record.partition(_FIELD)
            found.append((short_hash, subject))
    return found


def group(found: list[tuple[str, str]]) -> dict[str, list[str]]:
    """Note lines per section, in section order, keeping the commit order within each section."""
    groups: dict[str, list[str]] = {section: [] for section in SECTIONS}
    for short_hash, subject in found:
        match = _CONVENTIONAL.match(subject)
        section = _SECTION_BY_TYPE.get(match.group("type").lower(), OTHER_CHANGES) if match else OTHER_CHANGES
        if section == OTHER_CHANGES:
            # The type is the only hint of what kind of change it was, so it stays.
            text = subject
        else:
            scope = match.group("scope")
            text = f"{scope}: {match.group('desc')}" if scope else match.group("desc")
        groups[section].append(f"- {text} ({short_hash})")
    return groups


def render(image: str | Sequence[str], previous: Optional[str], groups: dict[str, list[str]]) -> str:
    images = [image] if isinstance(image, str) else list(image)
    lines = [f"Image: `{name}`" for name in images] + [""]
    if not any(groups.values()):
        lines.append(f"No changes since {previous}." if previous else "No changes in this first release.")
        return "\n".join(lines) + "\n"
    lines.append(f"Changes since {previous}:" if previous else "Changes in this first release:")
    for section in SECTIONS:
        entries = groups.get(section)
        if entries:
            lines.extend(["", f"### {section}", *entries])
    return "\n".join(lines) + "\n"


def notes(repo: str, new_tag: str, target: str, image: str | Sequence[str]) -> str:
    previous = previous_tag(repo, target, new_tag)
    return render(image, previous, group(commits(repo, target, previous)))


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Write the release notes for a new release tag.")
    parser.add_argument("--tag", required=True, help="the tag being created, e.g. v0.1.5")
    parser.add_argument("--target", default="HEAD", help="the commit the release points at")
    parser.add_argument(
        "--image", required=True, action="append",
        help="a published image, shown at the top of the notes; repeat for each registry",
    )
    parser.add_argument("--repo", default=".", help="the git repository to read")
    args = parser.parse_args(argv)
    try:
        text = notes(args.repo, args.tag, args.target, args.image)
    except GitError as exc:
        print(f"release_notes: {exc}", file=sys.stderr)
        return 1
    sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
