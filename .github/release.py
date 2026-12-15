"""The newest CHANGELOG.md section as release parts: python3 .github/release.py NOTES_FILE -> prints "VERSION<TAB>TITLE"."""
import re
import sys
from pathlib import Path

FOOTER = """
**Updating:** in Claude Code, update the plugin from the `/plugin` menu. If you copied the folder, run `git pull` in it.

Needs Python 3.10 or newer. Tested on Windows and Linux, and developed on a Mac.
"""

text = Path(__file__).resolve().parent.parent.joinpath("CHANGELOG.md").read_text(encoding="utf-8")
m = re.search(r"^## (\d+\.\d+\.\d+): ([^\n]+)\n(.*?)(?=^## |\Z)", text, re.M | re.S)
if not m or not m[3].strip():
    sys.exit("CHANGELOG.md: the newest section needs a '## X.Y.Z: title' line and notes under it")
Path(sys.argv[1]).write_text(m[3].strip() + "\n" + FOOTER, encoding="utf-8")
print(f"{m[1]}\t{m[2].strip()}")
