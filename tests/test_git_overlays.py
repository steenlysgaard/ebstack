import re

import pytest

from ebstack import git_overlays
from ebstack.errors import EbstackError


def test_pr_overlay_is_cached_only_after_all_files_are_written(tmp_path, monkeypatch):
    folder = "easybuild/easyconfigs"
    git_calls = []
    fail = True

    def run_git(args):
        git_calls.append(args)

    def git_stdout(args):
        git_calls.append(args)
        if args[2] == "diff":
            return f"{folder}/a.eb\n{folder}/b.eb\n"
        if fail and args[-1].endswith("b.eb"):
            raise EbstackError("download interrupted")
        return "cached content\n"

    monkeypatch.setattr(git_overlays, "run_git", run_git)
    monkeypatch.setattr(git_overlays, "git_stdout", git_stdout)
    messages = []
    options = {
        "repo_url": "example-repo",
        "cache_dir": tmp_path,
        "report": messages.append,
    }

    with pytest.raises(EbstackError, match="download interrupted"):
        git_overlays.materialize_easyconfigs_prs(("42",), **options)
    assert not list(tmp_path.rglob("pr-42"))

    fail = False
    (overlay,) = git_overlays.materialize_easyconfigs_prs(("42",), **options)
    assert (overlay / "a.eb").read_text() == "cached content\n"
    assert (overlay / "b.eb").read_text() == "cached content\n"

    git_calls.clear()
    assert git_overlays.materialize_easyconfigs_prs(("42",), **options) == (overlay,)
    assert git_calls == []
    assert re.fullmatch(
        r"Using cached easybuild-easyconfigs PR #42 from \d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}",
        messages[-1],
    )
