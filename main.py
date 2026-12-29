"""Sandbox entrypoint for predicted-stocks-week-01 (program/v1, Python 3.13, stdlib only).

Copies PREDICTED.json from /bot/PREDICTED.json (falling back to ./PREDICTED.json)
to /output/PREDICTED.json deterministically. No network access or secrets required.
"""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import sys


def main() -> int:
    bot_dir_env = os.environ.get("MAKEFUN_BOT_DIR", "").strip()
    output_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output"))
    output_dir.mkdir(parents=True, exist_ok=True)

    candidates: list[Path] = []
    if bot_dir_env:
        candidates.append(Path(bot_dir_env) / "PREDICTED.json")
    candidates.append(Path("/bot/PREDICTED.json"))
    candidates.append(Path(__file__).resolve().parent / "PREDICTED.json")
    candidates.append(Path("PREDICTED.json"))

    src: Path | None = None
    for candidate in candidates:
        if candidate.is_file():
            src = candidate
            break

    if src is None:
        print(
            f"PREDICTED.json not found in {[str(p) for p in candidates]}",
            file=sys.stderr,
        )
        return 1

    dst = output_dir / "PREDICTED.json"
    try:
        shutil.copyfile(src, dst)
    except OSError as exc:
        print(f"Failed to copy {src} to {dst}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
