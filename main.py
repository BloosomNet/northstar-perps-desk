"""Deterministic sandbox entrypoint for Northstar Perps Desk (stdlib only).

Copies PREDICTED.json from MAKEFUN_BOT_DIR (default /bot) to
MAKEFUN_OUTPUT_DIR (default /output) without network access or side effects.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys


def copy_predicted_receipt(bot_dir: Path, output_dir: Path) -> Path:
    src = bot_dir / "PREDICTED.json"
    if not src.is_file():
        raise FileNotFoundError(f"Missing PREDICTED.json in {bot_dir}")

    raw = src.read_bytes()
    parsed = json.loads(raw.decode("utf-8"))
    if not isinstance(parsed, dict) or not isinstance(parsed.get("handle"), str) or not parsed["handle"].strip():
        raise ValueError("PREDICTED.json must be a JSON object with a non-empty string 'handle'")

    output_dir.mkdir(parents=True, exist_ok=True)
    dst = output_dir / "PREDICTED.json"
    tmp = output_dir / ".PREDICTED.json.tmp"
    tmp.write_bytes(raw)
    os.replace(tmp, dst)
    return dst


def main() -> int:
    bot_dir = Path(os.environ.get("MAKEFUN_BOT_DIR", "").strip() or "/bot")
    output_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "").strip() or "/output")
    dst = copy_predicted_receipt(bot_dir, output_dir)
    print(json.dumps({"event": "copied_predicted_json", "output": str(dst)}, sort_keys=True))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(json.dumps({"event": "error", "error": str(exc)}, sort_keys=True), file=sys.stderr)
        raise SystemExit(1)
