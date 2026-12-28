"""Sandbox entrypoint for predicted-options-all-week-01 (program/v1, Python 3.13).

The grading sandbox is network-isolated with no secrets; the only scored
duty here is to publish the signed bind receipt: copy PREDICTED.json from
the repository root (/bot) to /output/PREDICTED.json so make.fun can verify
the handle, the far-below-touch bind order, and the predicted.gg signature.

Live trading runs off-box in bot/live_bot.py, driven by CT_API_KEY and
RACE_COMMIT8 from the local environment (never committed).
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import sys

MAX_RECEIPT_BYTES = 16384  # the scorer's bind_file cap; refuse to ship a fat receipt


def main() -> int:
    bot_dir = Path(os.environ.get("MAKEFUN_BOT_DIR", "/bot"))
    output_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output"))
    output_dir.mkdir(parents=True, exist_ok=True)
    src = bot_dir / "PREDICTED.json"
    dst = output_dir / "PREDICTED.json"
    try:
        shutil.copyfile(src, dst)
    except OSError as exc:
        print(f"PREDICTED.json could not be copied from {bot_dir}: {exc}", file=sys.stderr)
        return 1
    # Fail loudly on a receipt the scorer would refuse anyway (valid JSON,
    # within the size cap, carrying handle + order + receipt keys).
    try:
        doc = json.loads(dst.read_text(encoding="utf-8"))
        size = dst.stat().st_size
        missing = [k for k in ("handle", "order", "receipt") if k not in doc]
        if missing:
            print(f"PREDICTED.json missing keys: {missing}", file=sys.stderr)
            return 1
        if size > MAX_RECEIPT_BYTES:
            print(f"PREDICTED.json too large: {size} > {MAX_RECEIPT_BYTES}", file=sys.stderr)
            return 1
        print(f"published {dst} ({size} bytes, handle={doc['handle']})")
    except (OSError, ValueError) as exc:
        print(f"PREDICTED.json failed validation: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
