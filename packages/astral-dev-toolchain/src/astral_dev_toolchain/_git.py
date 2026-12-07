"""Fetch pinned tool sources and discover upstream tags."""

import logging
import os
import re
import subprocess
import time
from collections.abc import Callable, Collection
from pathlib import Path
from tempfile import TemporaryDirectory

from astral_dev_toolchain_core import Tool

logger = logging.getLogger(__name__)


class GitError(RuntimeError):
    pass


def checkout(tool: Tool, destination: Path) -> None:
    if not re.fullmatch(r"https://[A-Za-z0-9.-]+(?:/[A-Za-z0-9_.-]+)+", tool.tool.repo):
        raise GitError(f"expected a public HTTPS repository for {tool.tool.name}")

    # Tool definitions can come from pull requests. Fetch anonymously, without
    # inheriting host credentials, URL rewrites, hooks, or checkout filters.
    with TemporaryDirectory() as repo:
        env = {
            "PATH": os.environ["PATH"],
            "HOME": repo,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_ALLOW_PROTOCOL": "https",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_LFS_SKIP_SMUDGE": "1",
        }

        def git(*args: str) -> str:
            return subprocess.check_output(
                ["git", *args], cwd=repo, env=env, text=True
            ).strip()

        git(
            "clone",
            "--no-checkout",
            "--template=",
            "--depth=1",
            "--branch",
            tool.source.tag,
            "--",
            tool.tool.repo,
            ".",
        )
        actual = git("rev-parse", "HEAD")
        if actual != tool.source.commit:
            raise GitError(
                f"source commit mismatch for {tool.tool.name}: "
                f"expected {tool.source.commit}, got {actual}"
            )

        # Export only tracked files, without running post-checkout hooks.
        git("read-tree", actual)
        git("checkout-index", "--all", f"--prefix={destination}/")


class Git:
    def tags(
        self,
        repo: str,
        prefix: str = "",
        *,
        include: Callable[[str], bool] | None = None,
    ) -> dict[str, str]:
        patterns = (f"refs/tags/{prefix}*",) if prefix else ()
        return {
            tag: commit
            for tag, commit in self._read_refs(repo, patterns).items()
            if tag.startswith(prefix) and (include is None or include(tag))
        }

    def resolve_tags(self, repo: str, tags: Collection[str]) -> dict[str, str]:
        """Read fresh tag IDs together, omitting tags that no longer exist."""
        if not tags:
            return {}
        patterns = [
            ref for tag in tags for ref in (f"refs/tags/{tag}", f"refs/tags/{tag}^{{}}")
        ]
        refs = self._read_refs(repo, patterns)
        return {tag: refs[tag] for tag in tags if tag in refs}

    def _read_refs(self, repo: str, patterns: Collection[str]) -> dict[str, str]:
        refs: dict[str, str] = {}
        for line in self._ls_remote(repo, patterns).splitlines():
            match = re.fullmatch(r"([0-9a-f]{40}|[0-9a-f]{64})\trefs/tags/(\S+)", line)
            if match is None:
                raise GitError(f"invalid git ls-remote response for {repo}")
            commit, tag = match.groups()
            if tag in refs and refs[tag] != commit:
                raise GitError(f"tag changed during discovery: {repo}/{tag}")
            refs[tag] = commit
        for tag in refs:
            if tag.endswith("^{}") and tag[:-3] not in refs:
                raise GitError(f"peeled tag without a reference: {repo}/{tag}")
        return {
            tag: refs.get(f"{tag}^{{}}", commit)
            for tag, commit in refs.items()
            if not tag.endswith("^{}")
        }

    def _ls_remote(self, repo: str, patterns: Collection[str]) -> str:
        # Honor Git's configured transports and credentials, without prompting.
        env = os.environ | {
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_ASKPASS": "",
            "SSH_ASKPASS": "",
        }
        command = [
            "git",
            "ls-remote",
            "--tags",
            "--sort=v:refname",
            "--",
            repo,
            *patterns,
        ]
        logger.debug("git ls-remote: %s (refs %s)", repo, patterns or "all tags")
        started = time.monotonic()
        try:
            result = subprocess.run(
                command, env=env, capture_output=True, text=True, check=True, timeout=30
            )
        except subprocess.TimeoutExpired as error:
            raise GitError(
                f"git ls-remote timed out after 30 seconds: {repo}"
            ) from error
        except subprocess.CalledProcessError as error:
            raise GitError(
                f"git ls-remote failed for {repo}: {error.stderr.strip()}"
            ) from error
        except OSError as error:
            raise GitError(f"cannot run git ls-remote for {repo}: {error}") from error
        logger.debug(
            "git ls-remote: %s completed in %.1fs", repo, time.monotonic() - started
        )
        return result.stdout
