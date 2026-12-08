"""Fail CI when a dependency file isn't plain UTF-8.

Windows PowerShell 5.1 writes UTF-16 for `pip freeze > requirements.txt`.
pip still reads it, but GitHub shows the file as binary, so dependency
changes can't be reviewed. This has slipped in twice.

Usage: python scripts/check_text_files.py [files...]
"""
import sys
from pathlib import Path

DEFAULT_FILES = ["requirements.txt", "requirements-dev.txt"]


def problem(path: Path) -> str | None:
    raw = path.read_bytes()
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")) or b"\x00" in raw:
        return "is UTF-16; save it as UTF-8"
    if raw.startswith(b"\xef\xbb\xbf"):
        return "starts with a UTF-8 byte-order mark; save it as UTF-8 without BOM"
    try:
        raw.decode("utf-8")
    except UnicodeDecodeError:
        return "is not valid UTF-8"
    return None


def main(args: list[str]) -> int:
    root = Path(__file__).resolve().parents[1]
    failed = False
    for name in args or DEFAULT_FILES:
        path = root / name
        message = problem(path)
        if message:
            failed = True
            print(f"{name} {message}")
    if not failed:
        print("Dependency files are UTF-8.")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
