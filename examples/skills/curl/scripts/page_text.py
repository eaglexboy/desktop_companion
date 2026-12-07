#!/usr/bin/env python3
"""Print the readable text of a saved HTML page, one part at a time.

Standard library only. The output is short enough for a model to read whole.
"""

from __future__ import annotations

import argparse
import re
import sys
from html.parser import HTMLParser

PART_CHARS = 2400
SKIPPED = {"script", "style", "noscript", "template", "svg", "nav", "header",
           "footer", "aside", "form", "button", "select", "iframe"}  # fmt: skip
BLOCKS = {"p", "div", "br", "li", "tr", "table", "section", "article", "main",
          "ul", "ol", "blockquote", "pre", "h1", "h2", "h3", "h4", "h5", "h6"}  # fmt: skip
MAIN = {"main", "article"}
ENOUGH_IN_MAIN = 500  # characters; less, and the whole page is used


class PageText(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title: list[str] = []
        self.everything: list[str] = []
        self.main: list[str] = []
        self._skipped: list[str] = []
        self._in_main = 0
        self._in_title = False

    def _add(self, text: str) -> None:
        self.everything.append(text)
        if self._in_main:
            self.main.append(text)

    def handle_starttag(self, tag: str, attrs: list) -> None:
        if tag in SKIPPED:
            self._skipped.append(tag)
        elif tag == "title":
            self._in_title = True
        else:
            self._in_main += tag in MAIN
            if tag in BLOCKS:
                self._add("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in SKIPPED:
            # closes the nearest one, and any left open inside it
            if tag in self._skipped:
                while self._skipped.pop() != tag:
                    pass
        elif tag == "title":
            self._in_title = False
        else:
            if tag in BLOCKS:
                self._add("\n")
            if tag in MAIN and self._in_main:
                self._in_main -= 1

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title.append(data)
        elif not self._skipped:
            self._add(data)


def tidy(pieces: list[str]) -> str:
    lines = (" ".join(line.split()) for line in "".join(pieces).split("\n"))
    return "\n".join(line for line in lines if line)


def page_text(html: str) -> tuple[str, str]:
    parser = PageText()
    parser.feed(html)
    parser.close()
    main = tidy(parser.main)
    body = main if len(main) >= ENOUGH_IN_MAIN else tidy(parser.everything)
    return " ".join("".join(parser.title).split()), body


def parts(text: str, size: int = PART_CHARS) -> list[str]:
    """`text` in pieces of at most `size`, cut at a line or word where possible."""
    found = []
    while len(text) > size:
        cut = max(text.rfind("\n", 0, size), text.rfind(" ", 0, size))
        if cut < size // 2:
            cut = size
        found.append(text[:cut].rstrip())
        text = text[cut:].lstrip()
    return [*found, text] if text else found


def decode(raw: bytes) -> str:
    named = re.search(rb"charset=[\"']?([A-Za-z0-9_-]+)", raw[:4096])
    for encoding in (named.group(1).decode() if named else "utf-8", "utf-8"):
        try:
            return raw.decode(encoding)
        except (LookupError, UnicodeDecodeError):
            pass
    return raw.decode("utf-8", errors="replace")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Readable text of an HTML file.")
    ap.add_argument("file")
    ap.add_argument("--part", type=int, default=1)
    args = ap.parse_args(argv)
    try:
        with open(args.file, "rb") as handle:
            raw = handle.read()
    except OSError as exc:
        print(f"cannot read {args.file}: {exc.strerror}", file=sys.stderr)
        return 1
    title, body = page_text(decode(raw))
    pieces = parts(body)
    if not pieces:
        print(
            "no readable text (the page may need JavaScript)", file=sys.stderr
        )
        return 1
    if not 1 <= args.part <= len(pieces):
        print(f"there are {len(pieces)} parts", file=sys.stderr)
        return 1
    print(f"Title: {title}\nPart {args.part} of {len(pieces)}\n")
    print(pieces[args.part - 1])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
