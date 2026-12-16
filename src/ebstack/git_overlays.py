from __future__ import annotations

import os
import subprocess
from collections.abc import Callable
from contextlib import ExitStack
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

from platformdirs import user_cache_dir

from .errors import EbstackError


def cache_root() -> Path:
    return Path(user_cache_dir("ebstack"))


def materialize_easyconfigs_prs(
    prs: tuple[str, ...],
    *,
    repo_url: str,
    cache_dir: Path | None = None,
    report: Callable[[str], None] | None = None,
) -> tuple[Path, ...]:
    return materialize_prs(
        prs,
        repo_url=repo_url,
        repo_name="easybuild-easyconfigs",
        overlay_subdir="easybuild/easyconfigs",
        cache_dir=cache_dir,
        report=report,
    )


def materialize_easyblocks_prs(
    prs: tuple[str, ...],
    *,
    repo_url: str,
    cache_dir: Path | None = None,
    report: Callable[[str], None] | None = None,
) -> tuple[Path, ...]:
    return materialize_prs(
        prs,
        repo_url=repo_url,
        repo_name="easybuild-easyblocks",
        overlay_subdir="easybuild/easyblocks",
        cache_dir=cache_dir,
        report=report,
    )


def materialize_prs(
    prs: tuple[str, ...],
    *,
    repo_url: str,
    repo_name: str,
    overlay_subdir: str,
    cache_dir: Path | None = None,
    report: Callable[[str], None] | None = None,
) -> tuple[Path, ...]:
    if not prs:
        return ()

    root = cache_dir or cache_root()
    remote_key = sha256(repo_url.encode()).hexdigest()
    overlays_dir = root / "pr-overlays" / repo_name / remote_key
    overlays_dir.mkdir(parents=True, exist_ok=True)

    overlays: list[Path] = []
    repo_dir: Path | None = None
    with ExitStack() as temporary:
        for pr in prs:
            overlay = overlays_dir / f"pr-{pr}"
            overlay_root = overlay / overlay_subdir
            if overlay_root.is_dir():
                if report is not None:
                    cached_at = datetime.fromtimestamp(overlay.stat().st_mtime, tz=UTC)
                    timestamp = cached_at.astimezone().strftime("%Y-%m-%d %H:%M:%S")
                    report(f"Using cached {repo_name} PR #{pr} from {timestamp}")
            else:
                if repo_dir is None:
                    checkout = temporary.enter_context(
                        TemporaryDirectory(dir=overlays_dir)
                    )
                    repo_dir = Path(checkout) / "repo"
                    run_git(
                        [
                            "clone",
                            "--filter=blob:none",
                            "--no-checkout",
                            "--single-branch",
                            "--branch",
                            "develop",
                            "--no-tags",
                            repo_url,
                            str(repo_dir),
                        ]
                    )
                if report is not None:
                    report(f"Checking out {repo_name} PR #{pr}")
                publish_overlay(repo_dir, pr, overlay, overlay_subdir)
            overlays.append(overlay_root)

    return tuple(overlays)


def publish_overlay(
    repo_dir: Path, pr: str, overlay: Path, overlay_subdir: str
) -> None:
    pr_ref = f"refs/pr/{pr}"
    run_git(["-C", str(repo_dir), "fetch", "origin", f"+pull/{pr}/head:{pr_ref}"])
    changed = git_stdout(
        [
            "-C",
            str(repo_dir),
            "diff",
            "--name-only",
            "--diff-filter=AMCR",
            f"origin/develop...{pr_ref}",
            "--",
            overlay_subdir,
        ]
    ).splitlines()
    if not changed:
        raise EbstackError(f"PR #{pr} does not change files under {overlay_subdir}")

    with TemporaryDirectory(dir=overlay.parent) as directory:
        staged = Path(directory) / overlay.name
        for changed_file in changed:
            target = staged / changed_file
            target.parent.mkdir(parents=True, exist_ok=True)
            content = git_stdout(
                ["-C", str(repo_dir), "show", f"{pr_ref}:{changed_file}"]
            )
            target.write_text(content, encoding="utf-8")

        os.utime(staged)
        try:
            staged.rename(overlay)
        except OSError:
            # Another invocation may have published the same overlay first.
            if not (overlay / overlay_subdir).is_dir():
                raise


def run_git(args: list[str]) -> None:
    try:
        completed = subprocess.run(
            ["git", *args], text=True, capture_output=True, check=False
        )
    except OSError as err:
        raise EbstackError(f"Failed to run git: {err}") from err
    if completed.returncode != 0:
        stderr = completed.stderr.strip()
        raise EbstackError(f"git {' '.join(args)} failed: {stderr}")


def git_stdout(args: list[str]) -> str:
    try:
        completed = subprocess.run(
            ["git", *args], text=True, capture_output=True, check=False
        )
    except OSError as err:
        raise EbstackError(f"Failed to run git: {err}") from err
    if completed.returncode != 0:
        stderr = completed.stderr.strip()
        raise EbstackError(f"git {' '.join(args)} failed: {stderr}")
    return completed.stdout
