"""Download Stormware's Pohoda XML schemas (data.xsd and everything it imports) into a folder.

They are not part of the repository (their license is unknown); with them the export tests also
validate the Pohoda files:

  .venv/bin/python scripts/fetch_pohoda_xsd.py /tmp/pohoda-xsd
  POHODA_XSD_DIR=/tmp/pohoda-xsd .venv/bin/pytest tests/test_exports.py
"""

import re
import sys
import urllib.request
from pathlib import Path

BASE = "https://www.stormware.cz/schema/version_2/"


def fetch(out: Path, start: str = "data.xsd") -> list[str]:
    out.mkdir(parents=True, exist_ok=True)
    todo, seen = [start], set()
    while todo:
        name = todo.pop()
        if name in seen:
            continue
        seen.add(name)
        path = out / name
        if not path.exists():
            path.write_bytes(urllib.request.urlopen(BASE + name, timeout=30).read())
        text = path.read_bytes().decode("cp1250", "replace")
        todo += [m for m in re.findall(r'schemaLocation="([^"/]+\.xsd)"', text)]
    return sorted(seen)


if __name__ == "__main__":
    names = fetch(Path(sys.argv[1] if len(sys.argv) > 1 else "pohoda-xsd"))
    print(f"{len(names)} schémat")
