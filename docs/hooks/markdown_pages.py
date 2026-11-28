"""Finish the Markdown copy of each page that mkdocs-llmstxt writes.

Each page's ``index.md`` gets its canonical URL and the docs version under
its title: the package version, and the git commit the site was built
from. The build fails when ``/llms.txt`` is missing, when a page has no
copy (it is missing from the plugin's ``sections``), or when a copy still
holds a snippet include (``--8<--``): agents and "Copy page as Markdown"
read these files, so they must match the page a reader sees. Redirect
stubs (``redirect:`` in the front matter) have no copy.
"""

from __future__ import annotations

import subprocess
import tomllib
from pathlib import Path
from typing import Any

from mkdocs.config.defaults import MkDocsConfig
from mkdocs.exceptions import PluginError
from mkdocs.plugins import event_priority
from mkdocs.structure.pages import Page

_pages: dict[Path, tuple[str, str]] = {}
_version = ""


def _commit(root: Path) -> str | None:
    """``main @ abc1234``, or the bare commit when HEAD is detached."""

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=root, capture_output=True, text=True, check=True
        ).stdout.strip()

    try:
        commit = git("rev-parse", "--short", "HEAD")
        branch = git("rev-parse", "--abbrev-ref", "HEAD")
    except (OSError, subprocess.CalledProcessError):
        return None
    return commit if branch in ("", "HEAD") else f"{branch} @ {commit}"


def on_config(config: MkDocsConfig) -> None:
    global _version
    root = Path(config.config_file_path).parent
    project = tomllib.loads((root / "pyproject.toml").read_text("utf-8"))
    package = project["project"]["version"]
    commit = _commit(root)
    _version = f"{package} ({commit})" if commit else package
    _pages.clear()


def on_post_page(output: str, *, page: Page, **kwargs: Any) -> str:
    if not page.meta.get("redirect"):
        copy = Path(page.file.abs_dest_path).with_suffix(".md")
        _pages[copy] = (page.title or "", page.canonical_url or "")
    return output


# After mkdocs-llmstxt, which writes the copies in its own on_post_build.
@event_priority(-100)
def on_post_build(config: MkDocsConfig) -> None:
    site = Path(config.site_dir)
    if not (site / "llms.txt").is_file():
        raise PluginError("mkdocs-llmstxt wrote no llms.txt. Check mkdocs.yml.")
    for copy, (title, url) in _pages.items():
        where = copy.relative_to(site)
        if not copy.is_file():
            raise PluginError(
                f"No Markdown copy for {where.parent}/. Add the page to the "
                "llmstxt sections in mkdocs.yml."
            )
        text = copy.read_text("utf-8")
        if "--8<--" in text:
            raise PluginError(
                f"{where} still holds a snippet include (--8<--). "
                "Check the include's path in the page."
            )
        if not text.startswith("# "):
            text = f"# {title}\n\n{text}"
        heading, _, body = text.partition("\n")
        line = f"URL: {url} · Version: {_version}"
        copy.write_text(f"{heading}\n\n{line}\n{body}", "utf-8")
