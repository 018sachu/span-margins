"""
Give the site's scripts and styles a new address whenever any of them changes: js/app.js -> js/app.js?v=<hash>.

    python tools/stamp_assets.py [site folder]

Browsers keep .js and .css files for 4 hours (Cloudflare's setting) but always fetch a fresh index.html, so after an
update a returning visitor would run the old script on the new page. The update job runs this just before
publishing; the stamped files are not committed.
"""
from __future__ import annotations

import hashlib
import re
import sys
from pathlib import Path

Q = r"(?:\?v=\w+)?"


def stamp(site: Path) -> str:
    js, css = sorted((site / "js").glob("*.js")), sorted((site / "css").glob("*.css"))
    imports = re.compile(rf'(from\s+"\./[\w-]+\.js){Q}"')
    links = re.compile(rf'((?:href|src)="/?(?:css|js)/[\w.-]+\.(?:css|js)){Q}"')
    # hash of the files without earlier stamps, so running it twice changes nothing
    text = {p: imports.sub(r'\1"', p.read_bytes().decode("utf-8")) for p in js + css}
    v = hashlib.sha256("\0".join(text.values()).replace("\r\n", "\n").encode()).hexdigest()[:10]
    for p in js:  # modules import each other: every import of a file needs the same address, or it loads twice
        p.write_bytes(imports.sub(rf'\g<1>?v={v}"', text[p]).encode("utf-8"))
    for p in site.glob("*.html"):
        p.write_bytes(links.sub(rf'\g<1>?v={v}"', p.read_bytes().decode("utf-8")).encode("utf-8"))
    return v


if __name__ == "__main__":
    folder = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parents[1] / "site"
    print("scripts and styles stamped ?v=" + stamp(folder))
