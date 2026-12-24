#!/usr/bin/env python3
"""Inline the vendored map libraries (vendor/) into index.html between <!-- vendor:begin --> and <!-- vendor:end -->.

The page's CSP is built by phone_remote.load_page() from the sha256 of every plain <script> and <style> block, so each library
goes in as its own plain block (no attributes; an attribute would leave it out of the CSP). Nothing loads from a CDN.
Run again after updating a file in vendor/, then restart phone-remote (the page is read once at start).
  python3 -I build_page_vendor.py
The trailing "sourceMappingURL" comment of each file is dropped (the .map files are not shipped). A file that holds a closing
</script> or </style>, or "<!--", is refused, since it would end its block early.
"""
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
PAGE = os.path.join(HERE, "index.html")
BEGIN, END = "<!-- vendor:begin -->", "<!-- vendor:end -->"
FILES = (("style", "vendor/maplibre-gl.css"), ("script", "vendor/maplibre-gl.js"),
         ("script", "vendor/pmtiles.js"), ("script", "vendor/basemaps.js"))
MAPLINE = re.compile(r"\n?(//# sourceMappingURL=[^\n]*|/\*# sourceMappingURL=[^\n]*?\*/)\s*$")


def block(tag, rel):
    with open(os.path.join(HERE, rel), encoding="utf-8") as f:
        text = f.read()
    low = text.lower()
    for bad in ("</script", "</style", "<!--", "<script", "<style"):
        if bad in low:
            sys.exit(f"refused: {rel} contains {bad!r}")
    text = MAPLINE.sub("", text.rstrip()) + "\n"
    return f"<{tag}>/* {rel} */\n{text}</{tag}>"


def main():
    with open(PAGE, encoding="utf-8") as f:
        page = f.read()
    if page.count(BEGIN) != 1 or page.count(END) != 1 or page.index(BEGIN) > page.index(END):
        sys.exit(f"index.html needs exactly one {BEGIN} ... {END} pair")
    inner = "\n".join(block(tag, rel) for tag, rel in FILES)
    a, b = page.index(BEGIN) + len(BEGIN), page.index(END)
    out = page[:a] + "\n" + inner + "\n" + page[b:]
    tmp = PAGE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(out)
    os.replace(tmp, PAGE)
    print(f"index.html: {len(FILES)} vendor blocks, {len(inner.encode())} bytes between the markers")


if __name__ == "__main__":
    main()
