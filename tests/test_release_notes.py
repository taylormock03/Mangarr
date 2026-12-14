import importlib.util
import os
import subprocess

import pytest

from tests.conftest import REPO_ROOT

_SPEC = importlib.util.spec_from_file_location("release_notes", REPO_ROOT / "scripts" / "release_notes.py")
release_notes = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(release_notes)

IMAGE = "ghcr.io/taylormock03/mangarr:0.1.5"


class Repo:
    """A throwaway git repository whose commits get increasing, fixed dates."""

    def __init__(self, path):
        self.path = path
        self._commits = 0
        self.git("init", "-q", "-b", "main")

    def _env(self):
        date = f"2024-01-01T00:00:{self._commits:02d}+00:00"
        # Ignore the developer's own config, so signing or hooks cannot interfere.
        return {
            **os.environ,
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
            "GIT_AUTHOR_DATE": date,
            "GIT_COMMITTER_DATE": date,
        }

    def git(self, *args):
        completed = subprocess.run(
            ["git", *args], cwd=self.path, env=self._env(), capture_output=True, text=True, check=True
        )
        return completed.stdout.strip()

    def commit(self, subject):
        self._commits += 1
        self.git("commit", "-q", "--allow-empty", "-m", subject)
        return self.git("rev-parse", "--short", "HEAD")

    def tag(self, name):
        self.git("tag", name)

    def notes(self, tag="v0.1.5", target="HEAD"):
        return release_notes.notes(str(self.path), tag, target, IMAGE)


@pytest.fixture
def repo(tmp_dir):
    path = tmp_dir / "repo"
    path.mkdir()
    return Repo(path)


def _section(text, heading):
    """The lines under one ### heading, up to the next blank line."""
    lines = text.splitlines()
    start = lines.index(f"### {heading}") + 1
    found = []
    for line in lines[start:]:
        if not line:
            break
        found.append(line)
    return found


def test_every_commit_since_the_previous_tag_is_listed(repo):
    repo.commit("feat: the old feature")
    repo.tag("v0.1.1")
    repo.commit("feat: first new feature")
    repo.commit("fix: a new fix")
    repo.commit("docs: new docs")

    text = repo.notes()

    assert "Changes since v0.1.1:" in text
    assert "first new feature" in text
    assert "a new fix" in text
    assert "docs: new docs" in text
    assert "the old feature" not in text


def test_a_first_release_lists_every_commit(repo):
    repo.commit("feat: one")
    repo.commit("fix: two")
    repo.commit("chore: three")

    text = repo.notes()

    assert "Changes in this first release:" in text
    assert _section(text, "Features")[0].startswith("- one (")
    assert _section(text, "Bug fixes")[0].startswith("- two (")
    assert _section(text, "Other changes")[0].startswith("- chore: three (")


def test_commits_are_grouped_into_features_bug_fixes_and_other_changes(repo):
    hashes = {
        subject: repo.commit(subject)
        for subject in (
            "feat: add a thing",
            "fix: mend a thing",
            "ci: run the tests",
            "docs: describe a thing",
            "chore: tidy up",
            "test: cover a thing",
            "refactor: move a thing",
            "Initial commit",
        )
    }

    text = repo.notes()

    headings = [line for line in text.splitlines() if line.startswith("### ")]
    assert headings == ["### Features", "### Bug fixes", "### Other changes"]
    assert _section(text, "Features") == [f"- add a thing ({hashes['feat: add a thing']})"]
    assert _section(text, "Bug fixes") == [f"- mend a thing ({hashes['fix: mend a thing']})"]
    others = [subject for subject in hashes if not subject.startswith(("feat", "fix"))]
    # Newest first, as git log lists them.
    assert _section(text, "Other changes") == [f"- {subject} ({hashes[subject]})" for subject in reversed(others)]


