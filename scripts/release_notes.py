"""Print one version's section of CHANGELOG.md (heading excluded) for a release body.

    python scripts/release_notes.py 2.0.4
"""
import re
import sys
from pathlib import Path


def notes(version: str, text: str) -> str:
    m = re.search(rf"^## {re.escape(version)}\b[^\n]*\n(.*?)(?=^## |\Z)", text, re.S | re.M)
    return m.group(1).strip() if m else ""


if __name__ == "__main__":
    body = notes(sys.argv[1], (Path(__file__).resolve().parent.parent / "CHANGELOG.md").read_text(encoding="utf-8"))
    if not body:
        sys.exit(f"no CHANGELOG section for {sys.argv[1]}")
    print(body)
