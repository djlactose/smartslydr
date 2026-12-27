"""The release workflow must not publish without new written notes."""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / ".github" / "scripts" / "release-notes.sh"


@pytest.fixture
def repo(tmp_path):
    """An empty git repository with helpers to commit, tag and run the script."""

    class Repo:
        path = tmp_path / "repo"
        output = tmp_path / "out.md"

        def git(self, *args):
            env = {
                **os.environ,
                "GIT_AUTHOR_NAME": "t",
                "GIT_AUTHOR_EMAIL": "t@example.com",
                "GIT_COMMITTER_NAME": "t",
                "GIT_COMMITTER_EMAIL": "t@example.com",
                "GIT_CONFIG_GLOBAL": os.devnull,
            }
            subprocess.run(
                ["git", *args], cwd=self.path, env=env, check=True, capture_output=True
            )

        def write(self, channel, text):
            notes = self.path / "release-notes" / f"{channel}.md"
            notes.parent.mkdir(exist_ok=True)
            notes.write_text(text, encoding="utf-8")

        def release(self, tag):
            self.git("add", "-A")
            self.git("commit", "--allow-empty", "-m", tag)
            self.git("tag", tag)

        def run(self, channel):
            return subprocess.run(
                [shutil.which("bash"), str(SCRIPT), channel, str(self.output)],
                cwd=self.path,
                capture_output=True,
                text=True,
                check=False,
            )

    repo = Repo()
    repo.path.mkdir()
    repo.git("init", "-q")
    repo.release("v0.3.1-beta.6")  # from before the notes files existed
    return repo


@pytest.mark.parametrize("channel", ["beta", "stable"])
def test_new_notes_are_used(repo, channel):
    text = "## What's new\n\n- **Größer.** `code` & \"quotes\" $HOME\n"
    repo.write(channel, text)
    result = repo.run(channel)
    assert result.returncode == 0, result.stdout + result.stderr
    assert repo.output.read_text(encoding="utf-8") == text


@pytest.mark.parametrize("text", [None, "", "\n  \n", "<!-- write\nhere -->\n"])
def test_missing_or_empty_notes_stop_the_release(repo, text):
    if text is not None:
        repo.write("beta", text)
    result = repo.run("beta")
    assert result.returncode == 1
    assert "::error file=release-notes/beta.md::" in result.stdout
    assert not repo.output.exists()


@pytest.mark.parametrize("now", ["- One.\n", "\n-  One.\n\n<!-- x -->\n"])
def test_used_notes_stop_the_release(repo, now):
    repo.write("beta", "- One.\n")
    repo.release("v0.3.1-beta.7")
    repo.write("beta", "- Two.\n")
    repo.release("v0.3.1-beta.8")
    repo.write("beta", now)
    result = repo.run("beta")
    assert result.returncode == 1
    assert "already used for v0.3.1-beta.7" in result.stdout


def test_stable_notes_may_be_written_during_the_betas(repo):
    repo.write("beta", "- One.\n")
    repo.write("stable", "- All of it.\n")
    repo.release("v0.3.1-beta.7")
    assert repo.run("stable").returncode == 0
    repo.release("v0.3.1")
    assert repo.run("stable").returncode == 1


def test_a_stable_tag_does_not_use_up_beta_notes(repo):
    repo.write("beta", "- Next beta.\n")
    repo.release("v0.3.1")
    assert repo.run("beta").returncode == 0


def test_unknown_channel_is_refused(repo):
    assert repo.run("nightly").returncode == 2