def test_a_scope_is_kept_in_front_of_the_description(repo):
    repo.commit("feat(search): add a random button")
    repo.commit("fix(downloads)!: keep the old file")

    text = repo.notes()

    assert _section(text, "Features")[0].startswith("- search: add a random button (")
    assert _section(text, "Bug fixes")[0].startswith("- downloads: keep the old file (")


def test_each_line_ends_with_the_short_hash(repo):
    short_hash = repo.commit("feat: something")

    text = repo.notes()

    assert short_hash == repo.git("rev-parse", "--short", "HEAD")
    assert _section(text, "Features") == [f"- something ({short_hash})"]


def test_the_image_line_comes_first(repo):
    repo.commit("feat: something")

    text = repo.notes()

    assert text.splitlines()[0] == f"Image: `{IMAGE}`"


def test_the_previous_tag_is_the_highest_version_not_the_newest_name(repo):
    repo.commit("feat: before nine")
    repo.tag("v0.1.9")
    repo.commit("feat: before ten")
    repo.tag("v0.1.10")
    repo.commit("feat: after ten")

    text = repo.notes(tag="v0.1.11")

    assert "Changes since v0.1.10:" in text
    assert "after ten" in text
    assert "before ten" not in text


def test_the_tag_being_created_is_not_its_own_previous_release(repo):
    repo.commit("feat: old")
    repo.tag("v0.1.1")
    repo.commit("feat: new")
    repo.tag("v0.1.2")

    text = repo.notes(tag="v0.1.2")

    assert "Changes since v0.1.1:" in text
    assert "- new (" in text


def test_tags_not_reachable_from_the_target_are_ignored(repo):
    repo.commit("feat: base")
    repo.tag("v0.1.1")
    repo.git("checkout", "-q", "-b", "other")
    repo.commit("feat: elsewhere")
    repo.tag("v0.1.9")
    repo.git("checkout", "-q", "main")
    repo.commit("feat: on main")

    text = repo.notes(tag="v0.1.10")

    assert "Changes since v0.1.1:" in text
    assert "on main" in text
    assert "elsewhere" not in text


def test_merge_commits_are_left_out(repo):
    repo.commit("feat: base")
    repo.tag("v0.1.1")
    repo.git("checkout", "-q", "-b", "topic")
    repo.commit("feat: from the branch")
    repo.git("checkout", "-q", "main")
    repo.commit("fix: on main")
    repo.git("merge", "-q", "--no-ff", "-m", "Merge branch 'topic'", "topic")

    text = repo.notes()

    assert "from the branch" in text
    assert "on main" in text
    assert "Merge branch" not in text


def test_an_empty_range_says_there_are_no_changes(repo):
    repo.commit("feat: released")
    repo.tag("v0.1.1")

    text = repo.notes(tag="v0.1.2")

    assert text.splitlines() == [f"Image: `{IMAGE}`", "", "No changes since v0.1.1."]


def test_empty_sections_are_left_out(repo):
    repo.commit("fix: only a fix")

    text = repo.notes()

    assert "### Bug fixes" in text
    assert "### Features" not in text
    assert "### Other changes" not in text


def test_main_prints_the_notes_and_returns_zero(repo, capsys):
    short_hash = repo.commit("feat: printed")

    code = release_notes.main(["--repo", str(repo.path), "--tag", "v0.1.5", "--image", IMAGE])

    out = capsys.readouterr().out
    assert code == 0
    assert out.splitlines()[0] == f"Image: `{IMAGE}`"
    assert f"- printed ({short_hash})" in out


def test_every_published_image_is_listed_in_order(repo, capsys):
    repo.commit("feat: published twice")
    hub = "taylormock03/mangarr:0.1.5"

    code = release_notes.main(["--repo", str(repo.path), "--tag", "v0.1.5", "--image", IMAGE, "--image", hub])

    lines = capsys.readouterr().out.splitlines()
    assert code == 0
    assert lines[:3] == [f"Image: `{IMAGE}`", f"Image: `{hub}`", ""]
