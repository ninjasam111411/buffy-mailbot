#!/usr/bin/env python3
"""Apply every edit set in tools/edits_*.py and prove the result byte for byte.

Temporary tooling: it exists only because buffy_bot.py and tests/test_bot.py are
too large to post through the API. Nothing is written unless every replacement
matches exactly once and every resulting file matches the verified copy's hash.
"""

from __future__ import annotations

import hashlib
import importlib.util
import sys
from pathlib import Path

EXPECTED = {
    "buffy_bot.py": "b33f730b0955e7f4f106ea0c1910eb9986089e3f",
    "tests/test_bot.py": "0f8caf1dbb2410acf029b4cac25f2c448203297b",
}


def load(path: Path):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.EDITS


def blob_sha(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def main(argv) -> int:
    root = Path(argv[1] if len(argv) > 1 else ".")
    edits = [
        item
        for path in sorted((root / "tools").glob("edits_*.py"))
        for item in load(path)
    ]
    print(f"{len(edits)} edit(s) to apply")

    files = {}
    for path, label, old, new in edits:
        text = files.get(path)
        if text is None:
            text = (root / path).read_text(encoding="utf-8")
        count = text.count(old)
        if count != 1:
            print(f"FAIL {path}: {label!r} matched {count} times, expected 1")
            return 1
        files[path] = text.replace(old, new, 1)

    for path, text in files.items():
        data = text.encode("utf-8")
        seen = blob_sha(data)
        print(f"{path}: {len(data)} bytes, blob {seen}")
        if seen != EXPECTED.get(path):
            print(f"FAIL {path}: expected {EXPECTED.get(path)}")
            return 1

    for path, text in files.items():
        (root / path).write_bytes(text.encode("utf-8"))
    print("all edits applied and verified")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
