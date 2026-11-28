"""Prepare a page's HTML before mkdocs-llmstxt turns it into Markdown.

mkdocs.yml sets this as the plugin's ``preprocess``, with ``autoclean``
off: the plugin's clean-up drops tab labels, so the labels are kept here
first, as a bold line above each tab's content. Mermaid blocks get their
language, so the Markdown fence says ``mermaid``. Then the plugin's own
clean-up runs.
"""

from bs4 import BeautifulSoup
from mkdocs_llmstxt import autoclean


def preprocess(soup: BeautifulSoup, output: str) -> None:
    for tabs in soup.select("div.tabbed-set"):
        labels = tabs.select(".tabbed-labels > label")
        blocks = tabs.select(".tabbed-content > .tabbed-block")
        for label, block in zip(labels, blocks):
            line = soup.new_tag("p")
            name = soup.new_tag("strong")
            name.string = label.get_text(" ", strip=True)
            line.append(name)
            block.insert(0, line)
    for diagram in soup.select("pre.mermaid"):
        diagram["class"] = [*diagram.get("class", []), "language-mermaid"]
    autoclean(soup)
